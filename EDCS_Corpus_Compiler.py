import sys
import argparse
import platform
import traceback
from pathlib import Path
import secrets
import base64
import re
import json, csv, hashlib, datetime
from typing import List, Tuple, Dict, Optional

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    HAVE_TK = True
except ImportError:
    # Headless machine: the core and the command line still work.
    HAVE_TK = False

    class tk:  # placeholder so the GUI class statement below still parses
        Tk = object

    ttk = filedialog = messagebox = None

# ---------------------------------------------
# EDCS Corpus Compiler
# Builds reproducible corpora from EDCS export files. A key records the
# seed, the number of inscriptions, the datasets and the filters; the
# same key and the same data files always give the same corpus.
# Record splitting, text cleaning, the dataset fingerprint and the
# selection formula decide which corpus a key produces: changing any of
# them changes the output of existing keys.
# ---------------------------------------------

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).parent
else:
    BASE_DIR = Path(__file__).resolve().parent

DATA_FOLDER = BASE_DIR / "data"

# Regexes
GREEK_RANGE_RE = re.compile(r"[\u0370-\u03FF\u1F00-\u1FFF]")
DATE_RE = re.compile(r"dating:\s*(-?\d+)\s+to\s+(-?\d+)", re.I)
EDCS_RE = re.compile(r"EDCS-ID\s*:\s*([A-Za-z0-9\-]+)", re.I)
EDCS_BARE_RE = re.compile(r"^\s*(EDCS-\d+)\s*$", re.I)

APP_VERSION = "0.9.5"

# ---------------------------------------------
# Dataset code aliases
# ---------------------------------------------
_DATASET_CODE_ALIASES = {
    "A":  ["ammaedra", "ammaedara"],
    "BR": ["bulla_regio", "bullaregio", "bulla-regio", "bulla regio"],
    "C":  ["carthage"],
    "H":  ["hadrumetum"],
    "L":  ["lambaesis"],
    "MA": ["mactaris"],
    "MU": ["mustis"],
    "UM": ["uchi_maius", "uchimaius", "uchi-maius", "uchi maius"],
    "R":  ["rome"],
    "S":  ["sufetla", "sbeitla"],
    "TB": ["thibursicum_bure", "thibursicumbure", "thibursicum bure", "thibursicum-bure"],
    "T":  ["thugga", "dougga"],
}

# Human-readable display names for the checkbox panel
DATASET_DISPLAY_NAMES = {
    "A":  "Ammaedara",
    "BR": "Bulla Regio",
    "C":  "Carthage",
    "H":  "Hadrumetum",
    "L":  "Lambaesis",
    "MA": "Mactaris",
    "MU": "Mustis",
    "UM": "Uchi Maius",
    "R":  "Rome",
    "S":  "Sufetula",
    "TB": "Thibursicum Bure",
    "T":  "Thugga",
}

