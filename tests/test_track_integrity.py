import asyncio
import copy
import json
import shutil
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import aiohttp
import pytest
from mutagen import File
from mutagen.flac import FLAC

from streamrip.client.qobuz import QobuzClient, QobuzDownloadable
from streamrip.config import Config, ConfigData
from streamrip.converter import ALAC
from streamrip.db import Database, Downloads, Failed
from streamrip.integrity import FlacIntegrityError
from streamrip.media import track as track_module
from streamrip.media.track import Track
from streamrip.metadata import AlbumMetadata, TrackMetadata, tag_file
from streamrip.metadata.tagger import qobuz_file_ids


def test_retry_classifier_accepts_timeouts_on_supported_python_versions():
    assert track_module._retryable_qobuz_error(
        asyncio.TimeoutError(), changes_quality=False
    )
    assert track_module._retryable_qobuz_error(
        aiohttp.ServerTimeoutError("timed out"), changes_quality=False
    )


@pytest.fixture
def track(make_flac, tmp_path):
    source, _, _ = make_flac()
    with open("tests/qobuz_track_resp.json") as f:
        raw = json.load(f)
    raw = copy.deepcopy(raw)
    raw["duration"] = 0.1
    meta = TrackMetadata.from_qobuz(AlbumMetadata.from_qobuz(raw["album"]), raw)
    config = Config.defaults()
    config.session.cli.progress_bars = False
    config.session.downloads.max_connections = 6

    async def download(path, callback):
        shutil.copy(source, path)

    downloadable = SimpleNamespace(
        source="qobuz",
        extension="flac",
        size=AsyncMock(return_value=source.stat().st_size),
        download=AsyncMock(side_effect=download),
    )
    return Track(
        meta, downloadable, config, str(tmp_path / "download"), None, MagicMock()
    )


async def test_track_validates_before_tagging_conversion_and_history(
    track, monkeypatch
):
    order = []
    validate = track_module.validate_flac

    async def checked(path, **kwargs):
        assert not track.db.set_downloaded.called
        result = await validate(path, **kwargs)
        assert result.repaired
        order.append("validate")
        return result

    async def tag(path, *args, **kwargs):
        assert FLAC(path).info.md5_signature
        assert not track.db.set_downloaded.called
        order.append("tag")

    async def convert():
        assert not track.db.set_downloaded.called
        order.append("convert")

    monkeypatch.setattr(track_module, "validate_flac", checked)
    monkeypatch.setattr(track_module, "tag_file", tag)
    monkeypatch.setattr(Track, "_convert", AsyncMock(side_effect=convert))
    track.config.session.conversion.enabled = True
    await track.rip()
    assert order == ["validate", "convert", "tag"]
    track.db.set_downloaded.assert_called_once_with(track.meta.info.id)
    track.db.set_failed.assert_not_called()


async def test_converter_publish_error_preserves_source(
    tmp_path, make_flac, monkeypatch
):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg executable is required for conversion tests")
    source, _, _ = make_flac()
    original = source.read_bytes()
    engine = ALAC(str(source), remove_source=True)
    target = Path(engine.final_fn)
    target.write_bytes(b"existing output")

    def fail_replace(self, destination):
        raise OSError("publish failed")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="publish failed"):
        await engine.convert()
    assert source.read_bytes() == original
    assert target.read_bytes() == b"existing output"
    assert not list(tmp_path.glob(".streamrip-convert-*"))


async def test_invalid_duration_never_tags_or_marks_downloaded(track, monkeypatch):
    track.meta.info.duration = 180
    tag = AsyncMock()
    monkeypatch.setattr(track_module, "tag_file", tag)
    with pytest.raises(FlacIntegrityError, match="duration"):
        await track.rip()
    assert track.downloadable.download.await_count == 2
    track.db.set_downloaded.assert_not_called()
    track.db.set_failed.assert_called_once_with("qobuz", "track", track.meta.info.id)
    tag.assert_not_awaited()
    assert not await asyncio.to_thread(Path(track.download_path).exists)


async def test_transport_failure_never_reaches_postprocessing(track, monkeypatch):
    track.downloadable.download.side_effect = OSError("connection failed")
    tag = AsyncMock()
    monkeypatch.setattr(track_module, "tag_file", tag)
    with pytest.raises(OSError, match="connection failed"):
        await track.rip()
    assert track.downloadable.download.await_count == 2
    tag.assert_not_awaited()
    track.db.set_downloaded.assert_not_called()


