from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import List, Optional

import aiohttp

from ..config import Config
from ..exceptions import (
    AuthenticationError,
    IneligibleError,
    InvalidAppIdError,
    InvalidAppSecretError,
    MissingCredentialsError,
    NonStreamableError,
)
from ..lyrics import Lyrics, parse_qobuz_lyrics
from ..metadata.util import safe_get
from .client import Client
from .downloadable import BasicDownloadable

logger = logging.getLogger("streamrip")

QOBUZ_BASE_URL = "https://www.qobuz.com/api.json/0.2"

QOBUZ_FEATURED_KEYS = {
    "most-streamed",
    "recent-releases",
    "best-sellers",
    "press-awards",
    "ideal-discography",
    "editor-picks",
    "most-featured",
    "qobuzissims",
    "new-releases",
    "new-releases-full",
    "harmonia-mundi",
    "universal-classic",
    "universal-jazz",
    "universal-jeunesse",
    "universal-chanson",
}


class QobuzSpoofer:
    """Spoofs the information required to stream tracks from Qobuz."""

    def __init__(self, verify_ssl: bool = True):
        """Create a Spoofer."""
        self.seed_timezone_regex = (
            r'[a-z]\.initialSeed\("(?P<seed>[\w=]+)",window\.ut'
            r"imezone\.(?P<timezone>[a-z]+)\)"
        )
        # note: {timezones} should be replaced with every capitalized timezone joined by a |
        self.info_extras_regex = (
            r'name:"\w+/(?P<timezone>{timezones})",info:"'
            r'(?P<info>[\w=]+)",extras:"(?P<extras>[\w=]+)"'
        )
        self.app_id_regex = (
            r'production:{api:{appId:"(?P<app_id>\d{9})",appSecret:"(\w{32})'
        )
        self.session = None
        self.verify_ssl = verify_ssl

    async def get_app_id_and_secrets(self) -> tuple[str, list[str]]:
        assert self.session is not None
        async with self.session.get("https://play.qobuz.com/login") as req:
            login_page = await req.text()

        bundle_url_match = re.search(
            r'<script src="(/resources/\d+\.\d+\.\d+-[a-z]\d{3}/bundle\.js)"></script>',
            login_page,
        )
        assert bundle_url_match is not None
        bundle_url = bundle_url_match.group(1)

        async with self.session.get("https://play.qobuz.com" + bundle_url) as req:
            self.bundle = await req.text()

        match = re.search(self.app_id_regex, self.bundle)
        if match is None:
            raise Exception("Could not find app id.")

        app_id = str(match.group("app_id"))

        # get secrets
        seed_matches = re.finditer(self.seed_timezone_regex, self.bundle)
        secrets = OrderedDict()
        for match in seed_matches:
            seed, timezone = match.group("seed", "timezone")
            secrets[timezone] = [seed]

        """
        The code that follows switches around the first and second timezone.
        Qobuz uses two ternary (a shortened if statement) conditions that
        should always return false. The way Javascript's ternary syntax
        works, the second option listed is what runs if the condition returns
        false. Because of this, we must prioritize the *second* seed/timezone
        pair captured, not the first.
        """

        keypairs = list(secrets.items())
        secrets.move_to_end(keypairs[1][0], last=False)

        info_extras_regex = self.info_extras_regex.format(
            timezones="|".join(timezone.capitalize() for timezone in secrets),
        )
        info_extras_matches = re.finditer(info_extras_regex, self.bundle)
        for match in info_extras_matches:
            timezone, info, extras = match.group("timezone", "info", "extras")
            secrets[timezone.lower()] += [info, extras]

        for secret_pair in secrets:
            secrets[secret_pair] = base64.standard_b64decode(
                "".join(secrets[secret_pair])[:-44],
            ).decode("utf-8")

        vals: List[str] = list(secrets.values())
        if "" in vals:
            vals.remove("")

        secrets_list = vals

        return app_id, secrets_list

    async def __aenter__(self):
        from ..utils.ssl_utils import get_aiohttp_connector_kwargs

        # For the spoofer, always use SSL verification
        connector_kwargs = get_aiohttp_connector_kwargs(verify_ssl=True)
        connector = aiohttp.TCPConnector(**connector_kwargs)

        self.session = aiohttp.ClientSession(connector=connector)
        return self

    async def __aexit__(self, *_):
        if self.session is not None:
            await self.session.close()
        self.session = None


