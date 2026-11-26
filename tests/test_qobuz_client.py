import asyncio
import hashlib
import json
import logging
import os
import time
from email.utils import formatdate
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp import web
from util import arun

from streamrip.client.downloadable import BasicDownloadable
from streamrip.client.qobuz import QobuzClient
from streamrip.config import Config
from streamrip.db import Database, Dummy
from streamrip.exceptions import AuthenticationError, MissingCredentialsError
from streamrip.media.album import PendingAlbum
from streamrip.media.artwork import (
    artwork_session,
    download_artwork,
    remove_artwork_tempdirs,
)
from streamrip.media.track import PendingTrack
from streamrip.metadata import AlbumMetadata, Covers, TrackMetadata
from streamrip.metadata.tagger import Container
from streamrip.progress import Handle

logger = logging.getLogger("streamrip")


@pytest.fixture(scope="session")
def qobuz_client():
    config = Config.defaults()
    config.session.qobuz.email_or_userid = os.environ["QOBUZ_EMAIL"]
    config.session.qobuz.password_or_token = hashlib.md5(
        os.environ["QOBUZ_PASSWORD"].encode("utf-8"),
    ).hexdigest()
    if "QOBUZ_APP_ID" in os.environ and "QOBUZ_SECRETS" in os.environ:
        config.session.qobuz.app_id = os.environ["QOBUZ_APP_ID"]
        config.session.qobuz.secrets = os.environ["QOBUZ_SECRETS"].split(",")
    client = QobuzClient(config)
    arun(client.login())

    yield client

    arun(client.close())


def test_client_raises_missing_credentials():
    c = Config.defaults()
    with pytest.raises(MissingCredentialsError):
        arun(QobuzClient(c).login())


async def test_qobuz_login_does_not_echo_credentials(caplog):
    config = Config.defaults()
    config.session.qobuz.email_or_userid = "fake-account"
    config.session.qobuz.password_or_token = "fake-credential"
    config.session.qobuz.app_id = "test-app"
    config.session.qobuz.secrets = ["test-secret"]
    config.session.qobuz.use_auth_token = True
    client = QobuzClient(config)
    client._api_request = AsyncMock(return_value=(401, {"echo": "fake-credential"}))
    with caplog.at_level(logging.DEBUG, logger="streamrip"):
        with pytest.raises(AuthenticationError) as error:
            await client.login()
    assert "fake-credential" not in str(error.value)
    assert "fake-credential" not in caplog.text
    assert client.session.closed


async def test_qobuz_initial_lookup_retries_and_progress_uses_audio_get(
    tmp_path, make_flac, caplog, monkeypatch
):
    source, _, _ = make_flac()
    methods = []
    totals = []
    updates = []
    monkeypatch.setattr(
        "streamrip.media.track.get_progress_callback",
        lambda enabled, total, desc: Handle(
            updates.append, lambda: None, totals.append
        ),
    )

    async def audio(request):
        methods.append(request.method)
        assert "X-User-Auth-Token" not in request.headers
        assert "X-App-Id" not in request.headers
        if request.method == "HEAD":
            return web.Response(status=405)
        return web.FileResponse(source)

    app = web.Application()
    app.router.add_route("*", "/audio", audio)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0]
    config = Config.defaults()
    config.session.cli.progress_bars = True
    client = QobuzClient(config)
    client.logged_in, client.secret = True, "test-secret"
    client.session = aiohttp.ClientSession(
        headers={
            "X-User-Auth-Token": "test-token",
            "X-App-Id": "test-app",
        }
    )
    raw = json.loads(Path("tests/qobuz_track_resp.json").read_text())
    raw["duration"] = 0.1
    client.get_metadata = AsyncMock(return_value=raw)
    client._request_file_url = AsyncMock(
        side_effect=[
            (503, {}),
            (
                200,
                {
                    "url": f"http://{host}:{port}/audio",
                    "format_id": 6,
                    "bit_depth": 16,
                    "sampling_rate": 48,
                },
            ),
        ]
    )
    db = MagicMock()
    db.downloaded.return_value = False
    try:
        album = AlbumMetadata.from_track_resp(raw, "qobuz")
        track = await PendingTrack(
            str(raw["id"]), album, client, config, str(tmp_path), db, None
        ).resolve()
        client._request_file_url.assert_not_awaited()
        with caplog.at_level(logging.INFO, logger="streamrip"):
            await track.rip()
        assert methods == ["GET"]
        assert totals == [source.stat().st_size]
        assert sum(updates) == totals[0]
        assert [call.args[1] for call in client._request_file_url.await_args_list] == [
            3,
            3,
        ]
        assert track.downloadable.format_id == 6
        assert track.downloadable.bit_depth == 16
        assert track.downloadable.sampling_rate == 48
        assert "format 6" in caplog.text
        assert "Qobuz rendition 16 bit/48 kHz" in caplog.text
        assert "downloaded flac 16 bit/48000 hz" in caplog.text.lower()
        assert track.downloadable.session is await artwork_session(client)
        assert Path(track.download_path).is_file()
        db.set_downloaded.assert_called_once_with(str(raw["id"]))
    finally:
        assets = await client.get_media_session()
        await client.close()
        await runner.cleanup()
    assert client.session.closed and assets.closed


