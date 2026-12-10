from __future__ import annotations

import hashlib
import os
import re

from .models import ParsedBlock, ParseResult

# Supported file extensions -> parser format
SUPPORTED_EXTENSIONS: dict[str, str] = {
    ".str": "str",
    ".ini": "ini",
    ".inc": "ini",
}

# In BFME/Sage INI files, lines containing `=` are normally single-line key/value
# properties. Only these LHS keywords open a nested block closed by `End`.
_INI_ASSIGNMENT_BLOCK_OPENERS: frozenset[str] = frozenset({
    "body",
    "behavior",
    "draw",
    "clientupdate",
    "clientbehavior",
    "animation",
    "animationstate",
    "modelconditionstate",
    "transitionstate",
    "conditionstate",
    "defaultconditionstate",
    "defaultmodelconditionstate",
    "idleanimationstate",
    "weaponset",
    "armorset",
    "locomotorset",
    "attackset",
    "engineeringparameters",
    "replacemodule",
    "meleebehavior",
    "lodoptions",
    "soundstate",
    "soundupgrade",
    "threatbreakdown",
})

# Non-`=` directives inside INI blocks that are single-line (no matching `End`).
_INI_SINGLE_LINE_NO_EQUALS: frozenset[str] = frozenset({
    "removemodule",
    "beginscript",
    "endscript",
    "particlesysbone",
    "geometrycontactpoint",
    "geometryname",
    "rubbleneighbor",
    "animationspeedfactorrange",
    "pristineshowsubobject",
    "pristinehidesubobject",
    "damagedshowsubobject",
    "damagedhidesubobject",
    "reallydamagedshowsubobject",
    "reallydamagedhidesubobject",
    "rubbleshowsubobject",
    "rubblehidesubobject",
})

_DEFINE_RE = re.compile(r"^#define\s+([A-Za-z0-9_.\-]+)\b", re.IGNORECASE)
_INCLUDE_RE = re.compile(r"^#include\b", re.IGNORECASE)


def detect_format(rel_path: str) -> str | None:
    """Return 'str', 'ini', or None if the file extension is not patch-supported."""
    ext = os.path.splitext(rel_path)[1].lower()
    return SUPPORTED_EXTENSIONS.get(ext)


def normalize_block_hash(raw_bytes: bytes) -> str:
    """Compute a stable SHA-256 hash of a block independent of CRLF vs LF and trailing spaces."""
    text = raw_bytes.decode("latin-1")
    norm_lines = [line.rstrip(" \t\r\n") for line in text.splitlines()]
    normalized = "\n".join(norm_lines).encode("latin-1")
    return hashlib.sha256(normalized).hexdigest()


def _strip_str_comment(line: str) -> str:
    """Strip a `//` comment from a .str line outside double quotes."""
    in_quotes = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == '"':
            in_quotes = not in_quotes
        elif not in_quotes and ch == "/" and i + 1 < n and line[i + 1] == "/":
            return line[:i]
        i += 1
    return line


def _record_block(result: ParseResult, block: ParsedBlock) -> None:
    result.blocks.append(block)
    occ = result.occurrences_by_canonical.setdefault(block.canonical_key, [])
    occ.append(block)
    if len(occ) == 2:
        result.duplicate_keys.append(block.key)
    # Last definition wins in BFME/Sage engine
    result.by_canonical[block.canonical_key] = block


def _is_end_token(code: str) -> bool:
    """True if the line's first token is `End` (tolerating BFME quirks like `End =`)."""
    first = code.split(None, 1)[0].rstrip("=").lower()
    return first == "end"


def _strip_ini_comment(line: str) -> str:
    """Strip `;` or `//` comments from an INI line outside double quotes."""
    in_quotes = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == '"':
            in_quotes = not in_quotes
        elif not in_quotes:
            if ch == ";":
                return line[:i]
            if ch == "/" and i + 1 < n and line[i + 1] == "/":
                return line[:i]
        i += 1
    return line


