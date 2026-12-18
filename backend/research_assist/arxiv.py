"""arXiv API client (export.arxiv.org Atom API) and arXiv id normalisation.

arXiv asks API clients to make at most one request every 3 seconds over a single connection, so every
request goes through one module-level throttle (a lock held for the duration of the request). Failed
requests (HTTP 5xx/429, timeouts, connection errors, unparseable responses) are retried twice with
backoff; anything else raises ArxivError.

Tests mock HTTP with respx and replace `_sleep` so nothing actually waits.
"""

from __future__ import annotations

import difflib
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

import httpx

log = logging.getLogger(__name__)

API_URL = "https://export.arxiv.org/api/query"
USER_AGENT = "research-assist/0.1 (self-hosted)"
MIN_INTERVAL_S = 3.0          # arXiv policy: >= 3 s between requests
MAX_RETRIES = 2               # retries after the first attempt
BACKOFF_S = 3.0               # extra wait before retry n: BACKOFF_S * n
TIMEOUT_S = 30.0
BATCH_SIZE = 100              # ids per id_list request
TITLE_MATCH_THRESHOLD = 0.9

_NS = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}

_sleep = time.sleep           # test seam
_throttle = threading.Lock()
_last_request_at = 0.0        # time.monotonic() when the previous request finished


class ArxivError(RuntimeError):
    """The arXiv API could not be reached or returned an error."""


@dataclass
class ArxivMeta:
    arxiv_id: str
    title: str
    authors: list[str] = field(default_factory=list)
    abstract: str = ""
    published_date: str | None = None   # YYYY-MM-DD (v1)
    updated_date: str | None = None     # YYYY-MM-DD (latest version)
    categories: list[str] = field(default_factory=list)
    abs_url: str = ""
    pdf_url: str = ""


# ------------------------------------------------------------------------------------------------
# Id normalisation
# ------------------------------------------------------------------------------------------------
_NEW_ID = re.compile(r"(\d{2})(\d{2})\.(\d{4,5})(?:v\d+)?", re.ASCII)
# Pre-2007 archives (identifiers like "hep-th/9901001", optionally with a subject class "math.GT/...").
_OLD_ARCHIVES = (
    "acc-phys|adap-org|alg-geom|ao-sci|astro-ph|atom-ph|bayes-an|chao-dyn|chem-ph|cmp-lg|comp-gas|"
    "cond-mat|cs|dg-ga|funct-an|gr-qc|hep-ex|hep-lat|hep-ph|hep-th|math|math-ph|mtrl-th|nlin|nucl-ex|"
    "nucl-th|patt-sol|physics|plasm-ph|q-alg|q-bio|quant-ph|solv-int|supr-con"
)
_OLD_ID = re.compile(rf"({_OLD_ARCHIVES})(?:\.[A-Za-z]+(?:-[A-Za-z]+)*)?/(\d{{7}})(?:v\d+)?", re.ASCII)
_DOI = re.compile(r"10\.48550/arxiv\.(\S+)", re.I)
_PREFIXED = re.compile(r"\barxiv\s*:\s*(\S+)", re.I)
_EMBEDDED_URL = re.compile(
    r"(?:https?://)?(?:[\w-]+\.)*(?:arxiv\.org|alphaxiv\.org|huggingface\.co)/\S+", re.I
)
_TRAILING_JUNK = ".,;:)]}>\"'"


def _match_id(candidate: str) -> str | None:
    """The bare, version-less id if `candidate` is exactly an arXiv id (optionally with vN / .pdf)."""
    s = candidate.strip().strip(_TRAILING_JUNK)
    s = re.sub(r"\.pdf$", "", s, flags=re.I)
    m = _NEW_ID.fullmatch(s)
    if m:
        month = int(m.group(2))
        if 1 <= month <= 12:
            return f"{m.group(1)}{m.group(2)}.{m.group(3)}"
        return None
    m = _OLD_ID.fullmatch(s)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    return None


def _id_from_url(url: str) -> str | None:
    raw = url.strip().strip(_TRAILING_JUNK)
    if not re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.I):
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    path = unquote(parts.path).strip("/")
    segments = path.split("/") if path else []
    if not segments:
        return None
    rest = "/".join(segments[1:])
    if host == "arxiv.org" or host.endswith(".arxiv.org"):
        if segments[0] in {"abs", "pdf", "html", "format", "ps"}:
            return _match_id(rest)
        return None
    if host == "alphaxiv.org" or host.endswith(".alphaxiv.org"):
        if segments[0] in {"abs", "overview", "pdf"}:
            return _match_id(rest)
        return None
    if host in {"huggingface.co", "www.huggingface.co"} and segments[0] == "papers":
        return _match_id(rest)
    if host in {"doi.org", "dx.doi.org"}:
        m = _DOI.fullmatch(path)
        return _match_id(m.group(1)) if m else None
    return None


def normalize_arxiv_id(text: str | None) -> str | None:
    """Extract a bare arXiv id (no version) from an id, URL, DOI or "arXiv:" reference; None otherwise.

    Accepts e.g. "2501.12948v2", "arXiv:2501.12948", "https://arxiv.org/pdf/2501.12948v1.pdf",
    "alphaxiv.org/overview/2501.12948", "10.48550/arXiv.2501.12948", "hep-th/9901001",
    "math.GT/0309136" (→ "math/0309136"), "https://huggingface.co/papers/2501.12948".
    """
    if not text:
        return None
    s = text.strip().strip("<>\"'`")
    if not s:
        return None
    direct = _match_id(s)
    if direct:
        return direct
    m = _DOI.search(s)
    if m:
        found = _match_id(m.group(1))
        if found:
            return found
    if re.match(r"^(?:[a-z][a-z0-9+.-]*://|www\.)", s, re.I) and not any(c.isspace() for c in s):
        return _id_from_url(s)
    for m in _EMBEDDED_URL.finditer(s):
        found = _id_from_url(m.group(0))
        if found:
            return found
    m = _PREFIXED.search(s)
    if m:
        return _match_id(m.group(1))
    return None


