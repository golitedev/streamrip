import asyncio
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import tomlkit
from click.testing import CliRunner
from mutagen.flac import FLAC, Picture
from mutagen.id3 import COMM, TXXX
from mutagen.mp3 import MP3

from streamrip.config import Config
from streamrip.db import Downloads
from streamrip.exceptions import NonStreamableError
from streamrip.metadata import AlbumMetadata, backfill
from streamrip.rip.backfill_batch import save_recursive_plan
from streamrip.rip.cli import rip


@pytest.fixture
def release(tmp_path):
    folder = tmp_path / "album"
    paths = [folder / "01.flac", folder / "Disc 2" / "01.flac"]
    response = json.loads(Path("tests/qobuz_album_resp.json").read_text())
    tracks = [
        dict(
            id=id,
            audio_info={"replaygain_track_gain": -1, "replaygain_track_peak": 0.5},
        )
        for id in (101, 102)
    ]
    response.update(track_ids=[101, 102], tracks_count=2, tracks={"items": tracks})
    for path, track in zip(paths, tracks):
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile("tests/silence.flac", path)
        audio = FLAC(path)
        audio["qobuz_album_id"] = str(response["id"])
        audio["qobuz_track_id"] = str(track["id"])
        audio["qobuz_group_id"] = f"qobuz:album:{response['id']}"
        audio["releasedate"] = "1977"
        audio["compilation"] = "1"
        audio["albumartist"] = "My Album Credit"
        audio["custom"] = "my tag"
        audio["lyrics"] = "my embedded lyrics"
        audio["replaygain_track_gain"] = "-2.00 dB"
        picture = Picture()
        picture.data = Path("tests/1x1_pixel.jpg").read_bytes()
        picture.mime = "image/jpeg"
        picture.type = 3
        audio.add_picture(picture)
        audio.save()
        path.with_suffix(".lrc").write_text("[00:00.00]sidecar", encoding="utf-8")
    return folder, paths, SimpleNamespace(get_metadata=AsyncMock(return_value=response))


def test_backfill_command_is_dry_run_by_default_and_updates_only_selected_tags(
    release, monkeypatch
):
    folder, paths, client = release
    main = MagicMock()
    main.__aenter__.return_value.get_logged_in_client = AsyncMock(return_value=client)
    monkeypatch.setattr("streamrip.rip.cli.Main", lambda _: main)
    before = [path.read_bytes() for path in paths]
    runner = CliRunner()
    command = ["--config-path", "tests/test_config.toml", "backfill", str(folder)]
    result = runner.invoke(rip, command)
    assert result.exit_code == 0, result.output
    assert "Dry run" in result.output
    assert "RELEASEDATE" in result.output
    assert "QOBUZ_GROUP_ID" in result.output
    assert [path.read_bytes() for path in paths] == before

    result = runner.invoke(rip, [*command, "--apply"])
    assert result.exit_code == 0, result.output
    assert "Updated 2 tracks" in result.output
    for path in paths:
        audio = FLAC(path)
        assert audio["releasedate"] == ["1977-02-04"]
        assert audio["releasetype"] == ["album"]
        assert audio["qobuz_release_type"] == ["album"]
        assert "qobuz_group_id" not in audio
        assert "compilation" not in audio
        assert audio["albumartist"] == ["My Album Credit"]
        assert audio["custom"] == ["my tag"]
        assert audio["lyrics"] == ["my embedded lyrics"]
        assert audio["replaygain_track_gain"] == ["-2.00 dB"]
        assert audio["replaygain_track_peak"] == ["0.5"]
        assert audio.pictures[0].data == Path("tests/1x1_pixel.jpg").read_bytes()
        assert path.with_suffix(".lrc").read_text() == "[00:00.00]sidecar"
    result = runner.invoke(rip, command)
    assert "0 of 2 tracks need updates" in result.output


