import asyncio
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from mutagen.flac import FLAC

from streamrip.client.qobuz import QobuzClient
from streamrip.config import Config
from streamrip.converter import ALAC
from streamrip.db import Database, Downloads, Dummy, Failed
from streamrip.exceptions import NonStreamableError
from streamrip.integrity import validate_flac
from streamrip.media.album import PendingAlbum, _find_qobuz_album_folder
from streamrip.media.artwork import remove_artwork_tempdirs
from streamrip.media.booklet import download_booklets
from streamrip.media.track import PendingTrack, Track
from streamrip.metadata import tag_file
from streamrip.metadata.qobuz_archive import FILENAME


@pytest.fixture
def album(tmp_path, monkeypatch):
    response = json.loads(Path("tests/qobuz_album_resp.json").read_text())
    response.update(
        maximum_bit_depth=24,
        maximum_sampling_rate=192,
        tracks={"items": [{"id": 123}]},
    )
    config = Config("tests/test_config.toml")
    monkeypatch.chdir(tmp_path)
    config.session.downloads.folder = "./downloads"
    config.session.downloads.source_subdirectories = True
    config.session.filepaths.folder_format = "{bit_depth}B-{sampling_rate}kHz/{title}"
    client = SimpleNamespace(
        source="qobuz", session=None, get_metadata=AsyncMock(return_value=response)
    )
    monkeypatch.setattr(
        "streamrip.media.album.download_artwork", AsyncMock(return_value=(None, None))
    )
    result = asyncio.run(PendingAlbum("id", client, config, None).resolve())
    assert result is not None
    assert Path(result.folder).parent.name == "24B-192kHz"
    return result


def tracks(album, make_flac, formats):
    result = []
    for number, (bits, rate) in enumerate(formats, start=1):
        source, _, _ = make_flac(bits=bits, unset=False, sample_rate=rate)
        path = Path(album.folder) / f"Disc {number}" / "track.flac"
        path.parent.mkdir()
        shutil.copyfile(source, path)
        track = SimpleNamespace(download_path=str(path), rip=AsyncMock())
        result.append(SimpleNamespace(resolve=AsyncMock(return_value=track)))
    return result


@pytest.mark.parametrize(
    "formats, expected",
    [
        ([(24, 44100), (16, 192000), (24, 96000)], "24B-96kHz"),
        ([(16, 44100)], "16B-44.1kHz"),
    ],
)
def test_uses_highest_downloaded_track_and_moves_whole_folder(
    album, make_flac, monkeypatch, formats, expected
):
    album.tracks = tracks(album, make_flac, formats)
    source = Path(album.folder)
    (source / "cover.jpg").write_bytes(b"cover")
    (source / "Disc 1" / "track.lrc").write_bytes(b"lyrics")
    temporary_art = source / "__artwork"
    temporary_art.mkdir()
    monkeypatch.setattr(
        "streamrip.media.artwork._artwork_tempdirs",
        {os.path.join(album.folder, "__artwork")},
    )

    asyncio.run(album.rip())
    remove_artwork_tempdirs()

    target = Path(album.folder)
    assert target == source.parent.parent / expected / source.name
    assert not source.exists()
    assert (target / "cover.jpg").read_bytes() == b"cover"
    assert (target / "Disc 1" / "track.lrc").read_bytes() == b"lyrics"
    assert not (target / "__artwork").exists()
    assert len(list(target.rglob("*.flac"))) == len(formats)
    assert album.meta.info.sampling_rate == 192


async def test_album_folder_names_the_converted_codec(album, make_flac):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg executable is required for conversion tests")
    album.config.session.filepaths.folder_format = "{albumartist} [{format}]"
    path, _, _ = make_flac(bits=24, unset=False, sample_rate=96000)
    staged = Path(album.folder) / "song.flac"
    shutil.copyfile(path, staged)
    output = ALAC(str(staged), remove_source=True)
    await output.convert()
    track = SimpleNamespace(download_path=output.final_fn, rip=AsyncMock())
    album.tracks = [SimpleNamespace(resolve=AsyncMock(return_value=track))]
    await album.rip()
    assert Path(album.folder).name.endswith("[ALAC]")
    assert (Path(album.folder) / "song.m4a").is_file()