def abs_url(arxiv_id: str) -> str:
    return f"https://arxiv.org/abs/{arxiv_id}"


def pdf_url(arxiv_id: str) -> str:
    return f"https://arxiv.org/pdf/{arxiv_id}"


# ------------------------------------------------------------------------------------------------
# HTTP
# ------------------------------------------------------------------------------------------------
def _request(params: dict[str, str | int]) -> bytes:
    """GET the query API (throttled, with retries) and return the response body."""
    global _last_request_at
    last_error = "unknown error"
    with _throttle:
        for attempt in range(MAX_RETRIES + 1):
            if attempt:
                _sleep(BACKOFF_S * attempt)
            wait = _last_request_at + MIN_INTERVAL_S - time.monotonic()
            if wait > 0:
                _sleep(wait)
            try:
                resp = httpx.get(
                    API_URL, params=params, headers={"User-Agent": USER_AGENT},
                    timeout=TIMEOUT_S, follow_redirects=True,
                )
            except httpx.TimeoutException:
                last_error = "request timed out"
            except httpx.TransportError as e:
                last_error = f"connection error ({type(e).__name__})"
            else:
                if resp.status_code == 200:
                    try:
                        ET.fromstring(resp.content)
                    except ET.ParseError:
                        last_error = "response was not valid XML"
                    else:
                        return resp.content
                elif resp.status_code >= 500 or resp.status_code == 429:
                    last_error = f"HTTP {resp.status_code}"
                else:
                    raise ArxivError(f"arXiv API returned HTTP {resp.status_code}")
            finally:
                _last_request_at = time.monotonic()
            log.warning("arXiv request failed (attempt %d/%d): %s", attempt + 1, MAX_RETRIES + 1, last_error)
    raise ArxivError(f"arXiv API unavailable after {MAX_RETRIES + 1} attempts: {last_error}")


def _text(el: ET.Element, path: str) -> str:
    found = el.find(path, _NS)
    return " ".join((found.text or "").split()) if found is not None else ""


def parse_feed(xml_bytes: bytes | str) -> list[ArxivMeta]:
    """Parse an Atom response from the query API (error entries and malformed entries are skipped)."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise ArxivError(f"could not parse arXiv response: {e}") from e
    out: list[ArxivMeta] = []
    for entry in root.findall("a:entry", _NS):
        raw_id = _text(entry, "a:id")
        if "/api/errors" in raw_id:
            continue
        aid = normalize_arxiv_id(raw_id)
        title = _text(entry, "a:title")
        if not aid or not title or title == "Error":
            continue
        authors = [n for n in (_text(a, "a:name") for a in entry.findall("a:author", _NS)) if n]
        categories: list[str] = []
        primary = entry.find("arxiv:primary_category", _NS)
        if primary is not None and primary.get("term"):
            categories.append(primary.get("term", ""))
        for c in entry.findall("a:category", _NS):
            term = (c.get("term") or "").strip()
            if term and term not in categories:
                categories.append(term)
        out.append(
            ArxivMeta(
                arxiv_id=aid,
                title=title,
                authors=authors,
                abstract=_text(entry, "a:summary"),
                published_date=_text(entry, "a:published")[:10] or None,
                updated_date=_text(entry, "a:updated")[:10] or None,
                categories=categories,
                abs_url=abs_url(aid),
                pdf_url=pdf_url(aid),
            )
        )
    return out


def fetch_metadata(ids: list[str]) -> dict[str, ArxivMeta]:
    """Metadata for arXiv ids, keyed by normalised id; ids arXiv doesn't know are omitted.

    Inputs may be in any form normalize_arxiv_id accepts (invalid ones are ignored). Batched at 100
    ids per request with >= 3 s between requests. Raises ArxivError if a request fails after retries.
    """
    wanted = list(dict.fromkeys(n for n in (normalize_arxiv_id(i) for i in ids) if n))
    result: dict[str, ArxivMeta] = {}
    for start in range(0, len(wanted), BATCH_SIZE):
        batch = wanted[start:start + BATCH_SIZE]
        body = _request({"id_list": ",".join(batch), "max_results": len(batch), "start": 0})
        batch_set = set(batch)
        for meta in parse_feed(body):
            if meta.arxiv_id in batch_set:
                result[meta.arxiv_id] = meta
    return result


def normalize_title(title: str) -> str:
    """Lowercase, punctuation stripped, whitespace collapsed (for title comparison)."""
    return " ".join(re.sub(r"[^\w\s]|_", " ", title.lower()).split())


def title_similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, normalize_title(a), normalize_title(b)).ratio()


def search_title(title: str) -> ArxivMeta | None:
    """Find a paper by title; returns the best result only if its title closely matches (ratio >= 0.9).

    Raises ArxivError if arXiv is unreachable.
    """
    words = normalize_title(title).split()
    if not words:
        return None
    # Punctuation (quotes, colons, parentheses) would break the query syntax; arXiv tokenises titles
    # on punctuation anyway, so a phrase of the bare words matches the same papers.
    phrase = " ".join(words[:40]).replace('"', " ")
    body = _request({"search_query": f'ti:"{phrase}"', "max_results": 5, "start": 0})
    best: tuple[float, ArxivMeta] | None = None
    for meta in parse_feed(body):
        score = title_similarity(title, meta.title)
        if best is None or score > best[0]:
            best = (score, meta)
    if best and best[0] >= TITLE_MATCH_THRESHOLD:
        return best[1]
    return None
