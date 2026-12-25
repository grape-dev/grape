from __future__ import annotations

import html
import re
from urllib.parse import urljoin, urlsplit

from src.domains.grape_context.domain.models import AssetRef, SourceRef

_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
_HTML_IMAGE_RE = re.compile(r"<img\b[^>]*?src\s*=\s*[\"']([^\"']+)[\"'][^>]*>", re.IGNORECASE)


def canonical_image_key(url: str) -> str:
    parts = urlsplit(str(url or "").strip())
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path}"


def line_image_urls(line: str) -> list[str]:
    urls: list[str] = []
    for match in _MD_IMAGE_RE.finditer(line):
        urls.append(match.group(2))
    for match in _HTML_IMAGE_RE.finditer(line):
        urls.append(html.unescape(match.group(1)))
    return urls


def extract_images(text: str, base_url: str, ref: SourceRef) -> list[AssetRef]:
    found: list[tuple[int, str, str]] = []
    if not text:
        return []
    for match in _MD_IMAGE_RE.finditer(text):
        found.append((match.start(), match.group(2), match.group(1) or ""))
    for match in _HTML_IMAGE_RE.finditer(text):
        found.append((match.start(), html.unescape(match.group(1)), ""))
    found.sort(key=lambda item: item[0])
    out: list[AssetRef] = []
    seen: set[str] = set()
    for _, raw_url, alt in found:
        url = urljoin(base_url or "", raw_url.strip())
        key = canonical_image_key(url)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(AssetRef(url=url, canonical_key=key, alt=alt, source_ref=ref))
    return out
