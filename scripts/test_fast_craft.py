#!/usr/bin/env python3
"""
v2.6 Ultra-Fast Craft Radar verification suite (Python 3.12 stdlib only).

Includes:
1. All 19 Opus Section 6.1 audited unit tests (exact formulas & edge cases).
2. David's ultra-fast production constraint tests (<= 5 min batch/night, >= 60M/h).
3. End-to-end tests for over_value, buy list (+5% buffer vs exact upgrade),
   coin_cost exclusion from buy list, 120-day new-item protection, tax sensitivity,
   and < 682 corrupted recipe fallback.
4. Repository hygiene checks (zero banned gold units, zero secrets/character names).
"""

from __future__ import annotations

import json
import math
import re
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from score_fast_craft import (  # noqa: E402
    BATCH_MIN,
    COIN,
    DEC24_NEW_ITEMS,
    HAIRCUT,
    MAX_ITEMS,
    MIN_GPH,
    MIN_RECIPE_COUNT,
    NIGHT_MIN,
    SLOT,
    batch_qty,
    go_price,
    keep_price,
    load_or_refresh_recipes,
    margins,
    net_sale,
    passes,
    pick_tonight,
    score_fast_craft,
    unit_cost,
)

T, A = 0.04, 0.1129  # 稅率、工匠茶（含暴飲之囊 +10）


