"""Save recursive Qobuz backfill plans and apply them without catalog requests."""

import asyncio
import hashlib
import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp
import click
from mutagen import MutagenError

from ..db import Downloads
from ..exceptions import NonStreamableError
from ..media.album import plan_album_folder_rename
from ..media.booklet import download_booklet_files, missing_booklets
from ..metadata.backfill import (
    _BACKFILL_FIELDS,
    SIDECAR_BACKFILL_FIELDS,
    BackfillChange,
    apply_backfill,
    backfill_audio_paths,
    check_rename_destination,
    find_album_folders,
    optional_file_version,
    plan_sidecar_backfill,
    prepare_backfill,
    read_backfill_folder,
)
from ..metadata.qobuz_archive import FILENAME, public_metadata, write_archive

PLAN_FILENAME = "backfill-plan.jsonl"
PROGRESS_FILENAME = "backfill-progress.sqlite3"
RESULTS_FILENAME = "backfill-results.jsonl"
_ALBUM_ERRORS = (OSError, RuntimeError, ValueError, MutagenError, sqlite3.Error)
_CATALOG_ERRORS = (NonStreamableError, aiohttp.ClientError, asyncio.TimeoutError)
_RECORD_ERRORS = (*_ALBUM_ERRORS, KeyError, TypeError)
_REVIEWED_FLAC_DATE_FIELDS = {"date", "year", "originaldate"}


def _write_line(stream, record):
    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    stream.flush()


def _path_within(root: Path, relative: str) -> Path:
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Unsafe path in saved backfill: {relative}")
    path = root / path
    if path.resolve() != path:
        raise ValueError(f"Unexpected symlink in saved backfill: {path}")
    return path


def _snapshot(folder, files):
    return {
        str(file.path.relative_to(folder)): [file.track_id, list(file.version)]
        for file in files
    }


async def _plan_album(
    client,
    folder,
    root,
    config,
    *,
    album_artists,
    rename_folder,
    metadata_json,
    booklets,
    from_sidecar=False,
):
    album_id, files = await asyncio.to_thread(read_backfill_folder, folder)
    archive_path = folder / FILENAME
    archive_version = (
        await asyncio.to_thread(optional_file_version, archive_path)
        if metadata_json or from_sidecar
        else None
    )
    if from_sidecar:
        plan = await asyncio.to_thread(
            plan_sidecar_backfill,
            folder,
            album_id,
            files,
            exclude=config.session.metadata.exclude,
        )
        if (
            await asyncio.to_thread(optional_file_version, archive_path)
            != archive_version
        ):
            raise ValueError(f"Metadata sidecar changed while planning: {archive_path}")
    else:
        plan = await prepare_backfill(
            client,
            album_id,
            files,
            album_artists=album_artists or rename_folder,
            metadata_folder=folder if metadata_json else None,
        )
    target = None
    if rename_folder:
        _, rendered = await asyncio.to_thread(
            plan_album_folder_rename,
            folder,
            plan.album,
            [file.path for file in files],
            config,
            library_root=root,
        )
        if rendered != folder:
            target = str(rendered.relative_to(root))

    archive = plan.metadata_to_save
    if archive is not None:
        await archive.fetch_missing(client)
    pdfs = {}
    if booklets:
        pending = await asyncio.to_thread(
            missing_booklets, folder, plan.album.info.booklets or []
        )
        pdfs = {path.name: public_metadata(url) for path, url in pending.items()}
    return {
        "status": "planned"
        if plan.changes or target or archive or pdfs
        else "unchanged",
        "album_id": album_id,
        "files": _snapshot(folder, files),
        "changes": {
            str(change.file.path.relative_to(folder)): {
                "before": {key: change.file.tags.get(key) for key in change.tags},
                "after": change.tags,
            }
            for change in plan.changes
        },
        "rename_to": target,
        "archive": archive.document() if archive is not None else None,
        "archive_version": archive_version,
        "booklets": pdfs,
        **({"missing_track_ids": list(plan.missing_track_ids)} if from_sidecar else {}),
    }


def _planning_signature(folder: Path, *, metadata_json: bool, booklets: bool):
    try:
        paths = backfill_audio_paths(folder)
        if metadata_json and os.path.lexists(folder / FILENAME):
            paths.append(folder / FILENAME)
        if booklets:
            paths.extend(sorted(folder.glob("booklet*.pdf")))
        versions = []
        for path in paths:
            info = path.lstat()
            versions.append(
                (
                    str(path.relative_to(folder)),
                    info.st_dev,
                    info.st_ino,
                    info.st_mode,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )
            )
        return hashlib.sha256(json.dumps(versions).encode()).hexdigest()
    except OSError:
        # A folder that could not be fingerprinted must be checked again.
        return None


