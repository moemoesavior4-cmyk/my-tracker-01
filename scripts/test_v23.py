#!/usr/bin/env python3
"""v2.3 升級驗收測試（風險調整日賺 E[r]、0 GP 防呆、不可變小時存檔與自動清理、+0/+1..20 分檔輸出、滯後估值切換）。"""
from __future__ import annotations

import gzip
import json
import pathlib
import random
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import collect_and_score as M

T0, H = 1_798_000_560, 3600
BASE = dict(
    default_tax_rate=0.04,
    special_tax_rates={},
    default_slot_budget=100_000_000,
    history_buckets=2,
    volume_mode_override="1h_INCREMENTAL",
    regime_epoch=None,
    login_interval_h=4.0,
    tau_undercut_h=3.0,
)
R = random.Random(19)
U = [0.25 + 0.5 * R.random() for _ in range(500)]


def make_snaps(n, fn, value_fn=None, enh="0"):
    out = []
    for i in range(n):
        a, b, p, v = fn(i)
        s = {"api_ts": T0 + H * i, "marketData": {"/items/x": {enh: {"a": a, "b": b, **({"p": p, "v": v} if v else {})}}}}
        if value_fn is not None:
            val = value_fn(i) if callable(value_fn) else value_fn
            arr = [0] * (int(enh) + 1)
            arr[int(enh)] = val
            s["marketValues"] = {"x": arr}
        out.append(s)
    return out


def v01_est_daily_gp_uses_er():
    # High spread but lower p_rt: est_daily_gp must equal turns * q * b_eff * e_r (NOT kappa * r_net!)
    sn = make_snaps(48, lambda i: (150_000, 100_000, 102_000 if i % 4 != 0 else 148_000, 50))
    it = M.compute_all_scores(sn, {}, BASE)[1]["items"][0]
    b = it["best"]
    assert not b["veto_neg_ev"] and b["est_daily_gp"] > 0 and b["e_r"] > 0
    expected = b["turns_per_day"] * b["q_deploy"] * b["b_eff"] * b["e_r"]
    optimistic = b["turns_per_day"] * b["q_deploy"] * b["b_eff"] * b["kappa"] * b["r_net"]
    assert abs(b["est_daily_gp"] - expected) <= max(5.0, 0.01 * expected), f"est_daily_gp={b['est_daily_gp']} vs expected={expected}"
    assert b["est_daily_gp"] < optimistic * 0.95, "Expected risk-adjusted est_daily_gp to be strictly below optimistic kappa*r_net"
    return True


def v02_min_profitable_sell():
    # Real bug case from David's ledger: golem_essence buy=117 -> 122 gives floor(122*0.96)=117 (0 GP!) -> min profitable MUST be 123
    assert M.net_sale(122, 0.04) == 117
    assert M.min_profitable_sell(117, 0.04, 0) == 123
    assert M.net_sale(123, 0.04) == 118 > 117
    # Enhanced +5 item (5x tick ladder)
    p_enh = M.min_profitable_sell(1_000_000, 0.04, 5)
    assert M.net_sale(p_enh, 0.04) > 1_000_000
    assert (p_enh % M.get_mwi_step_up(p_enh, 5)) == 0
    # Cowbell 18% tax
    p_cb = M.min_profitable_sell(1_000_000, 0.18, 0)
    assert M.net_sale(p_cb, 0.18) > 1_000_000
    return True