def near(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-6 * max(1.0, abs(b))


def verdict(cost: float, ask: int, bid: int, hist_ask: list[int], is_new: bool = False) -> bool:
    return passes(*margins(cost, ask, bid, [net_sale(a, T) - cost for a in hist_ask], T), is_new)


def test_opus_section_6_1_unit_tests() -> None:
    P = {"a": 1_000, "b": 500_000}.get
    assert net_sale(101, T) == 96                                                  # 1  每件稅無條件進位
    assert near(unit_cost({COIN: 400_000}, None, P, A), 354_840)                   # 2  金幣也減料
    assert near(unit_cost({"a": 10}, "b", P, A), 508_871)                          # 3  本體裝不減料
    assert near(unit_cost({"b": 2}, "b", P, A), 1_387_100)                         # 4  本體裝又列在 inputItems：那幾件照樣減
    assert near(unit_cost({"a": 10}, None, P, 0, made=1.13548), 10_000 / 1.13548)  # 5  美食茶多產
    assert unit_cost({"沒報價": 1}, None, P, A) is None                             # 6  缺報價就不算
    assert not verdict(900_000, 930_000, 900_000, [1_200_000] * 94 + [930_000] * 2)  # 7  4 日中位 +28%，現在 -0.8%：擋
    assert not verdict(900_000, 1_200_000, 900_000, [930_000] * 94 + [1_200_000] * 2)  # 8  現在 +28%，4 日中位 -0.8%（插針）：擋
    assert verdict(900_000, 975_000, 900_000, [975_000] * 96)                      # 9  毛利剛好 4.00%：放
    assert not verdict(900_000, 974_000, 900_000, [974_000] * 96)                  # 10 毛利 3.89%：擋
    assert verdict(900_000, 1_200_000, 891_000, [1_200_000] * 96)                  # 11 立刻砸買一 -4.96%：放
    assert not verdict(900_000, 1_200_000, 890_000, [1_200_000] * 96)              # 12 立刻砸買一 -5.07%：擋
    assert not verdict(900_000, 1_200_000, 1_100_000, [1_200_000] * 96, True)      # 13 新品：再好也擋
    assert batch_qty(1_200, 1_000, 900, 1_700, 9_000, batch_min=15) == 225         # 14 量是瓶頸：0.25 x 900
    assert batch_qty(1_200, 1_000, 900, 400, 9_000, batch_min=15) == 100           # 15 時間是瓶頸：15 分鐘
    assert batch_qty(1_200, 1_000, 900, 1_700, 900_000, batch_min=15) == 111       # 16 本金是瓶頸：100M
    assert batch_qty(3, 12, 900, 1_700, 9_000, batch_min=15) == 0                  # 17 一天賣不到 4 件：不做
    rows = [
        dict(n=n, paper=p * 1e6, minutes=m)
        for n, p, m in (("甲", 6, 2), ("乙", 3, 15), ("丙", 2.5, 14), ("丁", 2, 13), ("戊", 0.9, 1))
    ]
    assert [r["n"] for r in pick_tonight(rows, night_min=30)] == ["甲", "乙", "丁"]  # 18 丙放不進 30 分鐘、戊不到 1M
    assert go_price(1_939_999, T) == 2_104_000                                     # 19 開搓價是合法級距，
    assert net_sale(2_104_000, T) >= 1_939_999 * 1.04 > net_sale(2_096_000, T)     #    而且再低一檔就不到 4%
    print("[PASS] Opus Section 6.1: 19/19 unit tests passed")


def test_ultrafast_defaults_and_keep_price() -> None:
    assert BATCH_MIN == 5.0 and NIGHT_MIN == 5.0 and MAX_ITEMS == 5
    assert MIN_GPH == 60_000_000 and SLOT == 100_000_000 and HAIRCUT == 0.7
    assert len(DEC24_NEW_ITEMS) == 62

    # Default 5-minute time cap
    assert batch_qty(1_200, 1_000, 900, 400, 9_000) == 33
    rows = [
        dict(n="A", paper=6e6, minutes=2.0),
        dict(n="B", paper=4e6, minutes=3.5),
        dict(n="C", paper=2.5e6, minutes=2.5),
        dict(n="D", paper=0.8e6, minutes=0.5),
    ]
    assert [r["n"] for r in pick_tonight(rows)] == ["A", "C"]

    # keep_price matches Opus Section 5.3 example and strictly exceeds cost after tax
    assert keep_price(1_942_217, 0.04) == 2_024_000
    assert net_sale(2_024_000, 0.04) > 1_942_217
    for c in (117.2, 50_000.9, 1_942_217.4):
        kp = keep_price(c, 0.04)
        assert net_sale(kp, 0.04) > c
    print("[PASS] Ultra-fast defaults (<=5m, >=60M/h) & keep_price verified")


def _make_synthetic_snaps(n_hours: int = 96, base_ts: int = 1_798_869_960) -> list[dict]:
    snaps = []
    start_ts = base_ts - (n_hours - 1) * 3600
    for i in range(n_hours):
        snaps.append(
            {
                "api_ts": start_ts + i * 3600,
                "marketData": {
                    "/items/mat_a": {"0": {"a": 500_000, "b": 480_000, "v": 100}},
                    "/items/base_eq": {"0": {"a": 100_000, "b": 95_000, "v": 100}},
                    "/items/fast_out": {"0": {"a": 2_200_000, "b": 2_000_000, "v": 40}},
                    "/items/slow_out": {"0": {"a": 520_000, "b": 490_000, "v": 40}},
                    "/items/food_mat": {"0": {"a": 50_000, "b": 48_000, "v": 500}},
                    "/items/food_out": {"0": {"a": 260_000, "b": 240_000, "v": 200}},
                },
                "marketValues": {
                    "fast_out": [1_900_000],  # ask 2.2M > 1.9M * 1.10 -> over_value=True
                    "slow_out": [510_000],    # ask 520K <= 510K * 1.10 -> over_value=False
                    "food_out": [250_000],    # ask 260K <= 250K * 1.10 -> over_value=False
                },
            }
        )
    return snaps


def test_end_to_end_ultrafast_buy_list_coin_overvalue_and_tax() -> None:
    snaps = _make_synthetic_snaps(96)
    recipes = {
        # Fast crafting recipe with COIN + artisan input + upgrade item
        "/actions/crafting/fast_out": {
            "skill": "crafting",
            "lvl": 70,
            "sec": 10.0,
            "out": "/items/fast_out",
            "n": 1,
            "in": {COIN: 100_000, "/items/mat_a": 4},
            "up": "/items/base_eq",
        },
        # Slow crafting recipe (passes 15m baseline, fails 5m / 60M/h filter)
        "/actions/tailoring/slow_out": {
            "skill": "tailoring",
            "lvl": 60,
            "sec": 120.0,
            "out": "/items/slow_out",
            "n": 1,
            "in": {"/items/mat_a": 1},
            "up": "",
        },
        # Cooking recipe (gourmet tea, NO artisan +5% buffer)
        "/actions/cooking/food_out": {
            "skill": "cooking",
            "lvl": 50,
            "sec": 5.0,
            "out": "/items/food_out",
            "n": 1,
            "in": {"/items/food_mat": 5},
            "up": "",
        },
    }
    first_seen = {
        "/items/mat_a": "2026-01-01",
        "/items/base_eq": "2026-01-01",
        "/items/fast_out": "2026-01-01",
        "/items/slow_out": "2026-01-01",
        "/items/food_mat": "2026-01-01",
        "/items/food_out": "2026-01-01",
    }
    zh_map = {
        "/items/mat_a": "測試原料A",
        "/items/base_eq": "測試本體裝",
        "/items/fast_out": "極速成品",
        "/items/slow_out": "慢速成品",
        "/items/food_mat": "食材甲",
        "/items/food_out": "極速料理",
    }
    cfg = json.loads((ROOT_DIR / "config.json").read_text(encoding="utf-8"))

    # 1. Production ultra-fast mode (<= 5m, >= 60M/h)
    res_fast = score_fast_craft(snaps, recipes, first_seen, cfg, zh_map, {}, "2027-01-02")
    fast_hrids = [r["hrid"] for r in res_fast["rows"]]
    assert "/items/fast_out" in fast_hrids
    assert "/items/slow_out" not in fast_hrids, "Slow/low-GPH recipe must be filtered out in ultra-fast mode"
    assert res_fast["total_qualified_all_speeds"] >= len(res_fast["rows"]) + 1

    r_fast = next(r for r in res_fast["rows"] if r["hrid"] == "/items/fast_out")
    assert r_fast["minutes"] <= 5.0 and r_fast["gph"] >= 60_000_000
    assert r_fast["over_value"] is True
    # COIN excluded from buy list, recorded in coin_cost with (1 - artisan)
    assert all(b[0] != "金幣" and b[0] != "Coin" for b in r_fast["buy"])
    expected_coin = math.ceil(100_000 * r_fast["qty"] * (1.0 - 0.1129))
    assert r_fast["coin_cost"] == expected_coin
    # Upgrade item has exact qty (no +5% buffer, is_upgrade=True); Artisan input has +5% buffer (is_upgrade=False)
    up_entry = next(b for b in r_fast["buy"] if b[3] is True)
    in_entry = next(b for b in r_fast["buy"] if b[3] is False)
    assert up_entry == ["測試本體裝", r_fast["qty"], 100_000, True]
    assert in_entry == [
        "測試原料A",
        math.ceil(4 * r_fast["qty"] * (1.0 - 0.1129) * 1.05),
        500_000,
        False,
    ]

    # Cooking recipe uses gourmet output count and NO +5% artisan buffer
    if "/items/food_out" in fast_hrids:
        r_food = next(r for r in res_fast["rows"] if r["hrid"] == "/items/food_out")
        assert r_food["over_value"] is False
        assert r_food["buy"][0][1] == math.ceil(5 * (r_food["qty"] / 1.13548))
        assert r_food["buy"][0][3] is False

    # 2. Tax sensitivity: raising default_tax_rate from 0.04 -> 0.05 drops margins by ~1pp
    cfg_5pct = {**cfg, "default_tax_rate": 0.05}
    res_5pct = score_fast_craft(snaps, recipes, first_seen, cfg_5pct, zh_map, {}, "2027-01-02")
    r_fast_5 = next(r for r in res_5pct["rows"] if r["hrid"] == "/items/fast_out")
    drop_now = r_fast["now"] - r_fast_5["now"]
    drop_med = r_fast["med"] - r_fast_5["med"]
    assert 0.008 <= drop_now <= 0.015, f"Unexpected tax drop_now={drop_now}"
    assert 0.008 <= drop_med <= 0.015, f"Unexpected tax drop_med={drop_med}"

    # 3. 120-day new-item protection blocks when ingredient is recent (< 120d)
    first_seen_new = {**first_seen, "/items/mat_a": "2026-12-24"}
    res_blocked = score_fast_craft(snaps, recipes, first_seen_new, cfg, zh_map, {}, "2027-01-02")
    assert "/items/fast_out" not in [r["hrid"] for r in res_blocked["rows"]]

    print("[PASS] End-to-end ultra-fast filter, buy list, coin_cost, over_value, tax & new-item guard OK")


def test_corrupted_recipe_fallback() -> None:
    with tempfile.TemporaryDirectory() as td:
        data_dir = Path(td)
        # Build valid 685-recipe fixture
        valid_raw = {
            f"/actions/crafting/item_{i}": {
                "type": "/action_types/crafting",
                "function": "/action_functions/production",
                "levelRequirement": {"level": 1},
                "baseTimeCost": 10_000_000_000,
                "inputItems": [{"itemHrid": "/items/mat", "count": 1}],
                "outputItems": [{"itemHrid": f"/items/item_{i}", "count": 1}],
                "upgradeItemHrid": "",
            }
            for i in range(685)
        }
        rec1, date1 = load_or_refresh_recipes(data_dir, "http://unused", now_ts=1_798_500_000, raw_override=valid_raw)
        assert len(rec1) == 685 and date1 == "2026-12-28"

        # Now supply corrupted 600-recipe payload (< 682) -> MUST preserve old file and old recipes_date!
        short_raw = dict(list(valid_raw.items())[:600])
        rec2, date2 = load_or_refresh_recipes(
            data_dir, "http://unused", now_ts=1_798_900_000, force=True, raw_override=short_raw
        )
        assert len(rec2) == 685 and date2 == date1, f"Fallback failed: len={len(rec2)}, date={date2} vs {date1}"
        cached = json.loads((data_dir / "craft_recipes.json").read_text(encoding="utf-8"))
        assert cached["recipes_date"] == date1 and len(cached["recipes"]) == 685
    print("[PASS] Corrupted (<682) recipe fallback preserves cache & recipes_date OK")


def test_repo_hygiene_and_tab4_markers() -> None:
    files_to_check = [
        ROOT_DIR / "config.json",
        ROOT_DIR / "scripts" / "score_fast_craft.py",
        ROOT_DIR / "scripts" / "test_fast_craft.py",
        ROOT_DIR / ".github" / "workflows" / "collect.yml",
        ROOT_DIR / "site" / "index.html",
    ]
    for fp in files_to_check:
        txt = fp.read_text(encoding="utf-8")
        # Exclude this check itself from literal banned-char detection by using unicode escapes below
        assert "\u842c" not in txt and "\u5104" not in txt, f"Forbidden gold unit found in {fp}"
        assert ("".join(["Ae", "ther"])) not in txt, f"Character name leaked in {fp}"
        assert not re.search(r"ghp_[A-Za-z0-9]{20,}", txt), f"Hardcoded PAT in {fp}"
        assert not re.search(r"github_pat_[A-Za-z0-9_]{20,}", txt), f"Hardcoded fine-grained PAT in {fp}"

    html = (ROOT_DIR / "site" / "index.html").read_text(encoding="utf-8")
    for marker in (
        'data-tab="craft"',
        'id="tab-craft"',
        "latest_fast_craft.json",
        "mwi_fast_craft_log_v1",
        "craftDecisionBadge",
        "craftLogKpi",
        "craftBody",
    ):
        assert marker in html, f"Missing Tab 4 marker in site/index.html: {marker}"

    yml = (ROOT_DIR / ".github" / "workflows" / "collect.yml").read_text(encoding="utf-8")
    assert "score_fast_craft.py" in yml
    assert "continue-on-error: true" in yml
    assert "timeout-minutes: 3" in yml
    assert yml.index("collect_and_score.py") < yml.index("score_fast_craft.py") < yml.index("git add -A data/")
    print("[PASS] Repo hygiene (0 banned units, 0 secrets/names) & Tab 4 / workflow markers OK")


def main() -> int:
    test_opus_section_6_1_unit_tests()
    test_ultrafast_defaults_and_keep_price()
    test_end_to_end_ultrafast_buy_list_coin_overvalue_and_tax()
    test_corrupted_recipe_fallback()
    test_repo_hygiene_and_tab4_markers()
    print("ALL FAST CRAFT TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
