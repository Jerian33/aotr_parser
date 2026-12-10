from __future__ import annotations

import json
import os
import shutil
from typing import Callable

from .models import (
    ApplyResult,
    ConflictEntry,
    DiffSummary,
    FilePatch,
    PATCH_MANIFEST_FILENAME,
    PATCHES_DIR,
    PatchManifest,
    PatchOp,
    RebaseResult,
)
from .parsers import detect_format, parse_bytes

SKIP_DIRS = {".git", PATCHES_DIR, "_rotwk_", "_extraartifacts_", ".checksums"}


def _atomic_write_bytes(dest_path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    tmp_path = dest_path + ".aotr_tmp"
    with open(tmp_path, "wb") as f:
        f.write(data)
    os.replace(tmp_path, dest_path)


def _detect_eol(data: bytes) -> bytes:
    if b"\r\n" in data:
        return b"\r\n"
    return b"\n"


def _ensure_trailing_eol(block_bytes: bytes, eol: bytes) -> bytes:
    if not block_bytes:
        return block_bytes
    if block_bytes.endswith(b"\n"):
        return block_bytes
    return block_bytes + eol


def diff_bytes(old_bytes: bytes, new_bytes: bytes, rel_path: str, fmt: str | None = None) -> DiffSummary:
    """Compute a block-level diff summary between two versions of a supported monolithic file."""
    resolved = fmt or detect_format(rel_path)
    if not resolved:
        raise ValueError(f"Unsupported file format for diff: {rel_path}")

    old_parsed = parse_bytes(old_bytes, rel_path, fmt=resolved)
    new_parsed = parse_bytes(new_bytes, rel_path, fmt=resolved)

    errors: list[str] = []
    if old_parsed.errors:
        errors.extend(f"base: {e}" for e in old_parsed.errors)
    if new_parsed.errors:
        errors.extend(f"target: {e}" for e in new_parsed.errors)
    if errors:
        return DiffSummary(rel_path=rel_path, format=resolved, parse_errors=errors)

    added: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []

    for canonical, new_block in new_parsed.by_canonical.items():
        old_block = old_parsed.by_canonical.get(canonical)
        if old_block is None:
            added.append(new_block.key)
        elif old_block.normalized_hash != new_block.normalized_hash:
            modified.append(new_block.key)

    for canonical, old_block in old_parsed.by_canonical.items():
        if canonical not in new_parsed.by_canonical:
            deleted.append(old_block.key)

    return DiffSummary(
        rel_path=rel_path,
        format=resolved,
        added_keys=added,
        modified_keys=modified,
        deleted_keys=deleted,
    )


def extract_file_patch(
    base_bytes: bytes,
    mod_bytes: bytes,
    rel_path: str,
    fmt: str | None = None,
) -> tuple[FilePatch | None, list[str]]:
    """Extract block-level patch ops from `(base_bytes -> mod_bytes)`.

    Returns `(FilePatch, warnings)`:
      - `FilePatch is None` means the file could not be safely patch-compiled (caller should ship raw file).
      - `FilePatch.ops == []` means no block-level differences were found.
    """
    resolved = fmt or detect_format(rel_path)
    if not resolved:
        return None, [f"Unsupported extension for '{rel_path}'"]

    base_parsed = parse_bytes(base_bytes, rel_path, fmt=resolved)
    if base_parsed.errors:
        return None, [f"Base parse error in '{rel_path}': {base_parsed.errors[0]}"]

    mod_parsed = parse_bytes(mod_bytes, rel_path, fmt=resolved)
    if mod_parsed.errors:
        return None, [f"Mod parse error in '{rel_path}': {mod_parsed.errors[0]}"]

    ops: list[PatchOp] = []
    warnings: list[str] = []

    for canonical, mod_block in mod_parsed.by_canonical.items():
        base_block = base_parsed.by_canonical.get(canonical)
        if base_block is None:
            ops.append(
                PatchOp(
                    op="add",
                    key=mod_block.key,
                    content=mod_block.raw_bytes.decode("latin-1"),
                )
            )
        elif base_block.normalized_hash != mod_block.normalized_hash:
            if len(base_parsed.occurrences_by_canonical.get(canonical, [])) > 1:
                warnings.append(
                    f"Modified key '{mod_block.key}' is duplicated in base '{rel_path}'; "
                    "falling back to raw file to avoid ambiguous patch."
                )
                return None, warnings
            ops.append(
                PatchOp(
                    op="replace",
                    key=mod_block.key,
                    base_hash=base_block.normalized_hash,
                    content=mod_block.raw_bytes.decode("latin-1"),
                )
            )

    for canonical, base_block in base_parsed.by_canonical.items():
        if canonical not in mod_parsed.by_canonical:
            if len(base_parsed.occurrences_by_canonical.get(canonical, [])) > 1:
                warnings.append(
                    f"Deleted key '{base_block.key}' is duplicated in base '{rel_path}'; "
                    "falling back to raw file to avoid ambiguous patch."
                )
                return None, warnings
            ops.append(
                PatchOp(
                    op="delete",
                    key=base_block.key,
                    base_hash=base_block.normalized_hash,
                )
            )

    return FilePatch(rel_path=rel_path, format=resolved, ops=ops), warnings


def extract_dir_patches(
    base_dir: str,
    mod_dir: str,
    *,
    base_aotr_version: str = "",
    skip_paths: set[str] | None = None,
) -> tuple[PatchManifest, list[str], list[str]]:
    """Scan `mod_dir` and compile supported modified monolithic files against `base_dir`.

    Returns `(manifest, compiled_rel_paths, warnings)`:
      - `compiled_rel_paths` lists every relative file path handled by the patch manifest
        (including files identical to base) that can be omitted from the published zip.
    """
    skip_norm = {p.replace("\\", "/").lower() for p in (skip_paths or set())}
    manifest = PatchManifest(base_aotr_version=base_aotr_version)
    compiled_paths: list[str] = []
    warnings: list[str] = []

    for root, dirs, files in os.walk(mod_dir):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and ".git" not in d]
        for filename in sorted(files):
            abs_mod = os.path.join(root, filename)
            rel_path = os.path.relpath(abs_mod, mod_dir).replace("\\", "/")
            if rel_path.lower() in skip_norm:
                continue
            if detect_format(rel_path) is None:
                continue

            abs_base = os.path.join(base_dir, rel_path.replace("/", os.sep))
            if not os.path.isfile(abs_base):
                # Brand-new file introduced by the submod -> ship normally as a regular file
                continue

            with open(abs_base, "rb") as f:
                base_bytes = f.read()
            with open(abs_mod, "rb") as f:
                mod_bytes = f.read()

            file_patch, file_warnings = extract_file_patch(base_bytes, mod_bytes, rel_path)
            warnings.extend(file_warnings)
            if file_patch is None:
                continue

            compiled_paths.append(rel_path)
            if file_patch.ops:
                manifest.files[rel_path] = file_patch

    return manifest, compiled_paths, warnings


