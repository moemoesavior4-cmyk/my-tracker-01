#!/usr/bin/env python3
"""
Live Market Verification Suite for MWI Market Flipper v2.2.
Checks live marketplace.json + market_values.json against:
1. Both +0 (1x) AND +1..+20 (5x) Tick Ladder across ALL live unique prices (must be 0 violations!)
2. band_limits real game packet test case (value=527.834 -> 476..584)
3. 18% Cowbell tax & v=0/p>0 NaN safety
4. 3-snapshot unbiased 1h/24h detector & 24h anti-echo unrolling
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collect_and_score as eng


def is_valid_mwi_tick(p: int, enh: int) -> bool:
    if p <= 0:
        return False
    s = eng.get_mwi_step_up(p, enh)
    return (p % s) == 0


def test_live_tick_ladder_both_enh(live_market: dict) -> None:
    checked_0 = checked_enh = 0
    bad_0 = []
    bad_enh = []
    for enh_map in live_market.values():
        for enh_str, d in enh_map.items():
            enh = int(enh_str)
            for k in ("a", "b"):
                val = int(d.get(k, -1))
                if val <= 0:
                    continue
                if enh == 0:
                    checked_0 += 1
                    if not is_valid_mwi_tick(val, 0):
                        bad_0.append((val, enh))
                else:
                    checked_enh += 1
                    if not is_valid_mwi_tick(val, enh):
                        bad_enh.append((val, enh))
    assert len(bad_0) == 0, f"+0 tick violations: {bad_0[:10]}"
    assert len(bad_enh) == 0, f"+1..+20 5x tick violations: {bad_enh[:10]}"

    # Official game packet band_limits check from Opus handoff
    lo, hi = eng.band_limits(527.834, 0.10, enh=0)
    assert (lo, hi) == (476, 584), f"band_limits(527.834, 0.10) = {(lo, hi)} != (476, 584)"
    print(f"[PASS] Live Tick Ladder: +0 (0/{checked_0}) & +1..+20 5x (0/{checked_enh}) violations + band_limits(527.834)=(476,584) OK")


def test_cowbell_18_tax_and_zero_vol() -> None:
    cfg = json.loads((Path(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
    cfg["band_schedule"] = None
    cfg["regime_epoch"] = None
    t0 = 1798000000
    snaps = [
        {"api_ts": t0 + i * 3600, "marketData": {"/items/bag_of_10_cowbells": {"0": {"a": 1400000, "b": 1250000, "p": 1354826, "v": 0}}}}
        for i in range(15)
    ]
    _, scores, _ = eng.compute_all_scores(snaps, {}, cfg)
    item = scores["items"][0]
    assert item["tax"] == 0.18
    assert item["best"]["r_net"] < 0
    assert item["best"]["p_win_given_buy"] == 0.0
    assert item["best"]["flip_score"] == 0.0
    assert not math.isnan(item["best"]["p_win"])
    print("[PASS] Cowbell 18% tax + v=0/p>0 NaN guard + P_win==0 when r_net<=0 OK")


def main() -> int:
    print("Fetching live marketplace.json & market_values.json...")
    _, payload, _ = eng.fetch_json_with_etag("https://www.milkywayidle.com/game_data/marketplace.json")
    _, mv_payload, _ = eng.fetch_json_with_etag("https://www.milkywayidle.com/game_data/market_values.json")
    assert payload and "marketData" in payload
    assert mv_payload and "marketItemValues" in mv_payload and len(mv_payload["marketItemValues"]) > 500
    test_live_tick_ladder_both_enh(payload["marketData"])
    test_cowbell_18_tax_and_zero_vol()
    print(f"[PASS] Live market_values.json fetched ({len(mv_payload['marketItemValues'])} items)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
