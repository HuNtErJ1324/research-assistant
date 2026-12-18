"""BibTeX for the library: cite keys, parsing, entry resolution (DBLP / arXiv), export; job 'bibtex_fill'.

Cite keys follow ``<first-author-lastname><year><first-significant-title-word>`` (ASCII-folded, lower
case, e.g. ``guo2025deepseek``); collisions get ``b``, ``c``, ... appended. A key is assigned on first
need and then only changes when the user edits it or when the user's own key for the paper turns up
(``claim_cite_key``): an imported .bib entry's key for an unkeyed paper, or a Zotero item's Better
BibTeX key, which also replaces a key the app generated or an earlier key of the same Zotero item, so
exported .bib files agree with the user's LaTeX. ``papers.cite_key_source`` (auto|imported|zotero|user)
records where the key came from. A key used by another paper (compared case-insensitively) is never taken.

Every stored entry (``papers.bibtex``) has its key rewritten to the paper's ``cite_key``;
``papers.bibtex_source`` records where it came from (dblp|arxiv|generated|imported|zotero|user).
Entries the user edited (``user``) are never overwritten by automatic sources.

Resolution (``resolve_entry``) prefers the published version from DBLP, then arXiv's own entry, then
one generated from metadata. DBLP: the search API (``/search/publ/api``) and ``/rec/<key>.bib`` per
the spec. DBLP currently answers automated clients on those endpoints with an Anubis browser check
(HTTP 202 + HTML); that is detected (never solved) and DBLP's public SPARQL endpoint is used instead
for the same lookups (by the arXiv DOI / DOI) and to build a DBLP-style entry. All DBLP requests
share one throttle (>= 1 s apart); arXiv requests go through arxiv.py's throttle (>= 3 s apart).
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from . import __version__, arxiv, db, jobs
from .models import PaperBibtex, PaperBibtexUpdate

log = logging.getLogger(__name__)

SOURCES = ("dblp", "arxiv", "generated", "imported", "zotero", "user")
MAX_KEY_LEN = 100

DBLP_SEARCH_URL = "https://dblp.org/search/publ/api"
DBLP_REC_URL = "https://dblp.org/rec/{key}.bib"
DBLP_SPARQL_URL = "https://sparql.dblp.org/sparql"
ARXIV_BIBTEX_URL = "https://arxiv.org/bibtex/{id}"
USER_AGENT = f"research-assist/{__version__} (self-hosted; BibTeX lookup)"
DBLP_MIN_INTERVAL_S = 1.0        # >= 1 s between DBLP requests (search API, .bib and SPARQL)
DBLP_BLOCK_COOLDOWN_S = 6 * 3600  # after a bot check, use SPARQL only for this long
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
TITLE_MATCH_THRESHOLD = 0.9
CACHE_TTL_S = 24 * 3600
CACHE_MAX = 2000
FILL_RETRY_DAYS = 7              # a paper that only got a generated entry is retried after this long
FILL_ATTEMPTS_KEY = "bibtex_fill_attempts"
MAX_GENERATED_AUTHORS = 50

# Characters BibTeX/biber cannot have in a key (plus whitespace).
_KEY_OK = re.compile(r"[^\s,{}()\"#%'=\\~]{1,100}")
_STOPWORDS = frozenset({
    "a", "an", "the", "on", "of", "in", "for", "to", "and", "or", "with", "without", "at", "by", "from", "is",
    "are", "be", "as", "via", "into", "onto", "towards", "toward", "do", "does", "can", "what", "why", "how",
    "when", "where", "which", "who", "not", "no", "its", "it", "this", "that", "these", "those", "we", "our",
    "you", "your", "about", "over", "under", "using", "through"
})
_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})
_NAME_PARTICLES = frozenset({"van", "von", "der", "den", "de", "del", "della", "di", "da", "du", "la", "le",
                             "ter", "ten", "dos", "das", "zu", "af"})
# Letters NFKD does not decompose into ASCII.
_FOLD = str.maketrans({
    "ß": "ss", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ø": "o", "Ø": "O", "ł": "l", "Ł": "L",
    "đ": "d", "Đ": "D", "ð": "d", "Ð": "D", "þ": "th", "Þ": "Th", "ı": "i", "ȷ": "j", "ĸ": "k", "ŋ": "n",
})
# LaTeX accent macros: \"{u}, {\"u}, \'e, \c{c}, \v{s} ... → the letter + a combining mark (NFC).
_LATEX_ACCENT = re.compile(r"\\([`'^\"~=.]|[uvHckbdtr](?![A-Za-z]))\s*\{?\s*(\\?[A-Za-z])\s*\}?")
_COMBINING = {
    "`": "\u0300", "'": "\u0301", "^": "\u0302", "~": "\u0303", "=": "\u0304", "u": "\u0306", ".": "\u0307",
    '"': "\u0308", "r": "\u030a", "H": "\u030b", "v": "\u030c", "d": "\u0323", "c": "\u0327", "k": "\u0328",
    "b": "\u0331", "t": "\u0361",
}
_LATEX_LETTERS = {
    "ss": "ß", "o": "ø", "O": "Ø", "ae": "æ", "AE": "Æ", "oe": "œ", "OE": "Œ", "aa": "å", "AA": "Å",
    "l": "ł", "L": "Ł", "i": "ı", "j": "ȷ",
}
_LATEX_LETTER = re.compile(r"\\(ss|ae|AE|oe|OE|aa|AA|o|O|l|L|i|j)(?![A-Za-z])\s*")
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_CONFERENCE_HINT = re.compile(
    r"(?i)\b(conference|proceedings|workshop|symposium|meeting|neurips|nips|icml|iclr|cvpr|iccv|eccv|acl|"
    r"emnlp|naacl|coling|aaai|ijcai|kdd|sigir|uai|aistats|colt|interspeech|icassp|corl|rss|icra|iros|wacv)\b"
)
_VENUE_ALIASES = {"NIPS": "NeurIPS", "Nat.": "Nature"}

_sleep = time.sleep  # test seam


class BibtexError(RuntimeError):
    """A BibTeX source could not be reached or returned something unusable."""


class DblpUnavailable(BibtexError):
    """DBLP could not be queried right now (network, rate limit, bot check)."""


class CiteKeyConflict(Exception):
    """The requested cite key is already used by another paper."""

    def __init__(self, key: str):
        super().__init__(f"cite key {key!r} is already used by another paper")
        self.key = key


# ------------------------------------------------------------------------------------------------
# Text helpers
# ------------------------------------------------------------------------------------------------
def latex_to_text(s: str) -> str:
    """Best-effort plain text for LaTeX-ish BibTeX values: accents resolved, braces and macros dropped."""
    if not s:
        return ""
    out = _LATEX_ACCENT.sub(lambda m: m.group(2).lstrip("\\") + _COMBINING[m.group(1)], s)
    out = unicodedata.normalize("NFC", _LATEX_LETTER.sub(lambda m: _LATEX_LETTERS[m.group(1)], out))
    out = re.sub(r"\\[A-Za-z]+\s*", "", out)        # remaining macros (\emph, \textit ...)
    out = out.replace("\\&", "&").replace("\\%", "%").replace("\\_", "_").replace("\\$", "$").replace("\\#", "#")
    out = out.replace("{", "").replace("}", "").replace("~", " ").replace("---", "—").replace("--", "–")
    return " ".join(out.split())


def ascii_fold(s: str) -> str:
    """Unicode → closest ASCII (diacritics stripped, ß→ss, ø→o, ...); other non-ASCII dropped."""
    s = s.translate(_FOLD)
    decomposed = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in decomposed if ord(ch) < 128 and not unicodedata.combining(ch))


def _slug_word(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", ascii_fold(latex_to_text(s)).lower())


def author_last_name(name: str) -> str:
    """Folded last name of "First Last", "Last, First" or "First von Last Jr."; "" when unknown."""
    raw = (name or "").strip()
    if not raw:
        return ""
    if raw.startswith("{") and raw.endswith("}") and raw.count("{") == 1:
        return _slug_word(raw)                      # {Google DeepMind}: a corporate name, one token
    text = latex_to_text(raw)
    if "," in text:
        return _slug_word(text.split(",", 1)[0])
    tokens = [t for t in text.split() if _slug_word(t)]
    while len(tokens) > 1 and _slug_word(tokens[-1]) in _NAME_SUFFIXES:
        tokens.pop()
    return _slug_word(tokens[-1]) if tokens else ""


def first_title_word(title: str) -> str:
    """First word of the title that isn't a stop word and has a letter ("DeepSeek-R1: ..." → "deepseek")."""
    words = re.split(r"[^a-z0-9]+", ascii_fold(latex_to_text(title or "")).lower())
    for w in words:
        if w and w not in _STOPWORDS and re.search(r"[a-z]", w):
            return w
    return ""


