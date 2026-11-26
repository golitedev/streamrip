import asyncio
import errno
import logging
import os
import shutil
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp
from mutagen import File, MutagenError

from .. import converter
from ..client import Client, Downloadable, QobuzClient
from ..client.qobuz import QobuzDownloadable, QobuzRenditionError
from ..config import Config
from ..db import Database
from ..exceptions import NonStreamableError
from ..filepath_utils import (
    FILENAME_MAX_BYTES,
    clean_filename,
    disambiguated_name,
    truncate_str,
)
from ..integrity import FlacIntegrityError, file_identity, validate_flac, validate_mp3
from ..lyrics import Lyrics, write_sidecar
from ..metadata import AlbumMetadata, Covers, TrackMetadata, tag_file
from ..metadata.tagger import qobuz_file_ids
from ..metadata.util import safe_get
from ..progress import add_title, get_progress_callback, remove_title
from .artwork import artwork_session, download_artwork
from .media import Media, Pending
from .semaphore import global_download_semaphore

logger = logging.getLogger("streamrip")

# Fields present in Qobuz's full embedded album tracks, including nullable tags.
# Composer and structured artists can be omitted independently of completeness.
_QOBUZ_EMBEDDED_FIELDS = {
    "title": str,
    "track_number": int,
    "media_number": int,
    "duration": (int, float),
    "parental_warning": bool,
    "performer": dict,
    "performers": str,
    "audio_info": dict,
    "maximum_bit_depth": (int, type(None)),
    "maximum_sampling_rate": (int, float, type(None)),
    "isrc": (str, type(None)),
    "copyright": (str, type(None)),
    "version": (str, type(None)),
    "work": (str, type(None)),
    "release_date_download": (str, type(None)),
    "release_date_stream": (str, type(None)),
    "release_date_original": (str, type(None)),
}


def _retryable_qobuz_error(error: Exception, *, changes_quality: bool) -> bool:
    if isinstance(error, QobuzRenditionError) and error.status == 200:
        return True
    if isinstance(error, (aiohttp.ClientResponseError, QobuzRenditionError)):
        if error.status in {401, 403, 429}:
            return not changes_quality
        return error.status in {404, 408, 416} or 500 <= error.status < 600
    if isinstance(error, (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch)):
        return False
    return isinstance(
        error,
        (
            aiohttp.ClientConnectionError,
            aiohttp.ClientPayloadError,
            asyncio.TimeoutError,
            FlacIntegrityError,
            MutagenError,
        ),
    )


async def prepare_download(client: Client, item: str, quality: int) -> Downloadable:
    if isinstance(client, QobuzClient):
        # Acquire signed URLs immediately before each transfer attempt.
        return QobuzDownloadable(client, item, quality)
    return await client.get_downloadable(item, quality)