def _norm_stem(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").strip().lower())

def infer_dataset_code_from_filename(filename: str) -> str:
    if not filename:
        return ""
    stem = _norm_stem(Path(filename).stem)
    for code, aliases in _DATASET_CODE_ALIASES.items():
        for a in aliases:
            if stem == _norm_stem(a):
                return code
    return ""

def resolve_dataset_code_to_files(code: str, all_files: List[Path]) -> List[Path]:
    code = (code or "").strip().upper()
    if not code:
        return []
    if code == "ALL":
        return list(all_files)
    if "+" in code:
        sub_codes = [c.strip() for c in code.split("+") if c.strip()]
        if "ALL" in sub_codes:
            raise ValueError("'ALL' cannot be combined with other dataset codes.")
        out: List[Path] = []
        for c in sub_codes:
            out.extend(resolve_dataset_code_to_files(c, all_files))
        return out
    aliases = _DATASET_CODE_ALIASES.get(code)
    if not aliases:
        raise ValueError(f"Unknown dataset code: {code}")
    matches: List[Path] = []
    for p in all_files:
        stem = _norm_stem(p.stem)
        for a in aliases:
            if stem == _norm_stem(a):
                matches.append(p)
                break
    if len(matches) > 1:
        names = ", ".join(m.name for m in matches)
        raise ValueError(f"Dataset code '{code}' matches multiple files: {names}")
    return matches

def normalize_edcs_id(id_or_header: str) -> str:
    m = EDCS_RE.search(id_or_header)
    raw = (m.group(1) if m else id_or_header).strip()
    return re.sub(r"[^A-Za-z0-9\-_]", "_", raw)


# ---------------------------------------------
# Seed utilities
# ---------------------------------------------
_SEED_NBYTES = 12
_BASE32_RE = re.compile(r"^[A-Z2-7]+$")

def _base32_nopad(b: bytes) -> str:
    return base64.b32encode(b).decode("ascii").rstrip("=")

def _group_seed(s: str, group: int = 4) -> str:
    s = s.strip().upper().replace("-", "").replace(" ", "")
    return "-".join(s[i:i+group] for i in range(0, len(s), group))

def generate_seed() -> str:
    return _base32_nopad(secrets.token_bytes(_SEED_NBYTES))

def canonicalize_seed(seed_text: str) -> str:
    s = (seed_text or "").strip().upper().replace("-", "").replace(" ", "")
    if not s:
        return ""
    if s.isdigit():
        return s
    if not _BASE32_RE.match(s):
        raise ValueError("Key must be decimal digits or Base32 (A-Z, 2-7), optionally with hyphens.")
    return s

def display_seed(seed_canon: str) -> str:
    if not seed_canon:
        return ""
    if seed_canon.isdigit():
        return seed_canon
    return _group_seed(seed_canon, 4)


# ---------------------------------------------
# Params suffix  (D - G - F - L)
# ---------------------------------------------
# Format:  D<start>-<end>-GI/GE/GO-F0/F1[-L<min>-<max>]
# Example: D1-400-GE-F1-L0-50
# Absent L component = no length filter.
# This format uses ONLY '-' as a delimiter (no '|' or ':') so the
# full key is safe to use directly as a filename.
# A key may also end with X<8 hex>, the first 8 digits of the dataset
# fingerprint; when present the local data is checked against it.

def _empty_params() -> Dict:
    """Parsed key parameters; None means 'not encoded in the key'."""
    return {
        "date_enabled": None, "start_year": None, "end_year": None,
        "greek_mode": None, "exclude_fragments": None,
        "len_min": None, "len_max": None,
        "fp": None,
    }


def _canonical_params_suffix(
    date_enabled: bool,
    start_year: Optional[int],
    end_year: Optional[int],
    greek_mode: str,
    exclude_fragments: bool,
    len_min: Optional[int] = None,
    len_max: Optional[int] = None,
) -> str:
    gmap = {"Include": "GI", "Exclude": "GE", "Greek Only": "GO"}
    greek_code = gmap.get((greek_mode or "").strip(), "GI")
    frag_code = "F1" if exclude_fragments else "F0"
    if date_enabled and start_year is not None and end_year is not None:
        start_tok = f"N{abs(int(start_year))}" if int(start_year) < 0 else str(int(start_year))
        end_tok = f"N{abs(int(end_year))}" if int(end_year) < 0 else str(int(end_year))
        date_code = f"D{start_tok}-{end_tok}"
    else:
        date_code = "ND"
    parts = [date_code, greek_code, frag_code]
    # Length filter slot — only included when at least one bound is set
    if len_min is not None or len_max is not None:
        lo = int(len_min) if len_min is not None else 0
        hi = int(len_max) if len_max is not None else 99999
        parts.append(f"L{lo}-{hi}")
    return "-".join(parts)


def _parse_params_parts(parts: List[str]) -> Dict:
    """
    Parse a flat list of '-'-split tokens into params.
    Handles multi-token fields (D<start>, <end> and L<min>, <max> each
    arrive as TWO separate list entries since '-' is the universal
    delimiter) by consuming a lookahead token where needed.
    """
    out = _empty_params()
    i = 0
    while i < len(parts):
        p = (parts[i] or "").strip().upper()
        if not p:
            i += 1
            continue
        if p == "ND":
            out["date_enabled"] = False
            i += 1
            continue
        if p.startswith("D") and len(p) > 1 and (p[1:].isdigit() or p[1:].startswith("N")):
            # D<start> followed by a separate <end> token; either may carry
            # an 'N' prefix denoting a negative (BCE) year, e.g. DN600-400
            def _decode_year_tok(tok: str) -> int:
                if tok.startswith("N"):
                    if not tok[1:].isdigit():
                        raise ValueError
                    return -int(tok[1:])
                if not tok.isdigit():
                    raise ValueError
                return int(tok)
            try:
                start_val = _decode_year_tok(p[1:])
                if i + 1 >= len(parts):
                    raise ValueError
                end_val = _decode_year_tok(parts[i + 1].strip().upper())
                out["date_enabled"] = True
                out["start_year"] = start_val
                out["end_year"] = end_val
                i += 2
                continue
            except Exception:
                raise ValueError("Invalid dating parameter. Use ND or D<start>-<end> (prefix negative years with N, e.g. DN600-400).")
        if p in ("GI", "GE", "GO"):
            out["greek_mode"] = {"GI": "Include", "GE": "Exclude", "GO": "Greek Only"}[p]
            i += 1
            continue
        if p in ("F0", "F1"):
            out["exclude_fragments"] = (p == "F1")
            i += 1
            continue
        if p.startswith("L") and (p[1:].isdigit() or p[1:] == ""):
            try:
                lo_val = int(p[1:])
                if i + 1 >= len(parts):
                    raise ValueError
                hi_val = int(parts[i + 1])
                out["len_min"] = lo_val
                out["len_max"] = hi_val
                i += 2
                continue
            except Exception:
                raise ValueError("Invalid length parameter. Use L<min>-<max> e.g. L0-50.")
        if len(p) == 9 and p[0] == "X" and re.fullmatch(r"[0-9A-F]{8}", p[1:]):
            out["fp"] = p[1:].lower()
            i += 1
            continue
        raise ValueError(f"Unrecognized token parameter: '{parts[i]}'.")
    return out


_SEED_CHARS = 20  # fixed width: 12 bytes -> 20 chars Base32 (no padding)

def parse_seed_token(seed_text: str) -> Tuple[str, int, str, Dict]:
    """
    Parse a key of the form:
        CODE-SEEDGROUP-SEEDGROUP-SEEDGROUP-SEEDGROUP-SEEDGROUP-N-PARAMS...
    where CODE may itself contain '+' for multi-site combos (e.g. L+T),
    SEED is always exactly 20 alphanumeric Base32 characters (5 groups
    of 4, '-'-separated), N is the inscription count, and PARAMS is the
    '-'-delimited parameter tail (see _parse_params_parts).

    Keys written with '|' and ':' separators (CODE-SEED:N|D<a>_<b>|...)
    are also accepted.
    """
    empty_params = _empty_params()
    if not seed_text:
        return "", 0, "", empty_params

    raw = seed_text.strip().upper()

    # ── '|'/':' format: presence of '|' or ':' ──
    if "|" in raw or ":" in raw:
        return _parse_pipe_key(raw)

    # ── New '-'-only format ─────────────────────────────────────────
    tokens = [t for t in raw.split("-") if t != ""]
    if not tokens:
        return "", 0, "", empty_params

    dataset_code = ""
    idx = 0

    # First token: dataset code, IF it is not itself a valid seed group.
    # A seed group is exactly 4 Base32 characters. The code is never a
    # bare 4-char Base32-looking group by construction (codes are 1-3
    # letters, or '+'-joined combos), but to be unambiguous we always
    # treat the first token as the code UNLESS the whole remaining
    # token stream doesn't have a code at all (manually written keys).
    first = tokens[0]
    is_known_code = (
        first == "ALL"
        or first in _DATASET_CODE_ALIASES
        or ("+" in first and all(
            c.strip() in _DATASET_CODE_ALIASES
            for c in first.split("+") if c.strip()
        ))
    )
    if is_known_code:
        if "+" in first:
            sub_codes = [c.strip() for c in first.split("+") if c.strip()]
            if "ALL" in sub_codes:
                raise ValueError("'ALL' cannot be combined with other dataset codes.")
            if sub_codes != sorted(sub_codes):
                raise ValueError(
                    f"Dataset codes must be alphabetically ordered: '{'+'.join(sorted(sub_codes))}'."
                )
        dataset_code = first
        idx = 1

    # Next 5 tokens (if Base32 groups) form the seed. Each group is
    # normally exactly 4 chars, but be lenient and just consume groups
    # until we hit _SEED_CHARS total length or run out of seed-looking
    # tokens.
    seed_chunks: List[str] = []
    seed_len = 0
    while idx < len(tokens) and seed_len < _SEED_CHARS:
        tok = tokens[idx]
        if _BASE32_RE.match(tok) or tok.isdigit():
            seed_chunks.append(tok)
            seed_len += len(tok)
            idx += 1
        else:
            break

    seed_part = "".join(seed_chunks)
    seed_canon = canonicalize_seed(seed_part)

    # Next token: N (inscription count)
    n_val = 0
    if idx < len(tokens):
        try:
            n_val = int(tokens[idx])
            idx += 1
        except ValueError:
            raise ValueError(f"Expected inscription count after seed, got '{tokens[idx]}'.")

    # Remaining tokens: params
    params_dict = _parse_params_parts(tokens[idx:]) if idx < len(tokens) else dict(empty_params)

    return seed_canon, n_val, dataset_code, params_dict


def _parse_pipe_key(raw: str) -> Tuple[str, int, str, Dict]:
    """Parser for keys written with '|' and ':' separators."""
    empty_params = _empty_params()
    dataset_code = ""
    rest = raw
    params_dict = dict(empty_params)

    if "|" in rest:
        rest, tail = rest.split("|", 1)
        tail_parts = [x for x in tail.split("|") if x.strip()]
        params_dict = _parse_pipe_params(tail_parts)

    if "-" in rest:
        maybe_code, maybe_rest = rest.split("-", 1)
        maybe_code = maybe_code.strip()
        if "+" in maybe_code:
            sub_codes = [c.strip() for c in maybe_code.split("+") if c.strip()]
            if "ALL" in sub_codes:
                raise ValueError("'ALL' cannot be combined with other dataset codes.")
            if all(c in _DATASET_CODE_ALIASES for c in sub_codes):
                if sub_codes != sorted(sub_codes):
                    raise ValueError(
                        f"Dataset codes must be alphabetically ordered: '{'+'.join(sorted(sub_codes))}'."
                    )
                dataset_code = maybe_code
                rest = maybe_rest.strip()
        elif maybe_code == "ALL" or maybe_code in _DATASET_CODE_ALIASES:
            dataset_code = maybe_code
            rest = maybe_rest.strip()

    if ":" in rest:
        seed_part, n_part = rest.split(":", 1)
        seed_part = seed_part.strip()
        n_part = n_part.strip()
        if not n_part:
            raise ValueError("Seed token has ':' but no number after it.")
        try:
            n_val = int(n_part)
        except ValueError:
            raise ValueError("Invalid number after ':' in seed token.")
    else:
        seed_part = rest.strip()
        n_val = 0

    seed_canon = canonicalize_seed(seed_part)
    return seed_canon, n_val, dataset_code, params_dict


def _parse_pipe_params(parts: List[str]) -> Dict:
    """'|'-delimited params parser (D<start>_<end>, L<min>_<max>
    use internal '_' rather than being split across tokens)."""
    out = _empty_params()
    for raw in parts:
        p = (raw or "").strip().upper()
        if not p:
            continue
        if p == "ND":
            out["date_enabled"] = False
            continue
        if p.startswith("D") and "_" in p[1:]:
            try:
                a, b = p[1:].split("_", 1)
                out["date_enabled"] = True
                out["start_year"] = int(a)
                out["end_year"] = int(b)
            except Exception:
                raise ValueError("Invalid dating parameter. Use ND or D<start>_<end>.")
            continue
        if p in ("GI", "GE", "GO"):
            out["greek_mode"] = {"GI": "Include", "GE": "Exclude", "GO": "Greek Only"}[p]
            continue
        if p in ("F0", "F1"):
            out["exclude_fragments"] = (p == "F1")
            continue
        if p.startswith("L") and "_" in p[1:]:
            try:
                lo, hi = p[1:].split("_", 1)
                out["len_min"] = int(lo)
                out["len_max"] = int(hi)
            except Exception:
                raise ValueError("Invalid length parameter. Use L<min>_<max> e.g. L0_50.")
            continue
        raise ValueError(f"Unrecognized token parameter: '{raw}'.")
    return out



# ---------------------------------------------
# SHA-256 deterministic selection
# ---------------------------------------------

def dataset_fingerprint(files: List[Path]) -> str:
    pairs = []
    for p in sorted([Path(x) for x in files], key=lambda x: x.name.lower()):
        pairs.append((p.name, _sha256_file(p)))
    h = hashlib.sha256()
    for name, sh in pairs:
        h.update(name.encode("utf-8"))
        h.update(b"\0")
        h.update(sh.encode("ascii", errors="ignore"))
        h.update(b"\n")
    return h.hexdigest()


def deterministic_select(
    inscriptions: List[Tuple[str, str]],
    n: int,
    seed_canon: str,
    ds_fp: str,
) -> List[Tuple[str, str]]:
    """
    Deterministically select n inscriptions using hash-ranking.
    score(id) = SHA256(seed | dataset_fingerprint | id)
    """
    if n <= 0:
        return []

    def score(eid: str) -> bytes:
        msg = f"{seed_canon}|{ds_fp}|{eid}".encode("utf-8")
        return hashlib.sha256(msg).digest()

    ranked = sorted(inscriptions, key=lambda it: (score(it[0]), it[0]))
    return ranked[:n]


_SELFTEST_EXPECTED = [
    "EDCS-00000001", "EDCS-00000005", "EDCS-00000004", "EDCS-00000006", "EDCS-00000007",
]


def sha256_self_test() -> bool:
    """
    Known-answer test: a fixed corpus, seed and fingerprint must select
    exactly the recorded IDs, in order. Fails if the scoring
    formula, the sort or the ID format ever changes.
    """
    fake = [(f"EDCS-{str(i).zfill(8)}", f"DMS FELIX PVA {i} HSE") for i in range(10)]
    got = [eid for eid, _ in deterministic_select(fake, 5, "TESTAAAA", "fakefingerprint123")]
    return got == _SELFTEST_EXPECTED


# ---------------------------------------------
# Character length utilities (non-space chars)
# ---------------------------------------------

def count_nonspace_chars(text: str) -> int:
    """Count non-space characters in cleaned inscription text."""
    return sum(1 for c in text if c != " " and c != "\n")


# AntConc's default Token (Word) Definition counts only maximal runs of
# letter characters — numbers, punctuation, and symbols are excluded
# entirely (they don't even act as separate tokens, just boundaries).
# This mirrors that default exactly so "****" separators, "EDCS-ID:"
# labels, ID numbers, and DATING numerals are excluded from the count,
# the same way AntConc excludes them when analysing the same file.
_ANTCONC_TOKEN_RE = re.compile(r"[^\W\d_]+", re.UNICODE)


def count_antconc_tokens(text: str) -> int:
    """Count tokens the way AntConc counts them under its default
    (letters-only) Token Definition, so Corpus Info stays consistent
    with what AntConc reports for the same file."""
    return len(_ANTCONC_TOKEN_RE.findall(text))


# The dating line survives text cleaning on purpose (record splitting,
# cleaning and the filters must stay unchanged so existing keys keep
# producing the same corpus). After cleaning it reads, for example,
# "DATING: 101 TO 200". It is metadata, not inscription text, so the
# Corpus Info figures Text Tokens and Avg Length leave it out. This is
# used for display only and never alters the cleaned text itself.
_CLEANED_DATING_LINE_RE = re.compile(r"^[ \t]*DATING\b.*$", re.I | re.M)
_CLEANED_DATING_RANGE_RE = re.compile(r"\bDATING\s*:?\s*-?\d+\s+TO\s+-?\d+", re.I)


def count_text_tokens(text: str) -> int:
    """Inscription-text tokens for Corpus Info: counted the way AntConc
    counts (letters only), but without the dating metadata line."""
    stripped = _CLEANED_DATING_LINE_RE.sub("", text)
    stripped = _CLEANED_DATING_RANGE_RE.sub(" ", stripped)
    return count_antconc_tokens(stripped)


def passes_length_filter(
    text: str,
    len_min: Optional[int],
    len_max: Optional[int],
) -> bool:
    """Return True if inscription passes the character length filter."""
    if len_min is None and len_max is None:
        return True
    n = count_nonspace_chars(text)
    if len_min is not None and n < len_min:
        return False
    if len_max is not None and n > len_max:
        return False
    return True


# ---------------------------------------------
# File hashing
# ---------------------------------------------

def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------
# Text cleaning
# ---------------------------------------------

ABBREVIATION_PATTERNS = {
    r"\bD\s+M\s+S\b": "DMS",
    r"\bD\s+M\b": "DM",
    r"\bH\s+S\s+E\b": "HSE",
    r"\bH\s+S\b": "HS",
    r"\bH\s+E\s+S\b": "HES",
    r"\bS\s+T\s+T\s+L\b": "STTL",
    r"\bB\s+M\b": "BM",
    r"\bF\s+F\b": "FF",
    r"\bF\s+C\b": "FC",
    r"\bV\s+S\s+L\s+M\b": "VSLM",
    r"\bP\s+V\s+A\s+N\b": "PVAN",
    r"\bP\s+V\s+A\b": "PVA",
    r"\bV\s+A\b": "VA",
    r"\bA\s+N\b": "AN",
    r"\bC\s+R\b": "CR",
    r"\bC\s+I\b": "CI",
    r"\bC\s+S\b": "CS",
    r"\bC\s+O\b": "CO",
    r"\bD\s+D\b": "DD",
    r"\bD\s+E\b": "DE",
    r"\bD\s+F\b": "DF",
    r"\bD\s+I\b": "DI",
    r"\bD\s+O\b": "DO",
    r"\bD\s+S\b": "DS",
    r"\bE\s+M\b": "EM",
    r"\bE\s+Q\b": "EQ",
    r"\bF\s+A\b": "FA",
    r"\bM\s+F\b": "MF",
    r"\bM\s+L\b": "ML",
    r"\bS\s+T\b": "ST",
}

METADATA_PREFIXES = (
    "province:", "place:", "findspot:", "author", "editor",
    "status:", "genus:", "comment:", "comments:", "inscriptiones",
    "publication:", "material", "localisation", "evidence", "inscriptions",
)


def clean_inscription_lines(lines: List[str], greek_only: bool = False) -> str:
    cleaned: List[str] = []
    for line in lines:
        original = line.strip()
        if not original:
            continue
        lower = original.lower()
        if lower.startswith("inscription genus") or any(
            lower.startswith(p) for p in METADATA_PREFIXES
        ):
            continue
        line = re.sub(r"\([^)]*\)", "", original)
        line = re.sub(r"<[^>]*>", "", line)
        line = line.replace("[", "").replace("]", "")
        line = re.sub(r"[uU]", "V", line)
        if greek_only:
            line = re.sub(r"[^A-ZΑ-Ωα-ωΆ-ώ0-9\s\-–:.·]", "", line.upper())
        else:
            line = re.sub(r"[^A-Z0-9\s\-–:.·]", "", line.upper())
        line = re.sub(r"\s{2,}", " ", line).strip()
        for pattern, repl in ABBREVIATION_PATTERNS.items():
            line = re.sub(pattern, repl, line)
        if line:
            cleaned.append(line)
    return "\n".join(cleaned)


# ---------------------------------------------
# Block parsing
# ---------------------------------------------

def split_into_blocks(lines: List[str]) -> List[Tuple[str, List[str]]]:
    blocks: List[Tuple[str, List[str]]] = []
    current_lines: List[str] = []
    current_id: Optional[str] = None

    for raw in lines:
        line = raw.rstrip("\n")
        m = EDCS_RE.search(line)
        m_bare = EDCS_BARE_RE.match(line) if not m else None
        if m:
            if current_id and current_lines:
                blocks.append((current_id, current_lines))
                current_lines = []
            current_id = f"EDCS-ID: {m.group(1)}"
            left = line[:m.start()].strip()
            if left:
                current_lines.append(left)
        elif m_bare:
            if current_id and current_lines:
                blocks.append((current_id, current_lines))
                current_lines = []
            current_id = f"EDCS-ID: {m_bare.group(1)}"
        else:
            current_lines.append(line.strip())

    if current_id and current_lines:
        blocks.append((current_id, current_lines))

    return blocks


# ---------------------------------------------
# Core corpus generation  (no GUI dependency)
# ---------------------------------------------

def build_corpus_core(
    source_files: List[Path],
    n: int,
    seed_canon: str,
    greek_filter: str,
    date_enabled: bool,
    start_year: Optional[int],
    end_year: Optional[int],
    exclude_fragments: bool,
    len_min: Optional[int],
    len_max: Optional[int],
    ds_fp: Optional[str] = None,
) -> Tuple[List[Tuple[str, str]], str, str]:
    """
    Pure corpus generation, with no GUI dependency.
    ds_fp: the dataset fingerprint of source_files, if already computed.
    Returns (subset_pairs, corpus_text, dataset_fingerprint).
    subset_pairs: [(bare_edcs_id, cleaned_text), ...]
    corpus_text: full rendered output string
    """
    inscriptions: List[Tuple[str, str]] = []
    seen_ids = set()

    for p in source_files:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        blocks = split_into_blocks(lines)

        for edcs_id_line, raw_lines in blocks:
            original_text = "\n".join(raw_lines)

            # Greek filter
            contains_greek = bool(GREEK_RANGE_RE.search(original_text))
            if greek_filter == "Exclude" and contains_greek:
                continue
            if greek_filter == "Greek Only" and not contains_greek:
                continue

            # Date filter
            if date_enabled:
                m = DATE_RE.search(original_text)
                if not m:
                    continue
                ds, de = map(int, m.groups())
                if de < start_year or ds > end_year:
                    continue

            # Clean
            cleaned = clean_inscription_lines(raw_lines, greek_filter == "Greek Only")
            if not cleaned:
                continue

            # Fragment filter (>3 non-space chars)
            if exclude_fragments and count_nonspace_chars(cleaned) <= 3:
                continue

            # Length filter (non-space chars, post-cleaning)
            if not passes_length_filter(cleaned, len_min, len_max):
                continue

            bare_id = normalize_edcs_id(edcs_id_line)
            if bare_id in seen_ids:
                continue

            seen_ids.add(bare_id)
            inscriptions.append((bare_id, cleaned))

    total_found = len(inscriptions)
    if total_found == 0:
        raise ValueError("No inscriptions matched your criteria.")
    if total_found < n:
        raise ValueError(
            f"Only {total_found} inscriptions matched your filters, but you requested {n}."
        )

    if ds_fp is None:
        ds_fp = dataset_fingerprint(source_files)
    subset_pairs = deterministic_select(inscriptions, n, seed_canon, ds_fp)

    rendered = [f"****\nEDCS-ID: {eid}\n{text}\n" for (eid, text) in subset_pairs]
    corpus_text = "\n".join(rendered)

    return subset_pairs, corpus_text, ds_fp


# ---------------------------------------------
# Key handling and headless build  (no GUI dependency)
# ---------------------------------------------
# One rule decides every setting: a key in the Key field is authoritative
# for everything it encodes; anything it does not encode comes from the
# controls. The GUI and the command line both go through these functions.

class DataMismatchError(ValueError):
    """The key names a dataset fingerprint that the local data does not match."""


# Control groups a key can decide. While a key decides a group, the GUI
# shows the key's values in it and greys it out.
KEY_GROUPS = ("datasets", "number", "greek", "fragments", "date", "length")

CLI_DEFAULTS = {
    "n": None, "greek": "Include", "date_enabled": False,
    "start_year": None, "end_year": None, "exclude_fragments": False,
    "len_min": None, "len_max": None, "codes": [],
}


def list_datasets(data_dir: Optional[Path] = None) -> List[Path]:
    """All .txt datasets in the data folder, in case-insensitive name order."""
    return sorted(Path(data_dir or DATA_FOLDER).glob("*.txt"), key=lambda p: p.name.lower())


def merge_key_and_ui(field_text: str, ui: Dict) -> Dict:
    """
    Combine the Key field with the control state into effective settings.

    Empty field: the controls decide everything and a fresh seed is drawn.
    Non-empty field: the key decides seed, N, datasets and filters wherever
    it encodes them. A key that carries a parameter tail but no L component
    means "no length filter", as the format specifies.
    eff["locked"] lists the control groups the key decides (see
    KEY_GROUPS); the GUI greys exactly those out.
    """
    eff = dict(ui)
    eff.update({"seed_canon": "", "ds_code": "", "fp": None, "from_key": False, "locked": set()})
    text = (field_text or "").strip()
    if not text:
        return eff

    seed_canon, n_key, ds_code, params = parse_seed_token(text)
    if not seed_canon:
        raise ValueError("The key has no seed. Paste a full key, or clear the Key field to use the controls.")
    eff.update({"seed_canon": seed_canon, "ds_code": ds_code, "fp": params.get("fp"), "from_key": True})
    locked = eff["locked"]
    if ds_code:
        locked.add("datasets")
    if n_key:
        eff["n"] = n_key
        locked.add("number")

    has_tail = any(params.get(k) is not None for k in ("date_enabled", "greek_mode", "exclude_fragments"))
    if params.get("greek_mode"):
        eff["greek"] = params["greek_mode"]
        locked.add("greek")
    if params.get("date_enabled") is not None:
        eff["date_enabled"] = bool(params["date_enabled"])
        eff["start_year"] = params.get("start_year")
        eff["end_year"] = params.get("end_year")
        locked.add("date")
    if params.get("exclude_fragments") is not None:
        eff["exclude_fragments"] = bool(params["exclude_fragments"])
        locked.add("fragments")
    if params.get("len_min") is not None or params.get("len_max") is not None:
        eff["len_min"], eff["len_max"] = params.get("len_min"), params.get("len_max")
        locked.add("length")
    elif has_tail:
        eff["len_min"] = eff["len_max"] = None
        locked.add("length")
    return eff


def codes_for_prefix(prefix: str, all_files: List[Path]) -> List[str]:
    """Site codes a key prefix stands for. ALL = every recognised file present."""
    if prefix == "ALL":
        return [c for c in (infer_dataset_code_from_filename(p.name) for p in all_files) if c]
    return [c.strip() for c in (prefix or "").split("+") if c.strip()]


def resolve_sources(ds_code: str, ui_codes: List[str], all_files: List[Path]) -> Tuple[List[str], List[Path], str]:
    """Return (site codes, source files, key prefix) for a key code or a checkbox selection."""
    if not all_files:
        raise ValueError(f"No .txt datasets found in: {DATA_FOLDER}")
    if ds_code:
        prefix = ds_code
    else:
        if not ui_codes:
            raise ValueError("Please tick at least one dataset.")
        prefix = "+".join(sorted(ui_codes))
        if len(all_files) > 1 and len(resolve_dataset_code_to_files(prefix, all_files)) == len(all_files):
            prefix = "ALL"

    codes = codes_for_prefix(prefix, all_files)
    if prefix != "ALL":
        for c in codes:
            if not resolve_dataset_code_to_files(c, all_files):
                raise ValueError(f"No dataset file found for code: {c}")
    files = resolve_dataset_code_to_files(prefix, all_files)
    return codes, files, prefix


def format_key(prefix: str, seed_canon: str, n: int, eff: Dict) -> str:
    date_on = bool(eff["date_enabled"])
    suffix = _canonical_params_suffix(
        date_enabled=date_on,
        start_year=eff["start_year"] if date_on else None,
        end_year=eff["end_year"] if date_on else None,
        greek_mode=eff["greek"],
        exclude_fragments=bool(eff["exclude_fragments"]),
        len_min=eff["len_min"],
        len_max=eff["len_max"],
    )
    body = display_seed(seed_canon)
    if prefix:
        body = f"{prefix}-{body}"
    return f"{body}-{n}-{suffix}"


def run_build(eff: Dict, all_files: List[Path], allow_mismatch: bool = False) -> Dict:
    """Validate effective settings, resolve the data, build the corpus and its key."""
    n = eff.get("n")
    if n is None:
        raise ValueError("Enter a number of inscriptions, or paste a full key.")
    if n < 1:
        raise ValueError("Number of inscriptions must be at least 1.")
    date_on = bool(eff["date_enabled"])
    if date_on:
        if eff["start_year"] is None or eff["end_year"] is None:
            raise ValueError("The date filter is on but has no start and end year.")
        if int(eff["start_year"]) > int(eff["end_year"]):
            raise ValueError("Start year cannot be greater than end year.")
    if eff["len_min"] is not None and eff["len_max"] is not None and eff["len_min"] > eff["len_max"]:
        raise ValueError("Min chars cannot be greater than max chars.")

    codes, files, prefix = resolve_sources(eff["ds_code"], eff.get("codes") or [], all_files)

    ds_fp = dataset_fingerprint(files)
    if eff.get("fp") and not ds_fp.startswith(eff["fp"]) and not allow_mismatch:
        raise DataMismatchError(
            f"The data files do not match this key (key expects fingerprint {eff['fp']}, "
            f"local data is {ds_fp[:8]}). The files differ from the ones the key was created with."
        )

    seed = eff["seed_canon"] or generate_seed()
    subset_pairs, corpus_text, ds_fp = build_corpus_core(
        source_files=files,
        n=n,
        seed_canon=seed,
        greek_filter=eff["greek"],
        date_enabled=date_on,
        start_year=int(eff["start_year"]) if date_on else None,
        end_year=int(eff["end_year"]) if date_on else None,
        exclude_fragments=bool(eff["exclude_fragments"]),
        len_min=eff["len_min"],
        len_max=eff["len_max"],
        ds_fp=ds_fp,
    )
    return {
        "subset_pairs": subset_pairs,
        "corpus_text": corpus_text,
        "ds_fp": ds_fp,
        "key": format_key(prefix, seed, n, eff),
        "code_prefix": prefix,
        "selected_codes": codes,
        "source_files": files,
        "eff": dict(eff, seed_canon=seed),
    }


def save_corpus(path: str, corpus_text: str, subset_pairs: List[Tuple[str, str]], key: str) -> None:
    """Write the corpus as .csv, .json or (default) .txt, chosen by extension.
    Line endings are fixed so the file's checksum is the same on every platform."""
    ext = Path(path).suffix.lower()
    if ext == ".csv":
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["edcs_id", "inscription_text"])
            for eid, text in subset_pairs:
                w.writerow([eid, text.replace("\n", " ")])
    elif ext == ".json":
        records = [{"edcs_id": eid, "inscription_text": text} for eid, text in subset_pairs]
        with open(path, "w", newline="\n", encoding="utf-8") as f:
            f.write(json.dumps({"key": key, "inscriptions": records}, ensure_ascii=False, indent=2))
    else:
        with open(path, "w", newline="\n", encoding="utf-8") as f:
            f.write(corpus_text)


