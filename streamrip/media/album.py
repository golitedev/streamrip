import asyncio
import glob
import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field, replace
from pathlib import Path
from string import Formatter
from weakref import WeakValueDictionary

import aiohttp
import mutagen

from .. import progress
from ..client import Client
from ..config import Config
from ..db import Database, Downloads
from ..exceptions import NonStreamableError
from ..filepath_utils import clean_filepath, disambiguated_name
from ..integrity import FlacIntegrityError, file_identity, validate_flac
from ..metadata import AlbumMetadata
from ..metadata.tagger import qobuz_album_signature, qobuz_file_ids
from ..metadata.util import get_album_track_ids
from .artwork import artwork_session, download_artwork, relocate_artwork_tempdir
from .booklet import download_booklets
from .media import Media, Pending
from .qobuz_metadata import QobuzMetadataArchive
from .semaphore import global_download_semaphore
from .track import PendingTrack

logger = logging.getLogger("streamrip")
_album_locks: WeakValueDictionary = WeakValueDictionary()


def _album_signatures(paths):
    signatures = set()
    for path in paths:
        try:
            audio = mutagen.File(path)
        except (OSError, mutagen.MutagenError):
            continue
        if audio is not None:
            signatures.add(qobuz_album_signature(audio))
    return signatures


async def rip_album_batches(batches):
    failed = 0
    for batch in batches:
        for result in await asyncio.gather(*batch, return_exceptions=True):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                logger.error("Album download failed: %s", result)
                failed += 1
    if failed:
        raise RuntimeError(f"{failed} album download(s) failed or were incomplete")


def format_album_folder(
    root: str, meta: AlbumMetadata, config: Config, template: str | None = None
) -> str:
    paths = config.session.filepaths
    return os.path.join(
        root,
        clean_filepath(
            meta.format_folder_path(template or paths.folder_format),
            paths.restrict_characters,
        ),
    )


def _with_downloaded_quality(meta: AlbumMetadata, paths) -> AlbumMetadata:
    quality = []
    containers = set()
    for path in paths:
        audio = mutagen.File(path)
        rate = getattr(audio.info, "sample_rate", 0) if audio is not None else 0
        if not rate:
            raise ValueError(f"Cannot determine audio quality for {path}")
        quality.append((getattr(audio.info, "bits_per_sample", 0) or 0, rate))
        container = Path(path).suffix[1:].upper()
        if container == "M4A":
            container = (
                "ALAC" if getattr(audio.info, "codec", None) == "alac" else "AAC"
            )
        containers.add(container)

    # Compare bit depth first and take the sample rate from that same track.
    bits, rate = max(quality)
    info = replace(
        meta.info,
        bit_depth=bits or None,
        sampling_rate=rate / 1000 if rate % 1000 else rate // 1000,
        container=containers.pop() if len(containers) == 1 else "Mixed",
    )
    return replace(meta, info=info)


def plan_album_folder_rename(folder: Path, meta: AlbumMetadata, paths, config: Config):
    template = config.session.filepaths.folder_format
    fields = {name for _, name, _, _ in Formatter().parse(template)}
    if fields.intersection({"bit_depth", "sampling_rate", "format", "container"}):
        meta = _with_downloaded_quality(meta, paths)
    try:
        relative = Path(format_album_folder("", meta, config))
    except KeyError as error:
        raise ValueError(f"Unknown album folder template field: {error}") from None
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError("Album folder template must produce a relative album path")

    downloads = config.session.downloads
    root = Path(downloads.folder).expanduser().resolve()
    if downloads.source_subdirectories:
        root = (root / "Qobuz").resolve()
    if folder == root:
        raise ValueError(f"Cannot rename the configured download root: {root}")
    if folder.is_relative_to(root):
        return root, root / relative
    if len(relative.parts) != 1:
        raise ValueError("Set --folder to the library root for a nested album template")
    return None, folder.parent / relative