@pytest.mark.parametrize("source,enabled", [("qobuz", False), ("deezer", True)])
async def test_other_sources_and_opt_out_skip_flac_validation(
    track, monkeypatch, source, enabled
):
    track.downloadable.source = source
    track.config.session.qobuz.verify_flac = enabled
    validate, tag = AsyncMock(), AsyncMock()
    monkeypatch.setattr(track_module, "validate_flac", validate)
    monkeypatch.setattr(track_module, "tag_file", tag)
    await track.rip()
    validate.assert_not_awaited()
    tag.assert_awaited_once()
    track.db.set_downloaded.assert_called_once()


async def test_missing_decoder_fails_before_download(track, monkeypatch):
    monkeypatch.setattr(track_module.shutil, "which", lambda name: None)
    with pytest.raises(FlacIntegrityError, match="requires"):
        await track.rip()
    track.downloadable.download.assert_not_awaited()
    track.db.set_downloaded.assert_not_called()


def test_old_config_gets_validation_defaults_without_migration():
    old = ConfigData.from_toml(open("tests/test_config.toml").read())
    assert old.qobuz.verify_flac is True
    assert old.qobuz.flac_validation_timeout == 1800
    assert old.qobuz.quality_fallback == "disabled"
    assert old.qobuz.allow_mp3_fallback is False


def test_invalid_quality_fallback_is_rejected():
    config = Config.defaults().file
    config.toml["qobuz"]["quality_fallback"] = "auto"
    with pytest.raises(ValueError, match="quality_fallback"):
        ConfigData.from_toml(config.toml.as_string())


@pytest.fixture
def qobuz_client(track):
    client = QobuzClient(track.config)
    client.logged_in = True
    client.secret = "test-secret"
    client.session = None
    client.get_media_session = AsyncMock(return_value=None)
    count = 0

    async def file_url(item, quality, secret):
        nonlocal count
        count += 1
        return 200, {"url": f"https://example.test/{quality}/{count}"}

    client._request_file_url = AsyncMock(side_effect=file_url)
    return client


@pytest.mark.parametrize(
    "mode,requested,attempts,successful",
    [
        ("disabled", 3, [3, 3], False),
        ("lower", 3, [3, 3, 2], True),
        ("higher", 2, [2, 2, 3, 4], True),
        ("lower", 2, [2, 2], False),
        ("higher", 4, [4, 4], False),
        ("higher", 1, [1, 1], False),
    ],
)
async def test_qobuz_quality_fallback_after_a_truncated_transfer(
    track, qobuz_client, monkeypatch, mode, requested, attempts, successful
):
    track.config.session.qobuz.quality_fallback = mode
    item = track.meta.info.id
    copy_audio = track.downloadable.download.side_effect
    track.downloadable = await qobuz_client.get_downloadable(item, requested)
    urls = []

    async def transfer(downloadable, path, callback):
        urls.append(downloadable.url)
        if successful and downloadable.quality == attempts[-1]:
            await copy_audio(path, callback)
        else:
            await asyncio.to_thread(Path(path).write_bytes, b"truncated")
            raise aiohttp.ClientPayloadError("incomplete response")

    monkeypatch.setattr(QobuzDownloadable, "_download", transfer)
    if successful:
        await track.rip()
        assert FLAC(track.download_path).info.md5_signature
        assert track.downloadable.quality == attempts[-1]
        track.db.set_failed.assert_not_called()
        track.db.clear_failed.assert_called_once_with("qobuz", "track", item)
    else:
        await track.preprocess()
        target = Path(track.download_path)
        await asyncio.to_thread(target.write_bytes, b"existing file")
        with pytest.raises(aiohttp.ClientPayloadError):
            await track.download()
        assert await asyncio.to_thread(target.read_bytes) == b"existing file"
        track.db.set_failed.assert_called_once_with("qobuz", "track", item)
        track.db.set_downloaded.assert_not_called()
    assert qobuz_client._request_file_url.await_args_list == [
        call(item, quality, "test-secret") for quality in attempts
    ]
    assert len(set(urls)) == len(attempts)
    assert not list(Path(track.folder).glob(".streamrip-track-*"))