def _initialize_progress(db, path: Path, settings: dict):
    # Keep the writer lock across commits. A second planner must not share this run.
    db.execute("PRAGMA locking_mode = EXCLUSIVE")
    db.execute("BEGIN EXCLUSIVE")
    if os.path.lexists(path):
        raise ValueError(f"Backfill plan already exists: {path}")
    db.execute("CREATE TABLE IF NOT EXISTS run (settings TEXT NOT NULL)")
    previous = db.execute("SELECT settings FROM run").fetchone()
    if previous is None:
        db.execute("INSERT INTO run VALUES (?)", (json.dumps(settings),))
    elif json.loads(previous[0]) != settings:
        raise ValueError(
            "Saved backfill progress uses a different library or planning settings. "
            "Use the original settings or a new --output-dir."
        )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS albums (
            folder TEXT PRIMARY KEY, signature TEXT, attempts INTEGER NOT NULL,
            status TEXT NOT NULL, record TEXT NOT NULL
        )
        """
    )
    db.commit()


def _check_planned_rename(
    folder, destination, output, album_folders, destinations, destination_parents
):
    check_rename_destination(folder, destination)
    if output.is_relative_to(folder):
        raise ValueError("Album move would also move the plan directory")
    if album_folders.intersection(destination.parents):
        raise ValueError(
            f"Rename would place the release inside another album folder: {destination}"
        )
    if (
        destination in destinations
        or destination in destination_parents
        or destinations.intersection(destination.parents)
    ):
        raise ValueError(f"Album rename destinations overlap at {destination}")
    destinations.add(destination)
    destination_parents.update(destination.parents)


def _publish_plan(db, path: Path, root: Path, folders: list[Path], *, schema_version=1):
    counts = Counter()
    album_folders = set(folders) - {root}
    destinations: set[Path] = set()
    destination_parents: set[Path] = set()
    with TemporaryDirectory(dir=path.parent, prefix=".streamrip-plan-") as staging:
        staged = Path(staging) / PLAN_FILENAME
        with staged.open("w", encoding="utf-8") as stream:
            _write_line(
                stream,
                {
                    "schema_version": schema_version,
                    "root": str(root),
                    "albums": len(folders),
                },
            )
            for folder in folders:
                relative = str(folder.relative_to(root))
                saved = db.execute(
                    "SELECT record FROM albums WHERE folder = ?", (relative,)
                ).fetchone()
                record = json.loads(saved[0])
                if target := record.get("rename_to"):
                    try:
                        _check_planned_rename(
                            folder,
                            root / target,
                            path.parent,
                            album_folders,
                            destinations,
                            destination_parents,
                        )
                    except (OSError, ValueError) as error:
                        record = {"status": "skipped", "message": str(error)}
                _write_line(stream, {"folder": relative, **record})
                counts[record["status"]] += 1
                counts["missing_track_responses"] += len(
                    record.get("missing_track_ids", ())
                )
            os.fsync(stream.fileno())
        if os.path.lexists(path):
            raise ValueError(f"Backfill plan already exists: {path}")
        staged.replace(path)
    click.echo(
        f"Plan: {counts['planned']} to update, {counts['unchanged']} unchanged, "
        f"{counts['skipped']} skipped, {counts['failed']} failed."
    )
    click.echo(f"Saved {path}")
    if counts["missing_track_responses"]:
        click.echo(
            f"Dedicated metadata missing for {counts['missing_track_responses']} tracks. "
            "See missing_track_ids in the saved plan."
        )


async def save_recursive_plan(
    root: Path,
    output: Path,
    config,
    get_client,
    *,
    album_artists,
    rename_folder,
    metadata_json,
    booklets,
    limit: int | None = None,
    from_sidecar: bool = False,
):
    path = output / PLAN_FILENAME
    if os.path.lexists(path):
        raise ValueError(f"Backfill plan already exists: {path}")
    options = dict(
        album_artists=album_artists,
        rename_folder=rename_folder,
        metadata_json=metadata_json,
        booklets=booklets,
    )
    settings = {"schema_version": 1, "root": str(root), **options}
    if from_sidecar:
        options["from_sidecar"] = True
        settings.update(
            from_sidecar=True, exclude=sorted(config.session.metadata.exclude)
        )
    if rename_folder:
        filepaths = config.session.filepaths
        settings.update(
            folder_format=filepaths.folder_format,
            restrict_characters=filepaths.restrict_characters,
        )
    output.mkdir(parents=True, exist_ok=True)
    checkpoint = output / PROGRESS_FILENAME
    with closing(sqlite3.connect(checkpoint, timeout=0)) as db:
        _initialize_progress(db, path, settings)
        folders = await asyncio.to_thread(find_album_folders, root)
        if output != root and output.is_relative_to(root):
            folders = [
                folder for folder in folders if not folder.is_relative_to(output)
            ]
        client = None
        processed = reused = remaining = 0
        with click.progressbar(folders, label="Checking albums") as progress:
            for folder in progress:
                relative = str(folder.relative_to(root))
                saved = db.execute(
                    "SELECT signature, attempts, status FROM albums WHERE folder = ?",
                    (relative,),
                ).fetchone()
                at_limit = limit is not None and processed >= limit
                if saved is None and at_limit:
                    remaining += 1
                    continue
                signature = await asyncio.to_thread(
                    _planning_signature,
                    folder,
                    metadata_json=metadata_json or from_sidecar,
                    booklets=booklets,
                )
                attempts = 0
                if (
                    saved is not None
                    and signature is not None
                    and saved[0] == signature
                ):
                    attempts = saved[1]
                    if saved[2] != "failed" or attempts >= 2:
                        reused += 1
                        continue
                if at_limit:
                    remaining += 1
                    continue
                if client is None and not from_sidecar:
                    client = await get_client()
                try:
                    record = await _plan_album(client, folder, root, config, **options)
                except _CATALOG_ERRORS as error:
                    record = {"status": "failed", "message": str(error)}
                    if attempts == 0:
                        remaining += 1
                except _RECORD_ERRORS as error:
                    record = {"status": "skipped", "message": str(error)}
                db.execute(
                    "INSERT OR REPLACE INTO albums VALUES (?, ?, ?, ?, ?)",
                    (
                        relative,
                        signature,
                        attempts + 1,
                        record["status"],
                        json.dumps(record),
                    ),
                )
                db.commit()
                processed += 1

        if remaining:
            click.echo(
                f"{processed} checked this run, {reused} reused, "
                f"{remaining} left to check or retry."
            )
            click.echo(f"Progress saved in {checkpoint}. Rerun to continue.")
            return
        _publish_plan(db, path, root, folders, schema_version=3 if from_sidecar else 1)


def _read_results(stream) -> dict:
    latest = {}
    stream.seek(0)
    while True:
        offset = stream.tell()
        line = stream.readline()
        if not line:
            break
        complete = line.endswith(b"\n")
        try:
            row = json.loads(line)
        except ValueError:
            if complete:
                raise
            # An interrupted append can leave a partial JSON or UTF-8 record.
            stream.truncate(offset)
            break
        latest[row["folder"]] = row
        if not complete:
            stream.write(b"\n")
            stream.flush()
    return latest


def _booklet_paths(folder: Path, urls: dict) -> dict[Path, str]:
    pending = {}
    for name, url in urls.items():
        if not re.fullmatch(r"booklet(?:-[0-9]+)?\.pdf", name):
            raise ValueError(f"Invalid booklet name in saved backfill: {name}")
        path = folder / name
        if url is not None and not os.path.lexists(path):
            pending[path] = url
    return pending


async def _apply_album(root, config, row, checkpoint, log, *, schema_version):
    folder = _path_within(root, row["folder"])
    if schema_version == 3:
        if (
            row["rename_to"] is not None
            or row["archive"] is not None
            or row["booklets"]
        ):
            raise ValueError("Sidecar plans can only fill empty FLAC tags.")
        version = await asyncio.to_thread(optional_file_version, folder / FILENAME)
        if version is None or version != row["archive_version"]:
            raise ValueError(
                f"Metadata sidecar changed since planning: {folder / FILENAME}"
            )
    target = (
        _path_within(root, row["rename_to"]) if row["rename_to"] is not None else None
    )
    if target == root:
        raise ValueError("Cannot move an album to the library root")
    destination = target or folder
    current = destination if checkpoint else folder
    album_id, files = await asyncio.to_thread(read_backfill_folder, current)
    expected = checkpoint["files"] if checkpoint else row["files"]
    if album_id != row["album_id"] or _snapshot(current, files) != expected:
        raise ValueError(f"Album changed since it was planned: {current}")

    archive = row["archive"]
    archive_current = False
    if archive is not None:
        if str(archive["album"]["id"]) != album_id:
            raise ValueError("Saved metadata belongs to another Qobuz album")
        archive_path = current / FILENAME
        version = await asyncio.to_thread(optional_file_version, archive_path)
        if version is not None:
            saved = await asyncio.to_thread(archive_path.read_text, encoding="utf-8")
            archive_current = json.loads(saved) == archive
        if not archive_current and version != row["archive_version"]:
            raise ValueError(f"Metadata sidecar changed since planning: {archive_path}")
    booklet_paths = _booklet_paths(destination, row["booklets"])
    if not checkpoint:
        by_path = {str(file.path.relative_to(folder)): file for file in files}
        changes = []
        for relative, change in row["changes"].items():
            file = by_path[relative]
            if schema_version == 3:
                if (
                    file.path.suffix.lower() != ".flac"
                    or change["after"].keys() - SIDECAR_BACKFILL_FIELDS
                    or change["after"].keys() != change["before"].keys()
                    or any(
                        not isinstance(value, list)
                        or not value
                        or any(not isinstance(v, str) or not v.strip() for v in value)
                        for value in change["after"].values()
                    )
                    or any(
                        any(v.strip() for v in file.tags.get(key, ()))
                        for key in change["after"]
                    )
                ):
                    raise ValueError(
                        f"Sidecar backfill may only fill empty FLAC tags: {file.path}"
                    )
            else:
                extra = change["after"].keys() - set(_BACKFILL_FIELDS)
                if extra and (
                    schema_version != 2
                    or file.path.suffix.lower() != ".flac"
                    or extra - _REVIEWED_FLAC_DATE_FIELDS
                    or extra - change["before"].keys()
                ):
                    raise ValueError("Unexpected tag in saved backfill")
            if any(
                file.tags.get(key) != value for key, value in change["before"].items()
            ):
                raise ValueError(f"Tags changed since planning: {file.path}")
            changes.append(BackfillChange(file, change["after"]))
        database = config.session.database

        def update_index():
            if database.downloads_enabled:
                Downloads(database.downloads_path).relocate_album_files(
                    str(root),
                    "qobuz",
                    album_id,
                    str(folder),
                    str(destination),
                    {
                        file.track_id: str(file.path.relative_to(folder))
                        for file in files
                    },
                )

        await asyncio.to_thread(
            apply_backfill,
            folder,
            files,
            changes,
            rename_to=target,
            update_index=update_index,
        )
        _, updated_files = await asyncio.to_thread(read_backfill_folder, destination)
        log({"status": "tags_applied", "files": _snapshot(destination, updated_files)})
    if archive is not None and not archive_current:
        await asyncio.to_thread(write_archive, destination, archive)
    if booklet_paths:
        await download_booklet_files(booklet_paths, config.session.downloads.verify_ssl)
    unavailable = [
        name for name in row["booklets"] if not os.path.lexists(destination / name)
    ]
    if unavailable:
        raise ValueError(f"Booklets unavailable: {', '.join(unavailable)}")
    log({"status": "applied"})


async def apply_recursive_plan(root: Path, output: Path, config):
    path = output / PLAN_FILENAME
    if not path.exists() and (output / PROGRESS_FILENAME).exists():
        raise ValueError("Backfill plan is incomplete. Rerun the dry run to continue.")
    results_path = output / RESULTS_FILENAME
    counts = Counter()
    with path.open(encoding="utf-8") as stream:
        header = json.loads(stream.readline())
        schema_version = header.get("schema_version")
        if schema_version not in (1, 2, 3) or header.get("root") != str(root):
            raise ValueError(
                "Saved backfill plan belongs to a different library or version"
            )
        with results_path.open("a+b") as receipts:
            results = _read_results(receipts)
            with click.progressbar(
                stream, length=header["albums"], label="Applying saved plan"
            ) as rows:
                for line in rows:
                    row = json.loads(line)
                    if row["status"] != "planned":
                        counts[row["status"]] += 1
                        continue
                    relative = row["folder"]
                    previous = results.get(relative, {})
                    if previous.get("status") == "applied":
                        counts["already applied"] += 1
                        continue

                    def log(record):
                        line = json.dumps(
                            {"folder": relative, **record}, ensure_ascii=False
                        )
                        receipts.write(line.encode("utf-8") + b"\n")
                        receipts.flush()
                        results[relative] = record

                    try:
                        checkpoint = (
                            previous
                            if previous.get("status") == "tags_applied"
                            else None
                        )
                        await _apply_album(
                            root,
                            config,
                            row,
                            checkpoint,
                            log,
                            schema_version=schema_version,
                        )
                    except _RECORD_ERRORS as error:
                        checkpoint = results.get(relative, {})
                        record = (
                            checkpoint
                            if checkpoint.get("status") == "tags_applied"
                            else {"status": "failed"}
                        )
                        log({**record, "message": str(error)})
                        counts["failed"] += 1
                    else:
                        counts["applied"] += 1
    click.echo(
        f"Apply: {counts['applied']} updated, {counts['already applied']} already applied, "
        f"{counts['unchanged']} unchanged, {counts['skipped']} skipped, "
        f"{counts['failed']} failed."
    )
    click.echo(f"Results: {results_path}")
    if counts["failed"]:
        raise RuntimeError(
            f"{counts['failed']} albums failed in the plan or during apply"
        )