def _read_album_folder(folder: Path, album_id: str, recorded: dict[str, str]):
    files: dict[str, str] = {}
    other_editions = set()
    if not folder.is_dir():
        return files, other_editions
    known_paths = {str(folder / path): track for track, path in recorded.items()}
    entries = list(folder.iterdir())
    for entry in entries.copy():
        if (
            entry.is_dir()
            and not entry.is_symlink()
            and re.fullmatch(r"Disc \d+", entry.name, re.IGNORECASE)
        ):
            entries.extend(entry.iterdir())
    for path in sorted(entries):
        if (
            path.is_symlink()
            or not path.is_file()
            or path.suffix.lower()
            not in {
                ".flac",
                ".mp3",
                ".m4a",
                ".ogg",
                ".opus",
            }
        ):
            continue
        try:
            audio = mutagen.File(path)
        except (OSError, mutagen.MutagenError):
            continue
        if audio is None:
            continue
        release_id, track_id = qobuz_file_ids(audio)
        if release_id is not None and release_id != album_id:
            other_editions.add(release_id)
        elif release_id == album_id and track_id:
            if track_id not in files or str(path) in known_paths:
                files[track_id] = str(path)
        elif (known := known_paths.get(str(path))) and track_id in (None, known):
            files[known] = str(path)
    return files, other_editions


def _find_qobuz_album_folder(root, advertised, meta, config, db, expected):
    root_path = Path(root).resolve()
    requested = Path(advertised)
    destination = requested.resolve()
    if destination == root_path or not destination.is_relative_to(root_path):
        raise ValueError(f"Album folder must be inside the download root: {advertised}")
    marker = "STREAMRIPGLOB"
    template = config.session.filepaths.folder_format
    parts = []
    for literal, name, spec, conversion in Formatter().parse(template):
        parts.append(literal.replace("{", "{{").replace("}", "}}"))
        if name in {"albumartist", "format", "container", "bit_depth", "sampling_rate"}:
            parts.append(marker)
        elif name is not None:
            convert = f"!{conversion}" if conversion else ""
            parts.append("{" + name + convert + (f":{spec}" if spec else "") + "}")
    pattern = glob.escape(
        format_album_folder(root, meta, config, "".join(parts))
    ).replace(marker, "*")
    indexed, tracks = (None, {})
    if isinstance(db.downloads, Downloads):
        indexed, tracks = db.downloads.album_files(
            str(root_path), "qobuz", meta.info.id
        )
    indexed_path = Path(indexed).resolve() if indexed is not None else None
    candidates = [requested]
    if indexed_path is not None:
        candidates.append(indexed_path)
    candidates.extend(Path(path) for path in sorted(glob.iglob(pattern)))
    best = (requested, {})
    requested_conflict = False
    seen = set()
    for candidate in candidates:
        path = candidate.resolve()
        if path in seen or path == root_path or not path.is_relative_to(root_path):
            continue
        seen.add(path)
        recorded = tracks if indexed_path is not None and path == indexed_path else {}
        found, others = _read_album_folder(candidate, meta.info.id, recorded)
        if candidate == requested:
            requested_conflict = bool(others)
        matching = {track: file for track, file in found.items() if track in expected}
        if not others and len(matching) > len(best[1]):
            best = candidate, matching
    if not best[1] and requested_conflict:
        target = requested.with_name(disambiguated_name(requested.name, meta.info.id))
        tracks, others = _read_album_folder(target, meta.info.id, {})
        if others:
            raise ValueError(
                f"Album destination contains another Qobuz release: {target}"
            )
        best = (
            target,
            {track: path for track, path in tracks.items() if track in expected},
        )
    return str(best[0]), best[1]