async def test_qobuz_requests_are_spaced_and_share_rate_limit_cooldown(monkeypatch):
    loop = asyncio.get_running_loop()
    received = []

    async def api(request):
        received.append((request.path, loop.time()))
        if request.path == "/limited":
            return web.json_response({}, status=429, headers={"Retry-After": "1"})
        if request.path == "/track/getFileUrl":
            timestamp = request.query["request_ts"]
            raw = f"trackgetFileUrlformat_id6intentstreamtrack_id123{timestamp}test-secret"
            assert request.query["request_sig"] == hashlib.md5(raw.encode()).hexdigest()
            assert time.time() - float(timestamp) < 0.9
        return web.json_response({})

    app = web.Application()
    app.router.add_get("/{path:.*}", api)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0]
    monkeypatch.setattr(
        "streamrip.client.qobuz.QOBUZ_BASE_URL", f"http://{host}:{port}"
    )
    config = Config.defaults()
    config.session.downloads.requests_per_minute = 1200
    client = QobuzClient(config)
    client.session = await client.get_session()
    try:
        assert (await client._api_request("limited", {}))[0] == 429
        responses = await asyncio.gather(
            client._request_file_url("123", 2, "test-secret"),
            client._api_request("album/get", {}),
        )
        assert [status for status, _ in responses] == [200, 200]
        assert [path for path, _ in received] == [
            "/limited",
            "/track/getFileUrl",
            "/album/get",
        ]
        assert received[1][1] - received[0][1] >= 0.95
        assert received[2][1] - received[1][1] >= 0.035
    finally:
        await client.close()
        await runner.cleanup()


async def test_qobuz_cooldown_accepts_http_date_and_never_shortens_deadline():
    client = QobuzClient(Config.defaults())
    loop = asyncio.get_running_loop()
    client.defer_rate_limited(formatdate(time.time() + 10, usegmt=True))
    deadline = client._next_request
    assert 8 <= deadline - loop.time() <= 10
    client.defer_rate_limited("invalid header")
    client.defer_rate_limited("1")
    assert client._next_request == deadline


