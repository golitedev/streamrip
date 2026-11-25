import asyncio
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp
from mutagen import MutagenError

from .. import converter
from ..client import Client, Downloadable, QobuzClient
from ..client.qobuz import QobuzDownloadable
from ..config import Config
from ..db import Database
from ..exceptions import NonStreamableError
from ..filepath_utils import clean_filename
from ..integrity import FlacIntegrityError, validate_flac
from ..lyrics import Lyrics, write_sidecar
from ..metadata import AlbumMetadata, Covers, TrackMetadata, tag_file
from ..progress import add_title, get_progress_callback, remove_title
from .artwork import download_artwork
from .media import Media, Pending
from .semaphore import global_download_semaphore

logger = logging.getLogger("streamrip")


def _retryable_qobuz_error(error: Exception, *, changes_quality: bool) -> bool:
    if isinstance(error, aiohttp.ClientResponseError):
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
            TimeoutError,
            FlacIntegrityError,
            MutagenError,
        ),
    )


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

    async def preprocess(self):
        self._set_download_path()
        os.makedirs(self.folder, exist_ok=True)
        if self.is_single:
            add_title(self.meta.title)

    async def rip(self):
        await self.preprocess()
        try:
            await self.download()
            await self.postprocess()
        finally:
            if self.is_single:
                remove_title(self.meta.title)

    def _verify_flac(self):
        return (
            self.downloadable.source == "qobuz"
            and self.downloadable.extension.lower() == "flac"
            and self.config.session.qobuz.verify_flac
        )

    async def download(self):
        initial = self.downloadable
        source = initial.source
        if self._verify_flac() and not shutil.which("flac"):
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

        async with global_download_semaphore(self.config.session.downloads):
            for attempt, quality in enumerate(attempts):
                try:
                    candidate = (
                        await qobuz.refresh(quality)
                        if qobuz is not None and quality is not None and attempt
                        else initial
                    )
                    await self._download_once(candidate, retry=bool(attempt))
                except Exception as exc:
                    if attempt + 1 < len(attempts):
                        next_quality = attempts[attempt + 1]
                        may_retry = (
                            qobuz is None
                            or _retryable_qobuz_error(
                                exc, changes_quality=quality != next_quality
                            )
                            or (
                                quality != requested
                                and isinstance(exc, NonStreamableError)
                            )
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
                if quality != requested:
                    logger.info(
                        "Downloaded %r using Qobuz fallback quality %d (requested %d)",
                        self.meta.title,
                        quality,
                        requested,
                    )
                return

    async def _download_once(self, downloadable: Downloadable, *, retry: bool):
        target = Path(self.download_path)
        with TemporaryDirectory(
            dir=target.parent, prefix=".streamrip-track-"
        ) as folder:
            part = Path(folder) / target.name
            progress_bars = self.config.session.cli.progress_bars
            with get_progress_callback(
                progress_bars,
                await downloadable.size() if progress_bars else 0,
                f"Track {self.meta.tracknumber}" + (" (retry)" if retry else ""),
            ) as callback:
                await downloadable.download(str(part), callback)
            if self._verify_flac():
                result = await validate_flac(
                    part,
                    expected_duration=self.meta.info.duration,
                    timeout=self.config.session.qobuz.flac_validation_timeout,
                )
                if result.repaired:
                    logger.info("Filled missing FLAC MD5: %s", self.meta.title)
            part.replace(target)

    async def postprocess(self):
        lyrics = await self._fetch_lyrics()
        qobuz = self.config.session.qobuz
        prefer_synced = qobuz.lyrics_synced or qobuz.lyrics_synced_only
        exclude = list(self.config.session.metadata.exclude)
        if self.downloadable.source == "qobuz":
            if lyrics and qobuz.lyrics_mode in {"embedded", "both"}:
                self.meta.lyrics = lyrics.text(prefer_synced)
            else:
                exclude.append("lyrics")
        await tag_file(
            self.download_path,
            self.meta,
            self.cover_path,
            exclude=exclude,
        )
        if self.config.session.conversion.enabled:
            await self._convert()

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
            remove_source=True,  # always going to delete the old file
        )
        await engine.convert()
        self.download_path = engine.final_fn  # because the extension changed

    def _set_download_path(self):
        c = self.config.session.filepaths
        formatter = c.track_format
        track_path = clean_filename(
            self.meta.format_track_path(formatter),
            restrict=c.restrict_characters,
        )
        if c.truncate_to > 0 and len(track_path) > c.truncate_to:
            track_path = track_path[: c.truncate_to]

        self.download_path = os.path.join(
            self.folder,
            f"{track_path}.{self.downloadable.extension}",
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

    async def resolve(self) -> Track | None:
        if self.db.downloaded(self.id):
            logger.info(
                f"Skipping track {self.id}. Marked as downloaded in the database.",
            )
            return None

        source = self.client.source
        try:
            resp = await self.client.get_metadata(self.id, "track")
        except NonStreamableError as e:
            logger.error(f"Track {self.id} not available for stream on {source}: {e}")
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
            downloadable = await self.client.get_downloadable(self.id, quality)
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
            self.client.get_downloadable(self.id, quality),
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
            self.client.session,
            folder,
            covers,
            self.config.session.artwork,
            for_playlist=False,
        )
        return embed_path
