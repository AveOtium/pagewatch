"""Fetch static HTML and prepare a serializable DOM snapshot."""

import os
import re
import time
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup, Comment
from webencodings import decode

from source import comment_out_scripts, script_comment

headers = {{
    "User-Agent": "PageWatchBot/1.0 (https://github.com/AveOtium/pagewatch)",
    "Accept": "text/html, application/xhtml+xml",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"
}}

MAX_HTML_BYTES = 4 * 1024 * 1024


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


def fetch_page(url):
    deadline = time.monotonic() + 30
    with httpx.Client(follow_redirects=True, max_redirects=5, timeout=10) as client:
        with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if media and media not in {"text/html", "application/xhtml+xml"}:
                raise ValueError(f"Ожидался HTML, получен {media}")
            data = bytearray()
            for chunk in response.iter_bytes(32768):
                if len(data) + len(chunk) > MAX_HTML_BYTES or time.monotonic() > deadline:
                    raise ValueError("Превышен лимит размера или времени загрузки HTML")
                data.extend(chunk)
            if not data.strip():
                raise ValueError("Получен пустой документ")
            return preprocess(bytes(data), str(response.url), response.charset_encoding)