@pytest.mark.parametrize(
    "case", ["complete", "missing", "partial", "unstreamable", "duplicate"]
)
async def test_qobuz_album_uses_complete_embedded_track_metadata(tmp_path, case):
    raw = json.loads(
        await asyncio.to_thread(Path("tests/qobuz_track_resp.json").read_text)
    )
    track_id = str(raw["id"])
    embedded = {key: value for key, value in raw.items() if key != "album"}
    items = [embedded]
    if case == "missing":
        items.clear()
    elif case == "partial":
        del embedded["audio_info"]
    elif case == "unstreamable":
        embedded["streamable"] = False
    elif case == "duplicate":
        items.append(embedded | {"title": "Ambiguous title"})
    response = raw["album"] | {"track_ids": [int(track_id)], "tracks": {"items": items}}
    config = Config.defaults()
    config.session.downloads.folder = str(tmp_path)
    client = QobuzClient(config)
    client.get_metadata = AsyncMock(side_effect=[response, raw])
    album = await PendingAlbum(
        str(response["id"]), client, config, Database(Dummy(), Dummy())
    ).resolve()
    resolved = await album.tracks[0].resolve()
    calls = [call.args for call in client.get_metadata.await_args_list]
    assert calls == [(str(response["id"]), "album")] + (
        [] if case == "complete" else [(track_id, "track")]
    )
    expected = TrackMetadata.from_qobuz(album.meta, raw)
    assert resolved.meta.info == expected.info
    assert Container.FLAC.get_tag_pairs(resolved.meta) == Container.FLAC.get_tag_pairs(
        expected
    )


async def test_qobuz_artwork_uses_unauthenticated_media_session(tmp_path):
    image = Path("tests/1x1_pixel.jpg")
    seen = []

    async def artwork(request):
        seen.append(request.headers)
        return web.FileResponse(image)

    app = web.Application()
    app.router.add_get("/cover.jpg", artwork)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0]
    config = Config.defaults()
    client = QobuzClient(config)
    client.session = aiohttp.ClientSession(
        headers={
            "X-User-Auth-Token": "test-token",
            "X-App-Id": "test-app",
        }
    )
    covers = Covers()
    covers.set_cover("large", f"http://{host}:{port}/cover.jpg", None)
    try:
        embed, saved = await download_artwork(
            await artwork_session(client),
            str(tmp_path),
            covers,
            config.session.artwork,
            for_playlist=False,
        )
        assert saved == str(tmp_path / "cover.jpg")
        assert embed is not None
        assert Path(embed).is_file()
        assert seen
        for headers in seen:
            assert "X-User-Auth-Token" not in headers
            assert "X-App-Id" not in headers
    finally:
        await client.close()
        remove_artwork_tempdirs()
        await runner.cleanup()


@pytest.mark.skipif(
    "QOBUZ_EMAIL" not in os.environ, reason="Qobuz credentials not found in env."
)
def test_client_get_metadata(qobuz_client):
    meta = arun(qobuz_client.get_metadata("s9nzkwg2rh1nc", "album"))
    assert meta["title"] == "I Killed Your Dog"
    assert len(meta["tracks"]["items"]) == 16
    assert meta["maximum_bit_depth"] == 24


@pytest.mark.skipif(
    "QOBUZ_EMAIL" not in os.environ, reason="Qobuz credentials not found in env."
)
def test_client_get_downloadable(qobuz_client):
    d = arun(qobuz_client.get_downloadable("19512574", 3))
    assert isinstance(d, BasicDownloadable)
    assert d.extension == "flac"
    assert isinstance(d.url, str)
    assert "https://" in d.url


@pytest.mark.skipif(
    "QOBUZ_EMAIL" not in os.environ, reason="Qobuz credentials not found in env."
)
def test_client_search_limit(qobuz_client):
    res = qobuz_client.search("album", "rumours", limit=5)
    total = 0
    for r in arun(res):
        total += len(r["albums"]["items"])
    assert total == 5


@pytest.mark.skipif(
    "QOBUZ_EMAIL" not in os.environ, reason="Qobuz credentials not found in env."
)
def test_client_search_no_limit(qobuz_client):
    # Setting no limit has become impossible because `limit: int` now
    res = qobuz_client.search("album", "rumours", limit=10000)
    correct_total = 0
    total = 0
    for r in arun(res):
        total += len(r["albums"]["items"])
        correct_total = max(correct_total, r["albums"]["total"])
    assert total == correct_total
