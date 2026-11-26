import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner
from mutagen.flac import FLAC, Picture
from mutagen.id3 import COMM, TXXX
from mutagen.mp3 import MP3

from streamrip.metadata import backfill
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
    assert [path.read_bytes() for path in paths] == before

    result = runner.invoke(rip, [*command, "--apply"])
    assert result.exit_code == 0, result.output
    assert "Updated 2 tracks" in result.output
    for path in paths:
        audio = FLAC(path)
        assert audio["releasedate"] == ["1977-02-04"]
        assert audio["releasetype"] == ["album"]
        assert audio["qobuz_release_type"] == ["album"]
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
    assert str(after.tags["TXXX:QOBUZ_GROUP_ID"]) == f"qobuz:album:{album_id}"
    assert not await backfill.plan_backfill(
        client, *backfill.read_backfill_folder(folder)
    )