def _year_of(date: str | None) -> str:
    m = re.match(r"\s*(\d{4})", date or "")
    return m.group(1) if m else ""


def base_cite_key(authors: list[str], year: str | None, title: str) -> str:
    """The un-suffixed key for this metadata, e.g. ``vaswani2017attention``."""
    last = author_last_name(authors[0]) if authors else ""
    key = f"{last or 'anon'}{_year_of(year)}{first_title_word(title)}"
    return key[:MAX_KEY_LEN - 4]


def valid_key(key: str) -> bool:
    """True if `key` is usable as a BibTeX citation key (no whitespace or reserved characters)."""
    return bool(key) and _KEY_OK.fullmatch(key) is not None


def split_authors(value: str) -> list[str]:
    """Split a BibTeX author field on top-level " and " (braced groups such as {Barnes and Noble} kept)."""
    parts: list[str] = []
    depth = 0
    start = 0
    i = 0
    text = value or ""
    while i < len(text):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif depth == 0 and text[i:i + 5].lower() == " and " :
            parts.append(text[start:i])
            start = i + 5
            i += 5
            continue
        i += 1
    parts.append(text[start:])
    return [" ".join(p.split()) for p in parts if p.strip()]


def display_name(name: str) -> str:
    """A BibTeX name as "First Last" plain text ("Vaswani, Ashish" → "Ashish Vaswani")."""
    text = latex_to_text(name)
    if "," not in text:
        return text
    parts = [p.strip() for p in text.split(",")]
    last, rest = parts[0], [p for p in parts[1:] if p]
    if len(rest) == 2:            # "Last, Jr, First"
        return f"{rest[1]} {last} {rest[0]}".strip()
    return f"{' '.join(rest)} {last}".strip()


def bibtex_name(name: str) -> str:
    """A "First Last" name as BibTeX "Last, First" (particles kept with the last name)."""
    n = " ".join((name or "").split())
    if not n or "," in n:
        return n
    tokens = n.split()
    if len(tokens) == 1:
        return "{" + tokens[0] + "}"   # single-token / corporate name: protect it
    suffix = ""
    if len(tokens) > 2 and _slug_word(tokens[-1]) in _NAME_SUFFIXES:
        suffix = tokens.pop()
    i = len(tokens) - 1
    while i > 1 and tokens[i - 1].lower() in _NAME_PARTICLES:
        i -= 1
    first, last = " ".join(tokens[:i]), " ".join(tokens[i:])
    return f"{last}, {suffix}, {first}" if suffix else f"{last}, {first}"


def _escape_value(value: str) -> str:
    """Escape LaTeX specials (& % # _) that aren't escaped yet; drop braces if unbalanced."""
    v = re.sub(r"(?<!\\)([&%#_])", r"\\\1", value)
    depth = 0
    for ch in v:
        depth += {"{": 1, "}": -1}.get(ch, 0)
        if depth < 0:
            break
    if depth != 0:
        v = v.replace("{", "").replace("}", "")
    return v


def format_entry(entry_type: str, key: str, fields: Iterable[tuple[str, str]]) -> str:
    """Serialise an entry: ``@type{key,`` then aligned ``name = {value}`` lines (empty values skipped)."""
    items = [(k, " ".join(str(v).split())) for k, v in fields if v is not None and str(v).strip()]
    width = max((len(k) for k, _ in items), default=0)
    lines = [f"  {k.ljust(width)} = {{{v}}}" for k, v in items]
    return f"@{entry_type}{{{key},\n" + ",\n".join(lines) + "\n}"


# ------------------------------------------------------------------------------------------------
# Cite keys
# ------------------------------------------------------------------------------------------------
def _key_taken(c: sqlite3.Connection, key: str, paper_id: str) -> bool:
    """Is `key` used by another paper? Case-insensitive: biber treats case-only differences as clashes."""
    return c.execute(
        "SELECT 1 FROM papers WHERE lower(cite_key) = lower(?) AND id != ? LIMIT 1", (key, paper_id)
    ).fetchone() is not None


def _suffixes() -> Iterator[str]:
    yield ""
    yield from "bcdefghijklmnopqrstuvwxyz"
    n = 2
    while True:
        yield f"_{n}"
        n += 1


def _base_key_of(row: sqlite3.Row | dict[str, Any]) -> str:
    authors = row["authors"]
    if isinstance(authors, str):
        authors = db.loads(authors, []) or []
    return base_cite_key(authors, row["published_date"], row["title"])


def _assign_key(c: sqlite3.Connection, row: sqlite3.Row | dict[str, Any]) -> str:
    """Give the paper in `row` a fresh key (inside the caller's transaction) and return it."""
    base = _base_key_of(row)
    for suffix in _suffixes():
        key = base + suffix
        if not _key_taken(c, key, row["id"]):
            c.execute("UPDATE papers SET cite_key = ?, cite_key_source = 'auto' WHERE id = ?", (key, row["id"]))
            return key
    raise AssertionError("unreachable")  # pragma: no cover


def _generated_key(row: sqlite3.Row | dict[str, Any]) -> bool:
    """Is the paper's key one the app generated? Keys from before cite_key_source existed (NULL) count
    when they still have the generated form for the paper's metadata (base key + optional suffix)."""
    source = row["cite_key_source"]
    if source is not None:
        return bool(source == "auto")
    m = re.fullmatch(re.escape(_base_key_of(row)) + r"(?:[b-z]|_[0-9]+)?", row["cite_key"] or "")
    return m is not None


def ensure_cite_key(paper_id: str) -> str:
    """The paper's cite key, assigning one (stable from then on) if it has none. LookupError if unknown."""
    for attempt in range(3):
        try:
            with db.transaction() as c:
                row = c.execute(
                    "SELECT id, cite_key, authors, published_date, title FROM papers WHERE id = ?", (paper_id,)
                ).fetchone()
                if row is None:
                    raise LookupError(f"paper not found: {paper_id}")
                if row["cite_key"]:
                    return str(row["cite_key"])
                return _assign_key(c, row)
        except sqlite3.IntegrityError:  # a concurrent writer took the key between check and set
            if attempt == 2:
                raise
    raise AssertionError("unreachable")  # pragma: no cover