async def test_backfill_rolls_back_published_files_and_rejects_incomplete_release(
    release, monkeypatch
):
    folder, paths, client = release
    album_id, files = backfill.read_backfill_folder(folder)
    with pytest.raises(ValueError, match="Missing track IDs: 102"):
        await backfill.plan_backfill(client, album_id, files[:1])
    changes = await backfill.plan_backfill(client, album_id, files, album_artists=True)
    assert changes[0].tags["albumartist"] == ["Fleetwood Mac"]
    before = [path.read_bytes() for path in paths]
    replace = backfill.os.replace

    def fail_second_update(source, target):
        if Path(source).name == "1.updated":
            raise OSError("cannot publish second track")
        replace(source, target)

    monkeypatch.setattr(backfill.os, "replace", fail_second_update)
    with pytest.raises(OSError, match="cannot publish second track"):
        backfill.apply_backfill(folder, files, changes)
    assert [path.read_bytes() for path in paths] == before
    assert not list(folder.glob(".streamrip-backfill-*"))


@pytest.mark.parametrize("byte_offset", [26, -1])
def test_backfill_rejects_changed_flac_streaminfo_or_audio(
    release, monkeypatch, byte_offset
):
    folder, paths, _ = release
    _, files = backfill.read_backfill_folder(folder)
    before = [path.read_bytes() for path in paths]
    save = FLAC.save

    def corrupt_staged_file(audio, *args, **kwargs):
        save(audio, *args, **kwargs)
        with open(audio.filename, "r+b") as staged:
            offset = staged.seek(byte_offset, 0 if byte_offset >= 0 else 2)
            byte = staged.read(1)
            staged.seek(offset)
            staged.write(bytes([byte[0] ^ 1]))

    monkeypatch.setattr(FLAC, "save", corrupt_staged_file)
    with pytest.raises(ValueError, match="Backfill verification failed"):
        backfill.apply_backfill(
            folder,
            files,
            [backfill.BackfillChange(files[0], {"releasedate": ["1977-02-04"]})],
        )
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize("recursive", [False, True])
def test_sidecar_backfill_keeps_curated_tags_and_fills_archived_credits(
    release, monkeypatch, recursive
):
    folder, paths, client = release
    response = client.get_metadata.return_value
    tracklist = response["tracks"]["items"]
    for i, track in enumerate(tracklist, start=1):
        track.update(
            title=f"Track {i}",
            track_number=1,
            media_number=i,
            streamable=False,
            parental_warning=False,
            performers="Eamon Murray, Bodhrán, Backing Vocals, Composer, Lyricist",
        )
    (folder / "qobuz-metadata.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "album": response,
                "tracks": {"101": tracklist[0]},
                "missing_track_ids": ["102"],
            }
        )
    )
    for path in paths:
        tags = FLAC(path)
        del tags["composer"]
        tags["date"] = "1999-01-02"
        tags["year"] = "1999"
        tags.save()
    audio = [backfill._audio_digest(path, FLAC(path)) for path in paths]
    originals = [path.read_bytes() for path in paths]

    def unexpected_network(*args, **kwargs):
        raise AssertionError("Sidecar backfill must not start an API client.")

    monkeypatch.setattr("streamrip.rip.cli.Main", unexpected_network)
    command = ["--config-path", "tests/test_config.toml", "backfill"]
    if recursive:
        command += [
            str(folder.parent),
            "--recursive",
            "--output-dir",
            str(folder.parent / "plan"),
        ]
    else:
        command += [str(folder)]
    runner = CliRunner()
    dry_run = runner.invoke(rip, [*command, "--from-sidecar"])
    assert dry_run.exit_code == 0, dry_run.output
    assert (
        "Dedicated track metadata missing" in dry_run.output
        or "missing_track_ids" in dry_run.output
    )
    assert [path.read_bytes() for path in paths] == originals
    if recursive:
        plan_path = folder.parent / "plan" / "backfill-plan.jsonl"
        original_plan = plan_path.read_text()
        plan = [json.loads(line) for line in original_plan.splitlines()]
        assert plan[0]["schema_version"] == 3 and plan[1]["missing_track_ids"] == [
            "102"
        ]
        change = plan[1]["changes"][paths[0].name]
        change["before"]["date"] = ["1999-01-02"]
        change["after"]["date"] = ["1977-02-04"]
        plan_path.write_text("".join(json.dumps(row) + "\n" for row in plan))
        blocked = runner.invoke(rip, [*command, "--apply"])
        assert blocked.exit_code == 1
        assert [path.read_bytes() for path in paths] == originals
        plan_path.write_text(original_plan)
    applied = runner.invoke(
        rip, [*command, "--apply", *([] if recursive else ["--from-sidecar"])]
    )
    assert applied.exit_code == 0, applied.output
    for path, digest in zip(paths, audio):
        tags = FLAC(path)
        assert tags["date"] == ["1999-01-02"] and tags["releasedate"] == ["1977"]
        assert tags["albumartist"] == ["My Album Credit"] and "albumartists" not in tags
        assert tags["lyrics"] == ["my embedded lyrics"] and tags["custom"] == ["my tag"]
        assert tags["itunesadvisory"] == ["0"]
        assert backfill._audio_digest(path, tags) == digest
    assert FLAC(paths[0])["composer"] == ["Eamon Murray"]
    assert "composer" not in FLAC(paths[1])


