from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from aotr_parser import (
    PATCH_MANIFEST_FILENAME,
    apply_file_patch,
    apply_patches_to_dir,
    diff_bytes,
    extract_dir_patches,
    extract_file_patch,
    load_manifest,
    parse_bytes,
    rebase_mod_dir,
    save_manifest,
)

SAMPLE_STR = (
    b"// Header comment\r\n"
    b"CONTROLBAR:TooltipA\r\n"
    b'"Old tooltip A for Barad-\xfbr"\r\n'
    b"END\r\n"
    b"\r\n"
    b"CONTROLBAR:TooltipB\r\n"
    b'"Old tooltip B"\r\n'
    b"END\r\n"
    b"\r\n"
    b"CONTROLBAR:TooltipC\r\n"
    b'"To be deleted"\r\n'
    b"END\r\n"
)

SAMPLE_HYBRID_INI = (
    b"; Hybrid weapon + define file\r\n"
    b'#include "\\includes\\weapons.inc"\r\n'
    b"#define GONDOR_SWORD_DAMAGE 50 ; base\r\n"
    b"#define ROHAN_SPEAR_DAMAGE 40\r\n"
    b"\r\n"
    b"Weapon GondorSword\r\n"
    b"  AttackRange = 20.0\r\n"
    b"  DamageNugget\r\n"
    b"    Damage = GONDOR_SWORD_DAMAGE\r\n"
    b"  End =\r\n"
    b"End\r\n"
    b"\r\n"
    b"Weapon RohanSpear\r\n"
    b"  AttackRange = 25.0\r\n"
    b"  DamageNugget\r\n"
    b"    Damage = ROHAN_SPEAR_DAMAGE\r\n"
    b"  End\r\n"
    b"End\r\n"
)


def test_str_extract_and_apply_preserves_win1252_and_crlf():
    mod_str = (
        b"// Header comment\r\n"
        b"CONTROLBAR:TooltipA\r\n"
        b'"New tooltip A for Barad-\xfbr"\r\n'
        b"END\r\n"
        b"\r\n"
        b"CONTROLBAR:TooltipB\r\n"
        b'"Old tooltip B"\r\n'
        b"END\r\n"
        b"\r\n"
        b"CONTROLBAR:TooltipD\r\n"
        b'"Brand new tooltip"\r\n'
        b"END\r\n"
    )
    file_patch, warnings = extract_file_patch(SAMPLE_STR, mod_str, "data/lotr.str")
    assert not warnings
    assert file_patch is not None
    ops_by_key = {op.key: op for op in file_patch.ops}
    assert set(ops_by_key) == {"CONTROLBAR:TooltipA", "CONTROLBAR:TooltipC", "CONTROLBAR:TooltipD"}
    assert ops_by_key["CONTROLBAR:TooltipA"].op == "replace"
    assert ops_by_key["CONTROLBAR:TooltipC"].op == "delete"
    assert ops_by_key["CONTROLBAR:TooltipD"].op == "add"

    merged, ops_applied, conflicts = apply_file_patch(SAMPLE_STR, file_patch)
    assert ops_applied == 3
    assert not conflicts
    assert b"// Header comment\r\n" in merged
    assert b'"New tooltip A for Barad-\xfbr"\r\n' in merged
    assert b'"Old tooltip B"\r\n' in merged
    assert b"CONTROLBAR:TooltipC" not in merged
    assert b"CONTROLBAR:TooltipD" in merged


def test_hybrid_ini_defines_and_nested_end_quirk():
    mod_ini = SAMPLE_HYBRID_INI.replace(
        b"#define GONDOR_SWORD_DAMAGE 50 ; base",
        b"#define GONDOR_SWORD_DAMAGE 75 ; buffed",
    ).replace(
        b"  AttackRange = 25.0",
        b"  AttackRange = 30.0",
    )

    file_patch, warnings = extract_file_patch(SAMPLE_HYBRID_INI, mod_ini, "data/ini/weapon.ini")
    assert not warnings
    assert file_patch is not None
    assert {op.key for op in file_patch.ops} == {"DEFINE:GONDOR_SWORD_DAMAGE", "Weapon:RohanSpear"}

    merged, ops_applied, conflicts = apply_file_patch(SAMPLE_HYBRID_INI, file_patch)
    assert ops_applied == 2
    assert not conflicts
    assert b'#include "\\includes\\weapons.inc"\r\n' in merged
    assert b"#define GONDOR_SWORD_DAMAGE 75 ; buffed\r\n" in merged
    assert b"  AttackRange = 30.0\r\n" in merged
    # Untouched block still intact
    assert b"  AttackRange = 20.0\r\n" in merged