def claim_cite_key(
    paper_id: str, key: str, source: Literal["imported", "zotero"] = "imported", *, replace: bool = True,
) -> bool:
    """Give the paper the user's own key for it, so exported keys match the user's LaTeX.

    `source` 'imported' (a .bib import) only keys a paper that has no key yet. 'zotero' (a Zotero item's
    Better BibTeX / native key) also replaces a key the app generated or an earlier Zotero key, and
    rewrites the key of the stored entry; keys from an import or set by the user are kept, and so is any
    key when `replace` is False (the caller knows another Zotero item of the paper has the current key).
    A key another paper uses (case-insensitively) is never taken. Returns True when the paper ends up with
    exactly this key (including when it already had it), False otherwise (paper unknown, keyed by an
    import, the user or another Zotero item, key taken or not a valid BibTeX key).
    """
    key = (key or "").strip()
    if not valid_key(key):
        return False
    try:
        with db.transaction() as c:
            row = c.execute(
                "SELECT id, cite_key, cite_key_source, bibtex, authors, published_date, title FROM papers "
                "WHERE id = ?",
                (paper_id,),
            ).fetchone()
            if row is None:
                return False
            current = row["cite_key"]
            if current == key:
                return True
            replaceable = replace and (row["cite_key_source"] == "zotero" or _generated_key(row))
            if current and not (source == "zotero" and replaceable):
                return False
            if _key_taken(c, key, paper_id):
                return False
            updates: dict[str, Any] = {"cite_key": key, "cite_key_source": source}
            if current:
                updates["updated_at"] = db.now_iso()
                if row["bibtex"]:
                    updates["bibtex"] = rewrite_key(row["bibtex"], key)
            _update(c, paper_id, updates)
            return True
    except sqlite3.IntegrityError:
        return False


def set_cite_key(paper_id: str, key: str) -> str:
    """User edit of a paper's key: validates syntax and uniqueness, rewrites its stored entry.

    Raises LookupError (unknown paper), ValueError (invalid key) or CiteKeyConflict (used by another paper).
    """
    key = key.strip()
    if not valid_key(key):
        raise ValueError(f"{key!r} is not a valid BibTeX key (no spaces, commas, braces, quotes or %#~=\\)")
    try:
        with db.transaction() as c:
            row = c.execute("SELECT cite_key, bibtex FROM papers WHERE id = ?", (paper_id,)).fetchone()
            if row is None:
                raise LookupError(f"paper not found: {paper_id}")
            if row["cite_key"] == key:
                return key
            if _key_taken(c, key, paper_id):
                raise CiteKeyConflict(key)
            updates: dict[str, Any] = {"cite_key": key, "cite_key_source": "user", "updated_at": db.now_iso()}
            if row["bibtex"]:
                updates["bibtex"] = rewrite_key(row["bibtex"], key)
            _update(c, paper_id, updates)
            return key
    except sqlite3.IntegrityError as e:
        raise CiteKeyConflict(key) from e


def _update(c: sqlite3.Connection, paper_id: str, updates: dict[str, Any]) -> None:
    if updates:
        c.execute(
            f"UPDATE papers SET {', '.join(f'{k} = ?' for k in updates)} WHERE id = ?",
            (*updates.values(), paper_id),
        )


# ------------------------------------------------------------------------------------------------
# Parsing
# ------------------------------------------------------------------------------------------------
_BLOCK_START = re.compile(r"@\s*([A-Za-z][A-Za-z0-9_-]*)\s*([{(])")
_HEADER = re.compile(r"^(\s*@\s*[A-Za-z][A-Za-z0-9_-]*\s*[{(]\s*)([^,\s{}()]*)(\s*,)")
_NON_ENTRY = ("comment", "preamble", "string")


def _block_end(text: str, start: int, opener: str) -> int | None:
    """Index just past the delimiter closing the block whose body starts at `start` (None: unterminated).

    Brace-entries end at the matching '}' (BibTeX counts braces only); paren-entries end at the first
    ')' outside braces and quoted values.
    """
    depth = 0
    in_quote = False
    for k in range(start, len(text)):
        ch = text[k]
        if ch == "{":
            depth += 1
        elif ch == "}":
            if depth == 0:
                return k + 1 if opener == "{" else None
            depth -= 1
        elif opener == "(" and depth == 0:
            if ch == '"':
                in_quote = not in_quote
            elif ch == ")" and not in_quote:
                return k + 1
    return None


def find_blocks(text: str) -> list[tuple[str, int, int, bool]]:
    """Top-level ``@type{...}`` blocks in `text`: [(type lowercased, start, end, closed)].

    Text between blocks (implicit comments, or other pasted lines) is not part of any block; an
    unterminated block (closed=False) runs to the end of the text.
    """
    out: list[tuple[str, int, int, bool]] = []
    pos = 0
    while True:
        m = _BLOCK_START.search(text, pos)
        if m is None:
            break
        end = _block_end(text, m.end(), m.group(2))
        if end is None:
            out.append((m.group(1).lower(), m.start(), len(text), False))
            break
        out.append((m.group(1).lower(), m.start(), end, True))
        pos = end
    return out


def _new_parser() -> Any:
    from bibtexparser.bparser import BibTexParser

    p = BibTexParser(common_strings=True, ignore_nonstandard_types=False, homogenize_fields=True)
    p.expect_multiple_parse = True
    return p