class QobuzDownloadable(BasicDownloadable):
    def __init__(
        self, client: QobuzClient, item: str, quality: int, rendition=None, session=None
    ):
        rendition = rendition or {}
        super().__init__(
            session, rendition.get("url", ""), "flac" if quality > 1 else "mp3", "qobuz"
        )
        self.client = client
        self.item = item
        self.quality = quality
        self.format_id = rendition.get("format_id")
        self.bit_depth = rendition.get("bit_depth")
        self.sampling_rate = rendition.get("sampling_rate")

    async def refresh(self, quality: int) -> QobuzDownloadable:
        return await self.client.get_downloadable(self.item, quality)


class QobuzRenditionError(NonStreamableError):
    def __init__(self, quality: int, status: int, detail: str | None = None):
        self.status = status
        super().__init__(
            detail or f"Qobuz quality {quality} URL request returned HTTP {status}"
        )


class QobuzClient(Client):
    source = "qobuz"
    max_quality = 4

    def __init__(self, config: Config):
        self.logged_in = False
        self.config = config
        rpm = config.session.downloads.requests_per_minute
        self._request_interval = 60 / rpm if rpm > 0 else 0
        self._next_request = 0.0
        self._request_lock = asyncio.Lock()
        self.secret: Optional[str] = None
        self._media_session: aiohttp.ClientSession | None = None

    async def get_media_session(self) -> aiohttp.ClientSession:
        if self._media_session is None or self._media_session.closed:
            self._media_session = await self.get_session(
                verify_ssl=self.config.session.downloads.verify_ssl
            )
        return self._media_session

    async def close(self):
        try:
            await super().close()
        finally:
            if self._media_session is not None:
                await self._media_session.close()
                self._media_session = None

    async def login(self):
        c = self.config.session.qobuz
        if not c.email_or_userid or not c.password_or_token:
            raise MissingCredentialsError
        assert not self.logged_in, "Already logged in"
        self.session = await self.get_session(
            verify_ssl=self.config.session.downloads.verify_ssl
        )
        try:
            await self._login()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            await self.session.close()
            raise AuthenticationError("Qobuz login request failed") from None
        except BaseException:
            await self.session.close()
            raise

    async def _login(self):
        c = self.config.session.qobuz
        if not c.app_id or not c.secrets:
            logger.info("App id/secrets not found, fetching")
            c.app_id, c.secrets = await self._get_app_id_and_secrets()
            # write to file
            f = self.config.file
            f.qobuz.app_id = c.app_id
            f.qobuz.secrets = c.secrets
            f.set_modified()

        self.session.headers.update({"X-App-Id": str(c.app_id)})

        if c.use_auth_token:
            params = {
                "user_id": c.email_or_userid,
                "user_auth_token": c.password_or_token,
                "app_id": str(c.app_id),
            }
        else:
            params = {
                "email": c.email_or_userid,
                "password": c.password_or_token,
                "app_id": str(c.app_id),
            }

        status, resp = await self._api_request("user/login", params)

        if status in {401, 403}:
            raise AuthenticationError("Qobuz rejected the supplied credentials")
        if status == 400:
            raise InvalidAppIdError("Qobuz rejected the configured app ID")
        if status != 200:
            raise AuthenticationError(f"Qobuz login returned HTTP {status}")

        if not safe_get(resp, "user", "credential", "parameters"):
            raise IneligibleError("Free accounts are not eligible to download tracks.")

        uat = resp.get("user_auth_token")
        if not uat:
            raise AuthenticationError("Qobuz login returned no account token")
        self.session.headers.update({"X-User-Auth-Token": uat})

        self.secret = await self._get_valid_secret(c.secrets)

        self.logged_in = True

    async def get_metadata(self, item: str, media_type: str):
        if media_type == "label":
            return await self.get_label(item)

        c = self.config.session.qobuz
        params = {
            "app_id": str(c.app_id),
            f"{media_type}_id": item,
            # Do these matter?
            "limit": 500,
            "offset": 0,
        }

        extras = {
            "album": "track_ids",
            "artist": "albums",
            "playlist": "tracks",
            "label": "albums",
        }

        if media_type in extras:
            params.update({"extra": extras[media_type]})

        logger.debug("request params: %s", params)

        epoint = f"{media_type}/get"

        status, resp = await self._api_request(epoint, params)

        if status != 200:
            raise NonStreamableError(
                f'Error fetching metadata. Message: "{resp["message"]}"',
            )

        return resp

    async def get_label(self, label_id: str) -> dict:
        c = self.config.session.qobuz
        page_limit = 500
        params = {
            "app_id": str(c.app_id),
            "label_id": label_id,
            "limit": page_limit,
            "offset": 0,
            "extra": "albums",
        }
        epoint = "label/get"
        status, label_resp = await self._api_request(epoint, params)
        assert status == 200
        albums_count = label_resp["albums_count"]

        if albums_count <= page_limit:
            return label_resp

        requests = [
            self._api_request(
                epoint,
                {
                    "app_id": str(c.app_id),
                    "label_id": label_id,
                    "limit": page_limit,
                    "offset": offset,
                    "extra": "albums",
                },
            )
            for offset in range(page_limit, albums_count, page_limit)
        ]

        results = await asyncio.gather(*requests)
        items = label_resp["albums"]["items"]
        for status, resp in results:
            assert status == 200
            items.extend(resp["albums"]["items"])

        return label_resp

    async def search(self, media_type: str, query: str, limit: int = 500) -> list[dict]:
        if media_type not in ("artist", "album", "track", "playlist"):
            raise Exception(f"{media_type} not available for search on qobuz")

        params = {
            "query": query,
        }
        epoint = f"{media_type}/search"

        return await self._paginate(epoint, params, limit=limit)

    async def get_featured(self, query, limit: int = 500) -> list[dict]:
        params = {
            "type": query,
        }
        assert query in QOBUZ_FEATURED_KEYS, f'query "{query}" is invalid.'
        epoint = "album/getFeatured"
        return await self._paginate(epoint, params, limit=limit)

    async def get_user_favorites(self, media_type: str, limit: int = 500) -> list[dict]:
        assert media_type in ("track", "artist", "album")
        params = {"type": f"{media_type}s"}
        epoint = "favorite/getUserFavorites"

        return await self._paginate(epoint, params, limit=limit)

    async def get_user_playlists(self, limit: int = 500) -> list[dict]:
        epoint = "playlist/getUserPlaylists"
        return await self._paginate(epoint, {}, limit=limit)

    async def get_downloadable(self, item: str, quality: int) -> QobuzDownloadable:
        assert self.secret is not None and self.logged_in and 1 <= quality <= 4
        status, resp_json = await self._request_file_url(item, quality, self.secret)
        if status in {401, 403}:
            raise AuthenticationError(f"Qobuz file URL request returned HTTP {status}")
        if status != 200:
            raise QobuzRenditionError(quality, status)
        stream_url = resp_json.get("url")

        if stream_url is None:
            restrictions = resp_json.get("restrictions")
            if restrictions:
                # Turn CamelCase code into a readable sentence
                words = re.findall(r"([A-Z][a-z]+)", restrictions[0].get("code", ""))
                if words:
                    raise QobuzRenditionError(
                        quality, status, " ".join(words).capitalize() + "."
                    )
            raise QobuzRenditionError(
                quality, status, f"No download URL for Qobuz quality {quality}"
            )

        if quality >= 2 and (
            resp_json.get("format_id") == 5
            or resp_json.get("mime_type") == "audio/mpeg"
        ):
            raise QobuzRenditionError(
                quality, status, "Qobuz returned MP3 for a FLAC request"
            )
        return QobuzDownloadable(
            self, item, quality, resp_json, await self.get_media_session()
        )

    async def _paginate(
        self,
        epoint: str,
        params: dict,
        limit: int = 500,
    ) -> list[dict]:
        """Paginate search results.

        params:
            limit: If None, all the results are yielded. Otherwise a maximum
            of `limit` results are yielded.

        Returns
        -------
            Generator that yields (status code, response) tuples
        """
        params.update({"limit": limit})
        status, page = await self._api_request(epoint, params)
        assert status == 200, status
        logger.debug("paginate: initial request made with status %d", status)
        # albums, tracks, etc.
        key = epoint.split("/")[0] + "s"
        items = page.get(key, {})
        total = items.get("total", 0)
        if limit is not None and limit < total:
            total = limit

        logger.debug("paginate: %d total items requested", total)

        if total == 0:
            logger.debug("Nothing found from %s epoint", epoint)
            return []

        limit = int(page.get(key, {}).get("limit", 500))
        offset = int(page.get(key, {}).get("offset", 0))

        logger.debug("paginate: from response: limit=%d, offset=%d", limit, offset)
        params.update({"limit": limit})

        pages = []
        requests = []
        assert status == 200, status
        pages.append(page)
        while (offset + limit) < total:
            offset += limit
            params.update({"offset": offset})
            requests.append(self._api_request(epoint, params.copy()))

        for status, resp in await asyncio.gather(*requests):
            assert status == 200
            pages.append(resp)

        return pages

    async def _get_app_id_and_secrets(self) -> tuple[str, list[str]]:
        async with QobuzSpoofer(
            verify_ssl=self.config.session.downloads.verify_ssl
        ) as spoofer:
            return await spoofer.get_app_id_and_secrets()

    async def _test_secret(self, secret: str) -> Optional[str]:
        status, _ = await self._request_file_url("19512574", 4, secret)
        if status == 400:
            return None
        if status == 200 or status == 401:
            return secret
        logger.warning("Got status %d when testing secret", status)
        return None

    async def _get_valid_secret(self, secrets: list[str]) -> str:
        results = await asyncio.gather(
            *[self._test_secret(secret) for secret in secrets],
        )
        working_secrets = [r for r in results if r is not None]
        if len(working_secrets) == 0:
            raise InvalidAppSecretError(
                "Qobuz rejected the configured app signing secrets"
            )

        return working_secrets[0]

    async def _request_file_url(
        self,
        track_id: str,
        quality: int,
        secret: str,
    ) -> tuple[int, dict]:
        format_id = self.get_quality(quality)

        def params():
            timestamp = time.time()
            raw = f"trackgetFileUrlformat_id{format_id}intentstreamtrack_id{track_id}{timestamp}{secret}"
            return {
                "request_ts": timestamp,
                "request_sig": hashlib.md5(raw.encode()).hexdigest(),
                "track_id": track_id,
                "format_id": format_id,
                "intent": "stream",
            }

        return await self._api_request("track/getFileUrl", params)

    async def get_lyrics(self, track_id: str) -> Lyrics | None:
        """Fetch Qobuz's original lyrics through its signed two-step endpoint."""
        if not self.logged_in or not self.secret:
            raise RuntimeError("Log in to Qobuz before requesting lyrics")
        await self._wait_for_api_slot()
        timestamp = str(int(time.time()))
        raw = f"tracklyricsUrltrack_id{track_id}{timestamp}{self.secret}"
        params = {
            "track_id": track_id,
            "app_id": str(self.config.session.qobuz.app_id),
            "request_ts": timestamp,
            "request_sig": hashlib.md5(raw.encode()).hexdigest(),
        }
        async with self.session.get(
            f"{QOBUZ_BASE_URL}/track/lyricsUrl",
            params=params,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:
            if response.status in {403, 404}:
                return None
            if response.status == 429:
                self.defer_rate_limited(response.headers.get("Retry-After"))
            if response.status != 200:
                raise RuntimeError(
                    f"Qobuz lyrics lookup returned HTTP {response.status}"
                )
            result = await response.json(content_type=None)
        url = result.get("lyrics_url")
        if not url:
            return None
        # A separate session keeps Qobuz account headers off the CDN request.
        async with await self.get_session(
            verify_ssl=self.config.session.downloads.verify_ssl
        ) as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status in {403, 404}:
                    return None
                if r.status == 429:
                    self.defer_rate_limited(r.headers.get("Retry-After"))
                if r.status != 200:
                    raise RuntimeError(
                        f"Qobuz lyrics document returned HTTP {r.status}"
                    )
                return parse_qobuz_lyrics(await r.json(content_type=None))

    async def _wait_for_api_slot(self):
        loop = asyncio.get_running_loop()
        async with self._request_lock:
            # A concurrent response can extend the deadline while we wait.
            while (delay := self._next_request - loop.time()) > 0:  # noqa: ASYNC110
                await asyncio.sleep(delay)
            self._next_request = loop.time() + self._request_interval

    def defer_rate_limited(self, retry_after: str | None):
        delay = max(1.0, self._request_interval)
        if retry_after:
            value = retry_after.strip()
            try:
                if value.isascii() and value.isdecimal():
                    delay = float(int(value))
                else:
                    date = parsedate_to_datetime(value)
                    if date.tzinfo is None:
                        date = date.replace(tzinfo=timezone.utc)
                    delay = max(0, (date - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, OverflowError, TypeError):
                delay = max(1.0, self._request_interval)
        self._next_request = max(
            self._next_request, asyncio.get_running_loop().time() + delay
        )

    async def _api_request(
        self, epoint: str, params: dict | Callable[[], dict]
    ) -> tuple[int, dict]:
        """Make a request to the API.
        returns: status code, json parsed response
        """
        url = f"{QOBUZ_BASE_URL}/{epoint}"
        logger.debug("Qobuz API request: %s", epoint)
        await self._wait_for_api_slot()
        async with self.session.get(
            url,
            params=params() if callable(params) else params,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:
            if response.status == 429:
                self.defer_rate_limited(response.headers.get("Retry-After"))
            try:
                return response.status, await response.json()
            except (aiohttp.ContentTypeError, ValueError):
                if response.status != 200:
                    return response.status, {"message": f"HTTP {response.status}"}
                raise aiohttp.ClientPayloadError(
                    "Qobuz returned an invalid API response"
                ) from None

    @staticmethod
    def get_quality(quality: int):
        quality_map = (5, 6, 7, 27)
        return quality_map[quality - 1]