def test_backfill_rename_previews_and_updates_the_album_index(release, monkeypatch):
    folder, paths, client = release
    root = folder.parent
    main = MagicMock()
    main.__aenter__.return_value.get_logged_in_client = AsyncMock(return_value=client)
    monkeypatch.setattr("streamrip.rip.cli.Main", lambda _: main)
    config = tomlkit.parse(Path("tests/test_config.toml").read_text())
    config["downloads"]["folder"] = str(root)
    config["downloads"]["source_subdirectories"] = False
    config["database"]["downloads_enabled"] = True
    config["database"]["downloads_path"] = str(root / "downloads.db")
    config["filepaths"]["folder_format"] = "Music/{albumartist}/{title} [{bit_depth}B]"
    config_path = root / "config.toml"
    config_path.write_text(tomlkit.dumps(config))
    album = AlbumMetadata.from_qobuz(client.get_metadata.return_value)
    album_id = album.info.id
    bits = FLAC(paths[0]).info.bits_per_sample
    expected = root / "Music" / "Fleetwood Mac" / f"{album.album} [{bits}B]"
    indexed_paths = {"101": "01.flac", "102": str(Path("Disc 2") / "01.flac")}
    index = Downloads(config["database"]["downloads_path"])
    index.record_album_files(str(root), "qobuz", album_id, str(folder), indexed_paths)
    for name in ("cover.jpg", "booklet.pdf", "qobuz-metadata.json"):
        (folder / name).write_bytes(b"keep")
    before = [path.read_bytes() for path in paths]

    runner = CliRunner()
    command = [
        "--config-path",
        str(config_path),
        "backfill",
        str(folder),
        "--rename-folder",
    ]
    result = runner.invoke(rip, command)
    assert result.exit_code == 0, result.output
    assert f"{folder} → {expected}" in result.output
    assert "Dry run" in result.output
    assert not (root / "Music").exists()
    assert index.album_files(str(root), "qobuz", album_id) == (
        str(folder),
        indexed_paths,
    )

    expected.mkdir(parents=True)
    result = runner.invoke(rip, [*command, "--apply"])
    assert result.exit_code != 0
    assert "destination already exists" in result.output
    assert expected.is_dir()
    assert [path.read_bytes() for path in paths] == before
    expected.rmdir()

    result = runner.invoke(rip, [*command, "--apply"])
    assert result.exit_code == 0, result.output
    assert not folder.exists()
    assert index.album_files(str(root), "qobuz", album_id) == (
        str(expected),
        indexed_paths,
    )
    for name in ("cover.jpg", "booklet.pdf", "qobuz-metadata.json"):
        assert (expected / name).read_bytes() == b"keep"
    for relative in indexed_paths.values():
        audio = expected / relative
        assert FLAC(audio)["albumartist"] == ["Fleetwood Mac"]
        assert audio.with_suffix(".lrc").is_file()
    result = runner.invoke(
        rip, [*command[:3], str(expected), "--rename-folder", "--apply"]
    )
    assert result.exit_code == 0, result.output
    assert "already matches" in result.output
    assert "Updated 0 tracks" in result.output

    config["filepaths"]["folder_format"] = "Sorted/{albumartist}/{id}"
    config_path.write_text(tomlkit.dumps(config))
    before_move = [(expected / path).read_bytes() for path in indexed_paths.values()]
    result = runner.invoke(
        rip, [*command[:3], str(expected), "--rename-folder", "--apply"]
    )
    assert result.exit_code == 0, result.output
    assert "Updated 0 tracks" in result.output
    new_folder = root / "Sorted" / "Fleetwood Mac" / album_id
    assert not expected.exists()
    assert index.album_files(str(root), "qobuz", album_id) == (
        str(new_folder),
        indexed_paths,
    )
    assert [
        (new_folder / path).read_bytes() for path in indexed_paths.values()
    ] == before_move