def write_manifest(out_path: str, result: Dict) -> Path:
    """Write <output>.manifest.json: everything needed to check a rebuild."""
    out = Path(out_path)
    eff = result["eff"]
    manifest = {
        "tool": {"name": "EDCS Corpus Compiler", "version": APP_VERSION},
        "python": platform.python_version(),
        "created_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "key": result["key"],
        "dataset_code": result["code_prefix"],
        "dataset_fingerprint": result["ds_fp"],
        "sources": [
            {"name": p.name, "sha256": _sha256_file(p), "size_bytes": p.stat().st_size}
            for p in result["source_files"]
        ],
        "settings": {
            "n": eff["n"],
            "greek": eff["greek"],
            "date_filter_enabled": bool(eff["date_enabled"]),
            "start_year": eff["start_year"] if eff["date_enabled"] else None,
            "end_year": eff["end_year"] if eff["date_enabled"] else None,
            "exclude_fragments": bool(eff["exclude_fragments"]),
            "len_min": eff["len_min"],
            "len_max": eff["len_max"],
        },
        "n_selected": len(result["subset_pairs"]),
        "output": {"name": out.name, "sha256": _sha256_file(out)},
    }
    mpath = out.with_name(out.name + ".manifest.json")
    with open(mpath, "w", newline="\n", encoding="utf-8") as f:
        f.write(json.dumps(manifest, ensure_ascii=False, indent=2))
    return mpath