@dataclass(slots=True)
class Track(Media):
    meta: TrackMetadata
    downloadable: Downloadable
    config: Config
    folder: str
    # Is None if a cover doesn't exist for the track
    cover_path: str | None
    db: Database
    # change?
    download_path: str = ""
    is_single: bool = False
    lyrics_client: QobuzClient | None = None
    _used_mp3_fallback: bool = field(init=False, default=False)

    async def preprocess(self):
        self._set_download_path()
        os.makedirs(self.folder, exist_ok=True)
        if self.is_single:
            add_title(self.meta.title)

    async def rip(
        self, *, replace_path: Path | None = None, replace_identity: tuple | None = None
    ):
        await self.preprocess()
        destination = replace_path or Path(self.download_path)
        try:
            with TemporaryDirectory(
                dir=destination.parent, prefix=".streamrip-track-"
            ) as stage:
                self.download_path = str(Path(stage) / destination.name)
                await self.download()
                try:
                    await self.postprocess(
                        publish_to=destination, replace_identity=replace_identity
                    )
                except Exception:
                    self.db.set_failed(
                        self.downloadable.source, "track", self.meta.info.id
                    )
                    raise
        except BaseException:
            self.download_path = str(destination)
            raise
        finally:
            if self.is_single:
                remove_title(self.meta.title)

    def _verify_flac(self, downloadable: Downloadable):
        return (
            downloadable.source == "qobuz"
            and downloadable.extension.lower() == "flac"
            and self.config.session.qobuz.verify_flac
        )

    async def download(self):
        initial = self.downloadable
        source = initial.source
        if self._verify_flac(initial) and not shutil.which("flac"):
            self.db.set_failed(source, "track", self.meta.info.id)
            raise FlacIntegrityError(
                "Qobuz FLAC validation requires the 'flac' executable"
            )

        qobuz = initial if isinstance(initial, QobuzDownloadable) else None
        requested = qobuz.quality if qobuz is not None else None
        attempts = [requested, requested]
        if requested is not None and requested >= 2:
            fallback = self.config.session.qobuz.quality_fallback
            if fallback == "lower":
                attempts.extend(range(requested - 1, 1, -1))
            elif fallback == "higher":
                attempts.extend(range(requested + 1, QobuzClient.max_quality + 1))
            if self.config.session.qobuz.allow_mp3_fallback:
                attempts.append(1)

        async with global_download_semaphore(self.config.session.downloads):
            for attempt, quality in enumerate(attempts):
                candidate = None
                mp3_fallback = requested is not None and requested >= 2 and quality == 1
                try:
                    candidate = (
                        await qobuz.refresh(quality)
                        if qobuz is not None
                        and quality is not None
                        and (attempt or not qobuz.url)
                        else initial
                    )
                    await self._download_once(
                        candidate, retry=bool(attempt), mp3_fallback=mp3_fallback
                    )
                except Exception as exc:
                    if (
                        qobuz is not None
                        and isinstance(exc, aiohttp.ClientResponseError)
                        and exc.status == 429
                    ):
                        qobuz.client.defer_rate_limited(
                            exc.headers.get("Retry-After") if exc.headers else None
                        )
                    if attempt + 1 < len(attempts):
                        next_quality = attempts[attempt + 1]
                        may_retry = qobuz is None or _retryable_qobuz_error(
                            exc, changes_quality=quality != next_quality
                        )
                    else:
                        may_retry = False
                    # HTTP errors can include a signed download URL.
                    reason = (
                        f"HTTP {exc.status}"
                        if qobuz is not None
                        and isinstance(exc, aiohttp.ClientResponseError)
                        else str(exc)
                    )
                    if (
                        isinstance(candidate, QobuzDownloadable)
                        and candidate.format_id is not None
                    ):
                        reason = f"format {candidate.format_id}: {reason}"
                    if may_retry:
                        if qobuz is not None:
                            logger.warning(
                                "Track %r failed at Qobuz quality %d (%s); retrying at quality %d",
                                self.meta.title,
                                quality,
                                reason,
                                next_quality,
                            )
                        else:
                            logger.warning(
                                "Error downloading track %r, retrying: %s",
                                self.meta.title,
                                reason,
                            )
                        continue
                    self.db.set_failed(source, "track", self.meta.info.id)
                    logger.error("Track %r failed: %s", self.meta.title, reason)
                    if qobuz is not None and isinstance(
                        exc, aiohttp.ClientResponseError
                    ):
                        raise RuntimeError(f"Qobuz download failed: {reason}") from None
                    raise

                self.downloadable = candidate
                self._used_mp3_fallback = mp3_fallback
                if mp3_fallback:
                    logger.warning("Using Qobuz MP3 fallback for %r", self.meta.title)
                if isinstance(candidate, QobuzDownloadable):
                    self._log_qobuz_rendition(candidate, requested)
                return

    def _log_qobuz_rendition(self, candidate: QobuzDownloadable, requested: int):
        try:
            audio = File(self.download_path)
        except (OSError, MutagenError):
            audio = None
        info = audio.info if audio is not None else None
        logger.info(
            "Qobuz transfer completed for %r (requested quality %d, attempted %d, format %s, "
            "Qobuz rendition %s bit/%s kHz, downloaded %s %s bit/%s Hz)",
            self.meta.title,
            requested,
            candidate.quality,
            candidate.format_id,
            candidate.bit_depth,
            candidate.sampling_rate,
            getattr(info, "codec", None) or candidate.extension.upper(),
            getattr(info, "bits_per_sample", None),
            getattr(info, "sample_rate", None),
        )

    async def _download_once(
        self, downloadable: Downloadable, *, retry: bool, mp3_fallback: bool
    ):
        target = Path(self.download_path).with_suffix(f".{downloadable.extension}")
        with TemporaryDirectory(
            dir=target.parent, prefix=".streamrip-track-"
        ) as folder:
            part = Path(folder) / target.name
            progress_bars = self.config.session.cli.progress_bars
            size = None
            if progress_bars and not isinstance(downloadable, QobuzDownloadable):
                size = 0
                try:
                    size = await downloadable.size()
                except (
                    aiohttp.ClientError,
                    asyncio.TimeoutError,
                    TypeError,
                    ValueError,
                ):
                    logger.debug(
                        "Download size unavailable for track %s", self.meta.info.id
                    )
            progress = get_progress_callback(
                progress_bars,
                size,
                f"Track {self.meta.tracknumber}" + (" (retry)" if retry else ""),
            )

            def transfer_progress(received: int):
                nonlocal size
                if (
                    progress_bars
                    and size is None
                    and isinstance(downloadable, QobuzDownloadable)
                    and downloadable.content_length is not None
                ):
                    size = downloadable.content_length
                    progress.set_total(size)
                progress.update(received)

            with progress:
                await downloadable.download(str(part), transfer_progress)
            if self._verify_flac(downloadable):
                result = await validate_flac(
                    part,
                    expected_duration=self.meta.info.duration,
                    timeout=self.config.session.qobuz.flac_validation_timeout,
                )
                if result.repaired:
                    logger.info("Filled missing FLAC MD5: %s", self.meta.title)
            if mp3_fallback:
                await validate_mp3(
                    part,
                    self.meta.info.duration,
                    self.config.session.qobuz.flac_validation_timeout,
                )
            part.replace(target)
            self.download_path = str(target)

    async def postprocess(
        self, *, publish_to: Path | None = None, replace_identity: tuple | None = None
    ):
        lyrics = await self._fetch_lyrics()
        qobuz = self.config.session.qobuz
        prefer_synced = qobuz.lyrics_synced or qobuz.lyrics_synced_only
        exclude = list(self.config.session.metadata.exclude)
        if self.downloadable.source == "qobuz":
            if lyrics and qobuz.lyrics_mode in {"embedded", "both"}:
                self.meta.lyrics = lyrics.text(prefer_synced)
            else:
                exclude.append("lyrics")
        if self.config.session.conversion.enabled and not self._used_mp3_fallback:
            await self._convert()
        await tag_file(
            self.download_path,
            self.meta,
            self.cover_path,
            exclude=exclude,
            verify=self.config.session.conversion.enabled or self._used_mp3_fallback,
        )
        if publish_to is not None:
            if replace_identity is not None:
                try:
                    current = file_identity(publish_to)
                except FileNotFoundError:
                    pass
                else:
                    if current != replace_identity:
                        raise FileExistsError(
                            f"Existing FLAC changed during replacement: {publish_to}"
                        )
            staged = Path(self.download_path)
            target = publish_to.with_suffix(staged.suffix)
            if self.meta.qobuz_track_id is None:
                staged.replace(target)
            else:
                target = self._publish_qobuz_track(staged, target)
            self.download_path = str(target)

        if lyrics and qobuz.lyrics_mode in {"sidecar", "both"}:
            try:
                await asyncio.to_thread(
                    write_sidecar,
                    self.download_path,
                    lyrics,
                    prefer_synced,
                    qobuz.lyrics_overwrite,
                )
            except Exception as exc:
                logger.warning(
                    "Could not save lyrics for track %s: %s", self.meta.info.id, exc
                )
        self.db.set_downloaded(self.meta.info.id)
        self.db.clear_failed(self.downloadable.source, "track", self.meta.info.id)

    def _publish_qobuz_track(self, staged: Path, requested: Path) -> Path:
        track_id = self.meta.qobuz_track_id
        for attempt in count():
            target = requested
            if attempt:
                label = track_id if attempt == 1 else f"{track_id}-{attempt}"
                target = requested.with_name(
                    disambiguated_name(requested.stem, label, requested.suffix)
                )
            try:
                try:
                    os.link(staged, target)
                except OSError as error:
                    if error.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS}:
                        raise
                    # Reserve the name on filesystems without hard-link support.
                    target.touch(exist_ok=False)
                    try:
                        staged.replace(target)
                    except BaseException:
                        target.unlink()
                        raise
            except FileExistsError:
                if target.is_symlink() or not target.is_file():
                    continue
                try:
                    current = File(target)
                except (OSError, MutagenError):
                    continue
                if current is None:
                    continue
                album_id, saved_track_id = qobuz_file_ids(current)
                if saved_track_id != track_id or album_id not in (
                    None,
                    self.meta.album.qobuz_album_id,
                ):
                    continue
                staged.replace(target)
            return target

    async def _fetch_lyrics(self) -> Lyrics | None:
        if (
            self.downloadable.source != "qobuz"
            or not self.config.session.qobuz.download_lyrics
            or self.lyrics_client is None
            or "lyrics" in {x.casefold() for x in self.config.session.metadata.exclude}
        ):
            return None
        try:
            lyrics = await self.lyrics_client.get_lyrics(self.meta.info.id)
            if (
                lyrics
                and self.config.session.qobuz.lyrics_synced_only
                and not lyrics.synced
            ):
                logger.info(
                    "Skipping lyrics without timestamps for track %s", self.meta.info.id
                )
                return None
            return lyrics
        except Exception as exc:
            logger.warning(
                "Could not fetch lyrics for track %s: %s", self.meta.info.id, exc
            )
            return None

    async def _convert(self):
        c = self.config.session.conversion
        engine_class = converter.get(c.codec)
        engine = engine_class(
            filename=self.download_path,
            sampling_rate=c.sampling_rate,
            bit_depth=c.bit_depth,
            copy_art=self.cover_path is None
            and engine_class.container not in {"ogg", "opus"},
            remove_source=True,  # always going to delete the old file
        )
        await engine.convert()
        self.download_path = engine.final_fn  # because the extension changed

    def _set_download_path(self):
        c = self.config.session.filepaths
        formatter = c.track_format
        extension = self.downloadable.extension
        reserve = len(f".{extension}".encode())
        conversion = self.config.session.conversion
        if conversion.enabled:
            reserve = max(
                reserve, len(f".{converter.get(conversion.codec).container}".encode())
            )
        track_path = clean_filename(
            self.meta.format_track_path(formatter),
            restrict=c.restrict_characters,
        )
        if c.truncate_to > 0 and len(track_path) > c.truncate_to:
            track_path = track_path[: c.truncate_to]

        self.download_path = os.path.join(
            self.folder,
            f"{truncate_str(track_path, FILENAME_MAX_BYTES - reserve)}.{extension}",
        )


