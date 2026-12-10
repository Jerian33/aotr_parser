from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PATCH_SCHEMA_VERSION = 1
PATCHES_DIR = "_patches_"
PATCH_MANIFEST_FILENAME = "manifest.json"


@dataclass(frozen=True)
class ParsedBlock:
    """A single top-level addressable unit inside a monolithic game file."""

    key: str              # Display/original-cased key (e.g. "CONTROLBAR:Foo", "Weapon:GondorSword", "DEFINE:FOO")
    canonical_key: str    # Case-insensitive lookup key
    start_line: int       # 0-based inclusive line index in the file
    end_line: int         # 0-based exclusive line index in the file
    raw_bytes: bytes      # Exact original bytes (preserving encoding & CRLF/LF)
    normalized_hash: str  # SHA-256 of normalized block content (line-ending & trailing-ws insensitive)


@dataclass
class ParseResult:
    """Result of parsing a monolithic game file into addressable blocks."""

    format: str                                    # "str" or "ini"
    lines: list[bytes]                             # Original file split with keepends=True
    blocks: list[ParsedBlock] = field(default_factory=list)
    by_canonical: dict[str, ParsedBlock] = field(default_factory=dict)
    occurrences_by_canonical: dict[str, list[ParsedBlock]] = field(default_factory=dict)
    duplicate_keys: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        """True if parsing completed with zero structural errors (untouched duplicate keys are allowed)."""
        return not self.errors

    @property
    def is_clean(self) -> bool:
        return not self.errors and not self.duplicate_keys


@dataclass
class PatchOp:
    """A single block-level patch operation."""

    op: str                     # "replace", "add", or "delete"
    key: str                    # Display key
    base_hash: str = ""         # SHA-256 of normalized base block (for replace/delete conflict detection)
    content: str = ""           # Block text encoded as latin-1 string (for replace/add)

    @property
    def canonical_key(self) -> str:
        return self.key.lower()

    def content_bytes(self) -> bytes:
        return self.content.encode("latin-1")

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"op": self.op, "key": self.key}
        if self.base_hash:
            d["base_hash"] = self.base_hash
        if self.op != "delete":
            d["content"] = self.content
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PatchOp:
        return cls(
            op=data["op"],
            key=data["key"],
            base_hash=data.get("base_hash", ""),
            content=data.get("content", ""),
        )


@dataclass
class FilePatch:
    """All block-level patch operations targeting a single relative game file."""

    rel_path: str
    format: str                  # "str" or "ini"
    ops: list[PatchOp] = field(default_factory=list)

    def touched_keys(self) -> list[str]:
        return [op.key for op in self.ops]

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "ops": [op.to_dict() for op in self.ops],
        }

    @classmethod
    def from_dict(cls, rel_path: str, data: dict[str, Any]) -> FilePatch:
        return cls(
            rel_path=rel_path,
            format=data["format"],
            ops=[PatchOp.from_dict(item) for item in data.get("ops", [])],
        )


@dataclass
class PatchManifest:
    """Serializable manifest stored at _patches_/manifest.json inside a submod."""

    schema_version: int = PATCH_SCHEMA_VERSION
    base_aotr_version: str = ""
    files: dict[str, FilePatch] = field(default_factory=dict)

    def touched_summary(self) -> dict[str, dict[str, Any]]:
        """Compact summary of touched files and keys (for API compatibility indexing)."""
        return {
            rel_path: {
                "format": fp.format,
                "keys": fp.touched_keys(),
            }
            for rel_path, fp in sorted(self.files.items())
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "base_aotr_version": self.base_aotr_version,
            "files": {
                rel_path: fp.to_dict()
                for rel_path, fp in sorted(self.files.items())
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PatchManifest:
        files = {
            rel_path: FilePatch.from_dict(rel_path, fp_data)
            for rel_path, fp_data in data.get("files", {}).items()
        }
        return cls(
            schema_version=data.get("schema_version", PATCH_SCHEMA_VERSION),
            base_aotr_version=data.get("base_aotr_version", ""),
            files=files,
        )


@dataclass
class ConflictEntry:
    """Describes a block-level conflict or discrepancy detected during apply/rebase."""

    kind: str            # "base_modified", "base_missing", "duplicate_add", "mod_overlap", "parse_error"
    rel_path: str
    key: str
    mod_slug: str = ""
    other_mod: str = ""
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "rel_path": self.rel_path,
            "key": self.key,
            "mod_slug": self.mod_slug,
            "other_mod": self.other_mod,
            "message": self.message,
        }


@dataclass
class ApplyResult:
    """Summary of applying one or more PatchManifests onto a game directory."""

    patched_files: list[str] = field(default_factory=list)
    ops_applied: int = 0
    conflicts: list[ConflictEntry] = field(default_factory=list)

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)


@dataclass
class DiffSummary:
    """Block-level diff summary between two versions of a monolithic file."""

    rel_path: str
    format: str
    added_keys: list[str] = field(default_factory=list)
    modified_keys: list[str] = field(default_factory=list)
    deleted_keys: list[str] = field(default_factory=list)
    parse_errors: list[str] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        return bool(self.added_keys or self.modified_keys or self.deleted_keys)

    def all_changed_keys(self) -> list[str]:
        return self.added_keys + self.modified_keys + self.deleted_keys

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "format": self.format,
            "added_keys": self.added_keys,
            "modified_keys": self.modified_keys,
            "deleted_keys": self.deleted_keys,
        }
        if self.parse_errors:
            d["parse_errors"] = self.parse_errors
        return d


@dataclass
class RebaseResult:
    """Summary of rebasing a submod's working files onto a new AotR base."""

    updated_files: list[str] = field(default_factory=list)
    ops_applied: int = 0
    conflicts: list[ConflictEntry] = field(default_factory=list)
    backup_dir: str = ""
    report_path: str = ""

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)