def apply_file_patch(
    base_bytes: bytes,
    file_patch: FilePatch,
    *,
    mod_slug: str = "",
    claimed_keys: dict[str, str] | None = None,
) -> tuple[bytes, int, list[ConflictEntry]]:
    """Apply a single `FilePatch` onto `base_bytes`.

    Returns `(merged_bytes, ops_applied, conflicts)`.
    """
    parsed = parse_bytes(base_bytes, file_patch.rel_path, fmt=file_patch.format)
    if parsed.errors:
        return (
            base_bytes,
            0,
            [
                ConflictEntry(
                    kind="parse_error",
                    rel_path=file_patch.rel_path,
                    key="",
                    mod_slug=mod_slug,
                    message=f"Could not parse base file '{file_patch.rel_path}': {parsed.errors[0]}",
                )
            ],
        )

    eol = _detect_eol(base_bytes)
    conflicts: list[ConflictEntry] = []
    # Map (start_line, end_line) -> replacement bytes (b"" for deletion)
    span_edits: list[tuple[int, int, bytes]] = []
    appends: list[bytes] = []
    ops_applied = 0

    for op in file_patch.ops:
        canonical = op.canonical_key
        prev_mod = claimed_keys.get(canonical) if claimed_keys is not None else None
        if prev_mod and prev_mod != mod_slug:
            conflicts.append(
                ConflictEntry(
                    kind="mod_overlap",
                    rel_path=file_patch.rel_path,
                    key=op.key,
                    mod_slug=mod_slug,
                    other_mod=prev_mod,
                    message=(
                        f"Mod '{mod_slug}' overrides '{op.key}' in '{file_patch.rel_path}' "
                        f"which was also patched by '{prev_mod}'."
                    ),
                )
            )
        if claimed_keys is not None:
            claimed_keys[canonical] = mod_slug

        target = parsed.by_canonical.get(canonical)

        if op.op == "replace":
            replacement = _ensure_trailing_eol(op.content_bytes(), eol)
            if target is None:
                conflicts.append(
                    ConflictEntry(
                        kind="base_missing",
                        rel_path=file_patch.rel_path,
                        key=op.key,
                        mod_slug=mod_slug,
                        message=(
                            f"Target block '{op.key}' was not found in base '{file_patch.rel_path}' "
                            "(removed or renamed in AotR); appended block instead."
                        ),
                    )
                )
                appends.append(replacement)
            else:
                if op.base_hash and not prev_mod and target.normalized_hash != op.base_hash:
                    conflicts.append(
                        ConflictEntry(
                            kind="base_modified",
                            rel_path=file_patch.rel_path,
                            key=op.key,
                            mod_slug=mod_slug,
                            message=(
                                f"Base block '{op.key}' in '{file_patch.rel_path}' changed since "
                                "this patch was created; applied mod override anyway."
                            ),
                        )
                    )
                span_edits.append((target.start_line, target.end_line, replacement))
            ops_applied += 1

        elif op.op == "delete":
            if target is None:
                conflicts.append(
                    ConflictEntry(
                        kind="base_missing",
                        rel_path=file_patch.rel_path,
                        key=op.key,
                        mod_slug=mod_slug,
                        message=(
                            f"Block '{op.key}' slated for deletion is already missing in "
                            f"'{file_patch.rel_path}'."
                        ),
                    )
                )
            else:
                if op.base_hash and not prev_mod and target.normalized_hash != op.base_hash:
                    conflicts.append(
                        ConflictEntry(
                            kind="base_modified",
                            rel_path=file_patch.rel_path,
                            key=op.key,
                            mod_slug=mod_slug,
                            message=(
                                f"Base block '{op.key}' in '{file_patch.rel_path}' changed before "
                                "deletion; deleted anyway."
                            ),
                        )
                    )
                span_edits.append((target.start_line, target.end_line, b""))
                ops_applied += 1

        elif op.op == "add":
            addition = _ensure_trailing_eol(op.content_bytes(), eol)
            if target is not None:
                conflicts.append(
                    ConflictEntry(
                        kind="duplicate_add",
                        rel_path=file_patch.rel_path,
                        key=op.key,
                        mod_slug=mod_slug,
                        message=(
                            f"Added block '{op.key}' already exists in '{file_patch.rel_path}'; "
                            "replaced existing block."
                        ),
                    )
                )
                span_edits.append((target.start_line, target.end_line, addition))
            else:
                appends.append(addition)
            ops_applied += 1

    out_lines = list(parsed.lines)
    # Apply span edits in reverse line order so indices remain valid
    for start_line, end_line, replacement in sorted(span_edits, key=lambda x: x[0], reverse=True):
        out_lines[start_line:end_line] = [replacement] if replacement else []

    if appends:
        if out_lines and not out_lines[-1].endswith(b"\n"):
            out_lines.append(eol)
        for addition in appends:
            out_lines.append(eol)
            out_lines.append(addition)

    return b"".join(out_lines), ops_applied, conflicts