def parse_str_bytes(data: bytes) -> ParseResult:
    """Parse a BFME `.str` string table (e.g. `data/lotr.str`) into top-level blocks."""
    lines = data.splitlines(keepends=True)
    result = ParseResult(format="str", lines=lines)

    i = 0
    n = len(lines)
    while i < n:
        text = _strip_str_comment(lines[i].decode("latin-1")).strip()
        if not text:
            i += 1
            continue

        if text.upper() == "END":
            result.errors.append(f"Unexpected END at line {i + 1}")
            i += 1
            continue

        if text.startswith('"'):
            result.errors.append(f"Unexpected string literal outside block at line {i + 1}")
            i += 1
            continue

        key = text
        start_line = i
        i += 1
        found_end = False
        while i < n:
            body_text = _strip_str_comment(lines[i].decode("latin-1")).strip()
            if body_text.upper() == "END":
                end_line = i + 1
                found_end = True
                i += 1
                break
            i += 1

        if not found_end:
            result.errors.append(f"Unterminated string block '{key}' starting at line {start_line + 1}")
            break

        raw = b"".join(lines[start_line:end_line])
        canonical = key.lower()
        block = ParsedBlock(
            key=key,
            canonical_key=canonical,
            start_line=start_line,
            end_line=end_line,
            raw_bytes=raw,
            normalized_hash=normalize_block_hash(raw),
        )
        _record_block(result, block)

    return result


def _is_ini_nested_opener(code: str) -> bool:
    """Return True if a non-empty, comment-stripped line inside an INI block opens a nested `End` block."""
    if "=" in code:
        lhs, rhs = code.split("=", 1)
        lhs_stripped = lhs.strip().lower()
        first_word = lhs_stripped.split()[0] if lhs_stripped else ""
        if first_word in _INI_ASSIGNMENT_BLOCK_OPENERS:
            return True
        # `AddEmotion = Terror_Base` is single-line, while `AddEmotion = OVERRIDE Taunt_Base ... End` is a block.
        if first_word == "addemotion" and rhs.strip().lower().startswith("override"):
            return True
        return False

    tokens = code.split()
    if not tokens:
        return False
    first = tokens[0].lower()

    if first.startswith("#"):
        return False

    if first in _INI_SINGLE_LINE_NO_EQUALS:
        return False

    # Multi-line value continuations or list items
    if first[0] in ('"', "+", "-", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9"):
        return False

    return True


def parse_ini_bytes(data: bytes) -> ParseResult:
    """Parse a BFME `.ini` / `.inc` file into top-level `#define`s and `Block ... End` entries."""
    lines = data.splitlines(keepends=True)
    result = ParseResult(format="ini", lines=lines)

    i = 0
    n = len(lines)
    while i < n:
        code = _strip_ini_comment(lines[i].decode("latin-1")).strip()
        if not code:
            i += 1
            continue

        if _INCLUDE_RE.match(code):
            i += 1
            continue

        define_match = _DEFINE_RE.match(code)
        if define_match:
            macro_name = define_match.group(1)
            start_line = i
            i += 1
            raw = lines[start_line]
            key = f"DEFINE:{macro_name}"
            canonical = key.lower()
            block = ParsedBlock(
                key=key,
                canonical_key=canonical,
                start_line=start_line,
                end_line=i,
                raw_bytes=raw,
                normalized_hash=normalize_block_hash(raw),
            )
            _record_block(result, block)
            continue

        if _is_end_token(code):
            result.errors.append(f"Unexpected top-level End at line {i + 1}")
            i += 1
            continue

        if "=" in code:
            i += 1
            continue

        tokens = code.split()
        block_type = tokens[0]
        block_name = tokens[1] if len(tokens) >= 2 else ""
        key = f"{block_type}:{block_name}" if block_name else block_type
        start_line = i
        depth = 1
        in_script = False
        i += 1

        while i < n and depth > 0:
            inner = _strip_ini_comment(lines[i].decode("latin-1")).strip()
            if not inner:
                i += 1
                continue

            lower_inner = inner.lower()
            if lower_inner == "beginscript":
                in_script = True
                i += 1
                continue
            if lower_inner == "endscript":
                in_script = False
                i += 1
                continue
            if in_script:
                i += 1
                continue

            if _is_end_token(inner):
                depth -= 1
                i += 1
                continue

            if _is_ini_nested_opener(inner):
                depth += 1
            i += 1

        if depth != 0:
            result.errors.append(
                f"Unterminated INI block '{key}' starting at line {start_line + 1} (remaining depth={depth})"
            )
            break

        end_line = i
        raw = b"".join(lines[start_line:end_line])
        canonical = key.lower()
        block = ParsedBlock(
            key=key,
            canonical_key=canonical,
            start_line=start_line,
            end_line=end_line,
            raw_bytes=raw,
            normalized_hash=normalize_block_hash(raw),
        )
        _record_block(result, block)

    return result


def parse_bytes(data: bytes, rel_path: str, fmt: str | None = None) -> ParseResult:
    """Parse raw file bytes using the detected or explicit format."""
    resolved = fmt or detect_format(rel_path)
    if resolved == "str":
        return parse_str_bytes(data)
    if resolved == "ini":
        return parse_ini_bytes(data)
    raise ValueError(f"Unsupported patch format for '{rel_path}': {resolved!r}")
