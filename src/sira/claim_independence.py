"""Conservative, offline duplicate detection for proposed claim evidence."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

PUBLISHER = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
TRACKING_KEYS = frozenset({"fbclid", "gclid", "msclkid"})
MIN_DISTINCT_SHINGLES = 10
NEAR_DUPLICATE_PERCENT = 85
MAX_CONTENT_CHARS = 16_000
SHINGLE_WIDTH = 3


def required_text(value: object, limit: int, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{label} must contain 1 to {limit} characters")
    return value.strip()


def canonical_url(value: object) -> str:
    """Normalize URL spellings without looking up or following any URL."""
    url = required_text(value, 2048, "source URL")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("invalid source URL")
    try:
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or parts.hostname is None
                or parts.username is not None or parts.password is not None
                or "\\" in parts.netloc):
            raise ValueError
        hostname = parts.hostname.rstrip(".").encode("idna").decode("ascii").removeprefix("www.")
        if not hostname:
            raise ValueError
        host = f"[{hostname}]" if ":" in hostname else hostname
        port = parts.port
        default = 443 if parts.scheme == "https" else 80
        netloc = f"{host}:{port}" if port is not None and port != default else host
        query = [(key, item) for key, item in parse_qsl(parts.query, keep_blank_values=True)
                 if not key.casefold().startswith("utm_") and key.casefold() not in TRACKING_KEYS]
        query.sort(key=lambda pair: pair[0])
    except (ValueError, UnicodeError):
        raise ValueError("invalid source URL") from None
    return urlunsplit(("https", netloc, parts.path or "/", urlencode(query), ""))


@dataclass(frozen=True)
class Evidence:
    content: str
    publisher: str | None
    url: str | None = None
    canonical_url: str | None = None
    origin_url: str | None = None
    source_date: str | None = None
    library_path: str | None = None
    library_ordinal: int | None = None
    file_sha256: str | None = None

    @classmethod
    def submitted(cls, item: object) -> Evidence:
        if not isinstance(item, dict) or item.keys() - {
            "content", "publisher", "url", "canonical_url", "origin_url", "source_date"
        }:
            raise ValueError("invalid submitted evidence fields")
        publisher = item.get("publisher")
        if publisher is not None and (not isinstance(publisher, str) or not PUBLISHER.fullmatch(publisher)):
            raise ValueError("publisher must be a lowercase publisher or original producer identifier")
        source_date = item.get("source_date")
        if source_date is not None:
            try:
                if not isinstance(source_date, str) or date.fromisoformat(source_date).isoformat() != source_date:
                    raise ValueError
            except ValueError:
                raise ValueError("source_date must use YYYY-MM-DD") from None
        return cls(
            content=required_text(item.get("content"), MAX_CONTENT_CHARS, "evidence content"),
            publisher=publisher,
            url=canonical_url(item.get("url")),
            canonical_url=canonical_url(item["canonical_url"]) if item.get("canonical_url") else None,
            origin_url=canonical_url(item["origin_url"]) if item.get("origin_url") else None,
            source_date=source_date,
        )

    @classmethod
    def from_library(cls, row: dict) -> Evidence:
        publisher = row["source"].casefold()
        return cls(content=row["text"], publisher=publisher if PUBLISHER.fullmatch(publisher) else None,
                   library_path=row["relpath"], library_ordinal=row["ordinal"], file_sha256=row["file_sha256"])

    @property
    def normalized_content(self) -> str:
        return " ".join(unicodedata.normalize("NFKC", self.content).casefold().split())

    @property
    def content_sha256(self) -> str:
        return sha256(self.normalized_content.encode("utf-8")).hexdigest()

    @property
    def source_urls(self) -> frozenset[str]:
        return frozenset(url for url in (self.url, self.canonical_url, self.origin_url) if url)


def _shingles(content: str) -> frozenset[tuple[str, ...]]:
    words = re.findall(r"[^\W_]+", content)
    return frozenset(tuple(words[i:i + SHINGLE_WIDTH]) for i in range(len(words) - SHINGLE_WIDTH + 1))


def assess_independence(evidence: list[Evidence]) -> dict:
    """Group connected copies and publisher lineages before counting possible support."""
    urls = [item.source_urls for item in evidence]
    hosts = [{urlsplit(url).hostname for url in item_urls} for item_urls in urls]
    hashes = [item.content_sha256 for item in evidence]
    shingles = [_shingles(item.normalized_content) for item in evidence]
    groups = list(range(1, len(evidence) + 1))
    links = []
    for j, other in enumerate(evidence):
        for i in range(j):
            item = evidence[i]
            reasons = []
            if urls[i] & urls[j]:
                reasons.append("canonical_or_original_url")
            if hosts[i] & hosts[j] or (item.publisher and item.publisher == other.publisher):
                reasons.append("same_publisher")
            if hashes[i] == hashes[j] or (item.file_sha256 and item.file_sha256 == other.file_sha256):
                reasons.append("same_content_hash")
            smallest = min(len(shingles[i]), len(shingles[j]))
            overlap = len(shingles[i] & shingles[j])
            if smallest >= MIN_DISTINCT_SHINGLES and overlap * 100 >= smallest * NEAR_DUPLICATE_PERCENT:
                reasons.append("near_duplicate")
            if reasons:
                links.append({"evidence": [i + 1, j + 1], "reasons": reasons})
                first, second = sorted((groups[i], groups[j]))
                groups = [first if group == second else group for group in groups]
    eligible = [i for i, item in enumerate(evidence, 1) if item.publisher]
    return {"groups": groups, "eligible": eligible,
            "possible_independent_sources": len({groups[i - 1] for i in eligible}), "links": links}
