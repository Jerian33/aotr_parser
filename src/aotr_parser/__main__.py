from __future__ import annotations

import argparse
import json
import os
import sys

from .models import PATCH_MANIFEST_FILENAME
from .ops import (
    apply_patches_to_dir,
    diff_bytes,
    extract_dir_patches,
    format_conflict_report,
    load_manifest,
    rebase_mod_dir,
    save_manifest,
)


def _cmd_extract(args: argparse.Namespace) -> int:
    manifest, compiled, warnings = extract_dir_patches(
        args.base_dir,
        args.mod_dir,
        base_aotr_version=args.aotr_version or "",
    )
    out_path = args.output
    if os.path.isdir(out_path) or not out_path.endswith(".json"):
        out_path = os.path.join(out_path, PATCH_MANIFEST_FILENAME)
    save_manifest(manifest, out_path)

    total_ops = sum(len(fp.ops) for fp in manifest.files.values())
    print(f"Extracted {total_ops} op(s) across {len(manifest.files)} file(s) -> {out_path}")
    print(f"Compiled/matched paths: {len(compiled)}")
    for w in warnings:
        print(f"WARNING: {w}", file=sys.stderr)
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    manifests = []
    for idx, manifest_path in enumerate(args.manifests, 1):
        if os.path.isdir(manifest_path):
            manifest_path = os.path.join(manifest_path, PATCH_MANIFEST_FILENAME)
        slug = os.path.basename(os.path.dirname(os.path.abspath(manifest_path))) or f"mod_{idx}"
        manifests.append((slug, load_manifest(manifest_path)))

    res = apply_patches_to_dir(args.game_dir, manifests, dry_run=args.dry_run)
    action = "Would patch" if args.dry_run else "Patched"
    print(f"{action} {len(res.patched_files)} file(s), {res.ops_applied} op(s) applied.")
    if res.has_conflicts:
        print(format_conflict_report(res.conflicts))
        return 2 if args.strict else 0
    return 0


def _cmd_rebase(args: argparse.Namespace) -> int:
    manifest_path = args.manifest
    if os.path.isdir(manifest_path):
        manifest_path = os.path.join(manifest_path, PATCH_MANIFEST_FILENAME)
    manifest = load_manifest(manifest_path)

    res = rebase_mod_dir(
        args.new_base_dir,
        manifest,
        args.working_dir,
        backup_dir=args.backup_dir,
        report_path=args.report,
    )
    print(f"Rebased {len(res.updated_files)} file(s), {res.ops_applied} op(s) applied -> {args.working_dir}")
    if res.has_conflicts:
        print(format_conflict_report(res.conflicts, title="AotR Submod Rebase Report"))
        return 2 if args.strict else 0
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    with open(args.old_file, "rb") as f:
        old_bytes = f.read()
    with open(args.new_file, "rb") as f:
        new_bytes = f.read()
    summary = diff_bytes(old_bytes, new_bytes, args.new_file)
    print(json.dumps(summary.to_dict(), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aotr_parser",
        description="Block-level parser, differ, and merger for AotR monolithic files (.str, .ini, .inc).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ext = sub.add_parser("extract", help="Extract block patches by diffing mod_dir against base_dir.")
    p_ext.add_argument("base_dir", help="Clean AotR game directory.")
    p_ext.add_argument("mod_dir", help="Submod source directory with edited files.")
    p_ext.add_argument("-o", "--output", required=True, help="Output manifest.json path or directory.")
    p_ext.add_argument("--aotr-version", default="", help="Base AotR version (e.g. 10.0.0).")
    p_ext.set_defaults(func=_cmd_extract)

    p_app = sub.add_parser("apply", help="Apply one or more patch manifests onto a game directory.")
    p_app.add_argument("game_dir", help="Target AotR game directory.")
    p_app.add_argument("manifests", nargs="+", help="One or more manifest.json files (or _patches_ dirs) in load order.")
    p_app.add_argument("--dry-run", action="store_true", help="Check conflicts without writing files.")
    p_app.add_argument("--strict", action="store_true", help="Exit with code 2 if conflicts are found.")
    p_app.set_defaults(func=_cmd_apply)

    p_chk = sub.add_parser("check", help="Dry-run conflict check (alias for apply --dry-run).")
    p_chk.add_argument("game_dir", help="Target AotR game directory.")
    p_chk.add_argument("manifests", nargs="+", help="One or more manifest.json files (or _patches_ dirs).")
    p_chk.add_argument("--strict", action="store_true", help="Exit with code 2 if conflicts are found.")
    p_chk.set_defaults(dry_run=True, func=_cmd_apply)

    p_reb = sub.add_parser("rebase", help="Regenerate editable working files onto a new AotR base.")
    p_reb.add_argument("new_base_dir", help="New AotR game directory.")
    p_reb.add_argument("manifest", help="Saved manifest.json (or _patches_ dir).")
    p_reb.add_argument("-o", "--working-dir", required=True, help="Destination mod source directory.")
    p_reb.add_argument("--backup-dir", default=None, help="Optional backup folder for previous working files.")
    p_reb.add_argument("--report", default=None, help="Optional path to write a text conflict report.")
    p_reb.add_argument("--strict", action="store_true", help="Exit with code 2 if conflicts are found.")
    p_reb.set_defaults(func=_cmd_rebase)

    p_dif = sub.add_parser("diff", help="Print block-level JSON diff between two files.")
    p_dif.add_argument("old_file", help="Older version of the file.")
    p_dif.add_argument("new_file", help="Newer version of the file.")
    p_dif.set_defaults(func=_cmd_diff)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