@dataclass(slots=True)
class Album(Media):
    meta: AlbumMetadata
    tracks: list[PendingTrack]
    config: Config
    # folder where the tracks will be downloaded
    folder: str
    db: Database
    folder_root: str | None = None
    downloaded_paths: list[str] = field(init=False, default_factory=list)
    existing_files: dict[str, str] | None = None
    expected_ids: tuple[str, ...] = ()
    qobuz_client: Client | None = None
    qobuz_metadata: QobuzMetadataArchive | None = field(default=None, repr=False)

    async def rip(self):
        if self.qobuz_client is None:
            return await super(Album, self).rip()
        key = (Path(self.folder_root).resolve(), self.meta.info.id)
        lock = _album_locks.setdefault(key, asyncio.Lock())
        async with lock:
            await self._prepare_qobuz_folder()
            await super(Album, self).rip()

    async def _prepare_qobuz_folder(self):
        self.folder, self.existing_files = await asyncio.to_thread(
            _find_qobuz_album_folder,
            self.folder_root,
            self.folder,
            self.meta,
            self.config,
            self.db,
            set(self.expected_ids),
        )
        try:
            self._remember_files()
        except sqlite3.IntegrityError:
            current = Path(self.folder)
            self.folder = str(
                current.with_name(disambiguated_name(current.name, self.meta.info.id))
            )
            self.existing_files, others = _read_album_folder(
                Path(self.folder), self.meta.info.id, {}
            )
            if others:
                raise ValueError(
                    f"Album destination contains another Qobuz release: {self.folder}"
                )
            self._remember_files()
        if not self.config.session.database.downloads_enabled:
            self.existing_files.clear()
        os.makedirs(self.folder, exist_ok=True)
        cover = Path(self.folder) / "cover.jpg"
        if not self.meta.covers.empty() and cover.is_file() and cover.stat().st_size:
            self.meta.covers.set_largest_path(str(cover))
        embed, _ = await download_artwork(
            await artwork_session(self.qobuz_client),
            self.folder,
            self.meta.covers,
            self.config.session.artwork,
            for_playlist=False,
        )
        for pending in self.tracks:
            pending.folder = self.folder
            pending.cover_path = embed

    async def preprocess(self):
        progress.add_title(self.meta.album)

    async def _verify_reused_flac(self, path: Path, identity):
        database = self.db.downloads
        if isinstance(database, Downloads) and await asyncio.to_thread(
            database.verified_flac, identity
        ):
            return
        async with global_download_semaphore(self.config.session.downloads):
            await validate_flac(
                path,
                repair=False,
                timeout=self.config.session.qobuz.flac_validation_timeout,
            )
        if await asyncio.to_thread(file_identity, path) != identity:
            raise FlacIntegrityError(
                f"FLAC changed during resume verification: {path.name}"
            )
        if isinstance(database, Downloads):
            await asyncio.to_thread(database.verified_flac, identity, record=True)

    async def download(self):
        reused = set(self.existing_files.values()) if self.existing_files else set()

        async def _resolve_and_download(pending: PendingTrack) -> str | None:
            item = str(pending.id) if self.existing_files is not None else None
            replacing = None
            identity = None
            if item is not None and item in self.existing_files:
                path = Path(self.existing_files[item])
                if (
                    path.suffix.lower() != ".flac"
                    or not self.config.session.qobuz.verify_flac
                ):
                    return str(path)
                try:
                    identity = await asyncio.to_thread(file_identity, path)
                    await self._verify_reused_flac(path, identity)
                except (FlacIntegrityError, OSError, mutagen.MutagenError) as error:
                    self.existing_files.pop(item)
                    logger.warning(
                        "Reused FLAC %s failed validation; downloading track %s again (%s)",
                        path.name,
                        item,
                        error,
                    )
                    replacing = path
                else:
                    return str(path)
            try:
                track = await pending.resolve()
                if track is None:
                    if item is not None:
                        self.db.set_failed("qobuz", "track", item)
                    return
                if replacing is None:
                    await track.rip()
                else:
                    await track.rip(replace_path=replacing, replace_identity=identity)
                    if identity is not None and Path(track.download_path) != replacing:
                        try:
                            if file_identity(replacing) == identity:
                                replacing.unlink()
                        except OSError as error:
                            logger.warning(
                                "Could not remove failed FLAC %s: %s", replacing, error
                            )
                if item is not None:
                    self.existing_files[item] = track.download_path
                    self._remember_files()
                return track.download_path
            except Exception as e:
                if item is not None:
                    self.db.set_failed("qobuz", "track", item)
                logger.error(f"Error downloading track: {e}")

        results = await asyncio.gather(
            *[_resolve_and_download(p) for p in self.tracks], return_exceptions=True
        )

        self.downloaded_paths = []
        for result in results:
            if isinstance(result, Exception):
                logger.error(f"Album track processing error: {result}")
            elif isinstance(result, str):
                self.downloaded_paths.append(result)

        completed = set(self.downloaded_paths)
        if (completed & reused) and (completed - reused):
            signatures = await asyncio.to_thread(_album_signatures, completed)
            if len(signatures) > 1:
                hint = (
                    " Use 'rip backfill' on the complete album to review updates."
                    if all(
                        Path(path).suffix.lower() in {".flac", ".mp3"}
                        for path in completed
                    )
                    else ""
                )
                logger.warning(
                    "Album %r contains reused and new tracks with different release tags. "
                    "Music servers can split the album.%s",
                    self.meta.album,
                    hint,
                )

    async def _save_qobuz_metadata(self, archive: QobuzMetadataArchive):
        folder = Path(self.folder)
        await asyncio.to_thread(archive.load_existing, folder)
        # A resumed download can reuse audio that predates the metadata file.
        if self.qobuz_client is not None and self.existing_files:

            async def fetch(track_id: str):
                try:
                    response = await self.qobuz_client.get_metadata(track_id, "track")
                except (
                    NonStreamableError,
                    aiohttp.ClientError,
                    asyncio.TimeoutError,
                ) as error:
                    logger.warning(
                        "Could not archive Qobuz track %s (%s)",
                        track_id,
                        type(error).__name__,
                    )
                else:
                    archive.record_track(track_id, response)

            await asyncio.gather(
                *(
                    fetch(track_id)
                    for track_id in archive.expected_tracks
                    if track_id in self.existing_files
                    and track_id not in archive.tracks
                )
            )
        await asyncio.to_thread(archive.save, folder)

    async def postprocess(self):
        progress.remove_title(self.meta.album)
        missing = [
            item
            for item in self.expected_ids
            if item not in (self.existing_files or {})
        ]
        if (
            self.folder_root is not None
            and self.tracks
            and not missing
            and len(set(self.downloaded_paths)) == len(self.tracks)
        ):
            await asyncio.to_thread(self._finalize_folder)
        if self.qobuz_metadata is not None:
            try:
                await self._save_qobuz_metadata(self.qobuz_metadata)
            except (OSError, ValueError) as error:
                logger.warning(
                    "Could not save Qobuz metadata for %r: %s", self.meta.album, error
                )
        booklets = self.meta.info.booklets
        if booklets and self.config.session.qobuz.download_booklets:
            await download_booklets(
                self.folder, booklets, self.config.session.downloads.verify_ssl
            )
        if missing:
            raise RuntimeError(
                f"Incomplete album {self.meta.album!r}: missing {len(missing)} of "
                f"{len(self.expected_ids)} tracks ({', '.join(missing)})"
            )

    def _remember_files(self):
        if self.folder_root is not None and isinstance(self.db.downloads, Downloads):
            self.db.downloads.record_album_files(
                str(Path(self.folder_root).resolve()),
                "qobuz",
                self.meta.info.id,
                str(Path(self.folder).resolve()),
                {
                    key: str(Path(value).relative_to(self.folder))
                    for key, value in self.existing_files.items()
                },
            )

    def _finalize_folder(self):
        root = self.folder_root
        assert root is not None
        template = self.config.session.filepaths.folder_format
        fields = {name for _, name, _, _ in Formatter().parse(template)}
        if not fields.intersection(
            {"bit_depth", "sampling_rate", "format", "container"}
        ):
            return

        try:
            meta = _with_downloaded_quality(self.meta, self.downloaded_paths)
        except (OSError, mutagen.MutagenError, ValueError) as error:
            logger.warning("Cannot read audio quality for %s: %s", self.folder, error)
            return
        rendered = format_album_folder(root, meta, self.config)
        source, target = Path(self.folder), Path(rendered)
        if source == target:
            return
        if (
            source in target.parents
            or target in source.parents
            or os.path.lexists(target)
        ):
            logger.warning(
                "Cannot rename album folder to %s; leaving %s", target, source
            )
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
        except OSError as error:
            logger.warning("Cannot rename album folder %s: %s", source, error)
            return
        relocate_artwork_tempdir(self.folder, str(target))
        self.folder = str(target)
        if self.existing_files is not None:
            self.existing_files = {
                key: str(target / Path(path).relative_to(source))
                for key, path in self.existing_files.items()
            }
            self._remember_files()