def test_backfill_adds_extras_after_rename_and_only_fetches_missing_data(
    release, monkeypatch
):
    folder, paths, client = release
    raw_album = client.get_metadata.return_value
    raw_album["goodies"] = [
        {"url": "https://example.test/existing.pdf"},
        {"url": "https://example.test/missing.pdf"},
        {"url": "https://example.test/missing.pdf"},
    ]
    album_id = str(raw_album["id"])
    track_available = False

    async def get_metadata(item, kind):
        if kind == "album":
            return raw_album
        if item == "102" and not track_available:
            raise NonStreamableError("temporarily unavailable")
        return {
            "id": int(item),
            "album": {"id": album_id},
            "performers": "Jean Dœ, Producer",
            "audio_info": {"replaygain_track_peak": 0.5},
        }

    client.get_metadata.side_effect = get_metadata
    main = MagicMock()
    main.__aenter__.return_value.get_logged_in_client = AsyncMock(return_value=client)
    monkeypatch.setattr("streamrip.rip.cli.Main", lambda _: main)
    booklet_urls = []

    async def download_pdf(downloadable, filename, callback):
        booklet_urls.append(downloadable.url)
        await asyncio.to_thread(Path(filename).write_bytes, b"%PDF-1.4 test")

    monkeypatch.setattr(
        "streamrip.media.booklet.BasicDownloadable.download", download_pdf
    )
    (folder / "booklet.pdf").write_bytes(b"existing booklet")
    config = tomlkit.parse(Path("tests/test_config.toml").read_text())
    config["filepaths"]["folder_format"] = "{albumartist} - {id}"
    config["qobuz"]["download_booklets"] = False
    config_path = folder.parent / "config.toml"
    config_path.write_text(tomlkit.dumps(config))
    target = folder.with_name(f"Fleetwood Mac - {album_id}")
    runner = CliRunner()
    command = ["--config-path", str(config_path), "--no-db", "backfill"]
    extras = ["--metadata-json", "--booklets"]

    result = runner.invoke(rip, [*command, str(folder), *extras, "--rename-folder"])
    assert result.exit_code == 0, result.output
    assert str(target / "qobuz-metadata.json") in result.output
    assert str(target / "booklet-2.pdf") in result.output
    assert [call.args for call in client.get_metadata.await_args_list] == [
        (album_id, "album")
    ]
    assert not booklet_urls
    assert not target.exists()
    assert not (folder / "qobuz-metadata.json").exists()

    # Reuse the dedicated response fetched by the ReplayGain tag planner.
    del raw_album["tracks"]["items"][0]["audio_info"]["replaygain_track_peak"]
    client.get_metadata.reset_mock()
    result = runner.invoke(
        rip, [*command, str(folder), *extras, "--rename-folder", "--apply"]
    )
    assert result.exit_code == 0, result.output
    assert not folder.exists()
    sidecar = target / "qobuz-metadata.json"
    saved = json.loads(sidecar.read_text())
    assert saved["album"]["id"] == raw_album["id"]
    assert saved["qobuz_group_id"] == f"qobuz:album:{album_id}"
    assert saved["tracks"]["101"]["performers"] == "Jean Dœ, Producer"
    assert saved["missing_track_ids"] == ["102"]
    assert [call.args for call in client.get_metadata.await_args_list] == [
        (album_id, "album"),
        ("101", "track"),
        ("102", "track"),
    ]
    assert (target / "booklet.pdf").read_bytes() == b"existing booklet"
    assert (target / "booklet-2.pdf").read_bytes() == b"%PDF-1.4 test"
    assert booklet_urls == ["https://example.test/missing.pdf"]
    assert all((target / path.relative_to(folder)).is_file() for path in paths)

    track_available = True
    client.get_metadata.reset_mock()
    result = runner.invoke(rip, [*command, str(target), *extras, "--apply"])
    assert result.exit_code == 0, result.output
    completed = json.loads(sidecar.read_text())
    assert completed["tracks"]["101"] == saved["tracks"]["101"]
    assert set(completed["tracks"]) == {"101", "102"}
    assert completed["missing_track_ids"] == []
    assert [call.args for call in client.get_metadata.await_args_list] == [
        (album_id, "album"),
        ("102", "track"),
    ]
    assert booklet_urls == ["https://example.test/missing.pdf"]

    # Upgrade an older complete sidecar without fetching track metadata again.
    del completed["qobuz_group_id"]
    sidecar.write_text(json.dumps(completed))
    client.get_metadata.reset_mock()
    result = runner.invoke(rip, [*command, str(target), *extras, "--apply"])
    assert result.exit_code == 0, result.output
    assert json.loads(sidecar.read_text()) == completed | {
        "qobuz_group_id": f"qobuz:album:{album_id}"
    }
    assert [call.args for call in client.get_metadata.await_args_list] == [
        (album_id, "album")
    ]

    client.get_metadata.reset_mock()
    result = runner.invoke(rip, [*command, str(target), *extras, "--apply"])
    assert result.exit_code == 0, result.output
    assert "already contains all track responses" in result.output
    assert [call.args for call in client.get_metadata.await_args_list] == [
        (album_id, "album")
    ]
    assert booklet_urls == ["https://example.test/missing.pdf"]