def _macro_refs(raw: str) -> set[str]:
    """Bare identifiers used as field values in an entry (macro references such as ``jmlr``)."""
    refs: set[str] = set()
    depth = 0
    in_quote = False
    body_start = raw.find(",")
    i = body_start + 1 if body_start >= 0 else len(raw)
    while i < len(raw):
        ch = raw[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        elif ch == '"' and depth == 0:
            in_quote = not in_quote
        elif depth == 0 and not in_quote and (ch.isalpha() or ch == "_"):
            m = re.match(r"[A-Za-z_][\w:.-]*", raw[i:])
            assert m is not None
            word = m.group(0)
            if not re.match(r"\s*=", raw[i + len(word):]):
                refs.add(word.lower())
            i += len(word)
            continue
        i += 1
    return refs


def parse_bibtex(text: str) -> list[dict[str, Any]]:
    """Parse BibTeX text into entries, in file order.

    Each entry is bibtexparser's dict (``ENTRYTYPE`` lowercased, ``ID``, lowercased + homogenised field
    names, @string macros expanded, LaTeX left as-is) plus ``_raw`` (the entry's original text) and
    ``_text`` (what to store: ``_raw``, or a re-serialisation with values expanded when the entry uses
    @string macros defined elsewhere in the file). @string/@preamble/@comment blocks are honoured but not
    returned. An entry that fails to parse is returned as ``{_raw, _error, ENTRYTYPE, ID}`` (ID best effort).
    """
    from bibtexparser.bibdatabase import COMMON_STRINGS

    parser = _new_parser()
    entries: list[dict[str, Any]] = []
    text = text or ""
    for kind, start, end, closed in find_blocks(text):
        raw = text[start:end].strip()
        if not closed and kind not in _NON_ENTRY:
            entries.append({"_raw": raw, "_error": "could not parse BibTeX entry: unbalanced braces (the entry is "
                            "never closed)", "ENTRYTYPE": kind, "ID": _guess_key(raw)})
            continue
        if kind in _NON_ENTRY:
            try:
                parser.parse(raw)
            except Exception as e:  # noqa: BLE001 - a malformed macro must not sink the file
                log.debug("skipping malformed @%s block: %s", kind, e)
            continue
        before = len(parser.bib_database.entries)
        try:
            parser.parse(raw)
        except Exception as e:  # noqa: BLE001 - pyparsing raises a variety of exceptions
            entries.append({"_raw": raw, "_error": _parse_error_message(e), "ENTRYTYPE": kind, "ID": _guess_key(raw)})
            continue
        new = parser.bib_database.entries[before:]
        if not new:
            entries.append({"_raw": raw, "_error": "could not parse BibTeX entry", "ENTRYTYPE": kind,
                            "ID": _guess_key(raw)})
            continue
        entry = dict(new[0])
        entry["_raw"] = raw
        user_macros = {k.lower() for k in parser.bib_database.strings} - {k.lower() for k in COMMON_STRINGS}
        if _macro_refs(raw) & user_macros:
            # bibtexparser inserts fields in reverse order (so the first duplicate wins): undo that.
            fields = [(k, v) for k, v in entry.items() if not k.startswith("_") and k not in ("ENTRYTYPE", "ID")]
            entry["_text"] = format_entry(entry["ENTRYTYPE"], entry["ID"], reversed(fields))
        else:
            entry["_text"] = raw
        entries.append(entry)
    return entries


def _guess_key(raw: str) -> str:
    m = _HEADER.match(raw)
    return m.group(2) if m else ""


def _parse_error_message(e: Exception) -> str:
    msg = getattr(e, "msg", None) or str(e) or type(e).__name__
    return f"could not parse BibTeX entry: {msg}"


def rewrite_key(entry: str, key: str) -> str:
    """The entry text with its citation key replaced by `key` (ValueError if it has no entry header)."""
    text = entry.strip()
    m = _HEADER.match(text)
    if m is None:
        raise ValueError("not a BibTeX entry (expected '@type{key, ...')")
    return text[: m.end(1)].rstrip() + key + "," + text[m.end(3):]


def parse_single(text: str) -> dict[str, Any]:
    """The one entry in `text` (ValueError when there is none, several, or it doesn't parse)."""
    entries = parse_bibtex(text)
    if not entries:
        raise ValueError("no BibTeX entry found (expected '@type{key, field = {value}, ...}')")
    if len(entries) > 1:
        raise ValueError(f"expected one BibTeX entry, found {len(entries)}")
    if "_error" in entries[0]:
        raise ValueError(entries[0]["_error"])
    return entries[0]


def entry_field(entry: dict[str, Any], name: str) -> str:
    """A field's value as single-spaced text ('' when absent)."""
    v = entry.get(name)
    return " ".join(str(v).split()) if v else ""


def entry_doi(entry: dict[str, Any]) -> str | None:
    """The entry's DOI, lowercased, without a resolver prefix."""
    raw = entry_field(entry, "doi")
    if not raw:
        m = re.search(r"doi\.org/(10\.\S+)", entry_field(entry, "url"), re.I)
        raw = m.group(1) if m else ""
    raw = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", raw.strip(), flags=re.I)
    return raw.lower().rstrip(".") if raw.startswith("10.") else None


def publisher_doi(doi: str | None) -> str | None:
    """`doi` lowercased, or None for arXiv's own DOIs (10.48550/arXiv.*), which name no published version."""
    doi = (doi or "").strip().lower()
    return doi if doi.startswith("10.") and not doi.startswith("10.48550/") else None


def entry_venue(entry: dict[str, Any]) -> str | None:
    """Journal / booktitle when it names a real venue (not arXiv/CoRR)."""
    for f in ("journal", "booktitle", "journaltitle"):
        v = latex_to_text(entry_field(entry, f))
        if v and not re.search(r"\b(arxiv|corr)\b", v, re.I):
            return v
    return None


def entry_to_ref(entry: dict[str, Any]) -> tuple[Literal["arxiv", "doi", "none"], str | None]:
    """What an entry points at: ("arxiv", id) when eprint/arxiv/url/doi/journal/note name an arXiv paper,
    else ("doi", doi) when it has a DOI, else ("none", None)."""
    prefix = entry_field(entry, "archiveprefix").lower()
    eprint = entry_field(entry, "eprint")
    if eprint and prefix in ("", "arxiv"):
        aid = arxiv.normalize_arxiv_id(eprint)
        if aid:
            return "arxiv", aid
    for name in ("arxiv", "arxivid", "url", "doi", "journal", "note", "howpublished", "eprint"):
        aid = arxiv.normalize_arxiv_id(entry_field(entry, name))
        if aid:
            return "arxiv", aid
    doi = entry_doi(entry)
    if doi:
        return "doi", doi
    return "none", None


def _entry_date(entry: dict[str, Any]) -> str | None:
    """YYYY, YYYY-MM or YYYY-MM-DD from date / year (+ month)."""
    date = entry_field(entry, "date")
    m = re.match(r"(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", date)
    if m:
        return "-".join(g for g in m.groups() if g)
    year = _year_of(entry_field(entry, "year"))
    if not year:
        return None
    month_raw = entry_field(entry, "month").lower()
    month = _MONTHS.get(month_raw[:3]) if month_raw[:3] in _MONTHS else None
    if month is None and month_raw.isdigit() and 1 <= int(month_raw) <= 12:
        month = int(month_raw)
    return f"{year}-{month:02d}" if month else year


def entry_paper_fields(entry: dict[str, Any]) -> dict[str, Any]:
    """Paper metadata from an entry (for non-arXiv references): title, authors, date, venue, doi, url, abstract."""
    authors = [display_name(a) for a in split_authors(entry_field(entry, "author"))]
    doi = entry_doi(entry)
    url = entry_field(entry, "url") or (f"https://doi.org/{doi}" if doi else None)
    return {
        "title": latex_to_text(entry_field(entry, "title")) or entry.get("ID") or "Untitled",
        "authors": [a for a in authors if a and a.lower() != "others"],
        "published_date": _entry_date(entry),
        "venue": entry_venue(entry),
        "doi": doi,
        "url": url,
        "abstract": latex_to_text(entry_field(entry, "abstract")),
    }


# ------------------------------------------------------------------------------------------------
# Storage
# ------------------------------------------------------------------------------------------------
def store_entry(paper_id: str, entry: str, source: str) -> None:
    """Store `entry` as the paper's BibTeX with its key rewritten to the paper's cite key.

    Assigns a cite key first if the paper has none. Never replaces a user-edited entry (source 'user')
    unless `source` is 'user' itself. Fills the paper's empty doi/venue from the entry. Raises
    LookupError for an unknown paper and ValueError for text without exactly one parseable entry.
    """
    if source not in SOURCES:
        raise ValueError(f"invalid bibtex source {source!r}")
    parsed = parse_single(entry)
    with db.transaction() as c:
        row = c.execute(
            "SELECT id, cite_key, authors, published_date, title, bibtex_source, doi, venue "
            "FROM papers WHERE id = ?",
            (paper_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"paper not found: {paper_id}")
        if row["bibtex_source"] == "user" and source != "user":
            return
        key = row["cite_key"] or _assign_key(c, row)
        updates: dict[str, Any] = {
            "bibtex": rewrite_key(parsed["_text"], key), "bibtex_source": source, "updated_at": db.now_iso(),
        }
        if not row["doi"] and (doi := publisher_doi(entry_doi(parsed))):
            updates["doi"] = doi
        if not row["venue"] and (venue := entry_venue(parsed)):
            updates["venue"] = venue
        _update(c, paper_id, updates)


def _set_meta(paper_id: str, venue: str | None, doi: str | None) -> None:
    """Record a resolved venue / DOI (never blanks existing values)."""
    updates: dict[str, Any] = {}
    if venue:
        updates["venue"] = venue
    if doi:
        updates["doi"] = doi.lower()
    if updates:
        with db.transaction() as c:
            _update(c, paper_id, updates)


# ------------------------------------------------------------------------------------------------
# Generation from metadata
# ------------------------------------------------------------------------------------------------
def generate_entry(paper: dict[str, Any], key: str | None = None) -> str:
    """An entry built from the paper's metadata.

    arXiv papers without a known venue → ``@misc`` (title, author, year, eprint, archivePrefix,
    primaryClass, url); with a venue → ``@inproceedings`` (conference-like venue) or ``@article``;
    other papers → ``@misc`` with url/doi.
    """
    key = key or paper.get("cite_key") or base_cite_key(
        list(paper.get("authors") or []), paper.get("published_date"), paper.get("title") or "")
    authors = [a for a in (paper.get("authors") or []) if a]
    names = [bibtex_name(a) for a in authors[:MAX_GENERATED_AUTHORS]]
    if len(authors) > MAX_GENERATED_AUTHORS:
        names.append("others")
    aid = paper.get("arxiv_id")
    venue = re.sub(r"\s+(19|20)\d{2}$", "", (paper.get("venue") or "").strip()) or None
    year = _year_of(paper.get("published_date"))
    doi = paper.get("doi")
    url = arxiv.abs_url(aid) if aid else (paper.get("url") or (f"https://doi.org/{doi}" if doi else None))
    fields: list[tuple[str, str]] = [
        ("title", _escape_value(paper.get("title") or "")),
        ("author", " and ".join(names)),
    ]
    if venue and _CONFERENCE_HINT.search(venue):
        entry_type = "inproceedings"
        fields.append(("booktitle", _escape_value(venue)))
    elif venue:
        entry_type = "article"
        fields.append(("journal", _escape_value(venue)))
    else:
        entry_type = "misc"
    fields.append(("year", year))
    if aid:
        categories = paper.get("categories") or []
        fields += [("eprint", aid), ("archivePrefix", "arXiv"), ("primaryClass", categories[0] if categories else "")]
    if doi and not (aid and doi.lower().startswith("10.48550/")):
        fields.append(("doi", doi))
    fields.append(("url", url or ""))
    return format_entry(entry_type, key, fields)


# ------------------------------------------------------------------------------------------------
# HTTP (throttled, cached)
# ------------------------------------------------------------------------------------------------
_dblp_lock = threading.Lock()
_dblp_last = 0.0
_dblp_blocked_until = 0.0          # time.monotonic(); search API / .bib answered with a bot check
_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, Any]] = {}


