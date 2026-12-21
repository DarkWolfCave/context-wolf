"""
Reference extraction - the identifiers an entry talks about.

Two entries are "about the same thing" when they share a rare identifier:
an explicit ContextWolf reference ("now #21", "TODO #12", "note #7"), a
commit hash, an issue number, or a short code that mixes letters and digits
("R7", "CVE-2026-1234", "v5.3.1", "ticket 3311"). Nothing here knows about a
particular user's naming: rarity is measured against the user's own data
(see FreshnessManager), so a code only counts when it is actually distinctive
in that database.

The extractor is pure (no DB access) so it can run in the save path, in the
lazy backfill and in tests alike.

Canonical ref strings (stored in ``action_refs.ref``):

    now:21       explicit Now item reference      ("now #21", "now:21")
    todo:12       explicit TODO reference          ("TODO #12", "todo:12")
    note:7        explicit note reference          ("note #7", "Notiz #7")
    action:15     explicit entry reference         ("action #15", "entry #15")
    cm:56        ContextWolf id, kind unknown     ("CM #56")
    num:23        bare hash-number                 ("#23")
    issue:23      issue / pull request number      ("issue #23", "fixes #23")
    hash:3f8690f  git commit hash (first 7 chars)
    code:r7       letter+digit code, lower-cased
    ver:2025.12.4 version number starting with a digit ("2025.12.4",
                  "10.3_p1-r1", "0.8.7-pg18"); dates and IP addresses excluded
    n:3311        standalone number with 4+ digits (not a year)
"""

import re
from typing import Iterable, List, Set, Tuple

# Bump whenever extraction rules change: stored indexes are rebuilt
# automatically (FreshnessManager.sync_refs) so old entries get the new kinds.
EXTRACTOR_VERSION = "2"

# Upper bound per entry - very long entries (dossiers, pasted logs) would
# otherwise flood the index with incidental tokens.
MAX_REFS_PER_ENTRY = 60

# Kinds that point at one global ContextWolf object. They are unambiguous
# across projects, so a shared one links entries regardless of project.
GLOBAL_KINDS = ("now", "todo", "note", "action", "cm", "hash")

# Kinds whose meaning depends on the project (issue #23 exists in every
# repository; a bare "#23" is ambiguous) - only linked within a project.
PROJECT_KINDS = ("num", "issue")

# Kinds whose weight depends on how rare they are in the user's data.
RARITY_KINDS = ("code", "ver", "n")

_KIND_WORDS = {
    "now": "now",
    "todo": "todo",
    "todos": "todo",
    "note": "note",
    "notes": "note",
    "notiz": "note",
    "action": "action",
    "entry": "action",
    "eintrag": "action",
    "cm": "cm",
}

# "now #21", "TODO 12", "note:7", "Notiz #7", "CM #56", "now#21"
_PREFIXED_RE = re.compile(
    r"(?<![\w])(now|todos?|notes?|notiz|action|entry|eintrag|cm)\s*(?:[#:]\s*|\s+#?)(\d{1,9})\b",
    re.IGNORECASE,
)
# "issue #23", "fixes #23", "closes #4", "PR #19", "pull request #7"
_ISSUE_RE = re.compile(
    r"(?<![\w])(?:issues?|fix(?:es|ed)?|close[sd]?|resolve[sd]?|pr|pull request|merge request|mr)\s*#(\d{1,7})\b",
    re.IGNORECASE,
)
_BARE_NUM_RE = re.compile(r"(?<![\w#&/])#(\d{1,9})\b")
# 7-40 hex chars with at least one digit and one letter; not part of a longer token
_HASH_RE = re.compile(r"(?<![\w-])([0-9a-f]{7,40})(?![\w-])")
# letter-first token that contains at least one digit: R7, v5.3.1, CVE-2026-1, pg18
_CODE_RE = re.compile(r"(?<![\w.#-])([A-Za-z][A-Za-z0-9]*(?:[._-][A-Za-z0-9]+)*)(?![\w-])")
# digit-first version: x.y.z(.w) or x.y with a suffix (_p1, -r1, -pg18, +build)
_VER_RE = re.compile(
    r"(?<![\w.#/:-])(\d{1,5}(?:\.\d{1,5}){1,3}(?:[-_+][0-9A-Za-z]+(?:[._-][0-9A-Za-z]+)*)?)(?![\w-]|\.\d)"
)
_DATE_LIKE_RE = re.compile(r"^\d{1,2}\.\d{1,2}\.(?:\d{2}|\d{4})?$")
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
# standalone 4+ digit number, not glued to dates, times, versions, IPs, paths
_NUM_RE = re.compile(r"(?<![\w.:/,#-])(\d{4,9})(?![\w.:/,-]?\d)(?![\w])")

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def _is_date(value: str) -> bool:
    """dd.mm. / dd.mm.yy / dd.mm.yyyy with a plausible day and month."""
    if not _DATE_LIKE_RE.match(value):
        return False
    day, month = (int(x) for x in value.split(".")[:2])
    return 1 <= day <= 31 and 1 <= month <= 12


