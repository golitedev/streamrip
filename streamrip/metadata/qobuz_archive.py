import asyncio
import json
import logging
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl, urlsplit

import aiohttp

from ..exceptions import NonStreamableError
from .util import safe_get

logger = logging.getLogger("streamrip")

FILENAME = "qobuz-metadata.json"
_PRIVATE_FIELDS = {
    "accesstoken",
    "apikey",
    "appsecret",
    "authorization",
    "authtoken",
    "cookie",
    "downloadurl",
    "lyricsurl",
    "password",
    "passwordortoken",
    "refreshtoken",
    "requestsig",
    "secret",
    "secrets",
    "sessiontoken",
    "signedurl",
    "streamurl",
    "token",
    "userauthtoken",
}
_PRIVATE_QUERY_FIELDS = _PRIVATE_FIELDS | {
    "auth",
    "hdnea",
    "hdnts",
    "keypairid",
    "policy",
    "sig",
    "signature",
}


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def public_metadata(value):
    if isinstance(value, dict):
        return {
            key: public_metadata(item)
            for key, item in value.items()
            if _key(key) not in _PRIVATE_FIELDS
        }
    if isinstance(value, list):
        return [public_metadata(item) for item in value]
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        try:
            url = urlsplit(value)
        except ValueError:
            return None
        if url.username is not None or any(
            _key(key) in _PRIVATE_QUERY_FIELDS
            or key.lower().startswith(("x-amz-", "x-goog-"))
            for key, _ in parse_qsl(url.query)
        ):
            return None
    return value


@dataclass(slots=True)
class QobuzMetadataArchive:
    album: dict
    expected_tracks: tuple[str, ...]
    tracks: dict[str, dict] = field(default_factory=dict)
    _attempted: set[str] = field(default_factory=set, init=False, repr=False)

    @property
    def group_id(self) -> str:
        return f"qobuz:album:{self.album['id']}"

    @property
    def missing_track_ids(self) -> list[str]:
        return [
            track_id for track_id in self.expected_tracks if track_id not in self.tracks
        ]

    def record_track(self, track_id: str, response: dict):
        if not isinstance(response, dict) or str(response.get("id")) != track_id:
            return
        release_id = safe_get(response, "album", "id")
        if release_id is None or str(release_id) == str(self.album["id"]):
            self.tracks[track_id] = response

    async def get_track(self, client, track_id: str):
        if track_id in self.tracks:
            return self.tracks[track_id]
        self._attempted.add(track_id)
        response = await client.get_metadata(track_id, "track")
        self.record_track(track_id, response)
        return response

    async def fetch_missing(self, client, track_ids: Collection[str] | None = None):
        async def fetch(track_id: str):
            try:
                await self.get_track(client, track_id)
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

        await asyncio.gather(
            *(
                fetch(track_id)
                for track_id in self.missing_track_ids
                if track_id not in self._attempted
                and (track_ids is None or track_id in track_ids)
            )
        )

    def load_existing(self, folder: Path) -> bool:
        """Load saved track responses and report whether the group ID is current."""
        path = folder / FILENAME
        if path.is_symlink():
            raise ValueError(f"Expected a regular metadata file: {path}")
        try:
            with path.open(encoding="utf-8") as source:
                data = json.load(source)
        except FileNotFoundError:
            return False
        if (
            safe_get(data, "schema_version") != 1
            or str(safe_get(data, "album", "id")) != str(self.album["id"])
            or not isinstance(data.get("tracks"), dict)
        ):
            raise ValueError(f"Unrecognized Qobuz metadata file or release: {path}")
        for track_id in self.expected_tracks:
            if track_id not in self.tracks and isinstance(
                response := data["tracks"].get(track_id), dict
            ):
                self.record_track(track_id, response)
        return data.get("qobuz_group_id") == self.group_id

    def save(self, folder: Path):
        write_archive(folder, self.document())

    def document(self) -> dict:
        return public_metadata(
            {
                "schema_version": 1,
                "qobuz_group_id": self.group_id,
                "album": self.album,
                "tracks": {
                    track_id: self.tracks[track_id]
                    for track_id in self.expected_tracks
                    if track_id in self.tracks
                },
                "missing_track_ids": self.missing_track_ids,
            }
        )


def write_archive(folder: Path, document: dict):
    with TemporaryDirectory(dir=folder, prefix=".streamrip-metadata-") as staging:
        path = Path(staging) / FILENAME
        with path.open("w", encoding="utf-8") as output:
            json.dump(document, output, ensure_ascii=False, indent=2)
            output.write("\n")
        path.replace(folder / FILENAME)