@pytest.mark.parametrize("skip_reason", ["partial", "collision"])
def test_leaves_unfinished_or_conflicting_downloads_in_place(
    album, make_flac, skip_reason
):
    album.tracks = tracks(album, make_flac, [(24, 96000)])
    source = Path(album.folder)
    target = source.parent.parent / "24B-96kHz" / source.name
    if skip_reason == "partial":
        album.tracks.append(SimpleNamespace(resolve=AsyncMock(return_value=None)))
    else:
        target.mkdir(parents=True)
        (target / "keep").write_bytes(b"existing")

    asyncio.run(album.rip())

    assert Path(album.folder) == source
    assert (source / "Disc 1" / "track.flac").is_file()
    if skip_reason == "collision":
        assert list(target.iterdir()) == [target / "keep"]
    else:
        assert not target.exists()


@pytest.mark.parametrize("enabled", [True, False])
async def test_qobuz_booklets_follow_the_final_album_folder(album, make_flac, enabled):
    album.tracks = tracks(album, make_flac, [(24, 96000)])
    requests = []
    pdf = b"%PDF-1.4\n%%EOF\n"

    async def serve_booklet(request):
        assert "X-User-Auth-Token" not in request.headers
        assert "X-App-Id" not in request.headers
        name = request.match_info["name"]
        requests.append(name)
        return web.Response(body=pdf if name != "bad" else b"not a PDF")

    app = web.Application()
    app.router.add_get("/{name}", serve_booklet)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        host, port = runner.addresses[0]
        base = f"http://{host}:{port}"
        album.meta.info.booklets = [
            {"file_format_id": 21, "url": f"{base}/first"},
            {"original_url": f"{base}/second.pdf?token=example"},
            {"url": f"{base}/second.pdf?token=example"},
            {"file_format_id": 21, "url": f"{base}/bad"},
            {"url": f"{base}/image.jpg"},
        ]
        album.config.session.qobuz.download_booklets = enabled
        await album.rip()
        folder = Path(album.folder)
        assert folder.parent.name == "24B-96kHz"
        if not enabled:
            assert not requests
            assert not list(folder.glob("*.pdf"))
            return

        assert requests == ["first", "second.pdf", "bad"]
        assert (folder / "booklet.pdf").read_bytes() == pdf
        assert (folder / "booklet-2.pdf").read_bytes() == pdf
        assert not (folder / "booklet-3.pdf").exists()
        assert not list(folder.glob(".streamrip-booklet-*"))

        (folder / "booklet.pdf").write_bytes(b"existing")
        requests.clear()
        await download_booklets(album.folder, album.meta.info.booklets, True)
        assert requests == ["bad"]
        assert (folder / "booklet.pdf").read_bytes() == b"existing"
    finally:
        await runner.cleanup()


