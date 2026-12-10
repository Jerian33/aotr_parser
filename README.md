# aotr_parser

Zero-dependency block-level parser, differ, and merger for Age of the Ring monolithic game files (`.str`, `.ini`, `.inc`).

Used as a shared Python dependency by both `AotR_Launcher` and `aotr_launcher_api`, and runnable standalone as a CLI tool (no Launcher required).

## Installation

Local editable install (for development alongside `AotR_Launcher` and `aotr_launcher_api`):

```powershell
pip install -e "C:\path\to\aotr_parser"
```

From GitHub:

```powershell
pip install git+https://github.com/Jerian33/aotr_parser.git
```

## CLI Usage

Once installed, run `aotr-parser` (or `python -m aotr_parser`) directly from any terminal:

```powershell
# Block-level JSON diff between two versions of a file
aotr-parser diff old\lotr.str new\lotr.str

# Extract block patches by diffing a submod folder against a clean AotR install
aotr-parser extract "C:\path\to\AgeoftheRing" "C:\path\to\my_mod\source" -o "C:\path\to\_patches_" --aotr-version 10.0.0

# Dry-run conflict check against a game install
aotr-parser check "C:\path\to\AgeoftheRing" "C:\path\to\_patches_"

# Apply one or more patch manifests in load order
aotr-parser apply "C:\path\to\AgeoftheRing" "C:\path\to\mod_a\_patches_" "C:\path\to\mod_b\_patches_"

# Rebase a submod's editable working files onto a newer AotR install
aotr-parser rebase "C:\path\to\AgeoftheRing" "C:\path\to\_patches_" -o "C:\path\to\my_mod\source" --backup-dir "C:\path\to\backup" --report "C:\path\to\rebase_conflicts.txt"
```
