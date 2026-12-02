"""
utils.py — Helper functions for prospect deduplication.

Optional speed-ups / accuracy boosts (used automatically when installed):
  * rapidfuzz    — much faster fuzzy matching than difflib
  * phonenumbers — proper international phone parsing (use --default-country)
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Iterator, Sequence

try:  # pragma: no cover - import guard
    from rapidfuzz import fuzz as _rf_fuzz
    from rapidfuzz import process as _rf_process

    HAVE_RAPIDFUZZ = True
except ImportError:  # pragma: no cover
    _rf_fuzz = _rf_process = None
    HAVE_RAPIDFUZZ = False

try:  # pragma: no cover - import guard
    import phonenumbers as _pn

    HAVE_PHONENUMBERS = True
except ImportError:  # pragma: no cover
    _pn = None
    HAVE_PHONENUMBERS = False


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Values that should be treated as "empty" when they appear in a cell.
BLANK_TOKENS = frozenset({"", "nan", "none", "null", "n/a", "#n/a"})

# Personal / free mail providers: a shared domain here says nothing about
# the company, so the DOMAIN pass skips them.
FREE_EMAIL_DOMAINS = frozenset(
    {
        "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.co.in",
        "ymail.com", "outlook.com", "hotmail.com", "hotmail.co.uk", "live.com",
        "msn.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me",
        "protonmail.com", "gmx.com", "gmx.de", "mail.com", "zoho.com",
        "yandex.com", "yandex.ru", "qq.com", "163.com", "126.com",
        "rediffmail.com", "web.de", "fastmail.com", "tutanota.com",
    }
)

# Legal-form words stripped from the END of a company name only, so
# "Acme Ltd" == "Acme Inc" but "Co-op Bank" keeps its "co".
_COMPANY_SUFFIXES = frozenset(
    {
        "inc", "incorporated", "llc", "llp", "lp", "ltd", "limited", "corp",
        "corporation", "co", "company", "plc", "gmbh", "ag", "sa", "sas", "bv",
        "nv", "pty", "pvt", "srl", "spa", "oy", "ab", "as", "kk",
    }
)

_EMAIL_RE = re.compile(r"^([^@\s]+)@([^@\s]+\.[^@\s]+)$")
_NON_WORD = re.compile(r"[^\w\s]")
_WS = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Basic cleaning
# ---------------------------------------------------------------------------

def is_blank(value) -> bool:
    """True for None, NaN, empty strings and placeholders like 'N/A'."""
    if value is None:
        return True
    if isinstance(value, float) and value != value:  # NaN
        return True
    return str(value).strip().lower() in BLANK_TOKENS


def normalize_email(email) -> str:
    """
    Return a canonical email for exact matching, or "" if invalid/blank.

    * lower-cased and trimmed
    * "+tag" removed from the local part   (jane+news@acme.com -> jane@acme.com)
    * dots removed for Gmail addresses     (j.ane@gmail.com    -> jane@gmail.com)
    """
    if is_blank(email):
        return ""
    email = str(email).strip().lower()
    if email.startswith("mailto:"):
        email = email[7:]
    m = _EMAIL_RE.match(email)
    if not m:
        return ""
    local, domain = m.groups()
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local = local.replace(".", "")
        domain = "gmail.com"
    if not local:
        return ""
    return f"{local}@{domain}"


def extract_domain(email) -> str:
    """Return the lowercase domain of an email address, or "" if invalid."""
    norm = normalize_email(email)
    return norm.partition("@")[2] if norm else ""


def normalize_phone(phone, default_region: str | None = None) -> str:
    """
    Return a comparable phone key, or "" if missing/too short.

    With `phonenumbers` installed AND a default_region (e.g. "KE", "US"),
    numbers are parsed properly and returned in E.164 form, so
    "0712 345 678" and "+254 712 345678" give the same key.

    Otherwise falls back to the original behaviour: digits only, last 10.
    (Pick one mode per run so all keys are comparable.)
    """
    if is_blank(phone):
        return ""
    raw = str(phone).strip()
    # Drop common extension markers: "555-1234 ext 22", "x22"
    raw = re.split(r"(?i)\s*(?:ext\.?|extension|x|#)\s*\d+\s*$", raw)[0]

    if HAVE_PHONENUMBERS and default_region:
        try:
            num = _pn.parse(raw, default_region.upper())
            if _pn.is_possible_number(num):
                return _pn.format_number(num, _pn.PhoneNumberFormat.E164)
        except _pn.NumberParseException:
            pass  # fall through to digit-based key

    digits = re.sub(r"\D", "", raw)
    if len(digits) < 7:
        return ""
    return digits[-10:]


def clean_company(name) -> str:
    """Lowercase, drop punctuation and trailing legal suffixes."""
    if is_blank(name):
        return ""
    n = str(name).lower().replace("&", " and ")
    n = _NON_WORD.sub(" ", n)
    tokens = n.split()
    if tokens and tokens[0] == "the":
        tokens = tokens[1:]
    stripped = list(tokens)
    while stripped and stripped[-1] in _COMPANY_SUFFIXES:
        stripped.pop()
    # A company literally called "Limited" keeps its name.
    return " ".join(stripped or tokens)


def clean_person(name) -> str:
    """Lowercase person name with punctuation removed."""
    if is_blank(name):
        return ""
    return _WS.sub(" ", _NON_WORD.sub(" ", str(name).lower())).strip()


# ---------------------------------------------------------------------------
# Similarity
# ---------------------------------------------------------------------------

def similarity(a: str, b: str) -> float:
    """Similarity in [0, 1] between two already-cleaned strings."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if HAVE_RAPIDFUZZ:
        return _rf_fuzz.ratio(a, b) / 100.0
    return SequenceMatcher(None, a, b).ratio()