def test_recursive_backfill_saves_preview_and_applies_unchanged_albums_offline(
    release, monkeypatch
):
    folder, paths, client = release
    root = folder.parent
    good = folder.rename(root / "A")
    stale = root / "B"
    shutil.copytree(good, stale)
    mixed = root / "Mixed"
    shutil.copytree(good, mixed)
    mismatched = FLAC(mixed / paths[0].name)
    mismatched["qobuz_album_id"] = "another release"
    mismatched.save()
    good_file = good / paths[0].name
    old_tags = good_file.read_bytes()
    main = MagicMock()
    main.__aenter__.return_value.get_logged_in_client = AsyncMock(return_value=client)
    monkeypatch.setattr("streamrip.rip.cli.Main", lambda _: main)
    runner = CliRunner()
    output = root / "report"
    command = [
        "--config-path",
        "tests/test_config.toml",
        "backfill",
        str(root),
        "--recursive",
        "--output-dir",
        str(output),
    ]
    result = runner.invoke(rip, command)
    assert result.exit_code == 0, result.output
    assert "2 to update, 0 unchanged, 1 skipped" in result.output
    assert "RELEASEDATE" not in result.output
    assert good_file.read_bytes() == old_tags
    plan = [
        json.loads(line)
        for line in (output / "backfill-plan.jsonl").read_text().splitlines()
    ]
    assert plan[1]["changes"][paths[0].name]["before"]["releasedate"] == ["1977"]
    assert plan[1]["changes"][paths[0].name]["after"]["releasedate"] == ["1977-02-04"]
    assert plan[3]["status"] == "skipped"

    changed = FLAC(stale / paths[0].name)
    changed["releasedate"] = "2000"
    changed.save()
    main.__aenter__.side_effect = AssertionError("Saved apply must not log in")
    result = runner.invoke(rip, [*command, "--apply"])
    assert result.exit_code == 1, result.output
    assert "1 updated, 0 already applied" in result.output
    assert FLAC(good_file)["releasedate"] == ["1977-02-04"]
    assert FLAC(stale / paths[0].name)["releasedate"] == ["2000"]
    receipts = [
        json.loads(line)
        for line in (output / "backfill-results.jsonl").read_text().splitlines()
    ]
    assert receipts[-1]["folder"] == "B"
    assert "changed since it was planned" in receipts[-1]["message"]
    result = runner.invoke(rip, [*command, "--apply"])
    assert "0 updated, 1 already applied" in result.output