async def test_qobuz_resume_finishes_partial_album_and_finds_final_folder(
    tmp_path, make_flac, monkeypatch, caplog
):
    response = json.loads(Path("tests/qobuz_album_resp.json").read_text())
    response.update(maximum_bit_depth=24, maximum_sampling_rate=192, track_ids=[1, 2])
    config = Config("tests/test_config.toml")
    root = tmp_path / "library"
    config.session.downloads.folder = str(root)
    config.session.filepaths.folder_format = (
        "{albumartist} [{format}] [{bit_depth}B-{sampling_rate}kHz]"
    )
    config.session.qobuz.download_booklets = False
    db = Database(
        Downloads(str(tmp_path / "downloads.db")), Failed(str(tmp_path / "failed.db"))
    )
    db.set_downloaded("2")  # Historical DB entry without a local file.
    client = SimpleNamespace(
        source="qobuz", session=None, get_metadata=AsyncMock(return_value=response)
    )
    source, _, _ = make_flac(bits=24, unset=False, sample_rate=96000)
    failed = {"2"}
    attempts = []

    async def resolve(pending):
        assert not pending.check_download_history
        path = Path(pending.folder) / f"{pending.id}.flac"

        async def rip(*, replace_path=None, replace_identity=None):
            attempts.append(pending.id)
            if pending.id in failed:
                raise OSError("truncated transfer")
            target = replace_path or path
            shutil.copyfile(source, target)
            audio = FLAC(target)
            audio["QOBUZ_ALBUM_ID"] = str(response["id"])
            audio["QOBUZ_TRACK_ID"] = pending.id
            if pending.id == "2":
                audio["RELEASEDATE"] = "1977-02-04"
            audio.save()

        return SimpleNamespace(download_path=str(path), rip=rip)

    async def artwork(session, folder, *args, **kwargs):
        (Path(folder) / "cover.jpg").touch()
        return None, None

    monkeypatch.setattr(PendingTrack, "resolve", resolve)
    monkeypatch.setattr("streamrip.media.album.download_artwork", artwork)
    pending = PendingAlbum(str(response["id"]), client, config, db)
    album = await pending.resolve()
    with pytest.raises(RuntimeError, match=r"missing 1 of 2 tracks \(2\)"):
        await album.rip()
    assert Path(album.folder).name.endswith("24B-192kHz]")
    assert attempts == ["1", "2"]

    failed.clear()
    album = await pending.resolve()
    await album.rip()
    assert attempts == ["1", "2", "2"]
    final = Path(album.folder)
    assert final.name.endswith("24B-96kHz]")
    assert len(list(final.glob("*.flac"))) == 2
    assert "reused and new tracks with different release tags" in caplog.text
    assert "releasedate" not in FLAC(final / "1.flac")

    # A separate empty database still discovers legacy files by their tags.
    legacy = Database(Downloads(str(tmp_path / "other.db")), db.failed)
    rerun = await PendingAlbum(str(response["id"]), client, config, legacy).resolve()
    await rerun.rip()
    assert attempts == ["1", "2", "2"]
    assert list(root.iterdir()) == [final]

    cached = AsyncMock(wraps=validate_flac)
    monkeypatch.setattr("streamrip.media.album.validate_flac", cached)
    complete = await PendingAlbum(str(response["id"]), client, config, legacy).resolve()
    await complete.rip()
    cached.assert_not_awaited()

    damaged = final / "1.flac"
    damaged.write_bytes(damaged.read_bytes()[:-10])
    assert FLAC(damaged)["qobuz_track_id"] == ["1"]
    complete = await PendingAlbum(str(response["id"]), client, config, legacy).resolve()
    await complete.rip()
    assert attempts == ["1", "2", "2", "1"]
    cached.assert_awaited_once()
    await validate_flac(damaged, repair=False)