async def test_qobuz_refreshes_at_requested_quality_and_clears_failure(
    track, qobuz_client, monkeypatch, tmp_path
):
    track.config.session.qobuz.quality_fallback = "lower"
    track.db = Database(
        Downloads(str(tmp_path / "downloads.db")),
        Failed(str(tmp_path / "failed.db")),
    )
    item = track.meta.info.id
    track.db.set_failed("qobuz", "track", item)
    track.db.set_failed("qobuz", "track", "unrelated")
    copy_audio = track.downloadable.download.side_effect
    track.downloadable = await qobuz_client.get_downloadable(item, 3)
    attempts = 0

    async def transfer(downloadable, path, callback):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await asyncio.to_thread(Path(path).write_bytes, b"invalid FLAC")
        else:
            await copy_audio(path, callback)

    monkeypatch.setattr(QobuzDownloadable, "_download", transfer)
    await track.rip()
    assert qobuz_client._request_file_url.await_args_list == [
        call(item, 3, "test-secret"),
        call(item, 3, "test-secret"),
    ]
    assert track.db.downloaded(item)
    assert track.db.get_failed_downloads() == [("qobuz", "track", "unrelated")]


async def test_qobuz_skips_an_unavailable_alternate_rendition(
    track, qobuz_client, monkeypatch
):
    track.config.session.qobuz.quality_fallback = "lower"
    qobuz_client._request_file_url.side_effect = [
        (200, {"url": "https://example.test/4/first"}),
        (200, {"url": "https://example.test/4/second"}),
        (200, {"restrictions": []}),
        (200, {"url": "https://example.test/2"}),
    ]
    copy_audio = track.downloadable.download.side_effect
    track.downloadable = await qobuz_client.get_downloadable(track.meta.info.id, 4)

    async def transfer(downloadable, path, callback):
        if downloadable.quality == 4:
            raise aiohttp.ClientPayloadError("incomplete response")
        await copy_audio(path, callback)

    monkeypatch.setattr(QobuzDownloadable, "_download", transfer)
    await track.rip()
    assert track.downloadable.quality == 2
    assert [c.args[1] for c in qobuz_client._request_file_url.await_args_list] == [
        4,
        4,
        3,
        2,
    ]


@pytest.mark.parametrize("http_status", [None, 403])
async def test_qobuz_does_not_change_quality_for_disk_or_authentication_errors(
    track, qobuz_client, monkeypatch, http_status
):
    track.config.session.qobuz.quality_fallback = "lower"
    track.config.session.qobuz.allow_mp3_fallback = True
    track.downloadable = await qobuz_client.get_downloadable(track.meta.info.id, 3)
    error = (
        OSError("disk full")
        if http_status is None
        else aiohttp.ClientResponseError(None, (), status=http_status)
    )
    monkeypatch.setattr(QobuzDownloadable, "_download", AsyncMock(side_effect=error))
    with pytest.raises(OSError if http_status is None else RuntimeError):
        await track.rip()
    assert [c.args[1] for c in qobuz_client._request_file_url.await_args_list] == (
        [3] if http_status is None else [3, 3]
    )


async def test_qobuz_fallback_publishes_native_mp3(
    track, qobuz_client, monkeypatch, tmp_path
):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg executable is required to generate the MP3 fixture")
    mp3 = tmp_path / "source.mp3"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc",
            "-t",
            "1",
            str(mp3),
        ],
        check=True,
    )
    track.meta.info.duration = 1
    track.config.session.qobuz.allow_mp3_fallback = True
    track.config.session.conversion.enabled = True
    track.config.session.conversion.codec = "ALAC"
    track.downloadable = await qobuz_client.get_downloadable(track.meta.info.id, 2)

    async def transfer(downloadable, path, callback):
        if downloadable.quality != 1:
            raise aiohttp.ClientPayloadError("incomplete response")
        await asyncio.to_thread(shutil.copyfile, mp3, path)

    monkeypatch.setattr(QobuzDownloadable, "_download", transfer)
    await track.rip()
    assert [c.args[1] for c in qobuz_client._request_file_url.await_args_list] == [
        2,
        2,
        1,
    ]
    published = Path(track.download_path)
    assert published.suffix == ".mp3"
    assert list(published.parent.iterdir()) == [published]
    assert qobuz_file_ids(File(published)) == (
        track.meta.album.qobuz_album_id,
        track.meta.info.id,
    )
    track.db.set_downloaded.assert_called_once_with(track.meta.info.id)


