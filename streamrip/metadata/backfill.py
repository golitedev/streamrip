"""Plan and apply a metadata-only update to one complete Qobuz FLAC release."""

import hashlib
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from mutagen.flac import FLAC

from ..exceptions import NonStreamableError
from .album import AlbumMetadata
from .qobuz import replaygain_tags
from .tagger import qobuz_file_ids
from .util import get_album_track_ids, safe_get

_AUDIO_SUFFIXES = {".flac", ".m4a", ".mp4", ".mp3", ".ogg", ".opus", ".wav", ".aiff"}
_TRACK_GAIN = ("replaygain_track_gain", "replaygain_track_peak")


def _file_version(path: Path) -> tuple:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular file: {path}")
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns


@dataclass(frozen=True)
class _AlbumFile:
    path: Path
    version: tuple
    track_id: str
    tags: Mapping[str, list[str]]


@dataclass(frozen=True)
class BackfillChange:
    file: _AlbumFile
    tags: dict[str, list[str] | None]


def read_backfill_folder(folder: Path) -> tuple[str, list[_AlbumFile]]:
    files = []
    album_id = None
    seen = set()
    for path in sorted(folder.rglob("*")):
        if path.is_dir() or path.suffix.lower() not in _AUDIO_SUFFIXES:
            continue
        if path.suffix.lower() != ".flac":
            raise ValueError(f"Backfill requires a FLAC-only album: {path}")
        version = _file_version(path)
        audio = FLAC(path)
        release, track = qobuz_file_ids(audio)
        if not release or not track:
            raise ValueError(f"Missing Qobuz release or track ID: {path}")
        if album_id is not None and album_id != release:
            raise ValueError(f"Folder contains multiple Qobuz releases: {path}")
        if track in seen:
            raise ValueError(f"Duplicate Qobuz track ID {track}: {path}")
        if any(key.casefold().startswith("qobuz_source_") for key in audio.keys()):
            raise ValueError(f"Track is tagged as part of a playlist album: {path}")
        if _file_version(path) != version:
            raise ValueError(f"File changed while reading tags: {path}")
        album_id = release
        seen.add(track)
        files.append(_AlbumFile(path, version, track, dict(audio.tags)))
    if album_id is None:
        raise ValueError(f"No Qobuz FLAC tracks found in {folder}")
    return album_id, files


async def plan_backfill(client, album_id, files, *, album_artists=False):
    response = await client.get_metadata(album_id, "album")
    if str(response.get("id")) != album_id:
        raise ValueError("Qobuz returned a different release ID")
    expected = set(map(str, get_album_track_ids("qobuz", response)))
    observed = {file.track_id for file in files}
    if expected != observed or len(expected) != response.get(
        "tracks_count", len(expected)
    ):
        raise ValueError(
            "Backfill requires the complete Qobuz release. "
            f"Missing track IDs: {', '.join(sorted(expected - observed)) or 'none'}. "
            f"Unexpected track IDs: {', '.join(sorted(observed - expected)) or 'none'}."
        )

    album = AlbumMetadata.from_qobuz(response)
    album_tags = {}
    if album.releasedate is not None:
        album_tags["releasedate"] = [album.releasedate]
    if album.qobuz_release_type is not None:
        album_tags["qobuz_release_type"] = [album.qobuz_release_type]
    if album.releasetype is not None:
        album_tags["releasetype"] = [album.releasetype]
        album_tags["compilation"] = [album.compilation] if album.compilation else None
    if album_artists and album.albumartists:
        album_tags.update(
            albumartist=[album.albumartist], albumartists=album.albumartists
        )

    embedded = {
        str(item["id"]): item
        for item in safe_get(response, "tracks", "items", default=[]) or []
    }
    plan = []
    for file in files:
        target = dict(album_tags)
        missing = {
            key
            for key in _TRACK_GAIN
            if not any(value.strip() for value in file.tags.get(key, ()))
        }
        gains = replaygain_tags(embedded.get(file.track_id, {}).get("audio_info"))
        if missing - gains.keys():
            try:
                track = await client.get_metadata(file.track_id, "track")
            except NonStreamableError:
                pass
            else:
                if (
                    str(track.get("id")) != file.track_id
                    or str(safe_get(track, "album", "id")) != album_id
                ):
                    raise ValueError(
                        f"Qobuz returned unrelated metadata for track {file.track_id}"
                    )
                gains.update(replaygain_tags(track.get("audio_info")))
        target.update({key: [gains[key]] for key in missing & gains.keys()})
        changes = {
            key: value for key, value in target.items() if file.tags.get(key) != value
        }
        if changes:
            plan.append(BackfillChange(file, changes))
    return plan