def main_cli(argv: List[str]) -> int:
    """Headless build:  --key KEY --out FILE [--data DIR] [--allow-data-mismatch]"""
    ap = argparse.ArgumentParser(
        prog="EDCS Corpus Compiler",
        description="Rebuild a corpus from its key without the GUI.",
    )
    ap.add_argument("--key", help="full corpus key")
    ap.add_argument("--out", help="output file (.txt, .csv or .json)")
    ap.add_argument("--data", default=None, help="folder of dataset .txt files (default: ./data)")
    ap.add_argument("--allow-data-mismatch", action="store_true",
                    help="build even if the data differs from the key's fingerprint")
    ap.add_argument("--selftest", action="store_true", help="run the selection self-test and exit")
    args = ap.parse_args(argv)

    if args.selftest:
        ok = sha256_self_test()
        print("SHA-256 selection self-test:", "PASSED" if ok else "FAILED")
        return 0 if ok else 1
    if not args.key or not args.out:
        ap.error("--key and --out are required")

    try:
        eff = merge_key_and_ui(args.key, CLI_DEFAULTS)
        if not eff["ds_code"] or not eff["n"]:
            raise ValueError("A complete key is required: CODE-SEED-N-PARAMS.")
        result = run_build(eff, list_datasets(args.data), allow_mismatch=args.allow_data_mismatch)
    except ValueError as ve:
        print(f"error: {ve}", file=sys.stderr)
        return 2
    save_corpus(args.out, result["corpus_text"], result["subset_pairs"], result["key"])
    mpath = write_manifest(args.out, result)
    print(f"key:      {result['key']}")
    print(f"selected: {len(result['subset_pairs'])} inscriptions")
    print(f"output:   {args.out}  sha256={_sha256_file(Path(args.out))}")
    print(f"manifest: {mpath}")
    return 0