def test_duplicate_key_policy_untouched_vs_modified():
    dup_base = (
        b"KEY:Dup\r\n\"first\"\r\nEND\r\n"
        b"KEY:Dup\r\n\"second\"\r\nEND\r\n"
        b"KEY:Unique\r\n\"orig\"\r\nEND\r\n"
    )
    # Modifying only the unique key succeeds cleanly
    mod_unique = dup_base.replace(b'"orig"', b'"changed"')
    fp, warnings = extract_file_patch(dup_base, mod_unique, "data/lotr.str")
    assert fp is not None
    assert not warnings
    assert [op.key for op in fp.ops] == ["KEY:Unique"]

    # Modifying the duplicated key falls back to None (ship raw file safely)
    mod_dup = dup_base.replace(b'"second"', b'"changed_dup"')
    fp_dup, warnings_dup = extract_file_patch(dup_base, mod_dup, "data/lotr.str")
    assert fp_dup is None
    assert any("duplicated" in w for w in warnings_dup)


def test_multi_mod_stacking_disjoint_and_overlapping(tmp_path):
    base_dir = tmp_path / "game"
    (base_dir / "data").mkdir(parents=True)
    (base_dir / "data" / "lotr.str").write_bytes(SAMPLE_STR)

    # Mod A edits TooltipA; Mod B edits TooltipB (disjoint -> 0 conflicts)
    mod_a_dir = tmp_path / "mod_a"
    (mod_a_dir / "data").mkdir(parents=True)
    (mod_a_dir / "data" / "lotr.str").write_bytes(SAMPLE_STR.replace(b"Old tooltip A", b"ModA tooltip A"))

    mod_b_dir = tmp_path / "mod_b"
    (mod_b_dir / "data").mkdir(parents=True)
    (mod_b_dir / "data" / "lotr.str").write_bytes(SAMPLE_STR.replace(b"Old tooltip B", b"ModB tooltip B"))

    m_a, _, _ = extract_dir_patches(str(base_dir), str(mod_a_dir), base_aotr_version="10.0.0")
    m_b, _, _ = extract_dir_patches(str(base_dir), str(mod_b_dir), base_aotr_version="10.0.0")

    res = apply_patches_to_dir(str(base_dir), [("mod-a", m_a), ("mod-b", m_b)])
    assert not res.has_conflicts
    assert res.patched_files == ["data/lotr.str"]
    final_bytes = (base_dir / "data" / "lotr.str").read_bytes()
    assert b"ModA tooltip A" in final_bytes
    assert b"ModB tooltip B" in final_bytes

    # Now Mod C also edits TooltipA -> mod_overlap conflict, Mod C wins (later load order)
    (base_dir / "data" / "lotr.str").write_bytes(SAMPLE_STR)
    mod_c_dir = tmp_path / "mod_c"
    (mod_c_dir / "data").mkdir(parents=True)
    (mod_c_dir / "data" / "lotr.str").write_bytes(SAMPLE_STR.replace(b"Old tooltip A", b"ModC tooltip A"))
    m_c, _, _ = extract_dir_patches(str(base_dir), str(mod_c_dir), base_aotr_version="10.0.0")

    res2 = apply_patches_to_dir(str(base_dir), [("mod-a", m_a), ("mod-c", m_c)])
    assert len(res2.conflicts) == 1
    assert res2.conflicts[0].kind == "mod_overlap"
    assert res2.conflicts[0].key == "CONTROLBAR:TooltipA"
    assert b"ModC tooltip A" in (base_dir / "data" / "lotr.str").read_bytes()