@dataclass(slots=True)
class PendingTrack(Pending):
    id: str
    album: AlbumMetadata
    client: Client
    config: Config
    folder: str
    db: Database
    # cover_path is None <==> Artwork for this track doesn't exist in API
    cover_path: str | None
    check_download_history: bool = True
    embedded_qobuz_track: dict | None = None

    def _embedded_metadata(self) -> TrackMetadata | None:
        raw = self.embedded_qobuz_track
        if (
            raw is None
            or raw.get("streamable") is not True
            or str(raw.get("id")) != str(self.id)
            or not all(
                key in raw and isinstance(raw[key], kind)
                for key, kind in _QOBUZ_EMBEDDED_FIELDS.items()
            )
        ):
            return None
        if (
            not raw["title"].strip()
            or not isinstance(safe_get(raw, "performer", "name"), str)
            or not raw["performer"]["name"].strip()
            or type(raw["track_number"]) is not int
            or type(raw["media_number"]) is not int
            or raw["track_number"] < 1
            or raw["media_number"] < 1
            or ("artists" in raw and not isinstance(raw["artists"], (list, type(None))))
            or (
                "composer" in raw
                and not isinstance(raw["composer"], (dict, type(None)))
            )
        ):
            return None
        try:
            meta = TrackMetadata.from_qobuz(self.album, raw)
        except (KeyError, TypeError, ValueError, AttributeError, AssertionError):
            return None
        return meta if meta is not None and meta.info.duration is not None else None

    async def resolve(self) -> Track | None:
        if self.check_download_history and self.db.downloaded(self.id):
            logger.info(
                f"Skipping track {self.id}. Marked as downloaded in the database.",
            )
            return None

        source = self.client.source
        meta = self._embedded_metadata() if source == "qobuz" else None
        if meta is None:
            try:
                resp = await self.client.get_metadata(self.id, "track")
            except NonStreamableError as e:
                logger.error(
                    f"Track {self.id} not available for stream on {source}: {e}"
                )
                return None

            try:
                meta = TrackMetadata.from_resp(self.album, source, resp)
            except Exception as e:
                logger.error(f"Error building track metadata for {self.id}: {e}")
                return None

        if meta is None:
            logger.error(f"Track {self.id} not available for stream on {source}")
            self.db.set_failed(source, "track", self.id)
            return None

        quality = self.config.session.get_source(source).quality
        try:
            downloadable = await prepare_download(self.client, self.id, quality)
        except NonStreamableError as e:
            logger.error(
                f"Error getting downloadable data for track {meta.tracknumber} [{self.id}]: {e}"
            )
            return None

        downloads_config = self.config.session.downloads
        if downloads_config.disc_subdirectories and self.album.disctotal > 1:
            folder = os.path.join(self.folder, f"Disc {meta.discnumber}")
        else:
            folder = self.folder

        return Track(
            meta,
            downloadable,
            self.config,
            folder,
            self.cover_path,
            self.db,
            lyrics_client=self.client if isinstance(self.client, QobuzClient) else None,
        )