async def test_qobuz_payload_error_counts_bytes(qobuz_client, tmp_path):
    async def chunks(_size):
        yield b"f"
        raise aiohttp.ClientPayloadError("truncated")

    @asynccontextmanager
    async def get(*args, **kwargs):
        yield SimpleNamespace(
            raise_for_status=lambda: None,
            headers={},
            content_length=93_083_268,
            content=SimpleNamespace(iter_chunked=chunks),
        )

    download = await qobuz_client.get_downloadable("1", 2)
    download.session = SimpleNamespace(get=get)
    with pytest.raises(
        aiohttp.ClientPayloadError, match="received 1 of 93083268 bytes"
    ):
        await download.download(str(tmp_path / "partial"), lambda _: None)


async def test_qobuz_rejects_an_invalid_mp3_fallback(track, qobuz_client, monkeypatch):
    track.config.session.qobuz.allow_mp3_fallback = True
    track.downloadable = await qobuz_client.get_downloadable(track.meta.info.id, 2)

    async def transfer(downloadable, path, callback):
        await asyncio.to_thread(Path(path).write_bytes, b"a broken audio response")
        if downloadable.quality != 1:
            raise aiohttp.ClientPayloadError("incomplete response")

    monkeypatch.setattr(QobuzDownloadable, "_download", transfer)
    with pytest.raises(track_module.MutagenError):
        await track.rip()
    assert not list(Path(track.folder).iterdir())
    track.db.set_downloaded.assert_not_called()


async def test_multibyte_track_filename_reserves_space_for_suffix(track):
    track.meta.title = "星" * 120
    track.config.session.filepaths.truncate_to = 120
    track.config.session.filepaths.track_format = "{title}"
    await track.preprocess()
    path = Path(track.download_path)
    assert path.stem == "星" * 83
    assert len(path.name.encode()) <= 255
    await asyncio.to_thread(path.touch)


async def test_colliding_qobuz_tracks_publish_both_ids(track):
    track.meta.title = "星" * 105 + " First"
    track.config.session.filepaths.track_format = "{title}"
    other = copy.deepcopy(track.meta)
    other.title = "星" * 105 + " Second"
    other.qobuz_track_id = other.info.id = "123"
    second = Track(
        other, track.downloadable, track.config, track.folder, None, track.db
    )
    await asyncio.gather(track.rip(), second.rip())
    files = list(Path(track.folder).glob("*.flac"))
    assert {qobuz_file_ids(FLAC(path))[1] for path in files} == {
        track.meta.info.id,
        "123",
    }
    assert all(len(path.name.encode()) <= 255 for path in files)
    assert sum(" [" in path.stem for path in files) == 1


async def test_invalid_first_download_can_retry_successfully(track):
    download = track.downloadable.download.side_effect
    attempt = 0

    async def transient(path, callback):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            await asyncio.to_thread(Path(path).write_bytes, b"incomplete FLAC")
        else:
            await download(path, callback)

    track.downloadable.download.side_effect = transient
    await track.rip()
    assert attempt == 2
    assert FLAC(track.download_path).info.md5_signature
    track.db.set_failed.assert_not_called()
    track.db.set_downloaded.assert_called_once()