def _cached(key: str) -> tuple[bool, Any]:
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.monotonic():
            return True, hit[1]
    return False, None


def _remember(key: str, value: Any) -> None:
    with _cache_lock:
        if len(_cache) >= CACHE_MAX:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[: CACHE_MAX // 4]:
                _cache.pop(k, None)
        _cache[key] = (time.monotonic() + CACHE_TTL_S, value)


def reset_state() -> None:
    """Forget caches and the DBLP bot-check cooldown (tests)."""
    global _dblp_blocked_until, _dblp_last
    with _cache_lock:
        _cache.clear()
    _dblp_blocked_until = 0.0
    _dblp_last = 0.0


def _dblp_api_blocked() -> bool:
    return time.monotonic() < _dblp_blocked_until


def _looks_like_bot_check(r: httpx.Response) -> bool:
    ctype = r.headers.get("content-type", "")
    return r.status_code == 202 or ("text/html" in ctype and "anubis" in r.text[:20000].lower())


def _dblp_get(url: str, params: dict[str, Any] | None = None, accept: str | None = None) -> httpx.Response:
    """GET a DBLP URL through the shared >= 1 s throttle. Raises DblpUnavailable on transport errors,
    429/5xx and bot checks (the latter also starts the search-API cooldown)."""
    global _dblp_last, _dblp_blocked_until
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    with _dblp_lock:
        wait = _dblp_last + DBLP_MIN_INTERVAL_S - time.monotonic()
        if wait > 0:
            _sleep(wait)
        try:
            r = httpx.get(url, params=params, headers=headers, timeout=TIMEOUT, follow_redirects=True)
        except httpx.TimeoutException as e:
            raise DblpUnavailable("DBLP timed out") from e
        except httpx.HTTPError as e:
            raise DblpUnavailable(f"could not reach DBLP ({type(e).__name__})") from e
        finally:
            _dblp_last = time.monotonic()
    if _looks_like_bot_check(r):
        if "sparql" not in url:
            _dblp_blocked_until = time.monotonic() + DBLP_BLOCK_COOLDOWN_S
        raise DblpUnavailable("DBLP answered with a browser check (bot protection)")
    if r.status_code == 429 or r.status_code >= 500:
        raise DblpUnavailable(f"DBLP returned HTTP {r.status_code}")
    return r


def _arxiv_bibtex(arxiv_id: str) -> str | None:
    """arXiv's own BibTeX for a paper (None if arXiv has none). Uses arxiv.py's 3 s throttle.

    Raises BibtexError when arXiv can't be reached.
    """
    hit, value = _cached(f"arxiv:{arxiv_id}")
    if hit:
        return value
    with arxiv._throttle:
        wait = arxiv._last_request_at + arxiv.MIN_INTERVAL_S - time.monotonic()
        if wait > 0:
            arxiv._sleep(wait)
        try:
            r = httpx.get(ARXIV_BIBTEX_URL.format(id=arxiv_id), headers={"User-Agent": arxiv.USER_AGENT},
                          timeout=TIMEOUT, follow_redirects=True)
        except httpx.HTTPError as e:
            raise BibtexError(f"could not reach arXiv ({type(e).__name__})") from e
        finally:
            arxiv._last_request_at = time.monotonic()
    if r.status_code == 404:
        _remember(f"arxiv:{arxiv_id}", None)
        return None
    if r.status_code != 200:
        raise BibtexError(f"arXiv BibTeX returned HTTP {r.status_code}")
    text = r.text.strip()
    if not text.startswith("@"):
        _remember(f"arxiv:{arxiv_id}", None)
        return None
    _remember(f"arxiv:{arxiv_id}", text)
    return text


# ------------------------------------------------------------------------------------------------
# DBLP
# ------------------------------------------------------------------------------------------------
@dataclass
class DblpHit:
    key: str                         # e.g. "conf/nips/VaswaniSPUJGKP17"
    title: str
    venue: str = ""
    year: str = ""
    type: str = ""                   # search API type ("Conference and Workshop Papers", ...) or bibtex type
    doi: str | None = None
    authors: list[str] = field(default_factory=list)

    @property
    def informal(self) -> bool:
        return self.venue.strip().lower() == "corr" or "informal" in self.type.lower() \
            or self.type.lower() in ("editorship", "proceedings")


@dataclass
class Resolved:
    entry: str
    source: Literal["dblp", "arxiv", "generated"]
    venue: str | None = None
    doi: str | None = None
    notes: list[str] = field(default_factory=list)
    dblp_unavailable: bool = False


def _as_list(v: Any) -> list[Any]:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _strip_dblp_name(name: str) -> str:
    return re.sub(r"\s+\d{4}$", "", " ".join(str(name).split()))   # "Wei Wang 0001" → "Wei Wang"


def dblp_search(title: str) -> list[DblpHit]:
    """DBLP publication search by title (top 5 hits). Raises DblpUnavailable."""
    q = " ".join(arxiv.normalize_title(title).split()[:30])
    hit, value = _cached(f"dblp-search:{q}")
    if hit:
        return value
    r = _dblp_get(DBLP_SEARCH_URL, {"q": q, "format": "json", "h": 5})
    if r.status_code != 200:
        raise DblpUnavailable(f"DBLP search returned HTTP {r.status_code}")
    try:
        hits_raw = ((r.json().get("result") or {}).get("hits") or {}).get("hit") or []
    except (ValueError, AttributeError) as e:
        raise DblpUnavailable("DBLP search returned invalid JSON") from e
    hits: list[DblpHit] = []
    for h in _as_list(hits_raw):
        info = (h or {}).get("info") or {}
        if not info.get("key") or not info.get("title"):
            continue
        authors = [_strip_dblp_name(a.get("text", "") if isinstance(a, dict) else a)
                   for a in _as_list((info.get("authors") or {}).get("author"))]
        venue = _as_list(info.get("venue"))
        hits.append(DblpHit(
            key=str(info["key"]), title=str(info["title"]), venue=str(venue[0]) if venue else "",
            year=str(info.get("year") or ""), type=str(info.get("type") or ""),
            doi=str(info["doi"]).lower() if info.get("doi") else None, authors=[a for a in authors if a],
        ))
    _remember(f"dblp-search:{q}", hits)
    return hits


def dblp_rec_bib(key: str) -> str:
    """DBLP's own BibTeX for a record key. Raises DblpUnavailable (incl. bot checks)."""
    hit, value = _cached(f"dblp-bib:{key}")
    if hit:
        return value
    r = _dblp_get(DBLP_REC_URL.format(key=key))
    text = r.text.strip() if r.status_code == 200 else ""
    if not text.startswith("@"):
        raise DblpUnavailable(f"DBLP has no BibTeX for {key} (HTTP {r.status_code})")
    _remember(f"dblp-bib:{key}", text)
    return text


_SPARQL_PREFIX = "PREFIX dblp: <https://dblp.org/rdf/schema#>\n"


def sparql(query: str) -> list[dict[str, str]]:
    """Run a query on DBLP's SPARQL endpoint; rows as {var: value}. Raises DblpUnavailable."""
    hit, value = _cached(f"sparql:{query}")
    if hit:
        return value
    r = _dblp_get(DBLP_SPARQL_URL, {"query": query}, accept="application/sparql-results+json")
    if r.status_code != 200:
        raise DblpUnavailable(f"DBLP SPARQL returned HTTP {r.status_code}")
    try:
        bindings = r.json()["results"]["bindings"]
    except (ValueError, KeyError, TypeError) as e:
        raise DblpUnavailable("DBLP SPARQL returned invalid JSON") from e
    rows = [{k: str(v.get("value", "")) for k, v in b.items()} for b in bindings if isinstance(b, dict)]
    _remember(f"sparql:{query}", rows)
    return rows


def _doi_iris(doi: str) -> str:
    forms = dict.fromkeys((doi, doi.upper(), doi.lower()))
    return " ".join(f"<https://doi.org/{_iri_safe(d)}>" for d in forms)


def _iri_safe(s: str) -> str:
    return re.sub(r"[<>\"{}|^`\\\s]", "", s)


def _sparql_literal(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _rec_key(iri: str) -> str:
    return iri.removeprefix("https://dblp.org/rec/")


def dblp_sparql_hits(paper: dict[str, Any]) -> list[DblpHit]:
    """Candidate DBLP records via SPARQL: for arXiv papers, the first author's records whose title shares
    the paper's longest title word (found through the CoRR record's arXiv DOI); else the record with the
    paper's DOI. Raises DblpUnavailable."""
    aid, doi = paper.get("arxiv_id"), paper.get("doi")
    if aid:
        words = sorted((w for w in arxiv.normalize_title(paper.get("title") or "").split() if len(w) >= 4),
                       key=len, reverse=True)
        word_filter = f"FILTER(CONTAINS(LCASE(STR(?title)), {_sparql_literal(words[0])}))" if words else ""
        query = _SPARQL_PREFIX + f"""SELECT DISTINCT ?pub ?title ?venue ?year ?type ?doi WHERE {{
  VALUES ?src_doi {{ {_doi_iris(f"10.48550/arXiv.{aid}")} }}
  ?src dblp:doi ?src_doi ; dblp:hasSignature ?sig .
  ?sig dblp:signatureOrdinal 1 ; dblp:signatureCreator ?author .
  ?pub dblp:authoredBy ?author ; dblp:title ?title .
  {word_filter}
  OPTIONAL {{ ?pub dblp:bibtexType ?type }}
  OPTIONAL {{ ?pub dblp:publishedIn ?venue }}
  OPTIONAL {{ ?pub dblp:yearOfPublication ?year }}
  OPTIONAL {{ ?pub dblp:doi ?doi }}
}} LIMIT 300"""
    elif doi:
        query = _SPARQL_PREFIX + f"""SELECT DISTINCT ?pub ?title ?venue ?year ?type ?doi WHERE {{
  VALUES ?doi {{ {_doi_iris(doi)} }}
  ?pub dblp:doi ?doi ; dblp:title ?title .
  OPTIONAL {{ ?pub dblp:bibtexType ?type }}
  OPTIONAL {{ ?pub dblp:publishedIn ?venue }}
  OPTIONAL {{ ?pub dblp:yearOfPublication ?year }}
}} LIMIT 10"""
    else:
        return []
    hits: dict[str, DblpHit] = {}
    for row in sparql(query):
        if not row.get("pub") or not row.get("title"):
            continue
        key = _rec_key(row["pub"])
        if key in hits:
            continue
        hits[key] = DblpHit(
            key=key, title=row["title"], venue=row.get("venue", ""), year=row.get("year", ""),
            type=row.get("type", "").rsplit("#", 1)[-1],
            doi=row["doi"].removeprefix("https://doi.org/").lower() if row.get("doi") else None,
        )
    return list(hits.values())


def dblp_sparql_entry(key: str) -> tuple[str, list[str]]:
    """A DBLP-style BibTeX entry for a record built from SPARQL data, plus its author list."""
    iri = f"<https://dblp.org/rec/{_iri_safe(key)}>"
    rows = sparql(_SPARQL_PREFIX + f"""SELECT ?title ?type ?venue ?year ?pages ?doi ?ee ?journal ?volume ?number
       ?booktitle ?ord ?name WHERE {{
  {iri} dblp:title ?title .
  OPTIONAL {{ {iri} dblp:bibtexType ?type }}
  OPTIONAL {{ {iri} dblp:publishedIn ?venue }}
  OPTIONAL {{ {iri} dblp:yearOfPublication ?year }}
  OPTIONAL {{ {iri} dblp:pagination ?pages }}
  OPTIONAL {{ {iri} dblp:doi ?doi }}
  OPTIONAL {{ {iri} dblp:primaryDocumentPage ?ee }}
  OPTIONAL {{ {iri} dblp:publishedInJournal ?journal }}
  OPTIONAL {{ {iri} dblp:publishedInJournalVolume ?volume }}
  OPTIONAL {{ {iri} dblp:publishedInJournalVolumeIssue ?number }}
  OPTIONAL {{ {iri} dblp:publishedAsPartOf ?parent . ?parent dblp:title ?booktitle }}
  OPTIONAL {{ {iri} dblp:hasSignature ?sig . ?sig dblp:signatureOrdinal ?ord ; dblp:signatureDblpName ?name }}
}} LIMIT 2000""")
    if not rows:
        raise DblpUnavailable(f"DBLP SPARQL has no record {key}")
    first = rows[0]
    by_ord: dict[int, str] = {}
    for r in rows:
        if r.get("ord", "").isdigit() and r.get("name"):
            by_ord.setdefault(int(r["ord"]), _strip_dblp_name(r["name"]))
    authors = [by_ord[o] for o in sorted(by_ord)]
    btype = first.get("type", "").rsplit("#", 1)[-1].lower() or "misc"
    doi = first.get("doi", "").removeprefix("https://doi.org/")
    fields: list[tuple[str, str]] = [
        ("author", " and ".join(authors)),
        ("title", _escape_value(first["title"].rstrip("."))),
    ]
    if btype == "article":
        fields += [("journal", first.get("journal") or first.get("venue", "")), ("volume", first.get("volume", "")),
                   ("number", first.get("number", ""))]
    elif btype == "inproceedings":
        fields.append(("booktitle", _escape_value(first.get("booktitle") or first.get("venue", ""))))
    fields += [
        ("pages", first.get("pages", "").replace("-", "--")),
        ("year", first.get("year", "")),
        ("url", first.get("ee", "")),
        ("doi", doi),
        ("biburl", DBLP_REC_URL.format(key=key)),
        ("bibsource", "dblp computer science bibliography, https://dblp.org"),
    ]
    return format_entry(btype, f"DBLP:{key}", fields), authors


def _short_venue(hit: DblpHit) -> str | None:
    v = re.sub(r"\s*\([^)]*\)\s*$", "", hit.venue or "").strip()
    v = _VENUE_ALIASES.get(v, v)
    if not v:
        return None
    return f"{v} {hit.year}".strip()


def best_dblp_hit(paper: dict[str, Any], hits: list[DblpHit]) -> DblpHit | None:
    """The closest published (non-CoRR) record: title ratio >= 0.9 and, when both sides list authors,
    the paper's first author among the record's authors."""
    title = paper.get("title") or ""
    first = author_last_name((paper.get("authors") or [""])[0])
    best: tuple[float, DblpHit] | None = None
    for h in hits:
        if h.informal:
            continue
        score = arxiv.title_similarity(title, h.title)
        if score < TITLE_MATCH_THRESHOLD:
            continue
        if first and h.authors and first not in {author_last_name(a) for a in h.authors}:
            continue
        if best is None or score > best[0]:
            best = (score, h)
    return best[1] if best else None


def _dblp_entry(match: DblpHit, via_sparql: bool) -> tuple[str, list[str] | None]:
    """(entry, authors): DBLP's own .bib when the search API is usable, else one built from SPARQL
    (then with the record's authors). Raises DblpUnavailable."""
    entry: str | None = None
    authors: list[str] | None = None
    if not via_sparql and not _dblp_api_blocked():
        try:
            entry = dblp_rec_bib(match.key)
        except DblpUnavailable as e:
            log.info("DBLP .bib for %s unavailable (%s); building it from SPARQL", match.key, e)
    if entry is None:
        entry, authors = dblp_sparql_entry(match.key)
    try:
        parse_single(entry)
    except ValueError as e:
        raise DblpUnavailable(f"DBLP returned an unparsable entry for {match.key}: {e}") from e
    return entry, authors


def _dblp_resolved(match: DblpHit, entry: str, how: str = "") -> Resolved:
    return Resolved(entry=entry, source="dblp", venue=_short_venue(match), doi=match.doi,
                    notes=[f"DBLP: {match.key} ({_short_venue(match) or match.venue}){how}"])


def resolve_dblp_doi(doi: str) -> Resolved | None:
    """The published DBLP record carrying exactly this DOI (titles often change on publication, so a DOI
    match needs no title check), or None. Raises DblpUnavailable."""
    doi = publisher_doi(doi) or ""
    if not doi:
        return None
    match = next((h for h in dblp_sparql_hits({"doi": doi}) if not h.informal), None)
    if match is None:
        return None
    entry, _ = _dblp_entry(match, via_sparql=True)
    return _dblp_resolved(match, entry, f", matched by DOI {doi}")


def resolve_dblp(paper: dict[str, Any]) -> Resolved | None:
    """The published version's entry from DBLP, or None when DBLP has no matching published record.

    A publisher DOI on the paper is looked up first; otherwise records are matched by title and first
    author. Raises DblpUnavailable when DBLP can't be queried (neither the search API nor SPARQL).
    """
    doi = publisher_doi(paper.get("doi"))
    if doi and (res := resolve_dblp_doi(doi)) is not None:
        return res
    hits: list[DblpHit] | None = None
    if not _dblp_api_blocked():
        try:
            hits = dblp_search(paper.get("title") or "")
        except DblpUnavailable as e:
            if not _dblp_api_blocked():
                raise
            log.info("DBLP search API unavailable (%s); using DBLP SPARQL", e)
    via_sparql = hits is None
    if hits is None:
        hits = dblp_sparql_hits(paper) if paper.get("arxiv_id") or not doi else []   # the DOI was just checked
    match = best_dblp_hit(paper, hits)
    if match is None:
        return None
    entry, authors = _dblp_entry(match, via_sparql)
    if authors is not None and not match.authors:
        match.authors = authors
        if best_dblp_hit(paper, [match]) is None:   # the first author doesn't match after all
            return None
    return _dblp_resolved(match, entry)


# ------------------------------------------------------------------------------------------------
# Resolution chain
# ------------------------------------------------------------------------------------------------
def resolve_entry(paper: dict[str, Any], *, use_dblp: bool = True) -> Resolved:
    """Best entry for a paper: DBLP published version → arXiv's entry → generated from metadata.

    Never raises for network problems (they become notes); the entry's key is the paper's cite key
    or the generated base key (store_entry rewrites it anyway).
    """
    notes: list[str] = []
    dblp_down = False
    if use_dblp and (paper.get("title") or "").strip():
        try:
            res = resolve_dblp(paper)
        except DblpUnavailable as e:
            dblp_down = True
            notes.append(f"DBLP unavailable: {e}")
        else:
            if res is not None:
                return res
            notes.append("DBLP: no published (non-CoRR) version matches the title")
    aid = paper.get("arxiv_id")
    if aid:
        try:
            text = _arxiv_bibtex(aid)
        except BibtexError as e:
            notes.append(f"arXiv BibTeX unavailable: {e}")
        else:
            if text:
                try:
                    parsed = parse_single(text)
                except ValueError as e:
                    notes.append(f"arXiv returned an unparsable entry: {e}")
                else:
                    doi = publisher_doi(entry_doi(parsed))
                    if doi and use_dblp and not dblp_down and doi != publisher_doi(paper.get("doi")):
                        try:   # the authors recorded the published version's DOI on arXiv
                            res = resolve_dblp_doi(doi)
                        except DblpUnavailable as e:
                            dblp_down = True
                            notes.append(f"DBLP unavailable: {e}")
                        else:
                            if res is not None:
                                res.notes = notes + res.notes
                                return res
                    return Resolved(entry=text, source="arxiv", doi=doi, notes=notes, dblp_unavailable=dblp_down)
            else:
                notes.append(f"arXiv has no BibTeX for {aid}")
    return Resolved(entry=generate_entry(paper), source="generated", notes=notes, dblp_unavailable=dblp_down)


# ------------------------------------------------------------------------------------------------
# Paper-level API (routes)
# ------------------------------------------------------------------------------------------------
def _paper(paper_id: str) -> dict[str, Any]:
    from . import papers

    row = papers.get_paper(paper_id)
    if row is None:
        raise LookupError(f"paper not found: {paper_id}")
    return row


def _to_model(row: dict[str, Any]) -> PaperBibtex:
    return PaperBibtex(paper_id=row["id"], cite_key=row["cite_key"], bibtex=row["bibtex"],
                       source=row["bibtex_source"] or "generated", venue=row["venue"], doi=row["doi"])


def get_paper_bibtex(paper_id: str) -> PaperBibtex:
    """The paper's key and entry; a missing key is assigned and a missing entry generated (and stored)."""
    key = ensure_cite_key(paper_id)
    row = _paper(paper_id)
    if not row["bibtex"]:
        store_entry(paper_id, generate_entry(row, key), "generated")
        row = _paper(paper_id)
    return _to_model(row)


def update_paper_bibtex(paper_id: str, req: PaperBibtexUpdate) -> PaperBibtex:
    """User edit: new cite key and/or a full entry (stored as source 'user', key rewritten).

    Raises LookupError, ValueError (unparsable entry / invalid key) or CiteKeyConflict.
    """
    _paper(paper_id)
    entry = parse_single(req.bibtex) if req.bibtex is not None else None   # validate before changing anything
    if req.cite_key is not None:
        set_cite_key(paper_id, req.cite_key)
    if entry is not None:
        store_entry(paper_id, entry["_text"], "user")
    return get_paper_bibtex(paper_id)


def refresh_paper_bibtex(paper_id: str) -> PaperBibtex:
    """Re-resolve the entry via DBLP / arXiv (synchronous, a few seconds). User-edited entries are kept;
    a generated result never replaces an entry from a better source."""
    row = _paper(paper_id)
    ensure_cite_key(paper_id)
    if row["bibtex_source"] == "user":
        return get_paper_bibtex(paper_id)
    res = resolve_entry(row)
    for note in res.notes:
        log.info("bibtex refresh %s: %s", paper_id, note)
    if res.source != "generated" or row["bibtex_source"] in (None, "generated"):
        store_entry(paper_id, res.entry, res.source)
        _set_meta(paper_id, res.venue, res.doi)
    _note_attempt([paper_id] if res.source == "generated" else [], done=[paper_id])
    return get_paper_bibtex(paper_id)


# ------------------------------------------------------------------------------------------------
# Export
# ------------------------------------------------------------------------------------------------
def export_bib(paper_ids: list[str], header: str) -> str:
    """A .bib file for these papers: ``@comment{header}`` then entries sorted by cite key.

    Missing keys are assigned; missing entries are generated from metadata on the fly (stored as
    'generated') and queued for ``bibtex_fill``. Stored entries are emitted verbatim (key = cite key).
    """
    from . import papers

    entries: list[tuple[str, str]] = []
    generated: list[str] = []
    for pid in dict.fromkeys(paper_ids):
        try:
            key = ensure_cite_key(pid)
        except LookupError:
            continue
        row = papers.get_paper(pid)
        if row is None:
            continue
        text = row["bibtex"]
        if not text:
            text = generate_entry(row, key)
            store_entry(pid, text, "generated")
            generated.append(pid)
        try:
            text = rewrite_key(text, key)
        except ValueError:
            log.warning("stored BibTeX of %s has no entry header; regenerating it", pid)
            text = generate_entry(row, key)
        entries.append((key, text.strip()))
    if generated:
        submit_fill(generated)
    entries.sort(key=lambda e: (e[0].lower(), e[0]))
    safe_header = " ".join(header.replace("{", "(").replace("}", ")").split())
    body = "\n\n".join(t for _, t in entries)
    return f"@comment{{{safe_header}}}\n\n" + (body + "\n" if body else "")


# ------------------------------------------------------------------------------------------------
# Job: bibtex_fill
# ------------------------------------------------------------------------------------------------
def submit_fill(paper_ids: list[str] | None = None, *, trigger: str = "chain") -> int | None:
    """Queue 'bibtex_fill' (for these papers, or every project paper). Never raises."""
    try:
        args = {"paper_ids": sorted(set(paper_ids))} if paper_ids else {}
        return jobs.submit("bibtex_fill", args, trigger=trigger)
    except Exception as e:  # noqa: BLE001 - resolution is best effort; export/UI must not fail
        log.warning("could not submit bibtex_fill: %s", e)
        return None


def _attempts() -> dict[str, str]:
    v = db.get_kv(FILL_ATTEMPTS_KEY, {})
    return v if isinstance(v, dict) else {}


def _note_attempt(generated: list[str], done: list[str]) -> None:
    """Remember papers that only got a generated entry (retried after FILL_RETRY_DAYS)."""
    att = _attempts()
    cutoff = time.time() - FILL_RETRY_DAYS * 86400
    att = {k: v for k, v in att.items() if (db.parse_iso(v) or db.parse_iso("1970-01-01T00:00:00Z")).timestamp() > cutoff}
    for pid in done:
        att.pop(pid, None)
    now = db.now_iso()
    for pid in generated:
        att[pid] = now
    db.set_kv(FILL_ATTEMPTS_KEY, att)


def fill_candidates(paper_ids: list[str] | None = None, *, force: bool = False) -> list[str]:
    """Papers needing an entry: project papers (or the given ones) without BibTeX or with only a
    generated one (not retried within FILL_RETRY_DAYS). force=True: also re-resolve dblp/arxiv entries."""
    sources = ("generated", "dblp", "arxiv") if force else ("generated",)
    cond = f"(p.bibtex IS NULL OR p.bibtex_source IS NULL OR p.bibtex_source IN ({','.join('?' * len(sources))}))"
    c = db.conn()
    if paper_ids:
        ids = list(dict.fromkeys(paper_ids))
        rows = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows += c.execute(
                f"SELECT p.id, p.bibtex_source FROM papers p WHERE p.id IN ({','.join('?' * len(chunk))}) AND {cond}",
                (*chunk, *sources),
            ).fetchall()
    else:
        rows = c.execute(
            f"SELECT DISTINCT p.id, p.bibtex_source, max(pp.added_at) AS added FROM papers p "
            f"JOIN project_papers pp ON pp.paper_id = p.id WHERE {cond} GROUP BY p.id ORDER BY added DESC, p.id",
            sources,
        ).fetchall()
    if force:
        return [r["id"] for r in rows]
    att = _attempts()
    cutoff = time.time() - FILL_RETRY_DAYS * 86400
    out = []
    for r in rows:
        tried = db.parse_iso(att.get(r["id"]))
        if r["bibtex_source"] == "generated" and tried is not None and tried.timestamp() > cutoff:
            continue
        out.append(r["id"])
    return out


@jobs.job("bibtex_fill", "Resolve BibTeX entries for project papers (DBLP published version, else arXiv)")
def run_fill(ctx: jobs.JobContext) -> dict[str, Any]:
    from . import papers

    ids = ctx.args.get("paper_ids") or None
    force = bool(ctx.args.get("force"))
    todo = fill_candidates(ids, force=force)
    counts = {"dblp": 0, "arxiv": 0, "generated": 0, "skipped": 0, "failed": 0}
    if not todo:
        ctx.progress("every project paper already has a BibTeX entry")
        return {**counts, "papers": 0}
    ctx.progress(f"resolving BibTeX for {len(todo)} papers (DBLP first, then arXiv)")
    use_dblp = True
    dblp_failures = 0
    generated: list[str] = []
    done: list[str] = []
    for n, pid in enumerate(todo, start=1):
        row = papers.get_paper(pid)
        if row is None or row["bibtex_source"] == "user":
            counts["skipped"] += 1
            continue
        ctx.progress(f"resolving {n}/{len(todo)}: {(row['title'] or pid)[:90]}")
        try:
            ensure_cite_key(pid)
            res = resolve_entry(row, use_dblp=use_dblp)
            if res.source == "generated" and row["bibtex_source"] not in (None, "generated"):
                counts["skipped"] += 1
                continue
            store_entry(pid, res.entry, res.source)
            _set_meta(pid, res.venue, res.doi)
        except Exception as e:  # noqa: BLE001 - one bad paper must not stop the run
            counts["failed"] += 1
            ctx.log(f"{pid}: failed: {type(e).__name__}: {e}")
            continue
        counts[res.source] += 1
        (generated if res.source == "generated" else done).append(pid)
        for note in res.notes:
            ctx.log(f"{pid}: {note}")
        if res.dblp_unavailable:
            dblp_failures += 1
            if use_dblp and dblp_failures >= 2:
                use_dblp = False
                ctx.log("DBLP is unavailable; using arXiv entries for the rest of this run")
        else:
            dblp_failures = 0
    _note_attempt(generated, done)
    ctx.progress(f"done: {counts['dblp']} from DBLP, {counts['arxiv']} from arXiv, {counts['generated']} generated"
                 + (f", {counts['failed']} failed" if counts["failed"] else ""))
    return {**counts, "papers": len(todo)}
