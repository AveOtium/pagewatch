"""Fetch static HTML and prepare a serializable DOM snapshot."""

import asyncio
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup, Comment
from webencodings import decode

from source import comment_out_scripts, script_comment

headers = {
    "User-Agent": "PageWatchBot/1.0 (https://github.com/AveOtium/pagewatch)",
    "Accept": "text/html, application/xhtml+xml",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"
}

log = logging.getLogger(__name__)
MAX_HTML_BYTES = 4 * 1024 * 1024
RETRY_STATUSES = {408, 500, 502, 503, 504}


def seconds(name, default):
    value = float(os.getenv(name, default))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} должен быть положительным числом")
    return value


READ_TIMEOUT = seconds("READ_TIMEOUT_SECONDS", 30)
FETCH_TIMEOUT = seconds("FETCH_TIMEOUT_SECONDS", 60)
REGISTER_TIMEOUT = seconds("REGISTER_TIMEOUT_SECONDS", 40)
RETRY_DELAYS = tuple(float(s) for s in os.getenv("RETRY_DELAYS_SECONDS", "5,15").split(",") if s.strip())
if any(not math.isfinite(s) or s < 0 for s in RETRY_DELAYS):
    raise ValueError("RETRY_DELAYS_SECONDS должен содержать неотрицательные интервалы")


def comment_js():
    return os.getenv("COMMENT_JS", "false").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Snapshot:
    html: str
    base_url: str
    source: str | None = None


def absolute_srcset(value, base):
    # URLs may themselves contain commas (notably data:). A trailing comma
    # or a comma after the descriptor terminates a candidate.
    candidates = []
    rest = value.strip(" \t\r\n\f,")
    while rest:
        match = re.match(r"\S+", rest)
        url = match[0]
        rest = rest[match.end():].lstrip()
        descriptor = ""
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            descriptor, _, rest = rest.partition(",")
        candidates.append((urljoin(base, url) + " " + descriptor.strip()).rstrip())
        rest = rest.lstrip(" \t\r\n\f,")
    return ", ".join(candidates)


def preprocess(source, final_url, encoding=None):
    soup = BeautifulSoup(source, "html5lib", from_encoding=encoding)
    decoded = decode(source, soup.original_encoding or "utf-8")[0] if isinstance(source, bytes) else source
    comment_scripts = comment_js()
    saved_source = comment_out_scripts(decoded) if comment_scripts else decoded
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
    if comment_scripts:
        for script in soup.find_all("script"):
            script.replace_with(Comment(script_comment(str(script))))
    # Convert obsolete framesets into ordinary static containers. Each external
    # frame then receives the same sandbox as a modern iframe.
    for frameset in soup.find_all("frameset"):
        frameset.name = "body" if frameset.parent is soup.html else "section"
    for frame in soup.find_all("frame"):
        frame.name = "iframe"
        frame.can_be_empty_element = False
    base = soup.find("base", href=True)
    base_url = urljoin(final_url, base["href"]) if base else final_url
    if not base_url.lower().startswith(("http://", "https://")):
        base_url = final_url
    for node in soup.find_all(True):
        if node.name == "link" and ("modulepreload" in node.get("rel", []) or
                                    node.get("as", "").lower() == "script"):
            node.decompose()
            continue
        if node.name == "meta" and node.get("http-equiv", "").lower() in {
            "refresh", "content-security-policy", "content-type"
        }:
            node.decompose()
            continue
        if node.name == "iframe":
            node["sandbox"] = ""
        for attr, value in list(node.attrs.items()):
            key = attr.lower()
            if (comment_scripts and key.startswith("on")) or key in {
                "srcdoc", "data-pw-change", "data-pw-word", "data-pw-from", "data-pw-to"
            }:
                del node[attr]
            elif key in {"href", "xlink:href", "src", "poster", "background", "action", "formaction", "data"}:
                if re.sub(r"[\x00-\x20]", "", value).lower().startswith(("javascript:", "vbscript:")):
                    del node[attr]
                elif node.name == "base" and key == "href":
                    node[attr] = base_url
                elif not value.startswith("#"):
                    node[attr] = urljoin(base_url, value)
            elif key in {"srcset", "imagesrcset"}:
                node[attr] = absolute_srcset(value, base_url)
    return Snapshot(str(soup), base_url, saved_source)


class FetchStopped(Exception):
    """The monitor stopped before this check completed."""


async def download(client, url):
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media and media not in {"text/html", "application/xhtml+xml"}:
            raise ValueError(f"Ожидался HTML, получен {media}")
        data = bytearray()
        async for chunk in response.aiter_bytes(32768):
            if len(data) + len(chunk) > MAX_HTML_BYTES:
                raise ValueError("Превышен лимит размера HTML")
            data.extend(chunk)
        if not data.strip():
            raise ValueError("Получен пустой документ")
        return bytes(data), str(response.url), response.charset_encoding


async def download_with_retries(url, deadline):
    timeout = httpx.Timeout(10, read=READ_TIMEOUT)
    async with httpx.AsyncClient(follow_redirects=True, max_redirects=5, timeout=timeout,
                                 headers=headers) as client:
        for attempt in range(len(RETRY_DELAYS) + 1):
            started = time.monotonic()
            try:
                return await download(client, url)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError,
                    httpx.HTTPStatusError) as error:
                if attempt == len(RETRY_DELAYS):
                    raise
                delay = RETRY_DELAYS[attempt]
                if isinstance(error, httpx.HTTPStatusError):
                    if error.response.status_code not in RETRY_STATUSES:
                        raise
                    retry_after = error.response.headers.get("Retry-After")
                    if retry_after:
                        if not retry_after.isascii() or not retry_after.isdigit():
                            raise  # Never retry earlier than a server-specified date.
                        delay = max(delay, float(retry_after))
                if time.monotonic() + delay >= deadline:
                    raise
                reason = (f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError)
                          else type(error).__name__)
                log.warning("Загрузка %s, попытка %d за %.2f с: %s. Повтор через %g с",
                            url, attempt + 1, time.monotonic() - started, reason, delay)
                await asyncio.sleep(delay)


async def bounded_download(url, limit, stopping):
    # A per-read timeout alone cannot bound redirects, slow streams or backoff.
    deadline = time.monotonic() + limit
    task = asyncio.create_task(download_with_retries(url, deadline))
    try:
        while not task.done():
            if stopping is not None and stopping.is_set():
                raise FetchStopped()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise httpx.TimeoutException(f"Общий лимит загрузки {limit:g} с исчерпан")
            await asyncio.wait({task}, timeout=remaining if stopping is None else min(0.25, remaining))
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def fetch_page(url, *, registering=False, stopping=None):
    limit = min(REGISTER_TIMEOUT, FETCH_TIMEOUT) if registering else FETCH_TIMEOUT
    started = time.monotonic()
    try:
        payload = asyncio.run(bounded_download(url, limit, stopping))
    except httpx.TimeoutException as error:
        raise httpx.TimeoutException(
            f"{type(error).__name__} за {time.monotonic() - started:.2f} с: {error}"
        ) from error
    return preprocess(*payload)