def test_rebase_updates_working_files_and_reports_base_drift(tmp_path):
    old_base = tmp_path / "aotr_10_0_0"
    new_base = tmp_path / "aotr_10_0_1"
    working = tmp_path / "my_submod"
    backup = tmp_path / "backup"
    report = tmp_path / "rebase_conflicts.txt"

    (old_base / "data").mkdir(parents=True)
    (new_base / "data").mkdir(parents=True)
    (working / "data").mkdir(parents=True)

    (old_base / "data" / "lotr.str").write_bytes(SAMPLE_STR)
    # Author edited TooltipA
    (working / "data" / "lotr.str").write_bytes(SAMPLE_STR.replace(b"Old tooltip A", b"Author tooltip A"))

    manifest, _, _ = extract_dir_patches(str(old_base), str(working), base_aotr_version="10.0.0")

    # AotR 10.0.1 changed TooltipA (conflict!) AND updated TooltipB (should flow into working file!)
    updated_aotr = SAMPLE_STR.replace(b"Old tooltip A", b"AotR 10.0.1 tooltip A").replace(
        b"Old tooltip B", b"AotR 10.0.1 tooltip B"
    )
    (new_base / "data" / "lotr.str").write_bytes(updated_aotr)

    reb = rebase_mod_dir(
        str(new_base),
        manifest,
        str(working),
        mod_slug="my-submod",
        backup_dir=str(backup),
        report_path=str(report),
    )
    assert reb.updated_files == ["data/lotr.str"]
    assert reb.has_conflicts
    assert reb.conflicts[0].kind == "base_modified"
    assert reb.conflicts[0].key == "CONTROLBAR:TooltipA"
    assert (backup / "data" / "lotr.str").is_file()
    assert report.is_file()
    assert "CONTROLBAR:TooltipA" in report.read_text(encoding="utf-8")

    # Working file now has AotR 10.0.1's TooltipB update AND author's TooltipA edit
    rebased_bytes = (working / "data" / "lotr.str").read_bytes()
    assert b"AotR 10.0.1 tooltip B" in rebased_bytes
    assert b"Author tooltip A" in rebased_bytes


def test_diff_bytes_and_cli_smoke(tmp_path):
    old_file = tmp_path / "old.str"
    new_file = tmp_path / "new.str"
    old_file.write_bytes(SAMPLE_STR)
    new_file.write_bytes(SAMPLE_STR.replace(b"Old tooltip B", b"Updated B"))

    summary = diff_bytes(old_file.read_bytes(), new_file.read_bytes(), "data/lotr.str")
    assert summary.modified_keys == ["CONTROLBAR:TooltipB"]
    assert summary.added_keys == []
    assert summary.deleted_keys == []

    proc = subprocess.run(
        [sys.executable, "-m", "aotr_parser", "diff", str(old_file), str(new_file)],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["modified_keys"] == ["CONTROLBAR:TooltipB"]


def test_parse_object_ini_nested_directives_and_single_line_keywords():
    sample_object = (
        b"Object GondorFarm\r\n"
        b"  Draw = W3DScriptedModelDraw ModuleTag_01\r\n"
        b"    LodOptions = LOW\r\n"
        b"      AllowMultipleModels = Yes\r\n"
        b"    End\r\n"
        b"    ModelConditionState = DAMAGED\r\n"
        b"      Model = gbNgran_d1\r\n"
        b"      ParticleSysBone SmokeSmall01 FireBuildingMedium\r\n"
        b"    End\r\n"
        b"    AnimationState = ACTIVELY_BEING_CONSTRUCTED\r\n"
        b"      Animation = gbNgran_bld\r\n"
        b"        AnimationName = gbNgran_bld.gbNgran_bld\r\n"
        b"        AnimationMode = MANUAL\r\n"
        b"      End\r\n"
        b"    End\r\n"
        b"  End\r\n"
        b"  ThreatBreakdown = GondorFarm_DetailedThreat\r\n"
        b"    AIKindOf = STRUCTURE\r\n"
        b"  End\r\n"
        b"  Behavior = HordeContain ModuleTag_Horde\r\n"
        b"    MeleeBehavior = Amoeba\r\n"
        b"    End\r\n"
        b"  End\r\n"
        b"  Behavior = EmotionTrackerUpdate ModuleTag_Emotion\r\n"
        b"    AddEmotion = Terror_Base\r\n"
        b"    AddEmotion = OVERRIDE Taunt_Base\r\n"
        b"      ;Commented\r\n"
        b"    End\r\n"
        b"  End\r\n"
        b"  Behavior = TransitionDamageFX ModuleTag_Doors\r\n"
        b"    PristineShowSubObject DOOR1 DOOR2\r\n"
        b"    DamagedHideSubObject DOOR1\r\n"
        b"  End\r\n"
        b"  ClientBehavior = ModelConditionSoundSelectorClientBehavior ModuleTag_MC\r\n"
        b"    SoundState = MOUNTED\r\n"
        b"      VoiceMove = HorseMove\r\n"
        b"    End\r\n"
        b"  End\r\n"
        b"  ClientBehavior = UpgradeSoundSelectorClientBehavior ModuleTag_Upg\r\n"
        b"    SoundUpgrade = Upgrade_Hammer\r\n"
        b"      VoiceAttack = HammerAttack\r\n"
        b"    End\r\n"
        b"  End\r\n"
        b"End\r\n"
    )
    parsed = parse_bytes(sample_object, "data/ini/object/farm.ini")
    assert parsed.errors == []
    assert list(parsed.by_canonical.keys()) == ["object:gondorfarm"]

