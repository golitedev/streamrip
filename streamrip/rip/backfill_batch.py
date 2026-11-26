"""Save recursive Qobuz backfill plans and apply them without catalog requests."""

import asyncio
import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import suppress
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
    BackfillChange,
    apply_backfill,
    check_rename_destination,
    find_album_folders,
    optional_file_version,
    prepare_backfill,
    read_backfill_folder,
)
from ..metadata.qobuz_archive import FILENAME, public_metadata, write_archive

PLAN_FILENAME = "backfill-plan.jsonl"
RESULTS_FILENAME = "backfill-results.jsonl"
_ALBUM_ERRORS = (OSError, RuntimeError, ValueError, MutagenError, sqlite3.Error)
_CATALOG_ERRORS = (NonStreamableError, aiohttp.ClientError, asyncio.TimeoutError)
_RECORD_ERRORS = (*_ALBUM_ERRORS, KeyError, TypeError)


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
):
    album_id, files = await asyncio.to_thread(read_backfill_folder, folder)
    archive_path = folder / FILENAME
    archive_version = (
        await asyncio.to_thread(optional_file_version, archive_path)
        if metadata_json
        else None
    )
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
            await asyncio.to_thread(check_rename_destination, folder, rendered)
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
    }


async def save_recursive_plan(
    root: Path,
    output: Path,
    config,
    client,
    *,
    album_artists,
    rename_folder,
    metadata_json,
    booklets,
):
    path = output / PLAN_FILENAME
    if os.path.lexists(path):
        raise ValueError(f"Backfill plan already exists: {path}")
    folders = await asyncio.to_thread(find_album_folders, root)
    if output != root and output.is_relative_to(root):
        folders = [folder for folder in folders if not folder.is_relative_to(output)]
    output.mkdir(parents=True, exist_ok=True)
    counts = Counter()
    album_folders = set(folders) - {root}
    destinations: set[Path] = set()
    destination_parents: set[Path] = set()
    with TemporaryDirectory(dir=output, prefix=".streamrip-plan-") as staging:
        staged = Path(staging) / PLAN_FILENAME
        with staged.open("w", encoding="utf-8") as stream:
            _write_line(
                stream, {"schema_version": 1, "root": str(root), "albums": len(folders)}
            )
            with click.progressbar(folders, label="Planning albums") as progress:
                for folder in progress:
                    try:
                        record = await _plan_album(
                            client,
                            folder,
                            root,
                            config,
                            album_artists=album_artists,
                            rename_folder=rename_folder,
                            metadata_json=metadata_json,
                            booklets=booklets,
                        )
                        target = record["rename_to"]
                        if target is not None:
                            destination = root / target
                            if output.is_relative_to(folder):
                                raise ValueError(
                                    "Album move would also move the plan directory"
                                )
                            if album_folders.intersection(destination.parents):
                                raise ValueError(
                                    f"Rename would place the release inside another album folder: {target}"
                                )
                            if (
                                destination in destinations
                                or destination in destination_parents
                                or destinations.intersection(destination.parents)
                            ):
                                raise ValueError(
                                    f"Album rename destinations overlap at {target}"
                                )
                            destinations.add(destination)
                            destination_parents.update(destination.parents)
                    except _CATALOG_ERRORS as error:
                        record = {"status": "failed", "message": str(error)}
                    except _RECORD_ERRORS as error:
                        record = {"status": "skipped", "message": str(error)}
                    _write_line(
                        stream, {"folder": str(folder.relative_to(root)), **record}
                    )
                    counts[record["status"]] += 1
        # Publish a complete plan and preserve any plan created concurrently.
        with path.open("x"):
            pass
        try:
            staged.replace(path)
        except OSError:
            with suppress(OSError):
                path.unlink()
            raise
    click.echo(
        f"Plan: {counts['planned']} to update, {counts['unchanged']} unchanged, "
        f"{counts['skipped']} skipped, {counts['failed']} failed."
    )
    click.echo(f"Saved {path}")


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


async def _apply_album(root, config, row, checkpoint, log):
    folder = _path_within(root, row["folder"])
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
            if set(change["after"]) - set(_BACKFILL_FIELDS):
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
    results_path = output / RESULTS_FILENAME
    counts = Counter()
    with path.open(encoding="utf-8") as stream:
        header = json.loads(stream.readline())
        if header.get("schema_version") != 1 or header.get("root") != str(root):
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
                        await _apply_album(root, config, row, checkpoint, log)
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