@dataclass(slots=True)
class PendingSingle(Pending):
    """Whereas PendingTrack is used in the context of an album, where the album metadata
    and cover have been resolved, PendingSingle is used when a single track is downloaded.

    This resolves the Album metadata and downloads the cover to pass to the Track class.
    """

    id: str
    client: Client
    config: Config
    db: Database

    async def resolve(self) -> Track | None:
        if self.db.downloaded(self.id):
            logger.info(
                f"Skipping track {self.id}. Marked as downloaded in the database.",
            )
            return None

        try:
            resp = await self.client.get_metadata(self.id, "track")
        except NonStreamableError as e:
            logger.error(f"Error fetching track {self.id}: {e}")
            return None
        # Patch for soundcloud
        try:
            album = AlbumMetadata.from_track_resp(resp, self.client.source)
        except Exception as e:
            logger.error(f"Error building album metadata for track {id=}: {e}")
            return None

        if album is None:
            self.db.set_failed(self.client.source, "track", self.id)
            logger.error(
                f"Cannot stream track (am) ({self.id}) on {self.client.source}",
            )
            return None

        try:
            meta = TrackMetadata.from_resp(album, self.client.source, resp)
        except Exception as e:
            logger.error(f"Error building track metadata for track {id=}: {e}")
            return None

        if meta is None:
            self.db.set_failed(self.client.source, "track", self.id)
            logger.error(
                f"Cannot stream track (tm) ({self.id}) on {self.client.source}",
            )
            return None

        config = self.config.session
        quality = getattr(config, self.client.source).quality
        assert isinstance(quality, int)
        parent = config.downloads.folder
        if config.filepaths.add_singles_to_folder:
            folder = self._format_folder(album)
        else:
            folder = parent

        os.makedirs(folder, exist_ok=True)

        embedded_cover_path, downloadable = await asyncio.gather(
            self._download_cover(album.covers, folder),
            prepare_download(self.client, self.id, quality),
        )
        return Track(
            meta,
            downloadable,
            self.config,
            folder,
            embedded_cover_path,
            self.db,
            is_single=True,
            lyrics_client=self.client if isinstance(self.client, QobuzClient) else None,
        )

    def _format_folder(self, meta: AlbumMetadata) -> str:
        c = self.config.session
        parent = c.downloads.folder
        formatter = c.filepaths.folder_format
        if c.downloads.source_subdirectories:
            parent = os.path.join(parent, self.client.source.capitalize())

        return os.path.join(parent, meta.format_folder_path(formatter))

    async def _download_cover(self, covers: Covers, folder: str) -> str | None:
        embed_path, _ = await download_artwork(
            await artwork_session(self.client),
            folder,
            covers,
            self.config.session.artwork,
            for_playlist=False,
        )
        return embed_path