def v03_hourly_storage_and_pruning():
    with tempfile.TemporaryDirectory() as d:
        data_dir = pathlib.Path(d)
        raw_dir = data_dir / "raw"
        raw_dir.mkdir(parents=True)
        # 1) Legacy daily file (old day -> should be pruned; recent day -> should be kept)
        with gzip.open(raw_dir / "2026-10-01.jsonl.gz", "wt", encoding="utf-8") as f:
            f.write(json.dumps({"api_ts": T0 - 90 * 86400, "marketData": {"/items/x": {"0": {"a": 10, "b": 5}}}}) + "\n")
        with gzip.open(raw_dir / "2026-12-28.jsonl.gz", "wt", encoding="utf-8") as f:
            f.write(json.dumps({"api_ts": T0, "marketData": {"/items/x": {"0": {"a": 100, "b": 90}}}, "marketValues": {"x": [95]}}) + "\n")
        # 2) New immutable hourly files (old folder -> pruned; recent folder -> kept & loaded alongside legacy)
        old_dir = raw_dir / "2026-10-02"
        old_dir.mkdir()
        with gzip.open(old_dir / "01_1700000000.json.gz", "wt", encoding="utf-8") as f:
            f.write(json.dumps({"api_ts": T0 - 89 * 86400, "marketData": {"/items/x": {"0": {"a": 10, "b": 5}}}}) + "\n")
        new_dir = raw_dir / "2026-12-29"
        new_dir.mkdir()
        with gzip.open(new_dir / f"01_{T0 + H}.json.gz", "wt", encoding="utf-8") as f:
            f.write(json.dumps({"api_ts": T0 + H, "marketData": {"/items/x": {"0": {"a": 102, "b": 92}}}, "marketValues": {"x": [96]}}) + "\n")
        # 3) Non-date directory MUST NEVER be pruned
        keep_non_date = raw_dir / "0000-ba-ckup"
        keep_non_date.mkdir()

        pruned = M.prune_old_raw_snapshots(data_dir, T0 + H, retention_days=30)
        assert pruned == 2, f"Expected 2 expired entries pruned, got {pruned}"
        assert not (raw_dir / "2026-10-01.jsonl.gz").exists()
        assert not old_dir.exists()
        assert keep_non_date.exists(), "Non-date directory was wrongly deleted!"
        assert (raw_dir / "2026-12-28.jsonl.gz").exists()
        assert (new_dir / f"01_{T0 + H}.json.gz").exists()

        snaps = M.load_raw_snapshots(data_dir, retention_days=30)
        assert len(snaps) == 2 and snaps[0]["api_ts"] == T0 and snaps[1]["api_ts"] == T0 + H
        assert snaps[0]["marketValues"] == {"x": [95]} and snaps[1]["marketValues"] == {"x": [96]}
    return True


def v04_split_outputs_and_compact_bt():
    sn = []
    for i in range(30):
        sn.append({
            "api_ts": T0 + H * i,
            "marketData": {
                "/items/x": {
                    "0": {"a": 125_000, "b": 100_000, "p": 112_000, "v": 200},
                    "5": {"a": 1_500_000, "b": 1_000_000, "p": 1_250_000, "v": 10},
                }
            },
            "marketValues": {"x": [110_000, 0, 0, 0, 0, 1_200_000]},
        })
    meta, scores, buckets = M.compute_all_scores(sn, {}, BASE)
    assert meta["version"] == "2.3" and meta["split_scores"] is True
    # Check modes.front exports turns_per_day & q_deploy
    it0 = [x for x in scores["items"] if x["enh"] == 0][0]
    assert "turns_per_day" in it0["modes"]["front"] and "q_deploy" in it0["modes"]["front"]
    assert it0["modes"]["front"]["turns_per_day"] > 0 and it0["modes"]["front"]["q_deploy"] > 0

    with tempfile.TemporaryDirectory() as d:
        out_dir = pathlib.Path(d)
        M.write_outputs(out_dir, meta, scores, buckets)
        d0 = json.loads((out_dir / "latest_scores_0.json").read_text(encoding="utf-8"))
        de = json.loads((out_dir / "latest_scores_enh.json").read_text(encoding="utf-8"))
        da = json.loads((out_dir / "latest_scores.json").read_text(encoding="utf-8"))
        assert len(d0["items"]) == 1 and d0["items"][0]["enh"] == 0
        assert len(de["items"]) == 1 and de["items"][0]["enh"] == 5
        assert len(da["items"]) == 2
    return True