def test_recursive_backfill_limits_resume_and_rechecks_changed_albums(
    release, monkeypatch
):
    folder, paths, client = release
    root = folder.parent
    first = folder.rename(root / "A")
    for name in ("B", "C", "D"):
        shutil.copytree(first, root / name)
    main = MagicMock()
    get_client = main.__aenter__.return_value.get_logged_in_client
    get_client.return_value = client
    monkeypatch.setattr("streamrip.rip.cli.Main", lambda _: main)
    runner = CliRunner()
    output = root / "report"
    command = [
        "--config-path",
        "tests/test_config.toml",
        "backfill",
        str(root),
        "--recursive",
        "--output-dir",
        str(output),
    ]
    plan_path = output / "backfill-plan.jsonl"
    assert runner.invoke(rip, [*command, "--limit", "0"]).exit_code == 2
    assert runner.invoke(rip, [*command, "--limit", "1", "--apply"]).exit_code == 2
    result = runner.invoke(rip, [*command, "--limit", "1"])
    assert result.exit_code == 0, result.output
    assert "1 checked this run, 0 reused, 3 left" in result.output
    assert not plan_path.exists()
    assert client.get_metadata.await_count == 1
    result = runner.invoke(rip, [*command, "--apply"])
    assert result.exit_code == 1
    assert "plan is incomplete" in result.output
    result = runner.invoke(rip, [*command, "--metadata-json"])
    assert result.exit_code == 1
    assert "different library or planning settings" in result.output
    assert get_client.await_count == 1

    file = first / paths[0].name
    audio = FLAC(file)
    audio["releasedate"] = "1980"
    audio.save()
    result = runner.invoke(rip, [*command, "--limit", "2"])
    assert result.exit_code == 0, result.output
    assert "2 checked this run, 0 reused, 2 left" in result.output
    assert not plan_path.exists()
    assert client.get_metadata.await_count == 3
    result = runner.invoke(rip, command)
    assert result.exit_code == 0, result.output
    assert client.get_metadata.await_count == 5
    header, *rows = map(json.loads, plan_path.read_text().splitlines())
    assert header["albums"] == 4
    assert [row["folder"] for row in rows] == ["A", "B", "C", "D"]
    assert rows[0]["changes"][file.name]["before"]["releasedate"] == ["1980"]
    assert FLAC(file)["releasedate"] == ["1980"]


@pytest.mark.parametrize(
    ("schema_version", "include_before", "accepted"),
    [(1, True, False), (2, False, False), (2, True, True)],
)
def test_recursive_backfill_applies_reviewed_flac_dates(
    release, monkeypatch, schema_version, include_before, accepted
):
    folder, paths, client = release
    date_tags = {
        "date": ["1977-02-04"],
        "year": ["1977"],
        "originaldate": ["1977-02-04"],
    }
    original_files = {}
    audio_digests = {}
    for path in paths:
        audio = FLAC(path)
        for field in date_tags:
            audio[field] = "1978"
        audio.save()
        original_files[path] = path.read_bytes()
        audio_digests[path] = backfill._audio_digest(path, audio)

    main = MagicMock()
    main.__aenter__.return_value.get_logged_in_client = AsyncMock(return_value=client)
    monkeypatch.setattr("streamrip.rip.cli.Main", lambda _: main)
    runner = CliRunner()
    output = folder.parent / "report"
    command = [
        "--config-path",
        "tests/test_config.toml",
        "backfill",
        str(folder.parent),
        "--recursive",
        "--output-dir",
        str(output),
    ]
    result = runner.invoke(rip, command)
    assert result.exit_code == 0, result.output
    plan_path = output / "backfill-plan.jsonl"
    header, row = map(json.loads, plan_path.read_text().splitlines())
    assert header["schema_version"] == 1
    header["schema_version"] = schema_version
    for change in row["changes"].values():
        change["after"].update(date_tags)
        if include_before:
            change["before"].update(dict.fromkeys(date_tags, ["1978"]))
    plan_path.write_text(json.dumps(header) + "\n" + json.dumps(row) + "\n")

    result = runner.invoke(rip, [*command, "--apply"])
    if accepted:
        assert result.exit_code == 0, result.output
        for path in paths:
            audio = FLAC(path)
            assert all(audio[field] == value for field, value in date_tags.items())
            assert backfill._audio_digest(path, audio) == audio_digests[path]
    else:
        assert result.exit_code == 1, result.output
        assert "Unexpected tag" in (output / "backfill-results.jsonl").read_text()
        assert all(path.read_bytes() == data for path, data in original_files.items())