def apply_patches_to_dir(
    game_dir: str,
    manifests_by_mod: list[tuple[str, PatchManifest]],
    *,
    dry_run: bool = False,
    write_fn: Callable[[str, bytes], None] | None = None,
) -> ApplyResult:
    """Apply one or more `(mod_slug, PatchManifest)` entries in load order onto `game_dir`."""
    writer = write_fn or _atomic_write_bytes
    result = ApplyResult()

    # Group patches by target relative path while preserving mod load order
    patches_per_file: dict[str, list[tuple[str, FilePatch]]] = {}
    for mod_slug, manifest in manifests_by_mod:
        for rel_path, file_patch in manifest.files.items():
            patches_per_file.setdefault(rel_path, []).append((mod_slug, file_patch))

    for rel_path, mod_patches in patches_per_file.items():
        abs_target = os.path.join(game_dir, rel_path.replace("/", os.sep))
        if not os.path.isfile(abs_target):
            for mod_slug, fp in mod_patches:
                result.conflicts.append(
                    ConflictEntry(
                        kind="base_missing",
                        rel_path=rel_path,
                        key="*",
                        mod_slug=mod_slug,
                        message=f"Target base file '{rel_path}' does not exist in game directory.",
                    )
                )
            continue

        with open(abs_target, "rb") as f:
            current_bytes = f.read()

        claimed_keys: dict[str, str] = {}
        file_ops = 0
        for mod_slug, file_patch in mod_patches:
            current_bytes, ops_count, conflicts = apply_file_patch(
                current_bytes,
                file_patch,
                mod_slug=mod_slug,
                claimed_keys=claimed_keys,
            )
            file_ops += ops_count
            result.conflicts.extend(conflicts)

        if file_ops > 0:
            if not dry_run:
                writer(abs_target, current_bytes)
            result.patched_files.append(rel_path)
            result.ops_applied += file_ops

    return result


