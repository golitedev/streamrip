"""Plan and apply tag updates to one complete Qobuz release."""

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from mutagen import id3
from mutagen.flac import FLAC
from mutagen.mp3 import MP3

from ..exceptions import NonStreamableError
from .album import AlbumMetadata
from .qobuz import ROLE_TAGS, name_key, replaygain_tags
from .qobuz_archive import FILENAME, QobuzMetadataArchive
from .tagger import CUSTOM_TAG_NAMES, FLAC_KEY, MP3_KEY, Container, qobuz_file_ids
from .track import TrackMetadata
from .util import get_album_track_ids, safe_get

_AUDIO_SUFFIXES = {".flac", ".m4a", ".mp4", ".mp3", ".ogg", ".opus", ".wav", ".aiff"}
_TRACK_GAIN = ("replaygain_track_gain", "replaygain_track_peak")
_BACKFILL_FIELDS = (
    "releasedate",
    "qobuz_release_type",
    "qobuz_group_id",
    "releasetype",
    "compilation",
    "albumartist",
    "albumartists",
    *_TRACK_GAIN,
)
_CREDIT_FIELDS = {
    *(
        tag
        for tags in ROLE_TAGS.values()
        for tag in tags
        if tag not in {"main", "featured"}
    ),
    "performer",
}
SIDECAR_BACKFILL_FIELDS = (set(FLAC_KEY) | _CREDIT_FIELDS | set(_TRACK_GAIN)) - {
    "lyrics",
    "encoder",
    "purchase_date",
    "grouping",
    "comment",
}


def _mp3_frame(key, values):
    if frame_type := MP3_KEY.get(key):
        return frame_type(encoding=3, text=values)
    label = CUSTOM_TAG_NAMES.get(key.upper(), key.upper())
    return id3.TXXX(encoding=3, desc=label, text=values)


def _backfill_tags(audio):
    if isinstance(audio, FLAC):
        return dict(audio.tags)
    frames = {key.casefold(): frame for key, frame in audio.tags.items()}
    result = {}
    for key in _BACKFILL_FIELDS:
        frame = frames.get(_mp3_frame(key, []).HashKey.casefold())
        if frame is not None:
            result[key] = [str(value) for value in frame.text]
    return result


def _file_version(path: Path) -> tuple:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular file: {path}")
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns


def optional_file_version(path: Path) -> list[int] | None:
    try:
        return list(_file_version(path))
    except FileNotFoundError:
        return None


def find_album_folders(root: Path) -> list[Path]:
    albums = set()
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = [name for name in subdirs if not name.startswith(".streamrip-")]
        if any(Path(name).suffix.lower() in _AUDIO_SUFFIXES for name in files):
            folder = Path(directory)
            while folder != root and re.fullmatch(r"Disc\s+\d+", folder.name, re.I):
                folder = folder.parent
            albums.add(folder)
    return sorted(albums)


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


@dataclass(frozen=True)
class BackfillPlan:
    album: AlbumMetadata
    changes: list[BackfillChange]
    metadata_to_save: QobuzMetadataArchive | None = None
    missing_track_ids: tuple[str, ...] = ()


def backfill_audio_paths(folder: Path) -> list[Path]:
    return sorted(
        path
        for path in folder.rglob("*")
        if path.suffix.lower() in _AUDIO_SUFFIXES and not path.is_dir()
    )


def read_backfill_folder(folder: Path) -> tuple[str, list[_AlbumFile]]:
    files = []
    album_id = None
    seen = set()
    for path in backfill_audio_paths(folder):
        if path.suffix.lower() not in {".flac", ".mp3"}:
            raise ValueError(f"Backfill supports FLAC and MP3: {path}")
        version = _file_version(path)
        audio = MP3(path) if path.suffix.lower() == ".mp3" else FLAC(path)
        release, track = qobuz_file_ids(audio)
        if not release or not track:
            raise ValueError(f"Missing Qobuz release or track ID: {path}")
        if album_id is not None and album_id != release:
            raise ValueError(f"Folder contains multiple Qobuz releases: {path}")
        if track in seen:
            raise ValueError(f"Duplicate Qobuz track ID {track}: {path}")
        if any(
            key.casefold().removeprefix("txxx:").startswith("qobuz_source_")
            for key in audio.keys()
        ):
            raise ValueError(f"Track is tagged as part of a playlist album: {path}")
        if _file_version(path) != version:
            raise ValueError(f"File changed while reading tags: {path}")
        album_id = release
        seen.add(track)
        files.append(_AlbumFile(path, version, track, _backfill_tags(audio)))
    if album_id is None:
        raise ValueError(f"No Qobuz FLAC or MP3 tracks found in {folder}")
    return album_id, files