async def test_cancelled_validation_cleans_partial_track_and_history(
    track, monkeypatch
):
    entered = asyncio.Event()

    async def validating(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(track_module, "validate_flac", validating)
    task = asyncio.create_task(track.rip())
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert not await asyncio.to_thread(Path(track.download_path).exists)
    track.db.set_downloaded.assert_not_called()


async def test_single_track_progress_is_removed_on_failure(track, monkeypatch):
    track.is_single = True
    add, remove = MagicMock(), MagicMock()
    monkeypatch.setattr(track_module, "add_title", add)
    monkeypatch.setattr(track_module, "remove_title", remove)
    monkeypatch.setattr(track_module.shutil, "which", lambda name: None)
    with pytest.raises(FlacIntegrityError):
        await track.rip()
    add.assert_called_once_with(track.meta.title)
    remove.assert_called_once_with(track.meta.title)


async def test_tag_failure_preserves_existing_track_and_records_failure(
    track, monkeypatch
):
    await track.preprocess()
    target = Path(track.download_path)
    target.write_bytes(b"existing audio")
    monkeypatch.setattr(
        track_module, "tag_file", AsyncMock(side_effect=OSError("tag write failed"))
    )
    with pytest.raises(OSError, match="tag write failed"):
        await track.rip()
    assert target.read_bytes() == b"existing audio"
    assert list(target.parent.iterdir()) == [target]
    track.db.set_downloaded.assert_not_called()
    track.db.set_failed.assert_called_once_with("qobuz", "track", track.meta.info.id)


@pytest.mark.parametrize(
    "codec,extension",
    [
        ("ALAC", ".m4a"),
        ("AAC", ".m4a"),
        ("MP3", ".mp3"),
        ("OGG", ".ogg"),
        ("OPUS", ".opus"),
    ],
)
async def test_converted_track_reopens_with_qobuz_tags(track, codec, extension):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg executable is required for conversion tests")
    track.config.session.conversion.enabled = True
    track.config.session.conversion.codec = codec
    track.meta.album.releasetype = "compilation"
    track.meta.album.compilation = "1"
    composers = ["John Darnielle", "Another Composer"]
    track.meta.credits["composer"] = composers
    track.meta.composer = ", ".join(composers)
    await track.rip()
    target = Path(track.download_path)
    assert target.suffix == extension
    assert list(target.parent.iterdir()) == [target]
    audio = File(target)
    assert qobuz_file_ids(audio) == (
        track.meta.album.qobuz_album_id,
        track.meta.info.id,
    )
    keys = {key.upper() for key in audio.tags.keys()}
    assert any(key.endswith("REPLAYGAIN_TRACK_GAIN") for key in keys)
    assert any(key.endswith("ISRC") or key == "TSRC" for key in keys)
    composer_key, date_key = {
        "ALAC": ("©wrt", "©day"),
        "AAC": ("©wrt", "©day"),
        "MP3": ("TCOM", "TDRC"),
        "OGG": ("COMPOSER", "DATE"),
        "OPUS": ("COMPOSER", "DATE"),
    }[codec]

    def first_tag(key):
        value = audio.tags.get(key)
        if isinstance(value, list):
            value = value[0]
        return str(value)

    composer_tag = audio.tags[composer_key]
    assert getattr(composer_tag, "text", composer_tag) == composers
    assert first_tag(date_key) == track.meta.album.date
    if codec == "MP3":
        assert str(audio.tags["TDRL"]) == track.meta.album.releasedate
        assert str(audio.tags["TCMP"]) == "1"
        assert str(audio.tags["TXXX:MusicBrainz Album Type"]) == "compilation"
    elif extension == ".m4a":
        assert audio.tags["©day"] == [track.meta.album.releasedate]
        assert audio.tags["cpil"] is True
        assert audio.tags["----:com.apple.iTunes:MusicBrainz Album Type"] == [
            b"compilation"
        ]
    else:
        assert audio.tags["releasedate"] == [track.meta.album.releasedate]
        assert audio.tags["compilation"] == ["1"]
        assert audio.tags["releasetype"] == ["compilation"]
    track.db.set_downloaded.assert_called_once_with(track.meta.info.id)

    track.meta.album.use_qobuz_playlist_album("Test playlist")
    await tag_file(str(target), track.meta, None, verify=True)
    playlist = File(target)
    keys = {key.casefold() for key in playlist.tags.keys()}
    assert not keys.intersection(
        {
            date_key.casefold(),
            "year",
            "originaldate",
            "releasedate",
            "releasetype",
            "compilation",
            "tdrl",
            "tcmp",
            "txxx:originaldate",
            "txxx:musicbrainz album type",
            "cpil",
            "----:com.apple.itunes:originaldate",
            "----:com.apple.itunes:musicbrainz album type",
        }
    )
    assert any(key.endswith("qobuz_source_releasedate") for key in keys)
    assert any(key.endswith("qobuz_source_releasetype") for key in keys)
    album_artist_key = {"MP3": "TPE2", "AAC": "aART", "ALAC": "aART"}.get(
        codec, "albumartist"
    )
    artist_tag = playlist.tags[album_artist_key]
    assert getattr(artist_tag, "text", artist_tag) == ["Various Artists"]