def format_conflict_report(conflicts: list[ConflictEntry], title: str = "AotR Patch Conflict Report") -> str:
    """Render a readable plain-text conflict report for authors or devs."""
    lines = [title, "=" * len(title), ""]
    if not conflicts:
        lines.append("No conflicts detected. All patches applied cleanly.")
        return "\n".join(lines) + "\n"

    lines.append(f"Total discrepancies/conflicts: {len(conflicts)}")
    lines.append("")
    for idx, c in enumerate(conflicts, 1):
        mod_part = f" [{c.mod_slug}]" if c.mod_slug else ""
        lines.append(f"{idx}. [{c.kind.upper()}]{mod_part} {c.rel_path} :: {c.key}")
        if c.message:
            lines.append(f"   {c.message}")
    return "\n".join(lines) + "\n"


def rebase_mod_dir(
    new_base_dir: str,
    manifest: PatchManifest,
    working_dir: str,
    *,
    mod_slug: str = "",
    backup_dir: str | None = None,
    report_path: str | None = None,
) -> RebaseResult:
    """Regenerate up-to-date editable working files in `working_dir` from `new_base_dir` + `manifest`.

    Backs up existing working files into `backup_dir` before overwriting, applies the saved
    patches onto the new base files, and writes a conflict report if any blocks drifted.
    """
    result = RebaseResult(backup_dir=backup_dir or "")

    for rel_path, file_patch in manifest.files.items():
        abs_new_base = os.path.join(new_base_dir, rel_path.replace("/", os.sep))
        abs_working = os.path.join(working_dir, rel_path.replace("/", os.sep))

        if not os.path.isfile(abs_new_base):
            result.conflicts.append(
                ConflictEntry(
                    kind="base_missing",
                    rel_path=rel_path,
                    key="*",
                    mod_slug=mod_slug,
                    message=f"Base file '{rel_path}' no longer exists in the new AotR installation.",
                )
            )
            continue

        if backup_dir and os.path.isfile(abs_working):
            abs_backup = os.path.join(backup_dir, rel_path.replace("/", os.sep))
            os.makedirs(os.path.dirname(abs_backup), exist_ok=True)
            shutil.copy2(abs_working, abs_backup)

        with open(abs_new_base, "rb") as f:
            new_base_bytes = f.read()

        merged_bytes, ops_count, conflicts = apply_file_patch(
            new_base_bytes,
            file_patch,
            mod_slug=mod_slug,
        )
        result.conflicts.extend(conflicts)
        _atomic_write_bytes(abs_working, merged_bytes)
        result.updated_files.append(rel_path)
        result.ops_applied += ops_count

    if report_path:
        os.makedirs(os.path.dirname(report_path), exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(format_conflict_report(result.conflicts, title="AotR Submod Rebase Report"))
        result.report_path = report_path

    return result


def load_manifest(path: str) -> PatchManifest:
    with open(path, "r", encoding="utf-8") as f:
        return PatchManifest.from_dict(json.load(f))


def save_manifest(manifest: PatchManifest, path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest.to_dict(), f, indent=2, ensure_ascii=False)


def manifest_path_in_dir(patches_dir: str) -> str:
    return os.path.join(patches_dir, PATCH_MANIFEST_FILENAME)