async def plan_backfill(client, album_id, files, *, album_artists=False):
    plan = await prepare_backfill(client, album_id, files, album_artists=album_artists)
    return plan.changes


def _validate_release(response, album_id, files):
    if str(response.get("id")) != album_id:
        raise ValueError("Qobuz returned a different release ID")
    expected_tracks = tuple(
        dict.fromkeys(map(str, get_album_track_ids("qobuz", response)))
    )
    expected = set(expected_tracks)
    observed = {file.track_id for file in files}
    if expected != observed or len(expected) != response.get(
        "tracks_count", len(expected)
    ):
        raise ValueError(
            "Backfill requires the complete Qobuz release. "
            f"Missing track IDs: {', '.join(sorted(expected - observed)) or 'none'}. "
            f"Unexpected track IDs: {', '.join(sorted(observed - expected)) or 'none'}."
        )
    return expected_tracks


def plan_sidecar_backfill(folder: Path, album_id, files, *, exclude=()) -> BackfillPlan:
    """Fill empty FLAC tags using only a locally archived Qobuz release."""
    if any(file.path.suffix.lower() != ".flac" for file in files):
        raise ValueError("Sidecar backfill supports FLAC albums.")
    path = folder / FILENAME
    version = _file_version(path)
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise ValueError(f"Unsupported Qobuz metadata sidecar: {path}")
    response, dedicated = document.get("album"), document.get("tracks")
    if not isinstance(response, dict) or not isinstance(dedicated, dict):
        raise ValueError(f"Missing album or track map in sidecar: {path}")
    expected = _validate_release(response, album_id, files)
    archive = QobuzMetadataArchive(response, expected)
    if document.get("qobuz_group_id", archive.group_id) != archive.group_id:
        raise ValueError(f"Mismatched Qobuz release group in sidecar: {path}")
    for track_id, raw in dedicated.items():
        if track_id not in expected or not isinstance(raw, dict):
            raise ValueError(f"Unexpected archived track {track_id}: {path}")
        archive.record_track(track_id, raw)
        if track_id not in archive.tracks:
            raise ValueError(
                f"Archived track {track_id} has a mismatched identity: {path}"
            )
    embedded = {
        str(item["id"]): item
        for item in safe_get(response, "tracks", "items", default=[]) or []
    }
    album = AlbumMetadata.from_qobuz(response)
    excluded = {field.casefold() for field in exclude}
    plan = []
    for file in files:
        raw = archive.tracks.get(file.track_id) or embedded.get(file.track_id)
        if not raw:
            continue
        track = TrackMetadata.from_qobuz(album, raw, allow_unstreamable=True)
        target = {
            key.lower(): value if isinstance(value, list) else [value]
            for key, value in Container.FLAC.get_tag_pairs(track)
            if key.lower() in SIDECAR_BACKFILL_FIELDS
        }
        if file.track_id not in archive.tracks:
            for key in _CREDIT_FIELDS:
                target.pop(key, None)
        # Respect a curated singular/plural credit pair and a curated release date.
        for group in (
            ("artist", "artists"),
            ("albumartist", "albumartists"),
            ("date", "year", "releasedate", "originaldate"),
        ):
            if any(
                key in target
                and (
                    current := [
                        name_key(v) for v in file.tags.get(key, ()) if v.strip()
                    ]
                )
                and current != [name_key(v) for v in target[key]]
                for key in group
            ):
                for key in group:
                    target.pop(key, None)
        missing = {
            key: value
            for key, value in target.items()
            if key not in excluded
            and not any(v.strip() for v in file.tags.get(key, ()))
        }
        if missing:
            plan.append(BackfillChange(file, missing))
    if _file_version(path) != version:
        raise ValueError(f"Metadata sidecar changed while planning: {path}")
    return BackfillPlan(album, plan, missing_track_ids=tuple(archive.missing_track_ids))


async def prepare_backfill(
    client, album_id, files, *, album_artists=False, metadata_folder: Path | None = None
) -> BackfillPlan:
    response = await client.get_metadata(album_id, "album")
    expected_tracks = _validate_release(response, album_id, files)

    album = AlbumMetadata.from_qobuz(response)
    archive = None
    metadata_to_save = None
    if metadata_folder is not None:
        archive = QobuzMetadataArchive(response, expected_tracks)
        current_group = await asyncio.to_thread(archive.load_existing, metadata_folder)
        if not current_group or archive.missing_track_ids:
            metadata_to_save = archive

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
        if "qobuz_group_id" in file.tags:
            target["qobuz_group_id"] = None
        missing = {
            key
            for key in _TRACK_GAIN
            if not any(value.strip() for value in file.tags.get(key, ()))
        }
        gains = replaygain_tags(embedded.get(file.track_id, {}).get("audio_info"))
        if missing - gains.keys():
            try:
                track = (
                    await client.get_metadata(file.track_id, "track")
                    if archive is None
                    else await archive.get_track(client, file.track_id)
                )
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
    return BackfillPlan(album, plan, metadata_to_save)