async def test_recursive_backfill_resumes_after_cancellation_and_retries_catalog_errors(
    release,
):
    folder, _, client = release
    root = folder.parent
    first = folder.rename(root / "A")
    for name in ("B", "C"):
        shutil.copytree(first, root / name)
    album = client.get_metadata.return_value
    client.get_metadata.side_effect = [
        album,
        asyncio.CancelledError(),
        NonStreamableError("Catalog temporarily unavailable"),
        album,
        album,
    ]
    output = root / "report"
    plan_path = output / "backfill-plan.jsonl"
    config = Config("tests/test_config.toml")
    run = dict(
        album_artists=False, rename_folder=False, metadata_json=False, booklets=False
    )
    connect = AsyncMock(return_value=client)

    with pytest.raises(asyncio.CancelledError):
        await save_recursive_plan(root, output, config, connect, **run)
    assert client.get_metadata.await_count == 2
    assert not plan_path.exists()
    await save_recursive_plan(root, output, config, connect, **run)
    assert client.get_metadata.await_count == 4
    assert not plan_path.exists()
    await save_recursive_plan(root, output, config, connect, limit=1, **run)
    assert client.get_metadata.await_count == 5
    rows = list(map(json.loads, plan_path.read_text().splitlines()))[1:]
    assert [(row["folder"], row["status"]) for row in rows] == [
        ("A", "planned"),
        ("B", "planned"),
        ("C", "planned"),
    ]


def test_recursive_backfill_reuses_saved_sidecar_metadata_after_rename(
    release, monkeypatch
):
    folder, _, client = release
    root = folder.parent
    raw_album = client.get_metadata.return_value
    raw_album["goodies"] = [{"url": "https://example.test/booklet.pdf"}]
    album_id = str(raw_album["id"])

    async def get_metadata(item, kind):
        if kind == "album":
            return raw_album
        return {
            "id": int(item),
            "album": {"id": album_id},
            "performers": "Example, Violin",
        }

    client.get_metadata.side_effect = get_metadata
    main = MagicMock()
    main.__aenter__.return_value.get_logged_in_client = AsyncMock(return_value=client)
    monkeypatch.setattr("streamrip.rip.cli.Main", lambda _: main)
    downloads = []
    booklet_available = False

    async def download_pdf(downloadable, filename, callback):
        downloads.append(downloadable.url)
        if not booklet_available:
            raise OSError("test download interruption")
        await asyncio.to_thread(Path(filename).write_bytes, b"%PDF-1.4 test")

    monkeypatch.setattr(
        "streamrip.media.booklet.BasicDownloadable.download", download_pdf
    )
    config = tomlkit.parse(Path("tests/test_config.toml").read_text())
    config["filepaths"]["folder_format"] = "{albumartist}/{id}"
    config_path = root / "config.toml"
    config_path.write_text(tomlkit.dumps(config))
    output = root / "report"
    target = root / "Fleetwood Mac" / album_id
    runner = CliRunner()
    command = [
        "--config-path",
        str(config_path),
        "--no-db",
        "backfill",
        str(root),
        "--recursive",
        "--output-dir",
        str(output),
    ]
    result = runner.invoke(
        rip, [*command, "--metadata-json", "--booklets", "--rename-folder"]
    )
    assert result.exit_code == 0, result.output
    assert not downloads
    assert not target.exists()
    assert not (folder / "qobuz-metadata.json").exists()
    main.__aenter__.side_effect = AssertionError("Saved apply must not log in")
    result = runner.invoke(rip, [*command, "--apply"])
    assert result.exit_code == 1, result.output
    assert "1 failed" in result.output
    assert not folder.exists()
    sidecar = json.loads((target / "qobuz-metadata.json").read_text())
    assert set(sidecar["tracks"]) == {"101", "102"}
    assert not (target / "booklet.pdf").exists()
    booklet_available = True
    result = runner.invoke(rip, [*command, "--apply"])
    assert result.exit_code == 0, result.output
    assert (target / "booklet.pdf").read_bytes() == b"%PDF-1.4 test"
    assert downloads == ["https://example.test/booklet.pdf"] * 2


