import asyncio
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import aiofiles
import aiohttp

from ..client import BasicDownloadable, Client

logger = logging.getLogger("streamrip")


async def download_booklets(folder: str, booklets: list[dict], verify_ssl: bool):
    urls: dict[str, None] = {}
    for booklet in booklets:
        if not isinstance(booklet, dict):
            continue
        for url in (booklet.get("url"), booklet.get("original_url")):
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                continue
            try:
                path = urlsplit(url).path
            except ValueError:
                continue
            if booklet.get("file_format_id") == 21 or path.lower().endswith(".pdf"):
                urls[url] = None
                break

    if not urls:
        return

    # Use a separate session so API credentials stay off booklet requests.
    async with await Client.get_session(verify_ssl=verify_ssl) as session:
        for number, url in enumerate(urls, start=1):
            filename = "booklet.pdf" if number == 1 else f"booklet-{number}.pdf"
            target = Path(folder) / filename
            if await asyncio.to_thread(target.exists):
                continue
            try:
                with TemporaryDirectory(
                    dir=folder, prefix=".streamrip-booklet-"
                ) as tmp:
                    pending = Path(tmp) / filename
                    await BasicDownloadable(session, url, "pdf").download(
                        str(pending), lambda _: None
                    )
                    async with aiofiles.open(pending, "rb") as file:
                        if await file.read(5) != b"%PDF-":
                            raise ValueError("response is not a PDF")
                    await asyncio.to_thread(target.hardlink_to, pending)
            except FileExistsError:
                continue
            except aiohttp.ClientResponseError as error:
                logger.warning("Could not save %s: HTTP %s", target, error.status)
            except (
                OSError,
                ValueError,
                asyncio.TimeoutError,
                aiohttp.ClientError,
            ) as error:
                logger.warning("Could not save %s (%s)", target, type(error).__name__)