@dataclass(slots=True)
class PendingAlbum(Pending):
    id: str
    client: Client
    config: Config
    db: Database

    async def resolve(self) -> Album | None:
        recover = self.client.source == "qobuz" and isinstance(self.db, Database)
        try:
            resp = await self.client.get_metadata(self.id, "album")
        except NonStreamableError as e:
            if recover:
                raise RuntimeError(
                    f"Could not resolve Qobuz album {self.id}: {e}"
                ) from None
            logger.error(
                f"Album {self.id} not available to stream on {self.client.source} ({e})",
            )
            return None

        try:
            meta = AlbumMetadata.from_album_resp(resp, self.client.source)
        except Exception as e:
            if recover:
                raise RuntimeError(
                    f"Could not read Qobuz album metadata for {self.id}: {e}"
                ) from None
            logger.error(f"Error building album metadata for {id=}: {e}")
            return None

        if meta is None:
            logger.error(
                f"Album {self.id} not available to stream on {self.client.source}",
            )
            return None

        tracklist = get_album_track_ids(self.client.source, resp)
        if recover:
            tracklist = list(dict.fromkeys(map(str, tracklist)))
        qobuz_metadata = (
            QobuzMetadataArchive(resp, tuple(dict.fromkeys(map(str, tracklist))))
            if self.client.source == "qobuz"
            and self.config.session.qobuz.save_metadata_json
            else None
        )
        downloads = self.config.session.downloads
        folder_root = downloads.folder
        if downloads.source_subdirectories:
            folder_root = os.path.join(folder_root, self.client.source.capitalize())
        album_folder = format_album_folder(folder_root, meta, self.config)
        embed_cover = None
        if not recover:
            os.makedirs(album_folder, exist_ok=True)
            embed_cover, _ = await download_artwork(
                await artwork_session(self.client),
                album_folder,
                meta.covers,
                self.config.session.artwork,
                for_playlist=False,
            )
        pending_tracks = [
            PendingTrack(
                id,
                album=meta,
                client=self.client,
                config=self.config,
                folder=album_folder,
                db=self.db,
                cover_path=embed_cover,
                check_download_history=not recover,
                qobuz_metadata=qobuz_metadata,
            )
            for id in tracklist
        ]
        logger.debug("Pending tracks: %s", pending_tracks)
        return Album(
            meta,
            pending_tracks,
            self.config,
            album_folder,
            self.db,
            folder_root,
            expected_ids=tuple(map(str, tracklist)) if recover else (),
            qobuz_client=self.client if recover else None,
            qobuz_metadata=qobuz_metadata,
        )