def test_recursive_backfill_recovers_a_torn_results_line(release, monkeypatch):
    folder, paths, client = release
    output = folder.parent / "report"
    main = MagicMock()
    main.__aenter__.return_value.get_logged_in_client = AsyncMock(return_value=client)
    monkeypatch.setattr("streamrip.rip.cli.Main", lambda _: main)
    runner = CliRunner()
    command = [
        "--config-path",
        "tests/test_config.toml",
        "backfill",
        str(folder.parent),
        "--recursive",
        "--output-dir",
        str(output),
    ]
    assert runner.invoke(rip, command).exit_code == 0
    assert runner.invoke(rip, [*command, "--apply"]).exit_code == 0
    before = [path.read_bytes() for path in paths]
    receipt = output / "backfill-results.jsonl"
    with receipt.open("ab") as stream:
        stream.write(b'{"folder":"interrupted","status')

    result = runner.invoke(rip, [*command, "--apply"])
    assert result.exit_code == 0, result.output
    assert "1 already applied" in result.output
    assert [path.read_bytes() for path in paths] == before
    assert all(json.loads(line) for line in receipt.read_bytes().splitlines())


def test_recursive_rename_rejects_target_inside_another_album(release, monkeypatch):
    folder, _, client = release
    root = folder.parent
    shutil.copytree(folder, root / "Fleetwood Mac")
    main = MagicMock()
    main.__aenter__.return_value.get_logged_in_client = AsyncMock(return_value=client)
    monkeypatch.setattr("streamrip.rip.cli.Main", lambda _: main)
    config = tomlkit.parse(Path("tests/test_config.toml").read_text())
    config["filepaths"]["folder_format"] = "{albumartist}/{id}"
    config_path = root / "config.toml"
    config_path.write_text(tomlkit.dumps(config))
    output = root / "report"
    command = [
        "--config-path",
        str(config_path),
        "backfill",
        str(root),
        "--recursive",
        "--output-dir",
        str(output),
        "--rename-folder",
    ]
    result = CliRunner().invoke(rip, command)
    assert result.exit_code == 0, result.output
    plan = [
        json.loads(line)
        for line in (output / "backfill-plan.jsonl").read_text().splitlines()
    ][1:]
    entry = next(row for row in plan if row["folder"] == folder.name)
    assert entry["status"] == "skipped"
    assert "inside another album folder" in entry["message"]


async def test_backfill_rename_rolls_back_if_index_update_fails(release):
    folder, paths, client = release
    album_id, files = backfill.read_backfill_folder(folder)
    changes = await backfill.plan_backfill(client, album_id, files, album_artists=True)
    before = [path.read_bytes() for path in paths]
    target = folder.with_name("renamed")

    def fail_index_update():
        assert target.is_dir()
        raise sqlite3.OperationalError("index unavailable")

    with pytest.raises(sqlite3.OperationalError, match="index unavailable"):
        backfill.apply_backfill(
            folder, files, changes, rename_to=target, update_index=fail_index_update
        )
    assert not target.exists()
    assert [path.read_bytes() for path in paths] == before
    assert not list(folder.glob(".streamrip-backfill-*"))


async def test_mixed_album_backfill_keeps_mp3_audio_and_unrelated_frames(release):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is required for the MP3 fixture")
    folder, paths, client = release
    mp3 = paths[1].with_suffix(".mp3")
    await asyncio.to_thread(
        subprocess.run,
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", paths[1], mp3],
        check=True,
    )
    paths[1].unlink()
    audio = MP3(mp3)
    if audio.tags is None:
        audio.add_tags()
    audio.tags.add(TXXX(encoding=3, desc="QOBUZ_ALBUM_ID", text=["0603497941032"]))
    audio.tags.add(TXXX(encoding=3, desc="QOBUZ_TRACK_ID", text=["102"]))
    audio.tags.add(TXXX(encoding=3, desc="QOBUZ_GROUP_ID", text=["legacy"]))
    audio.tags.add(COMM(encoding=3, lang="eng", desc="extra", text=["keep this"]))
    audio.save()
    before = backfill._audio_digest(mp3, MP3(mp3))
    album_id, files = backfill.read_backfill_folder(folder)
    plan = await backfill.plan_backfill(client, album_id, files)
    backfill.apply_backfill(folder, files, plan)
    after = MP3(mp3)
    assert backfill._audio_digest(mp3, after) == before
    assert after.tags["COMM:extra:eng"].text == ["keep this"]
    assert str(after.tags["TDRL"]) == "1977-02-04"
    assert not any(key.casefold() == "txxx:qobuz_group_id" for key in after.tags)
    assert not await backfill.plan_backfill(
        client, *backfill.read_backfill_folder(folder)
    )