def _flac_audio_start(source, path, metadata_digest=None):
    if source.read(4) != b"fLaC":
        raise ValueError(f"Expected a native FLAC stream: {path}")
    while True:
        header = source.read(4)
        if len(header) != 4:
            raise ValueError(f"Truncated FLAC metadata: {path}")
        size = int.from_bytes(header[1:], "big")
        block_type = header[0] & 127
        if metadata_digest is not None and block_type not in {1, 4}:
            # The last-block bit can change when Vorbis comments are added.
            metadata_digest.update(bytes([block_type]) + header[1:])
            block = source.read(size)
            if len(block) != size:
                raise ValueError(f"Truncated FLAC metadata: {path}")
            metadata_digest.update(block)
        else:
            source.seek(size, os.SEEK_CUR)
        if header[0] & 128:
            return source.tell()


def _audio_digest(path: Path, audio, *, metadata_digest=None) -> bytes:
    """Hash stream bytes independently of Vorbis comments or ID3 tags."""
    with path.open("rb") as source:
        end = source.seek(0, os.SEEK_END)
        if isinstance(audio, MP3):
            start = audio.tags.size
            if end >= 128:
                source.seek(-128, os.SEEK_END)
                if source.read(3) == b"TAG":
                    end -= 128
        else:
            source.seek(0)
            start = _flac_audio_start(source, path, metadata_digest)
        if start >= end:
            raise ValueError(f"Missing audio frames: {path}")
        source.seek(start)
        digest = hashlib.sha256()
        while remaining := end - source.tell():
            chunk = source.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError(f"Audio changed while hashing: {path}")
            digest.update(chunk)
        return digest.digest()


def _stage_file(change: BackfillChange, staged: Path) -> None:
    source = change.file.path
    if _file_version(source) != change.file.version:
        raise ValueError(f"File changed since planning: {source}")
    shutil.copy2(source, staged)
    loader = MP3 if source.suffix.lower() == ".mp3" else FLAC
    audio = loader(staged)
    original_metadata = hashlib.sha256()
    written_metadata = hashlib.sha256()
    original = _audio_digest(source, audio, metadata_digest=original_metadata)
    for key, value in change.tags.items():
        if isinstance(audio, MP3):
            frame = _mp3_frame(key, value or [])
            for alias in list(audio.tags):
                if alias.casefold() == frame.HashKey.casefold():
                    del audio.tags[alias]
            if value is not None:
                audio.tags.add(frame)
        elif value is None:
            del audio[key]
        else:
            audio[key] = value
    expected = dict(audio.tags)
    audio.save()
    written = loader(staged)
    if (
        dict(written.tags) != expected
        or original != _audio_digest(staged, written, metadata_digest=written_metadata)
        or original_metadata.digest() != written_metadata.digest()
    ):
        raise ValueError(f"Backfill verification failed: {source}")


def check_rename_destination(folder: Path, target: Path):
    if target == folder:
        return
    if os.path.lexists(target):
        raise FileExistsError(f"Album rename destination already exists: {target}")
    if (
        target.resolve() != target
        or folder in target.parents
        or target in folder.parents
    ):
        raise ValueError(f"Unsafe album rename destination: {target}")


def _rename_folder(folder: Path, target: Path):
    check_rename_destination(folder, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        # Windows rename already fails if the destination exists.
        folder.rename(target)
        return
    # POSIX rename can replace an empty directory. Reserve the path exclusively
    # so it can only replace the empty directory created by this operation.
    target.mkdir()
    try:
        folder.rename(target)
    except BaseException:
        with suppress(OSError):
            target.rmdir()
        raise


def apply_backfill(
    folder: Path,
    files: list[_AlbumFile],
    plan: list[BackfillChange],
    *,
    rename_to: Path | None = None,
    update_index: Callable[[], None] | None = None,
):
    if rename_to == folder:
        rename_to = None
    if not plan and rename_to is None:
        return
    if rename_to is not None:
        check_rename_destination(folder, rename_to)
    staging = Path(tempfile.mkdtemp(prefix=".streamrip-backfill-", dir=folder))
    staged_files = []
    published = []
    keep_backups = False
    moved = False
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
        if rename_to is not None:
            _rename_folder(folder, rename_to)
            staging = rename_to / staging.name
            moved = True
            if update_index is not None:
                update_index()
    except BaseException:
        if moved:
            try:
                _rename_folder(rename_to, folder)
                staging = folder / staging.name
            except (OSError, ValueError):
                keep_backups = True
                raise RuntimeError(
                    f"Album rollback incomplete. Album is at {rename_to}. "
                    f"Backfill staging is in {staging}."
                ) from None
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