# ---------------------------------------------
# GUI  (AntConc-inspired layout)
# ---------------------------------------------
class CorpusCompilerApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self._locked: set = set()   # control groups currently decided by the key
        self.title("EDCS Corpus Compiler")
        self.geometry("1100x700")
        self.minsize(900, 580)
        self.configure(bg="#e8e8e8")
        self.protocol("WM_DELETE_WINDOW", self._on_closing)

        # Run SHA-256 self-test on startup
        self._sha256_ok = sha256_self_test()

        self._build_ui()

        if not self._sha256_ok:
            messagebox.showwarning(
                "SHA-256 Test Failed",
                "Deterministic selection self-test failed.\nResults may not be reproducible.\nPlease report this as a bug."
            )
        else:
            self._set_status("Ready  |  SHA-256 self-test: PASSED")

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------
    def _build_ui(self):
        BG = "#e8e8e8"
        PANEL_BG = "#f5f5f5"
        HEADER_BG = "#2b2b2b"
        HEADER_FG = "#ffffff"
        BTN_BG = "#4a7c59"
        BTN_FG = "#ffffff"
        ENTRY_BG = "#ffffff"
        BORDER = "#cccccc"
        LABEL_FONT = ("Segoe UI", 9)
        MONO_FONT = ("Courier New", 9)

        # ── Top header bar ──────────────────────────────────────────────
        header = tk.Frame(self, bg=HEADER_BG, height=36)
        header.pack(fill="x", side="top")
        header.pack_propagate(False)
        tk.Label(
            header,
            text="EDCS Corpus Compiler",
            font=("Segoe UI", 11, "bold"),
            bg=HEADER_BG, fg=HEADER_FG,
            padx=12
        ).pack(side="left", fill="y")

        # ── Controls strip (below header) ───────────────────────────────
        ctrl = tk.Frame(self, bg=BG, pady=4)
        ctrl.pack(fill="x", side="top", padx=6)

        # Row 1: Number / Greek / Exclude fragments / Build
        row1 = tk.Frame(ctrl, bg=BG)
        row1.pack(fill="x", pady=2)

        tk.Label(row1, text="Number:", bg=BG, font=LABEL_FONT).pack(side="left", padx=(4,2))
        self.num_entry = tk.Entry(row1, width=7, bg=ENTRY_BG, font=LABEL_FONT, relief="solid", bd=1)
        self.num_entry.pack(side="left", padx=(0,8))
        self._add_context_menu(self.num_entry)

        tk.Label(row1, text="Greek:", bg=BG, font=LABEL_FONT).pack(side="left", padx=(0,2))
        self.greek_option = tk.StringVar(value="Include")
        self.greek_dropdown = ttk.Combobox(
            row1, textvariable=self.greek_option,
            values=["Include", "Exclude", "Greek Only"],
            width=11, state="readonly", font=LABEL_FONT
        )
        self.greek_dropdown.pack(side="left", padx=(0,12))

        self.exclude_short = tk.BooleanVar(value=False)
        self.frag_check = tk.Checkbutton(
            row1, text="Exclude Fragments",
            variable=self.exclude_short,
            bg=BG, font=LABEL_FONT
        )
        self.frag_check.pack(side="left", padx=(0,12))

        # Build button — right-aligned in row1
        tk.Button(
            row1, text="Build Corpus",
            command=self.build_corpus,
            bg=BTN_BG, fg=BTN_FG,
            font=("Segoe UI", 9, "bold"),
            relief="flat", padx=14, pady=3,
            cursor="hand2"
        ).pack(side="right", padx=(0,4))

        # Shows whether the key is deciding the settings
        self.lock_label = tk.Label(row1, text="", bg=BG, fg="#8a5a00",
                                   font=("Segoe UI", 8, "italic"))
        self.lock_label.pack(side="right", padx=(0,10))

        # Row 2: Key / Copy / Save / Browse  +  date/length filters
        row2 = tk.Frame(ctrl, bg=BG)
        row2.pack(fill="x", pady=2)

        tk.Label(row2, text="Key:", bg=BG, font=LABEL_FONT).pack(side="left", padx=(4,2))
        self.key_var = tk.StringVar(value="")
        self.seed_entry = tk.Entry(row2, width=32, bg=ENTRY_BG, font=MONO_FONT, relief="solid", bd=1,
                                   textvariable=self.key_var)
        self.seed_entry.pack(side="left", padx=(0,3))
        self._add_context_menu(self.seed_entry, replace_on_paste=True)
        # A key is always pasted whole, so a paste replaces the field's
        # contents instead of being inserted next to another key.
        self.seed_entry.bind("<<Paste>>", self._paste_key)
        tk.Button(
            row2, text="Copy", command=self.copy_seed_to_clipboard,
            font=LABEL_FONT, relief="flat", bg="#d0d0d0", padx=6
        ).pack(side="left", padx=(0,3))
        tk.Button(
            row2, text="Clear Key", command=self.clear_key,
            font=LABEL_FONT, relief="flat", bg="#d0d0d0", padx=6
        ).pack(side="left", padx=(0,10))

        tk.Label(row2, text="Save to:", bg=BG, font=LABEL_FONT).pack(side="left", padx=(0,2))
        self.save_entry = tk.Entry(row2, width=34, bg=ENTRY_BG, font=LABEL_FONT, relief="solid", bd=1)
        self.save_entry.pack(side="left", padx=(0,3))
        self._add_context_menu(self.save_entry)
        tk.Button(
            row2, text="Browse", command=self.select_save_location,
            font=LABEL_FONT, relief="flat", bg="#d0d0d0", padx=6
        ).pack(side="left", padx=(0,0))

        # Row 3: Date filter + Length filter — compact inline
        row3 = tk.Frame(ctrl, bg=BG)
        row3.pack(fill="x", pady=2)

        self.date_filter_enabled = tk.BooleanVar(value=False)
        self.date_check = tk.Checkbutton(
            row3, text="Date Filter",
            variable=self.date_filter_enabled,
            command=self.toggle_date_widgets,
            bg=BG, font=LABEL_FONT
        )
        self.date_check.pack(side="left", padx=(4,2))

        tk.Label(row3, text="From:", bg=BG, font=LABEL_FONT).pack(side="left", padx=(0,2))
        self.start_year_spin = ttk.Spinbox(
            row3, from_=-600, to=1500, width=6, state="disabled", font=LABEL_FONT
        )
        self.start_year_spin.set(1)
        self.start_year_spin.pack(side="left", padx=(0,4))

        tk.Label(row3, text="To:", bg=BG, font=LABEL_FONT).pack(side="left", padx=(0,2))
        self.end_year_spin = ttk.Spinbox(
            row3, from_=-600, to=1500, width=6, state="disabled", font=LABEL_FONT
        )
        self.end_year_spin.set(400)
        self.end_year_spin.pack(side="left", padx=(0,16))

        # Separator
        tk.Frame(row3, bg=BORDER, width=1).pack(side="left", fill="y", padx=4)

        self.len_filter_enabled = tk.BooleanVar(value=False)
        self.len_check = tk.Checkbutton(
            row3, text="Length Filter",
            variable=self.len_filter_enabled,
            command=self.toggle_len_widgets,
            bg=BG, font=LABEL_FONT
        )
        self.len_check.pack(side="left", padx=(8,2))

        tk.Label(row3, text="Min:", bg=BG, font=LABEL_FONT).pack(side="left", padx=(0,2))
        self.len_min_spin = ttk.Spinbox(
            row3, from_=0, to=99999, width=6, state="disabled", font=LABEL_FONT
        )
        self.len_min_spin.set(0)
        self.len_min_spin.pack(side="left", padx=(0,4))

        tk.Label(row3, text="Max:", bg=BG, font=LABEL_FONT).pack(side="left", padx=(0,2))
        self.len_max_spin = ttk.Spinbox(
            row3, from_=0, to=99999, width=6, state="disabled", font=LABEL_FONT
        )
        self.len_max_spin.set(50)
        self.len_max_spin.pack(side="left", padx=(0,4))

        self.len_hint = tk.Label(row3, text="", bg=BG, fg="#666", font=("Segoe UI", 8, "italic"))
        self.len_hint.pack(side="left", padx=(4,0))

        # ── Thin separator ───────────────────────────────────────────────
        tk.Frame(self, bg=BORDER, height=1).pack(fill="x", side="top")

        # ── Main area: dataset panel + left info panel + corpus preview ──
        main = tk.Frame(self, bg=BG)
        main.pack(fill="both", expand=True, side="top")
        main.columnconfigure(2, weight=1)
        main.rowconfigure(0, weight=1)

        # Dataset selection panel (leftmost)
        ds_panel = tk.Frame(main, bg=PANEL_BG, width=170, relief="flat")
        ds_panel.grid(row=0, column=0, sticky="ns", padx=(4,0), pady=4)
        ds_panel.pack_propagate(False)

        tk.Label(
            ds_panel, text="Datasets",
            bg="#3a3a3a", fg="white",
            font=("Segoe UI", 9, "bold"),
            anchor="w", padx=8, pady=4
        ).pack(fill="x")

        # Select All / Deselect All buttons
        btn_row = tk.Frame(ds_panel, bg=PANEL_BG)
        btn_row.pack(fill="x", padx=4, pady=(4,2))
        self.ds_all_btn = tk.Button(
            btn_row, text="All", font=("Segoe UI", 7), relief="flat",
            bg="#d0d0d0", padx=4,
            command=self._select_all_datasets
        )
        self.ds_all_btn.pack(side="left", padx=(0,2))
        self.ds_none_btn = tk.Button(
            btn_row, text="None", font=("Segoe UI", 7), relief="flat",
            bg="#d0d0d0", padx=4,
            command=self._deselect_all_datasets
        )
        self.ds_none_btn.pack(side="left")

        # Scrollable checkbox area
        ds_canvas = tk.Canvas(ds_panel, bg=PANEL_BG, highlightthickness=0)
        ds_scroll = ttk.Scrollbar(ds_panel, orient="vertical", command=ds_canvas.yview)
        self._ds_checkbox_frame = tk.Frame(ds_canvas, bg=PANEL_BG)
        self._ds_checkbox_frame.bind(
            "<Configure>",
            lambda _event: ds_canvas.configure(scrollregion=ds_canvas.bbox("all"))
        )
        ds_canvas.create_window((0, 0), window=self._ds_checkbox_frame, anchor="nw")
        ds_canvas.configure(yscrollcommand=ds_scroll.set)
        ds_canvas.pack(side="left", fill="both", expand=True, padx=(4,0), pady=2)
        ds_scroll.pack(side="right", fill="y")

        # Populate checkboxes from available datasets
        self._dataset_vars: Dict[str, tk.BooleanVar] = {}
        self._dataset_checks: Dict[str, tk.Checkbutton] = {}
        self._populate_dataset_checkboxes()

        # Left info panel (AntConc-style)
        left_panel = tk.Frame(main, bg=PANEL_BG, width=190, relief="flat")
        left_panel.grid(row=0, column=1, sticky="ns", padx=(4,0), pady=4)
        left_panel.pack_propagate(False)

        tk.Label(
            left_panel, text="Corpus Info",
            bg="#3a3a3a", fg="white",
            font=("Segoe UI", 9, "bold"),
            anchor="w", padx=8, pady=4
        ).pack(fill="x")

        self._info_labels = {}
        info_fields = [
            ("dataset",      "Dataset"),
            ("inscriptions", "Inscriptions"),
            ("tokens",       "Total Tokens"),
            ("text_tokens",  "Text Tokens"),
            ("avg_len",      "Avg Length"),
            ("date_range",   "Date Filter"),
            ("len_filter",   "Length Filter"),
            ("greek",        "Greek"),
        ]
        for key, label in info_fields:
            row = tk.Frame(left_panel, bg=PANEL_BG)
            row.pack(fill="x", padx=6, pady=2)
            tk.Label(row, text=label + ":", bg=PANEL_BG,
                     font=("Segoe UI", 8, "bold"), anchor="w", width=13
                     ).pack(side="left")
            val_lbl = tk.Label(row, text="—", bg=PANEL_BG,
                               font=("Segoe UI", 8), anchor="w",
                               wraplength=110, justify="left")
            val_lbl.pack(side="left", fill="x")
            self._info_labels[key] = val_lbl

        # Seed display at bottom of panel
        tk.Frame(left_panel, bg=BORDER, height=1).pack(fill="x", pady=(8,0))
        tk.Label(
            left_panel, text="Active Key",
            bg=PANEL_BG, fg="#555",
            font=("Segoe UI", 8, "bold"),
            anchor="w", padx=6
        ).pack(fill="x", pady=(4,1))
        self.key_display = tk.Text(
            left_panel, height=4, wrap="char",
            bg="#f0f0f0", fg="#222",
            font=("Courier New", 7),
            relief="flat", bd=0,
            state="disabled"
        )
        self.key_display.pack(fill="x", padx=6, pady=(0,6))

        # Right: corpus preview with scrollbar
        preview_frame = tk.Frame(main, bg=BG)
        preview_frame.grid(row=0, column=2, sticky="nsew", padx=4, pady=4)
        preview_frame.rowconfigure(0, weight=1)
        preview_frame.columnconfigure(0, weight=1)

        self.info_box = tk.Text(
            preview_frame,
            wrap="word",
            bg="white", fg="#111",
            font=("Courier New", 9),
            relief="solid", bd=1,
            state="normal",
            selectbackground="#b3d1ff"
        )
        self.info_box.grid(row=0, column=0, sticky="nsew")
        self._add_text_context_menu(self.info_box)

        scrollbar = ttk.Scrollbar(preview_frame, orient="vertical", command=self.info_box.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.info_box.configure(yscrollcommand=scrollbar.set)

        # ── Status bar ───────────────────────────────────────────────────
        self.status = tk.Label(
            self, text="Ready", bg="#2b2b2b", fg="#cccccc",
            anchor="w", font=("Segoe UI", 8), padx=8
        )
        self.status.pack(side="bottom", fill="x")

        # ── Key lock ─────────────────────────────────────────────────────
        # Typing, pasting or clearing a key re-evaluates which controls it
        # decides; those are set to the key's values and greyed out.
        self.key_var.trace_add("write", lambda *_: self._on_key_changed())
        self._on_key_changed()

    # ------------------------------------------------------------------
    # Dataset checkbox helpers
    # ------------------------------------------------------------------

    def _populate_dataset_checkboxes(self):
        """Build checkboxes for all datasets found in DATA_FOLDER."""
        for widget in self._ds_checkbox_frame.winfo_children():
            widget.destroy()
        self._dataset_vars.clear()
        self._dataset_checks.clear()

        all_files = list_datasets()
        found_codes = []
        for p in all_files:
            code = infer_dataset_code_from_filename(p.name)
            if code and code not in found_codes:
                found_codes.append(code)

        for code in found_codes:
            display = DATASET_DISPLAY_NAMES.get(code, code)
            var = tk.BooleanVar(value=False)
            self._dataset_vars[code] = var
            cb = tk.Checkbutton(
                self._ds_checkbox_frame,
                text=display,
                variable=var,
                bg="#f5f5f5",
                font=("Segoe UI", 8),
                anchor="w"
            )
            cb.pack(fill="x", padx=6, pady=1)
            self._dataset_checks[code] = cb

    def _select_all_datasets(self):
        for var in self._dataset_vars.values():
            var.set(True)

    def _deselect_all_datasets(self):
        for var in self._dataset_vars.values():
            var.set(False)

    def _get_selected_codes(self) -> List[str]:
        return [code for code, var in self._dataset_vars.items() if var.get()]

    # ------------------------------------------------------------------
    # Panel update helpers
    # ------------------------------------------------------------------

    def _set_status(self, text: str):
        self.status.config(text=text)

    def _update_info_panel(
        self, dataset: str, n: int, corpus_text: str,
        date_enabled: bool, start_year, end_year,
        len_min, len_max, greek: str, token_display: str, text_tokens: int
    ):
        # Total Tokens counts the saved file the way AntConc does by
        # default (letters only), so it includes the "EDCS" and "ID" label
        # words of every record and the "DATING" and "TO" words of every
        # dating line. Text Tokens counts inscription text only, without
        # any of that metadata, and Avg Length is based on it.
        total_tokens = count_antconc_tokens(corpus_text)
        avg = round(text_tokens / n, 1) if n else 0

        self._info_labels["dataset"].config(text=dataset if dataset else "—")
        self._info_labels["inscriptions"].config(text=str(n))
        self._info_labels["tokens"].config(text=f"{total_tokens:,}")
        self._info_labels["text_tokens"].config(text=f"{text_tokens:,}")
        self._info_labels["avg_len"].config(text=f"{avg} tokens")

        if date_enabled and start_year is not None:
            self._info_labels["date_range"].config(text=f"{start_year} to {end_year}")
        else:
            self._info_labels["date_range"].config(text="None")

        if len_min is not None or len_max is not None:
            lo = len_min if len_min is not None else 0
            hi = len_max if len_max is not None else "∞"
            self._info_labels["len_filter"].config(text=f"{lo}–{hi} chars")
        else:
            self._info_labels["len_filter"].config(text="None")

        self._info_labels["greek"].config(text=greek)

        # Key display box
        self.key_display.config(state="normal")
        self.key_display.delete("1.0", tk.END)
        self.key_display.insert(tk.END, token_display)
        self.key_display.config(state="disabled")

    # ------------------------------------------------------------------
    # UI toggle helpers
    # ------------------------------------------------------------------

    def toggle_date_widgets(self):
        on = self.date_filter_enabled.get() and "date" not in self._locked
        state = "normal" if on else "disabled"
        self.start_year_spin.configure(state=state)
        self.end_year_spin.configure(state=state)

    def toggle_len_widgets(self):
        on = self.len_filter_enabled.get() and "length" not in self._locked
        state = "normal" if on else "disabled"
        self.len_min_spin.configure(state=state)
        self.len_max_spin.configure(state=state)
        self.len_hint.config(
            text="e.g. DMS FELIX PVA XXX HSE = 17" if self.len_filter_enabled.get() else ""
        )

    def select_save_location(self):
        path = filedialog.asksaveasfilename(
            defaultextension=".txt",
            filetypes=[
                ("Text files", "*.txt"),
                ("CSV files", "*.csv"),
                ("JSON files", "*.json"),
                ("All files", "*.*"),
            ],
            title="Save Corpus As"
        )
        if path:
            self.save_entry.delete(0, tk.END)
            self.save_entry.insert(0, path)

    def copy_seed_to_clipboard(self):
        text = self.seed_entry.get().strip()
        if not text:
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update()
            self._set_status("Key copied to clipboard")
            self.after(1500, lambda: self._set_status("Ready"))
        except Exception:
            pass

    def _on_closing(self):
        try:
            clip_data = self.clipboard_get()
            if clip_data:
                self.clipboard_clear()
                self.clipboard_append(clip_data)
                self.update()
        except Exception:
            pass
        finally:
            self.destroy()

    def _paste_key(self, event=None):
        """Replace the whole Key field with the clipboard text."""
        try:
            txt = self.clipboard_get()
        except tk.TclError:
            return "break"
        self.key_var.set(txt.strip())
        self.seed_entry.icursor(tk.END)
        return "break"

    def _add_context_menu(self, widget, replace_on_paste: bool = False):
        menu = tk.Menu(widget, tearoff=0)

        def do_cut():
            widget.focus_set()
            widget.event_generate("<<Cut>>")

        def do_copy():
            widget.focus_set()
            widget.event_generate("<<Copy>>")

        def do_paste():
            widget.focus_set()
            if replace_on_paste:
                self._paste_key()
                return
            try:
                txt = widget.clipboard_get()
            except tk.TclError:
                return
            try:
                if widget.selection_present():
                    widget.delete(widget.index("sel.first"), widget.index("sel.last"))
            except Exception:
                pass
            widget.insert(widget.index(tk.INSERT), txt)

        def do_select_all():
            widget.focus_set()
            try:
                widget.select_range(0, tk.END)
                widget.icursor(tk.END)
            except Exception:
                pass

        menu.add_command(label="Cut", command=do_cut)
        menu.add_command(label="Copy", command=do_copy)
        menu.add_command(label="Paste", command=do_paste)
        menu.add_separator()
        menu.add_command(label="Select All", command=do_select_all)

        def show(event):
            widget.focus_set()
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()

        widget.bind("<Button-3>", show)
        try:
            if self.tk.call("tk", "windowingsystem") == "aqua":
                widget.bind("<Button-2>", show)
                widget.bind("<Control-Button-1>", show)
        except Exception:
            pass

    def _add_text_context_menu(self, text_widget):
        menu = tk.Menu(text_widget, tearoff=0)
        menu.add_command(label="Copy", command=lambda: text_widget.event_generate("<<Copy>>"))
        menu.add_separator()
        menu.add_command(label="Select All", command=lambda: text_widget.tag_add(tk.SEL, "1.0", tk.END))

        def show(event):
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()

        text_widget.bind("<Button-3>", show)
        try:
            if self.tk.call("tk", "windowingsystem") == "aqua":
                text_widget.bind("<Button-2>", show)
                text_widget.bind("<Control-Button-1>", show)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Key lock
    # ------------------------------------------------------------------

    _GROUP_LABELS = {
        "datasets": "datasets", "number": "number", "greek": "Greek",
        "fragments": "fragments", "date": "date", "length": "length",
    }

    @staticmethod
    def _write_field(widget, value):
        """Write into an Entry/Spinbox even if it is currently disabled."""
        state = str(widget.cget("state"))
        widget.configure(state="normal")
        try:
            widget.delete(0, tk.END)
            widget.insert(0, str(value))
        finally:
            widget.configure(state=state)

    def _apply_lock(self, groups):
        """Grey out every control in `groups`; re-enable the rest."""
        self._locked = set(groups)

        def st(group):
            return "disabled" if group in self._locked else "normal"

        self.num_entry.configure(state=st("number"))
        self.greek_dropdown.configure(state="disabled" if "greek" in self._locked else "readonly")
        self.frag_check.configure(state=st("fragments"))
        self.date_check.configure(state=st("date"))
        self.len_check.configure(state=st("length"))
        self.toggle_date_widgets()
        self.toggle_len_widgets()
        for cb in self._dataset_checks.values():
            cb.configure(state=st("datasets"))
        self.ds_all_btn.configure(state=st("datasets"))
        self.ds_none_btn.configure(state=st("datasets"))

    def _show_key_settings(self, eff: Dict):
        """Set every control the key decides to the key's value."""
        locked = eff["locked"]
        if "number" in locked:
            self._write_field(self.num_entry, eff["n"])
        if "greek" in locked:
            self.greek_option.set(eff["greek"])
        if "fragments" in locked:
            self.exclude_short.set(bool(eff["exclude_fragments"]))
        if "date" in locked:
            self.date_filter_enabled.set(bool(eff["date_enabled"]))
            if eff["date_enabled"]:
                self._write_field(self.start_year_spin, int(eff["start_year"]))
                self._write_field(self.end_year_spin, int(eff["end_year"]))
        if "length" in locked:
            has_len = eff["len_min"] is not None or eff["len_max"] is not None
            self.len_filter_enabled.set(has_len)
            if has_len:
                self._write_field(self.len_min_spin, int(eff["len_min"]) if eff["len_min"] is not None else 0)
                self._write_field(self.len_max_spin, int(eff["len_max"]) if eff["len_max"] is not None else 99999)
        if "datasets" in locked:
            codes = set(codes_for_prefix(eff["ds_code"], list_datasets()))
            for code, var in self._dataset_vars.items():
                var.set(code in codes)

    def _on_key_changed(self):
        """Runs whenever the Key field changes (typed, pasted, cleared, or
        written by a build). The controls the key decides take the key's
        values and are locked; all others stay editable."""
        text = self.key_var.get().strip()
        if not text:
            self._apply_lock(set())
            self.lock_label.config(text="")
            return
        try:
            eff = merge_key_and_ui(text, CLI_DEFAULTS)
        except ValueError:
            self._apply_lock(set())
            self.lock_label.config(text="Key not recognised: settings come from the controls", fg="#b00020")
            return

        self._apply_lock(set())          # unlock so the key's values can be written
        self._show_key_settings(eff)
        self._apply_lock(eff["locked"])

        locked = eff["locked"]
        if set(KEY_GROUPS) <= locked:
            msg = "Settings locked by key. Clear Key to edit."
        elif locked:
            names = ", ".join(self._GROUP_LABELS[g] for g in KEY_GROUPS if g in locked)
            msg = f"Locked by key: {names}. Clear Key to edit."
        else:
            msg = "Seed only: settings come from the controls."
        self.lock_label.config(text=msg, fg="#8a5a00")

    def clear_key(self):
        """Empty the Key field: unlocks every control. The controls keep
        the values they showed, and the next build draws a fresh seed."""
        self.seed_entry.delete(0, tk.END)
        self._set_status("Key cleared: settings unlocked. The next build uses a new seed.")

    # ------------------------------------------------------------------
    # Build
    # ------------------------------------------------------------------

    def _read_ui_state(self) -> Dict:
        """Current control values. Raises ValueError on a non-integer field."""
        date_on = bool(self.date_filter_enabled.get())
        len_on = bool(self.len_filter_enabled.get())
        num_text = self.num_entry.get().strip()
        return {
            "n": int(num_text) if num_text else None,
            "greek": self.greek_option.get(),
            "date_enabled": date_on,
            "start_year": int(self.start_year_spin.get()) if date_on else None,
            "end_year": int(self.end_year_spin.get()) if date_on else None,
            "exclude_fragments": bool(self.exclude_short.get()),
            "len_min": int(self.len_min_spin.get()) if len_on else None,
            "len_max": int(self.len_max_spin.get()) if len_on else None,
            "codes": self._get_selected_codes(),
        }

    def build_corpus(self):
        try:
            try:
                ui = self._read_ui_state()
            except ValueError:
                messagebox.showerror("Invalid Input", "Number, year and length fields must be whole numbers.")
                return

            try:
                eff = merge_key_and_ui(self.seed_entry.get(), ui)
            except ValueError as ve:
                messagebox.showwarning("Invalid Key", str(ve))
                return

            save_path = self.save_entry.get().strip()
            if not save_path:
                messagebox.showerror("Missing Path", "Please choose where to save the output.")
                return

            self._set_status("Generating corpus via SHA-256 deterministic selection...")
            self.update()

            all_files = list_datasets()
            try:
                try:
                    result = run_build(eff, all_files)
                except DataMismatchError as dm:
                    proceed = messagebox.askyesno(
                        "Data Does Not Match Key",
                        f"{dm}\n\nBuild anyway? The result will NOT be the corpus this key was created for."
                    )
                    if not proceed:
                        self._set_status("Cancelled: data does not match key")
                        return
                    result = run_build(eff, all_files, allow_mismatch=True)
            except ValueError as ve:
                messagebox.showerror("Build Error", str(ve))
                self._set_status("Build failed")
                return

            key = result["key"]
            eff = result["eff"]
            n = eff["n"]
            corpus_text = result["corpus_text"]
            subset_pairs = result["subset_pairs"]

            save_corpus(save_path, corpus_text, subset_pairs, key)
            write_manifest(save_path, result)

            # The build succeeded: only now show its key. Writing it into the
            # Key field sets every control to the key's values and locks them.
            self.seed_entry.delete(0, tk.END)
            self.seed_entry.insert(0, key)

            self.info_box.delete("1.0", tk.END)
            self.info_box.insert(tk.END, corpus_text)
            self.info_box.see("1.0")

            if result["code_prefix"] == "ALL":
                dataset_label = "All Sites"
            else:
                dataset_label = " + ".join(
                    DATASET_DISPLAY_NAMES.get(c, c) for c in result["selected_codes"]
                )

            date_on = bool(eff["date_enabled"])
            self._update_info_panel(
                dataset=dataset_label,
                n=n,
                corpus_text=corpus_text,
                date_enabled=date_on,
                start_year=eff["start_year"] if date_on else None,
                end_year=eff["end_year"] if date_on else None,
                len_min=eff["len_min"],
                len_max=eff["len_max"],
                greek=eff["greek"],
                token_display=key,
                text_tokens=sum(count_text_tokens(text) for _, text in subset_pairs),
            )

            self._set_status(f"Done  |  {n} inscriptions  |  Saved: {save_path}  |  Key: {key}")

        except Exception as exc:
            traceback.print_exc()
            messagebox.showerror("Unexpected Error", str(exc))


# ---------------------------------------------
# Entry point
# ---------------------------------------------
# With arguments: headless command line (see main_cli).
# Without arguments: the GUI.
if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(main_cli(sys.argv[1:]))
    if not HAVE_TK:
        print("Tkinter is not installed, so the window cannot open. "
              "Use the command line instead: --key KEY --out FILE", file=sys.stderr)
        sys.exit(1)
    app = CorpusCompilerApp()
    app.mainloop()