def fuzzy_name_match(name_a: str, name_b: str, threshold: float = 0.85) -> bool:
    """
    Backwards-compatible helper: True if two company names are similar
    enough (after suffix/punctuation cleaning) to be the same entity.
    """
    a, b = clean_company(name_a), clean_company(name_b)
    return similarity(a, b) >= threshold


def person_names_compatible(a: str, b: str, threshold: float = 0.85) -> bool:
    """
    Could two (cleaned) person names belong to the same person?

    * Either missing        -> True (no evidence they differ)
    * Fuzzy score >= threshold -> True
    * Same last name and same first initial ("J Smith" vs "John Smith") -> True
    """
    if not a or not b:
        return True
    if similarity(a, b) >= threshold:
        return True
    ta, tb = a.split(), b.split()
    if len(ta) >= 2 and len(tb) >= 2:
        return ta[-1] == tb[-1] and ta[0][0] == tb[0][0]
    return False


def iter_similar_pairs(
    names: Sequence[str], min_score: float, chunk: int = 2000
) -> Iterator[tuple[int, int, float]]:
    """
    Yield (i, j, score) for every pair i < j with similarity >= min_score.

    Uses rapidfuzz's vectorised cdist in row chunks (fast, bounded memory);
    falls back to a pure-Python double loop.
    """
    n = len(names)
    if n < 2:
        return
    if HAVE_RAPIDFUZZ:
        cutoff = int(min_score * 100)
        for start in range(0, n, chunk):
            block = names[start : start + chunk]
            mat = _rf_process.cdist(
                block, names, scorer=_rf_fuzz.ratio, score_cutoff=cutoff, workers=-1
            )
            rows, cols = (mat >= cutoff).nonzero()
            for r, c in zip(rows.tolist(), cols.tolist()):
                i = start + r
                if c > i:
                    yield i, c, float(mat[r, c]) / 100.0
        return
    for i in range(n):
        for j in range(i + 1, n):
            s = similarity(names[i], names[j])
            if s >= min_score:
                yield i, j, s