def _audio_digest(path: Path) -> bytes:
    """Hash native FLAC stream bytes after the metadata blocks."""
    with path.open("rb") as source:
        if source.read(4) != b"fLaC":
            raise ValueError(f"Expected a native FLAC stream: {path}")
        while True:
            header = source.read(4)
            if len(header) != 4:
                raise ValueError(f"Truncated FLAC metadata: {path}")
            source.seek(int.from_bytes(header[1:], "big"), os.SEEK_CUR)
            if header[0] & 128:
                break
        digest = hashlib.sha256()
        if not (chunk := source.read(1024 * 1024)):
            raise ValueError(f"Missing FLAC audio frames: {path}")
        while chunk:
            digest.update(chunk)
            chunk = source.read(1024 * 1024)
        return digest.digest()


def _stage_file(change: BackfillChange, staged: Path) -> None:
    source = change.file.path
    if _file_version(source) != change.file.version:
        raise ValueError(f"File changed since planning: {source}")
    shutil.copy2(source, staged)
    audio = FLAC(staged)
    for key, value in change.tags.items():
        if value is None:
            del audio[key]
        else:
            audio[key] = value
    audio.save()
    expected = dict(change.file.tags)
    for key, value in change.tags.items():
        if value is None:
            expected.pop(key, None)
        else:
            expected[key] = value
    if dict(FLAC(staged).tags) != expected or _audio_digest(source) != _audio_digest(
        staged
    ):
        raise ValueError(f"Backfill verification failed: {source}")


def apply_backfill(folder: Path, files: list[_AlbumFile], plan: list[BackfillChange]):
    if not plan:
        return
    staging = Path(tempfile.mkdtemp(prefix=".streamrip-backfill-", dir=folder))
    staged_files = []
    published = []
    keep_backups = False
    try:
        (staging / "original-paths.json").write_text(
            json.dumps(
                {
                    f"{index}.original": str(change.file.path)
                    for index, change in enumerate(plan)
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        for index, change in enumerate(plan):
            updated = staging / f"{index}.updated"
            backup = staging / f"{index}.original"
            _stage_file(change, updated)
            try:
                os.link(change.file.path, backup)
            except OSError:
                shutil.copy2(change.file.path, backup)
            staged_files.append((change.file, updated, backup))

        for file in files:
            if _file_version(file.path) != file.version:
                raise ValueError(f"File changed since planning: {file.path}")
        for file, updated, backup in staged_files:
            if _file_version(file.path) != file.version:
                raise ValueError(f"File changed during backfill: {file.path}")
            new_version = _file_version(updated)
            os.replace(updated, file.path)
            published.append((file.path, backup, new_version))
    except BaseException:
        for path, backup, new_version in reversed(published):
            try:
                if _file_version(path) != new_version:
                    raise ValueError(f"File changed after publishing: {path}")
                os.replace(backup, path)
            except (OSError, ValueError):
                keep_backups = True
        if keep_backups:
            raise RuntimeError(
                f"Backfill rollback incomplete. Original files are in {staging}."
            ) from None
        raise
    finally:
        if not keep_backups:
            shutil.rmtree(staging)