def _is_year(value: str) -> bool:
    return len(value) == 4 and value[:2] in ("19", "20")


def _code_ok(token: str) -> bool:
    if not any(c.isdigit() for c in token):
        return False
    if len(token) < 2 or len(token) > 32:
        return False
    # pure hex of hash length is handled by _HASH_RE
    if _HASH_RE.fullmatch(token.lower()) and len(token) >= 7:
        return False
    return True


def extract_refs(text: str) -> List[Tuple[str, str]]:
    """Return ``[(kind, canonical_ref), ...]`` found in ``text`` (deduplicated, ordered).

    Explicit references come first so the per-entry cap never drops them in
    favour of incidental codes.
    """
    if not text:
        return []

    # URLs carry hashes and codes that are noise (query strings, CDN paths)
    cleaned = _URL_RE.sub(" ", text)

    found: List[Tuple[str, str]] = []
    seen: Set[str] = set()

    def add(kind: str, value: str) -> None:
        ref = f"{kind}:{value}"
        if ref not in seen:
            seen.add(ref)
            found.append((kind, ref))

    spans_taken: List[Tuple[int, int]] = []

    for m in _PREFIXED_RE.finditer(cleaned):
        kind = _KIND_WORDS[m.group(1).lower()]
        add(kind, str(int(m.group(2))))
        spans_taken.append(m.span())

    for m in _ISSUE_RE.finditer(cleaned):
        add("issue", str(int(m.group(1))))
        spans_taken.append(m.span())

    def taken(pos: int) -> bool:
        return any(a <= pos < b for a, b in spans_taken)

    for m in _BARE_NUM_RE.finditer(cleaned):
        if not taken(m.start()):
            add("num", str(int(m.group(1))))

    for m in _HASH_RE.finditer(cleaned):
        h = m.group(1)
        if any(c.isdigit() for c in h) and any(c.isalpha() for c in h) and not taken(m.start()):
            add("hash", h[:7].lower())

    for m in _VER_RE.finditer(cleaned):
        v = m.group(1).rstrip("._-+")
        has_suffix = any(c in v for c in "-_+")
        core = re.split(r"[-_+]", v, maxsplit=1)[0]
        dots = core.count(".")
        if taken(m.start()) or _is_date(core) or _IPV4_RE.match(core):
            continue
        if dots >= 2 or (dots == 1 and has_suffix):
            add("ver", v.lower())
            spans_taken.append(m.span())

    for m in _CODE_RE.finditer(cleaned):
        tok = m.group(1).rstrip("._-")
        if _code_ok(tok) and not taken(m.start()):
            add("code", tok.lower())

    for m in _NUM_RE.finditer(cleaned):
        val = m.group(1)
        if not _is_year(val) and not taken(m.start()):
            add("n", str(int(val)))

    explicit = [f for f in found if f[0] in GLOBAL_KINDS + PROJECT_KINDS]
    rest = [f for f in found if f[0] not in GLOBAL_KINDS + PROJECT_KINDS]
    return (explicit + rest)[:MAX_REFS_PER_ENTRY]


def ref_ids(refs: Iterable[Tuple[str, str]], kind: str) -> List[int]:
    """IDs of all refs of one kind, e.g. ``ref_ids(refs, "now") -> [21]``."""
    out = []
    for k, ref in refs:
        if k == kind:
            try:
                out.append(int(ref.split(":", 1)[1]))
            except ValueError:
                pass
    return out


_WORD_RE = re.compile(r"[A-Za-zÀ-ÿ0-9][A-Za-zÀ-ÿ0-9._-]{2,}")

# Words that never make two texts "about the same thing". English and German,
# kept short on purpose - rarity filtering does the heavy lifting elsewhere.
_STOP = {
    "the", "and", "for", "with", "from", "this", "that", "into", "not", "are",
    "was", "were", "has", "have", "will", "all", "any", "new", "old", "now",
    "todo", "done", "open", "fix", "feat", "add", "update", "check", "via",
    "der", "die", "das", "und", "mit", "für", "von", "auf", "ist", "nicht",
    "ein", "eine", "einen", "dem", "den", "des", "bei", "nach", "noch", "auch",
    "aus", "wie", "oder", "als", "dann", "wenn", "nur", "sich", "alle", "alte",
    "alten", "neue", "neuen", "prüfen", "erledigt", "offen", "entfernen",
}


def significant_words(text: str) -> Set[str]:
    """Lower-cased content words (3+ chars, no stop words) for title overlap checks."""
    if not text:
        return set()
    return {
        w.lower().rstrip("._-")
        for w in _WORD_RE.findall(text)
        if w.lower() not in _STOP and not w.isdigit()
    }