def v05_lagging_mv_vwap_fallback_and_band_flags():
    # Band OFF + lagging mv (100K) while real trades are at 140K (+40% gap) -> fc.basis MUST switch to "vwap" & emit BAND_RETURN_RISK
    sn_lag = make_snaps(30, lambda i: (155_000, 130_000, 140_000, 200), value_fn=100_000)
    it_lag = M.compute_all_scores(sn_lag, {}, {**BASE, "band_schedule": [{"from": T0 - H, "band": None}]})[1]["items"][0]
    assert it_lag["fc"]["basis"] == "vwap", f"Expected vwap fallback on lagging mv, got {it_lag['fc']}"
    assert "BAND_RETURN_RISK" in it_lag["flags"]
    assert not it_lag["best"]["veto_neg_ev"] and it_lag["best"]["est_daily_gp"] > 0

    # Band ON + wide ask clamped by ±10% -> fc.basis == "mv" & emit BAND_CLAMPED
    sn_on = make_snaps(30, lambda i: (180_000, 100_000, 110_000, 200), value_fn=110_000)
    it_on = M.compute_all_scores(sn_on, {}, {**BASE, "band_schedule": [{"from": T0 - H, "band": 0.10}]})[1]["items"][0]
    assert it_on["fc"]["basis"] == "mv"
    assert "BAND_CLAMPED" in it_on["flags"]
    return True


def v06_transmute_live_drops_export():
    catalog = {
        "/items/philosophers_stone": {"n": "Philosopher's Stone", "c": "resource", "sp": 100},
        "/items/test_armor": {
            "n": "Test Armor", "c": "equipment", "sp": 10000,
            "tm": [0.5, [["/items/philosophers_stone", 1.0, 2.0]]],
        },
    }
    sn = []
    for i in range(15):
        sn.append({
            "api_ts": T0 + H * i,
            "marketData": {
                "/items/philosophers_stone": {"0": {"a": 12_000_000, "b": 11_000_000, "p": 11_500_000, "v": 100}},
                "/items/prime_catalyst": {"0": {"a": 500_000, "b": 450_000, "p": 480_000, "v": 50}},
                "/items/test_armor": {"0": {"a": 11_500_000, "b": 10_000_000, "p": 10_800_000, "v": 20}},
            },
            "marketValues": {"philosophers_stone": [11_500_000], "test_armor": [10_800_000]},
        })
    items = M.compute_all_scores(sn, catalog, BASE)[1]["items"]
    armor = [x for x in items if x["id"] == "/items/test_armor"][0]
    tm = armor["tm"]
    assert tm is not None and tm["sr"] == 0.5 and tm["drops"] == [["/items/philosophers_stone", 2.0]]
    assert tm["ev_bid"] > 1_000_000 and tm["coin_fee"] == 2000
    return True


TESTS = [
    ("V01 est_daily_gp 改用風險調整 E[r]", v01_est_daily_gp_uses_er),
    ("V02 min_profitable_sell 防止 0 GP 整數稅陷阱", v02_min_profitable_sell),
    ("V03 不可變小時存檔相容舊日檔＋自動清理過期檔", v03_hourly_storage_and_pruning),
    ("V04 分檔輸出 (+0 / +1..20) 與 modes 匯出 turns_per_day", v04_split_outputs_and_compact_bt),
    ("V05 滯後估值切換 vwap 流量基準＋限價帶警告/夾價標籤", v05_lagging_mv_vwap_fallback_and_band_flags),
    ("V06 煉金錨點匯出 drops 供前端即時重算", v06_transmute_live_drops_export),
]

bad = 0
for name, fn in TESTS:
    try:
        ok = bool(fn())
        why = ""
    except Exception as e:
        ok = False
        why = f"  ({type(e).__name__}: {e})"
    bad += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}{why}")
print(f"{len(TESTS) - bad}/{len(TESTS)} passed")
sys.exit(bool(bad))
