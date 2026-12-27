#!/usr/bin/env python3
"""
Automated Verification Suite for MWI Market Flipper v2.1.
Tests:
1. Live MWI API Tick Ladder validation (must be 0 violations across all live unique prices)
2. 18% Cowbell tax & v=0/p>0 NaN safety
3. 3-snapshot unbiased 1h vs 24h volume detector + 24h expiry anti-echo unrolling
4. Thick-book equilibrium item (rainbow_milk) backtest > 0% fill rate (fixing v1 blind spot)
5. Negative-EV "picking up pennies in front of a steamroller" Hard Veto (FlipScore == 0)
6. Integer-unit over-budget guard (100M budget vs 5.1B trident => q_deploy == 0)
7. Soft Regime Reset (regime_epoch_ts) + 48h Patch Shield activation
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collect_and_score as eng


def is_valid_mwi_tick(p: int) -> bool:
    if p <= 0:
        return False
    if p < 400:
        return True
    s = eng.get_mwi_step_up(p)
    return (p % s) == 0


def test_live_tick_ladder(live_market: dict) -> None:
    prices: set[int] = set()
    for enh_map in live_market.values():
        for d in enh_map.values():
            if d.get("a", -1) > 0:
                prices.add(int(d["a"]))
            if d.get("b", -1) > 0:
                prices.add(int(d["b"]))
    bad = [p for p in sorted(prices) if not is_valid_mwi_tick(p)]
    assert len(bad) == 0, f"Tick ladder violations: {bad[:10]} (total {len(bad)}/{len(prices)})"
    # Verify stepUp1 / stepDown1 round-trip identity on boundary prices
    for bp in [1, 399, 400, 798, 800, 1196, 1200, 1500, 1800, 2400, 3000, 3600, 4800, 6000, 7500, 9000, 12000, 1335000, 5100000000]:
        u = eng.step_up_1(bp)
        assert is_valid_mwi_tick(u), f"step_up_1({bp})={u} invalid"
        assert eng.step_down_1(u) == bp, f"step_down_1(step_up_1({bp}))={eng.step_down_1(u)} != {bp}"
    print(f"[PASS] Tick Ladder: 0 / {len(prices)} violations on live MWI market + boundary round-trip OK")


def test_cowbell_18_tax_and_zero_vol_guard() -> None:
    cfg = json.loads((Path(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
    t0 = 1798000000
    snaps = [
        {"api_ts": t0, "marketData": {"/items/bag_of_10_cowbells": {"0": {"a": 1400000, "b": 1250000, "p": 1354826, "v": 0}}}},
        {"api_ts": t0 + 3600, "marketData": {"/items/bag_of_10_cowbells": {"0": {"a": 1400000, "b": 1250000, "p": 1354826, "v": 0}}}},
    ]
    _, scores, _ = eng.compute_all_scores(snaps, {}, cfg)
    item = scores["items"][0]
    assert item["tax"] == 0.18, f"Expected 18% cowbell tax, got {item['tax']}"
    assert item["best"]["r_net"] < 0, f"Expected negative net ROI for +12% spread under 18% tax, got {item['best']['r_net']}"
    assert item["best"]["flip_score"] == 0.0, "Negative EV cowbell must be vetoed to 0"
    assert not math.isnan(item["best"]["p_win"]), "NaN leaked when p>0 and v=0"
    print("[PASS] Cowbell 18% tax veto + v=0/p>0 NaN guard OK")


def test_3snap_volume_detector_and_anti_echo() -> None:
    # Build 30 hourly snapshots under 24h_ROLLING where 20 items trade once at t=1h then stop
    t0 = 1798000000
    ts_list = [t0 + i * 3600 for i in range(30)]
    series_rolling = {}
    for k in range(20):
        rows = []
        for i in range(30):
            if i == 0:
                rows.append((110, 100, None, 0.0))
            elif 1 <= i <= 24:
                rows.append((110, 100, 105.0, 1.0))
            else:
                rows.append((110, 100, None, 0.0))
        series_rolling[f"/items/test_{k}#0"] = rows

    mode_r, diag_r = eng.detect_volume_mode(ts_list, series_rolling)
    assert mode_r == "24h_ROLLING", f"Expected 24h_ROLLING, got {mode_r} ({diag_r})"

    # Anti-echo test: trade 1 @100 at i=1, trade 1 @120 at i=2, then ZERO trades; at i=25 trade 1 expires -> v drops 2->1, p changes 110->120
    echo_rows = []
    for i in range(30):
        if i == 0:
            echo_rows.append((130, 95, None, 0.0))
        elif i == 1:
            echo_rows.append((130, 95, 100.0, 1.0))
        elif 2 <= i <= 24:
            echo_rows.append((130, 95, 110.0, 2.0))
        elif i == 25:
            echo_rows.append((130, 95, 120.0, 1.0))  # expiry of trade 1! NOT a new trade!
        else:
            echo_rows.append((130, 95, None, 0.0))

    vd, _ = eng.compute_incremental_trades(ts_list, echo_rows, "24h_ROLLING")
    assert vd[1] == 1.0 and vd[2] == 1.0, f"Expected real trades at i=1,2; got {vd[:4]}"
    assert vd[25] == 0.0, f"24h expiry echo bug! Expected vd[25]==0, got {vd[25]}"

    # Build 1h_INCREMENTAL test
    series_1h = {}
    for k in range(20):
        rows = [(110, 100, 105.0, 1.0) if i == 1 else (110, 100, None, 0.0) for i in range(5)]
        series_1h[f"/items/inc_{k}#0"] = rows
    mode_i, _ = eng.detect_volume_mode(ts_list[:5], series_1h)
    assert mode_i == "1h_INCREMENTAL", f"Expected 1h_INCREMENTAL, got {mode_i}"
    print("[PASS] 3-snapshot 1h/24h detector + 24h expiry anti-echo OK")


def test_thick_book_and_over_budget_and_steamroller() -> None:
    cfg = json.loads((Path(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
    cfg["volume_mode_override"] = "1h_INCREMENTAL"
    cfg["default_slot_budget"] = 100_000_000
    t0 = 1798000000
    snaps = []
    # 120 hours (5 days) of synthetic market
    for i in range(120):
        # 1. Thick book rainbow_milk: constant b=514, a=580, p=526, v=250k/hr (sell-to-bid & buy-to-ask both active!)
        # 2. Steamroller: narrow spread (+1.1%), crashes -12% every 24h
        # 3. Over-budget 5.1B trident
        is_crash_bar = (i % 24 == 18)
        sb = 8800 if is_crash_bar else 10000
        sa = 9300 if is_crash_bar else 10640
        sp = 8850 if is_crash_bar else 10300
        snaps.append({
            "api_ts": t0 + i * 3600,
            "marketData": {
                "/items/rainbow_milk": {"0": {"a": 580, "b": 514, "p": 526, "v": 250000}},
                "/items/steamroller_tea": {"0": {"a": sa, "b": sb, "p": sp, "v": 10000}},
                "/items/rippling_trident_refined": {"14": {"a": 6125000000, "b": 5100000000, "p": 5500000000, "v": 1}},
            },
        })

    meta, scores, _ = eng.compute_all_scores(snaps, {}, cfg)
    by_key = {x["key"]: x for x in scores["items"]}

    rm = by_key["/items/rainbow_milk#0"]
    assert rm["modes"]["front"]["p_buy_hat"] > 0.8, f"Thick book rainbow_milk should fill in Track B! got {rm['modes']['front']['p_buy_hat']}"
    assert rm["best"]["flip_score"] > 50, f"Thick book rainbow_milk should score high, got {rm['best']['flip_score']}"

    tr = by_key["/items/rippling_trident_refined#14"]
    assert tr["best"]["over_budget"] is True and tr["best"]["q_deploy"] == 0 and tr["best"]["flip_score"] == 0.0, \
        f"5.1B trident must be marked over_budget for 100M slot: {tr['best']}"

    sr = by_key["/items/steamroller_tea#0"]
    assert sr["best"]["e_r"] <= 0 and sr["best"]["flip_score"] == 0.0, \
        f"Negative EV steamroller must be vetoed: e_r={sr['best']['e_r']}, score={sr['best']['flip_score']}"

    # Patch Shield test: set regime_epoch to 10h ago
    cfg["regime_epoch"] = snaps[-1]["api_ts"] - 10 * 3600
    meta_ps, scores_ps, _ = eng.compute_all_scores(snaps, {}, cfg)
    assert meta_ps["patch_shield"] is True, "Patch Shield should activate within 48h of regime_epoch"
    print(f"[PASS] Thick-book fill ({rm['modes']['front']['p_buy_hat']*100:.0f}%), Over-budget guard, Steamroller veto & Patch Shield OK")


def main() -> int:
    print("Fetching live marketplace.json for tick validation...")
    _, payload, _ = eng.fetch_json_with_etag("https://www.milkywayidle.com/game_data/marketplace.json")
    assert payload and "marketData" in payload
    test_live_tick_ladder(payload["marketData"])
    test_cowbell_18_tax_and_zero_vol_guard()
    test_3snap_volume_detector_and_anti_echo()
    test_thick_book_and_over_budget_and_steamroller()
    print("\nALL v2.1 VERIFICATION TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
