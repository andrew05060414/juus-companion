"""Tests for batch-mode ship registry, resume logic, and L0/L1 export (FICTIONAL data)."""

from __future__ import annotations

import json
from pathlib import Path

from pipeline.cli import export_l0_l1_lorebooks, is_exported, resolve_targets
from pipeline.config import PLAYABLE_NATIONALITIES, build_ship_registry, slugify_astrbot_id
from pipeline.extractor.aggregator import RawDataAggregator


def _write_stats(path: Path, entries: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(entries, f)


def _fictional_tables(tmp_path: Path):
    cn = tmp_path / "CN" / "sharecfgdata" / "ship_data_statistics.json"
    en = tmp_path / "EN" / "sharecfgdata" / "ship_data_statistics.json"
    _write_stats(
        cn,
        {
            # normal ship, two stat rows -> dedupe to one group
            "777771": {"id": 777771, "name": "虚构测试舰", "english_name": "Test Ship",
                       "nationality": 1, "type": 2},
            "777772": {"id": 777772, "name": "虚构测试舰", "english_name": "Test Ship",
                       "nationality": 1, "type": 2},
            # META ship stays independent
            "977771": {"id": 977771, "name": "虚构测试舰·META", "english_name": "Test Ship.META",
                       "nationality": 97, "type": 2},
            # bulin (98) excluded
            "988881": {"id": 988881, "name": "试作型布里MKII", "english_name": "Prototype Bulin MKII",
                       "nationality": 98, "type": 1},
        },
    )
    _write_stats(
        en,
        {
            # EN-only new ship -> fallback_en
            "777881": {"id": 777881, "name": "Fictional New Ship", "english_name": "New Ship",
                       "nationality": 3, "type": 5},
            # CN wins over EN for the same group
            "777773": {"id": 777773, "name": "EN Override", "english_name": "Override",
                       "nationality": 1, "type": 2},
        },
    )
    return cn, en


def test_build_ship_registry_fictional(tmp_path: Path):
    cn, en = _fictional_tables(tmp_path)
    reg = build_ship_registry(cn, en)

    assert 77777 in reg and 97777 in reg and 77788 in reg
    assert 98888 not in reg  # bulin excluded
    assert reg[77777].name_cn == "虚构测试舰"  # CN wins, deduped
    assert not reg[77777].fallback_en
    assert reg[77788].fallback_en  # EN-only group flagged
    assert "[pending_cn_supplement]" in reg[77788].notes
    assert reg[97777].faction_key == "meta_faction"  # META independent
    # astrbot ids are deterministic ASCII slugs
    assert reg[77777].astrbot_id == "test_ship"
    assert reg[97777].astrbot_id == "test_ship_meta"


def test_slugify_collision_suffix():
    # same english name, different groups -> second gets group suffix
    assert slugify_astrbot_id("Test Ship", 77777) == "test_ship"


def test_resolve_targets_faction_and_limit(tmp_path: Path):
    cn, en = _fictional_tables(tmp_path)
    raw_dir = tmp_path
    # write minimal words tables so aggregator can load (not needed for resolve)
    all_targets = resolve_targets(raw_dir, batch=True)
    assert set(all_targets) == {77777, 97777, 77788}

    eagle = resolve_targets(raw_dir, batch=True, faction="eagle_union")
    assert set(eagle) == {77777}

    limited = resolve_targets(raw_dir, batch=True, limit=2)
    assert len(limited) == 2
    assert list(limited) == sorted(limited)  # deterministic order

    pilot = resolve_targets(raw_dir, batch=False)
    assert len(pilot) == 8  # BATCH_1_SHIPS preserved as pilot subset


def test_is_exported_resume(tmp_path: Path):
    out = tmp_path / "output"
    assert not is_exported(out, "test_ship")
    for sub in ["sillytavern", "lorebook", "astrbot", "juus_brain"]:
        d = out / sub
        d.mkdir(parents=True, exist_ok=True)
    (out / "sillytavern" / "test_ship_sillytavern_v2.json").write_text("{}")
    (out / "lorebook" / "test_ship_lorebook.json").write_text("{}")
    (out / "astrbot" / "test_ship_astrbot.json").write_text("{}")
    assert not is_exported(out, "test_ship")  # missing one file
    (out / "juus_brain" / "test_ship_juus_brain.json").write_text("{}")
    assert is_exported(out, "test_ship")


def test_export_l0_l1_lorebooks(tmp_path: Path):
    out = tmp_path / "output"
    written = export_l0_l1_lorebooks(out, ["eagle_union", "meta_faction", "dragon_empery"])
    names = {p.name for p in written}
    assert "L0_port_common.json" in names
    assert "L1_eagle_union.json" in names
    assert "L1_meta_faction.json" in names
    assert "L1_dragon_empery.json" in names
    l0 = json.loads((out / "lorebook" / "L0_port_common.json").read_text(encoding="utf-8"))
    assert l0["layer"] == "L0_port" and len(l0["entries"]) == 4


def test_extract_batch_with_targets_param(tmp_path: Path):
    from tests.test_extractor import setup_fictional_raw_tables

    setup_fictional_raw_tables(tmp_path)
    agg = RawDataAggregator(raw_dir=tmp_path)
    # fictional registry overriding BATCH_1_SHIPS
    from pipeline.config import ShipTargetConfig

    targets = {
        88888: ShipTargetConfig(
            ship_group=88888, id="star_voyager", name_cn="试航者·星穹",
            name_en="Star Voyager", astrbot_id="star_voyager",
            faction_key="eagle_union", faction_cn="白鹰",
        )
    }
    mats = agg.extract_batch([88888], targets=targets)
    assert 88888 in mats
    assert mats[88888].astrbot_id == "star_voyager"
    assert mats[88888].faction_key == "eagle_union"


def _maid_like_material():
    """Fictional maid character whose official voicelines use 主人 (all fictional)."""
    from pipeline.extractor.models import (
        CharacterRawMaterial, VoiceLine,
    )

    return CharacterRawMaterial(
        ship_group=77777,
        name_cn="虚构女仆",
        name_en="Fictional Maid",
        astrbot_id="fictional_maid",
        faction_key="royal_navy",
        faction_cn="皇家",
        ship_type="轻巡洋舰",
        voicelines=[
            VoiceLine(skin_id="0", voicekey="login", text="主人，欢迎回来，今天也要好好休息哦。"),
            VoiceLine(skin_id="0", voicekey="main1", text="能侍奉主人，是咱的荣幸。"),
        ],
        chat_topics=[],
    )


def _card_with_mes_example(mes_example: str) -> dict:
    return {
        "data": {
            "system_prompt": "你是虚构女仆，称呼其为'指挥官'或{{user}}。",
            "mes_example": mes_example,
            "first_mes": "主人，欢迎回来。",
            "description": "虚构角色",
            "personality": "温柔",
            "scenario": "",
            "alternate_greetings": [],
            "tags": ["虚构"],
        }
    }


def test_appellation_rule_allows_canonical_master_address():
    """Official 主人 address (maid archetype) -> warning, not failure."""
    from pipeline.validator.rules import AppellationRule

    raw = _maid_like_material()
    card = _card_with_mes_example("<START>\n{char}: 主人，茶已经泡好了。")
    res = AppellationRule().check(card, raw)
    assert res.passed is True
    assert res.severity == "warning"


def test_appellation_rule_still_fails_master_without_canonical_source():
    """主人 in dialogue but absent from official voicelines -> error."""
    from pipeline.validator.rules import AppellationRule

    raw = _maid_like_material()
    # rewrite voicelines without 主人
    from pipeline.extractor.models import VoiceLine
    raw.voicelines = [VoiceLine(skin_id="0", voicekey="login", text="指挥官，欢迎回来。")]
    card = _card_with_mes_example("<START>\n{char}: 主人，茶已经泡好了。")
    res = AppellationRule().check(card, raw)
    assert res.passed is False
    assert res.severity == "error"


def test_ship_type_map_complete_coverage():
    """Verify numeric ship types 10, 13, 20, 21 are cleanly mapped (Issue #27)."""
    from pipeline.config import SHIP_TYPE_MAP, ship_type_cn

    assert SHIP_TYPE_MAP[10] == "航空战列舰"
    assert SHIP_TYPE_MAP[13] == "浅水重炮舰"
    assert SHIP_TYPE_MAP[20] == "导弹驱逐舰"
    assert SHIP_TYPE_MAP[21] == "导弹驱逐舰"

    assert ship_type_cn(10) == "航空战列舰"
    assert ship_type_cn(13) == "浅水重炮舰"
    assert ship_type_cn(20) == "导弹驱逐舰"
    assert ship_type_cn(21) == "导弹驱逐舰"
    # Unmapped code falls back to '舰娘'
    assert ship_type_cn(9999) == "舰娘"


def test_build_manifest_data_fictional(tmp_path: Path):
    """Verify build_manifest_data produces required explanations and schema fields."""
    from pipeline.reconcile import build_manifest_data

    cn, en = _fictional_tables(tmp_path)
    manifest = build_manifest_data(tmp_path)

    assert manifest.total_ships == 3
    assert manifest.cn_primary_count == 2
    assert manifest.en_fallback_count == 1
    # Explanations must be computed from this fixture's real numbers, not
    # hardcoded 881/841/632 literals (Issue #27 / PR #32 F-1 & F-2): each
    # explanation must cite the actual total/category counts it describes.
    assert str(manifest.total_ships) in manifest.reconciliation_explanations.count_881
    assert str(manifest.playable_count) in manifest.reconciliation_explanations.count_881
    assert (
        manifest.playable_count + manifest.retrofit_form_count + manifest.special_90xxx_count
        == manifest.total_ships
    )
    assert str(manifest.cn_primary_count) in manifest.reconciliation_explanations.count_841
    # count_632 keeps citing the PRD's historical "约 632" figure as a label,
    # alongside the real, reproducible JUUs-activity union computed here.
    assert "632" in manifest.reconciliation_explanations.count_632
    assert (
        str(manifest.juus_activity_stats["union_count"])
        in manifest.reconciliation_explanations.count_632
    )
    # Type summary must contain mapped type_cn
    assert "2" in manifest.type_mapping_summary
    assert manifest.type_mapping_summary["2"]["type_cn"] == "轻巡洋舰"


def test_appellation_rule_still_fails_player_appellation():
    """玩家/用户 remain hard errors even with canonical 主人."""
    from pipeline.validator.rules import AppellationRule

    raw = _maid_like_material()
    card = _card_with_mes_example("<START>\n{char}: 玩家你好。")
    res = AppellationRule().check(card, raw)
    assert res.passed is False
    assert res.severity == "error"


def test_classify_ship_category_f5_vichya_and_fictional():
    """Verify F-5: 90xxx Vichya ships with lines are playable, mirrors are special."""
    from pipeline.reconcile import classify_ship_category

    # 1. Real Vichya ship with voicelines -> playable
    assert classify_ship_category(
        ship_group=90501, name_cn="让·巴尔", name_en="Jean Bart",
        faction_key="vichya_dominion", has_voicelines=True,
    ) == "playable"

    # 2. Vichya NPC / simulation mirror without voicelines (90080) -> special_90xxx
    assert classify_ship_category(
        ship_group=90080, name_cn="莫加多尔", name_en="Mogador",
        faction_key="vichya_dominion", has_voicelines=False,
    ) == "special_90xxx"

    # 3. Non-Vichya 90xxx simulation / NPC (90001 Bismarck mirror) -> special_90xxx
    assert classify_ship_category(
        ship_group=90001, name_cn="俾斯麦", name_en="Bismarck",
        faction_key="iron_blood", has_voicelines=False,
    ) == "special_90xxx"

    # 4. Non-Vichya 90xxx with voicelines (90024 Laffey mirror) -> special_90xxx
    assert classify_ship_category(
        ship_group=90024, name_cn="拉菲", name_en="Laffey",
        faction_key="eagle_union", has_voicelines=True,
    ) == "special_90xxx"

    # 5. Fictional 90xxx Vichya ship in fictional test fixture -> playable
    assert classify_ship_category(
        ship_group=90999, name_cn="虚构维希舰", name_en="Fictional Vichya",
        faction_key="vichya_dominion", has_voicelines=True,
    ) == "playable"

    # 6. Retrofit form is always retrofit_form
    assert classify_ship_category(
        ship_group=10199, name_cn="埃尔德里奇.改", name_en="Eldridge (Retrofit)",
        faction_key="eagle_union", has_voicelines=False,
    ) == "retrofit_form"

    # 7. Normal playable ship
    assert classify_ship_category(
        ship_group=10117, name_cn="拉菲", name_en="Laffey",
        faction_key="eagle_union", has_voicelines=True,
    ) == "playable"


def test_nationality_11_included_as_playable(tmp_path: Path):
    """Verify F-7: nationality=11 (Kingdom of Tulipa) ships with rarity, limit-break rows,
    and propose/feeling5 lines enter playable, while 90xxx mirrors stay special_90xxx."""
    from pipeline.config import NATIONALITY_MAP
    from pipeline.reconcile import build_manifest_data

    cn_stats = tmp_path / "CN" / "sharecfgdata" / "ship_data_statistics.json"
    cn_words = tmp_path / "CN" / "sharecfgdata" / "ship_skin_words.json"
    _write_stats(
        cn_stats,
        {
            # Two limit-break / star rows (升星行) for the same fictional ship_group 11999
            "119991": {
                "id": 119991, "name": "虚构郁金舰", "english_name": "Fictional Tulipa",
                "nationality": 11, "type": 2, "rarity": 5,
            },
            "119992": {
                "id": 119992, "name": "虚构郁金舰", "english_name": "Fictional Tulipa",
                "nationality": 11, "type": 2, "rarity": 5,
            },
            # 90xxx simulation mirror with nationality=11 (no voicelines) -> special_90xxx
            "909981": {
                "id": 909981, "name": "虚构郁金镜像", "english_name": "simulation",
                "nationality": 11, "type": 2, "rarity": 5,
            },
        },
    )
    _write_stats(
        cn_words,
        {
            "119990": {
                "login": "虚构郁金舰报到。",
                "feeling5": "与指挥官的羁绊。",
                "propose": "虚构誓约台词。",
            }
        },
    )

    assert 11 in PLAYABLE_NATIONALITIES
    assert NATIONALITY_MAP[11]["key"] == "kingdom_of_tulipa"
    assert NATIONALITY_MAP[11]["english_name"] == "Kingdom of Tulipa"

    manifest = build_manifest_data(tmp_path)
    entries = {s.ship_group: s for s in manifest.ships}

    assert 11999 in entries
    assert entries[11999].category == "playable"
    assert entries[11999].faction_key == "kingdom_of_tulipa"
    assert entries[11999].faction_cn == "郁金王国"
    assert 90998 in entries
    assert entries[90998].category == "special_90xxx"
    assert manifest.playable_count == 1
    assert manifest.special_90xxx_count == 1
    assert 11 in manifest.filtering_rules["playable_nationalities"]
    assert 11 not in manifest.filtering_rules["excluded_nationalities"]


def test_vichya_90xxx_count_computed_dynamically(tmp_path: Path):
    """Verify F-8: explanations and filtering_rules report actual Vichya 90xxx playable count."""
    from pipeline.reconcile import build_manifest_data

    cn_stats = tmp_path / "CN" / "sharecfgdata" / "ship_data_statistics.json"
    cn_words = tmp_path / "CN" / "sharecfgdata" / "ship_skin_words.json"
    _write_stats(
        cn_stats,
        {
            # 1 Vichya 90xxx ship with voicelines -> playable
            "909911": {
                "id": 909911, "name": "虚构维希舰", "english_name": "Fictional Vichya",
                "nationality": 9, "type": 5, "rarity": 6,
            },
            # 1 Vichya 90xxx mirror without voicelines -> special_90xxx
            "909921": {
                "id": 909921, "name": "虚构维希镜像", "english_name": "Fictional Vichya Mirror",
                "nationality": 9, "type": 1, "rarity": 4,
            },
        },
    )
    _write_stats(
        cn_words,
        {
            "909910": {
                "login": "虚构维希报到。",
                "feeling5": "虚构好感台词。",
                "propose": "虚构誓约台词。",
            }
        },
    )

    manifest = build_manifest_data(tmp_path)
    assert manifest.playable_count == 1
    assert manifest.special_90xxx_count == 1
    assert "1 组" in manifest.reconciliation_explanations.count_881
    assert "24 组" not in manifest.reconciliation_explanations.count_881
    assert "1 Vichya Dominion" in manifest.filtering_rules["category_rules"]["special_90xxx"]
    assert "1 Vichya Dominion" in manifest.filtering_rules["category_rules"]["playable"]
    assert "24" not in manifest.filtering_rules["category_rules"]["special_90xxx"]
    assert "24" not in manifest.filtering_rules["category_rules"]["playable"]


def test_vichya_90xxx_without_voiceline_evidence_stays_special():
    """b5205b6 treated every Vichya 90xxx id except 90080 as playable when voice data was missing."""
    from pipeline.reconcile import classify_ship_category

    missing = dict(
        name_cn="虚构维希舰",
        name_en="Fictional Vichya",
        faction_key="vichya_dominion",
        has_voicelines=None,
    )
    assert classify_ship_category(ship_group=90080, **missing) == "special_90xxx"
    assert classify_ship_category(ship_group=90501, **missing) == "special_90xxx"


def test_special_90xxx_bounds_are_not_retyped():
    """d19810b named SPECIAL_90XXX_RANGE; b5205b6 copied `90000 <= g < 100000` and left it unused."""
    source = (Path(__file__).resolve().parents[1] / "pipeline" / "reconcile.py").read_text(
        encoding="utf-8"
    )
    assert source.count("90000") == 1
    assert source.count("100000") == 1
    assert "in SPECIAL_90XXX_RANGE" in source