async def test_qobuz_metadata_sidecar_keeps_raw_responses_across_resume(
    tmp_path, make_flac, monkeypatch
):
    raw = json.loads(
        await asyncio.to_thread(Path("tests/qobuz_track_resp.json").read_text)
    )
    album_id = str(raw["album"]["id"])
    first = str(raw["id"])
    second = str(int(first) + 1)
    raw["performers"] = "Jean Dœ, Producer\r - Jane Doe, Composer"
    raw["has_lyrics"] = True
    raw["extra_metadata"] = {
        "catalogue_node": [4, None, "x"],
        "user_auth_token": "private",
    }
    response = raw["album"] | {
        "maximum_bit_depth": 24,
        "maximum_sampling_rate": 192,
        "track_ids": [int(first), int(second)],
        "tracks": {"items": [{"id": int(first)}, {"id": int(second)}]},
        "goodies": [
            {"url": "https://example.com/booklet.pdf?Signature=private"},
            {"url": "https://example.com/booklet.pdf?lang=fr"},
        ],
    }
    config = Config.defaults()
    config.session.downloads.folder = str(tmp_path / "library")
    config.session.filepaths.folder_format = "{title} [{bit_depth}B-{sampling_rate}kHz]"
    config.session.artwork.embed = config.session.artwork.save_artwork = False
    config.session.qobuz.download_booklets = False
    config.session.qobuz.save_metadata_json = True
    client = QobuzClient(config)
    db = Database(Dummy(), Dummy())
    calls = []
    second_available = False

    async def get_metadata(item, kind):
        calls.append((item, kind))
        if kind == "album":
            return response
        if item == first:
            return raw
        if not second_available:
            raise NonStreamableError("unavailable")
        return raw | {"id": int(second), "title": "Second track"}

    client.get_metadata = get_metadata
    seed, _, _ = make_flac(bits=16, unset=False, sample_rate=48000)

    async def rip_track(track):
        path = Path(track.folder) / f"{track.meta.info.id}.flac"
        await asyncio.to_thread(shutil.copyfile, seed, path)
        await tag_file(str(path), track.meta, None)
        track.download_path = str(path)

    monkeypatch.setattr(Track, "rip", rip_track)
    pending = PendingAlbum(album_id, client, config, db)
    try:
        partial = await pending.resolve()
        with pytest.raises(RuntimeError, match="Incomplete album"):
            await partial.rip()
        first_sidecar = Path(partial.folder) / FILENAME
        saved = json.loads(await asyncio.to_thread(first_sidecar.read_text))
        assert calls == [(album_id, "album"), (first, "track"), (second, "track")]
        assert saved["missing_track_ids"] == [second]
        assert saved["qobuz_group_id"] == f"qobuz:album:{album_id}"
        assert saved["album"]["tracks"] == response["tracks"]
        assert saved["album"]["goodies"] == [
            {"url": None},
            {"url": "https://example.com/booklet.pdf?lang=fr"},
        ]
        assert saved["tracks"][first] == raw | {
            "extra_metadata": {"catalogue_node": [4, None, "x"]}
        }

        calls.clear()
        second_available = True
        album = await pending.resolve()
        await album.rip()
        final = Path(album.folder)
        sidecar = final / FILENAME
        saved = json.loads(await asyncio.to_thread(sidecar.read_text))
        assert final.name.endswith("[16B-48kHz]")
        assert not first_sidecar.exists()
        assert calls == [(album_id, "album"), (second, "track")]
        assert saved["missing_track_ids"] == []
        assert set(saved["tracks"]) == {first, second}

        # A complete archive avoids repeat lookups on a subsequent resume.
        calls.clear()
        await (await pending.resolve()).rip()
        assert calls == [(album_id, "album")]

        # A pre-sidecar album fetches missing metadata once, without new audio.
        await asyncio.to_thread(sidecar.unlink)
        calls.clear()
        await (await pending.resolve()).rip()
        assert calls[0] == (album_id, "album")
        assert set(calls[1:]) == {(first, "track"), (second, "track")}
        assert json.loads(await asyncio.to_thread(sidecar.read_text)) == saved

        await asyncio.to_thread(sidecar.unlink)
        config.session.qobuz.save_metadata_json = False
        calls.clear()
        await (await pending.resolve()).rip()
        assert calls == [(album_id, "album")]
        assert not sidecar.exists()
    finally:
        await client.close()


def test_album_folder_collision_reserves_release_id(tmp_path):
    original = tmp_path / ("x" * 255)
    original.mkdir()
    track = original / "01.flac"
    shutil.copyfile("tests/silence.flac", track)
    audio = FLAC(track)
    audio["qobuz_album_id"] = "other"
    audio["qobuz_track_id"] = "123"
    audio.save()
    config = Config.defaults()
    config.session.filepaths.folder_format = original.name
    from streamrip.metadata import AlbumMetadata

    response = json.loads(Path("tests/qobuz_album_resp.json").read_text())
    album = AlbumMetadata.from_qobuz(response)
    db = Database(
        Downloads(str(tmp_path / "downloads.db")), Failed(str(tmp_path / "failed.db"))
    )
    target, existing = _find_qobuz_album_folder(
        str(tmp_path), str(original), album, config, db, {"123"}
    )
    assert Path(target).name.endswith(f" [{album.info.id}]")
    assert len(Path(target).name.encode()) == 255 and not existing
