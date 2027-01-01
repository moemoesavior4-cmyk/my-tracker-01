#!/usr/bin/env python3
"""v2.2 驗收測試（Opus 5.6 17 項全驗收）。用法：python3 test_v22.py [模組名，預設 collect_and_score]"""
import gzip, importlib, json, pathlib, random, sys, tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
M = importlib.import_module(sys.argv[1] if len(sys.argv) > 1 else "collect_and_score")
T0, H = 1_798_000_560, 3600
BASE = dict(default_tax_rate=0.04, special_tax_rates={}, default_slot_budget=100_000_000, history_buckets=2,
            volume_mode_override="1h_INCREMENTAL", regime_epoch=None, login_interval_h=4, tau_undercut_h=3)


def snaps(n, f, value=None):
    out = []
    for i in range(n):
        a, b, p, v = f(i)
        s = {"api_ts": T0 + H * i, "marketData": {"/items/x": {"0": {"a": a, "b": b, **({"p": p, "v": v} if v else {})}}}}
        if value:
            s["marketValues"] = {"x": [value]}
        out.append(s)
    return out


def top(sn, **cfg):
    it = M.compute_all_scores(sn, {}, {**BASE, **cfg})[1]["items"][0]
    return it, it["best"]


R = random.Random(7)
U = [0.2 + 0.6 * R.random() for _ in range(2000)]
flat = lambda a, b, v, u=None: (lambda i: (a, b, round(b + (a - b) * (U[i] if u is None else u), 1), v))
def last(n, f, g, k=1):
    return lambda i: g(i) if i >= n - k else f(i)
wide = flat(125_000, 100_000, 200)


def t01(): return M.step_up_1(3_760_000, 5) == 3_840_000 and M.step_down_1(4_640_000, 5) == 4_560_000
def t02(): n = 337; b = top(snaps(n, last(n, wide, flat(125_000, 118_000, 200))))[1]; return b["e_r"] <= b["r_net"] + 1e-9
def t03():
    s = snaps(721, wide)
    b = top(s, regime_epoch=T0 + H * 719)[1]
    return b["n_eff"] <= 0.1 * top(s)[1]["n_eff"] and b["est_daily_gp"] == 0
def t04(): b = top(snaps(721, flat(125_000, 100_000, 200, 0.0)))[1]; return b["est_daily_gp"] == 0 and b["flip_score"] == 0
def t05(): b = top(snaps(22, wide))[1]; return b["p_win_given_buy"] <= b["p_rt_given_buy"] + 1e-6
def t06(): return top(snaps(22, flat(129_000, 128_500, 900)))[1]["p_win_given_buy"] == 0
def t07(): return top(snaps(337, flat(125_000, 100_000, 400, 0.97)))[1]["p_buy_hat"] <= 0.2
def t08(): return top(snaps(22, last(22, flat(2000, 1984, 40_000), flat(2088, 1668, 40_000, 0.96), 2)))[1]["est_daily_gp"] < 1e6
def t09():
    s = snaps(121, wide); e = [top(s, login_interval_h=h)[1]["est_daily_gp"] for h in (1, 8)]
    return e[0] >= 1.5 * e[1] > 0
def t10():
    f = lambda i: (104_000, 100_000, 102_000, 5000 if 72 <= i < 96 else 100)
    sch = [{"from": T0 - H, "band": 0.10}, {"from": T0 + H * 71, "band": None}, {"from": T0 + H * 95, "band": 0.10}]
    return top(snaps(102, f), band_schedule=sch)[0]["v_24h"] <= 3000
def t11(): return top(snaps(30, flat(398_400, 217_600, 300), 224_000), band_schedule=[{"from": T0 - H, "band": 0.10}])[1]["a_eff"] <= 249_000
def t12():
    it_warn, b_warn = top(snaps(30, flat(260_000, 170_000, 300), 150_000), band_schedule=[{"from": T0 - H, "band": None}])
    _, b_veto = top(snaps(30, flat(260_000, 170_000, 300), 150_000), band_schedule=[{"from": T0 - H, "band": None}], veto_if_band_returns=True)
    return ("BAND_RETURN_RISK" in it_warn["flags"]) and (b_warn["r_if_band_returns"] <= 0) and (b_veto["est_daily_gp"] == 0)
def t13():
    f = lambda i: (160_000, 100_000, 102_000, 400) if i == 29 else (104_000, 100_000, 140_000, 1) if i == 24 else (104_000, 100_000, 102_000, 400)
    return "SPIKE_ASK" in top(snaps(30, f))[0]["flags"]
def t14(): return top(snaps(30, flat(125_000, 100_000, 100)))[0]["v_24h"] == 2400
def t15():
    b = top(snaps(30, flat(13, 9, 500)))[1]
    return abs(b["r_net"] - (int(0.96 * b["a_eff"] + 1e-9) - b["b_eff"]) / b["b_eff"]) < 1e-4
def t16():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d) / "raw"; p.mkdir()
        with gzip.open(p / "2026-12-28.jsonl.gz", "wt") as f:
            f.write(json.dumps({"api_ts": T0, "fetched_at": T0, "marketData": {"/items/x": {"0": {"a": 2, "b": 1}}}, "marketValues": {"x": [1]}}) + "\n")
        return bool(M.load_raw_snapshots(pathlib.Path(d))[0].get("marketValues"))
def t17():
    it = top(snaps(121, lambda i: (134_800, 100_000, 100_000 if i % 7 < 3 else 134_800, 200)))[0]
    return it["trend"] in ("SIDEWAYS", "UP_MILD") and it["sigma_24h"] <= 0.03


NAMES = ["強化裝備 5 倍階梯", "E[r] 不超過 r_net", "epoch 剛設就生效，且樣本不足不推薦", "30 天沒人用賣價買要否決", "P_win|buy 不大於 P_rt|buy",
         "r_net<=0 時勝率為 0", "買方量遠小於單量時回測不算買滿", "量在別的價位時不採計", "日賺隨上線頻率改變", "只用同區間狀態的量",
         "區間開著時賣價夾在上緣", "區間關著時標記改回 10% 風險（選配硬否決）", "1 件高價成交不解除 SPIKE_ASK", "24h 剛好 24 根", "稅每件取整", "讀檔保留 marketValues", "報價不動時不算趨勢或波動"]
bad = 0
for k, name in enumerate(NAMES, 1):
    try:
        good, why = bool(globals()[f"t{k:02d}"]()), ""
    except Exception as e:
        good, why = False, f"  ({type(e).__name__}: {str(e)[:60]})"
    bad += not good
    print(f"{'PASS' if good else 'FAIL'}  T{k:02d} {name}{why}")
print(f"{len(NAMES) - bad}/{len(NAMES)} passed")
sys.exit(bool(bad))
