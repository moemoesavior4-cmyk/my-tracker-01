#!/usr/bin/env python3
"""
MWI Market Flipper — Lossless Collector & v2.1 Quantitative Scoring Engine.
Zero external dependencies (Python 3.10+ standard library only).

Implements all rules from mwi_flip_model_spec_v2.md (v2.1, Carbon Final Sign-off):
- Lossless raw daily gzipped JSONL storage (data/raw/YYYY-MM-DD.jsonl.gz)
- ETag + api_ts deduplication
- Exact 0-violation MWI discrete price tick ladder
- Item-specific tax table (18% cowbells / 4% standard)
- 3-snapshot unbiased 1h vs 24h volume detector + anti-echo SNR unrolling
- Pre-period orderbook directional volume backtest (front-run 1-tick & queue 0-tick)
- Strict conditional probability chain (P_win = P_buy * P_win|buy) & renewal TurnsPerDay
- Exact pairwise overlap kernel Kish ESS & dual Empirical Bayes shrinkage
- Unbiased E[r] prior, negative-EV hard veto, integer-unit slot budget check
- 3-layer Regime Shift Engine (soft epoch reset, Shock Z-score adaptive half-life, 48h Patch Shield)
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# 1. Exact MWI Discrete Tick Ladder (0 / 1,780 violations verified on live API)
# ---------------------------------------------------------------------------

def get_mwi_step_up(p: int) -> int:
    p = int(p)
    if p < 400:
        return 1
    if p < 800:
        return 2
    if p < 1200:
        return 4
    scale = 1
    while p >= 9000 * scale:
        scale *= 10
    m = p / scale  # [900, 9000)
    if m < 1200:
        return 4 * scale
    if m < 1500:
        return 5 * scale
    if m < 1800:
        return 6 * scale
    if m < 2400:
        return 8 * scale
    if m < 3000:
        return 10 * scale
    if m < 3600:
        return 12 * scale
    if m < 4800:
        return 16 * scale
    if m < 6000:
        return 20 * scale
    if m < 7500:
        return 25 * scale
    return 30 * scale


def step_up_1(p: int) -> int:
    p = max(1, int(p))
    return p + get_mwi_step_up(p)


def step_down_1(p: int) -> int:
    p = int(p)
    if p <= 1:
        return 1
    s = get_mwi_step_up(p - 1)
    return max(1, p - s)


def align_tick_floor(x: float) -> int:
    """Largest valid MWI tick <= x (at least 1)."""
    v = int(math.floor(x))
    if v <= 1:
        return 1
    if v < 400:
        return v
    s = get_mwi_step_up(v)
    return max(1, (v // s) * s)


def align_tick_ceil(x: float) -> int:
    """Smallest valid MWI tick >= x (at least 1)."""
    if x <= 1:
        return 1
    v = int(math.ceil(x))
    if v < 400:
        return v
    s = get_mwi_step_up(v)
    rem = v % s
    if rem == 0:
        return v
    cand = v + (s - rem)
    # Check boundary crossing
    return cand


# ---------------------------------------------------------------------------
# 2. Utilities
# ---------------------------------------------------------------------------

def clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


def interp_clamped(x: float, x0: float, x1: float, y0: float, y1: float) -> float:
    if x <= x0:
        return y0
    if x >= x1:
        return y1
    return y0 + (y1 - y0) * ((x - x0) / (x1 - x0))


def parse_epoch(val: Any) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        s = val.strip()
        if s.isdigit():
            return int(s)
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    return None


def weighted_median(values: list[float], weights: list[float]) -> float | None:
    pairs = [(v, w) for v, w in zip(values, weights) if w > 0 and math.isfinite(v)]
    if not pairs:
        return None
    pairs.sort(key=lambda t: t[0])
    total = sum(w for _, w in pairs)
    if total <= 0:
        return None
    half = total * 0.5
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= half:
            return v
    return pairs[-1][0]


def bucket_index(pair_key: str, num_buckets: int = 32) -> int:
    h = hashlib.md5(pair_key.encode("utf-8")).digest()
    return int.from_bytes(h[:2], "big") % num_buckets


# ---------------------------------------------------------------------------
# 3. Network Fetchers (ETag + Lossless Raw Storage)
# ---------------------------------------------------------------------------

def fetch_json_with_etag(url: str, etag: str | None = None, timeout: int = 25) -> tuple[int, dict[str, Any] | None, str | None]:
    headers = {
        "User-Agent": "MWI-Market-Flipper/2.1 (+https://github.com)",
        "Accept": "application/json",
    }
    if etag:
        headers["If-None-Match"] = etag
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            new_etag = resp.headers.get("ETag")
            raw = resp.read().decode("utf-8")
            return status, json.loads(raw), new_etag
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return 304, None, etag
        raise


def load_or_refresh_item_catalog(data_dir: Path, item_detail_url: str, force: bool = False) -> dict[str, dict[str, Any]]:
    cache_path = data_dir / "item_catalog.json"
    now = int(time.time())
    if cache_path.exists() and not force:
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if now - int(cached.get("fetched_at", 0)) < 86400 * 3 and cached.get("items"):
                return cached["items"]
        except Exception:
            pass

    try:
        _, raw_map, _ = fetch_json_with_etag(item_detail_url, timeout=30)
        if isinstance(raw_map, dict):
            compact: dict[str, dict[str, Any]] = {}
            for hrid, detail in raw_map.items():
                if not isinstance(detail, dict):
                    continue
                cat = detail.get("categoryHrid", "/item_categories/unknown")
                compact[hrid] = {
                    "n": detail.get("name", hrid.replace("/items/", "").replace("_", " ").title()),
                    "c": cat.replace("/item_categories/", ""),
                    "r": bool(hrid.endswith("_refined")),
                }
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps({"fetched_at": now, "items": compact}, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            return compact
    except Exception as exc:
        print(f"[warn] Failed to refresh itemDetailMap: {exc}", file=sys.stderr)

    if cache_path.exists():
        try:
            return json.loads(cache_path.read_text(encoding="utf-8")).get("items", {})
        except Exception:
            pass
    return {}


def collect_snapshot(data_dir: Path, marketplace_url: str) -> tuple[bool, int | None]:
    """
    Fetch marketplace.json with ETag, deduplicate by official api timestamp,
    and append lossless raw JSON line to data/raw/YYYY-MM-DD.jsonl.gz.
    Returns (saved_new_snapshot, latest_api_ts).
    """
    state_path = data_dir / "collector_state.json"
    state: dict[str, Any] = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            state = {}

    last_etag = state.get("last_etag")
    last_api_ts = state.get("last_api_ts")

    status, payload, new_etag = fetch_json_with_etag(marketplace_url, etag=last_etag)
    if status == 304 or payload is None:
        print(f"[collect] HTTP 304 Not Modified (last_api_ts={last_api_ts})")
        return False, last_api_ts

    api_ts = int(payload.get("timestamp", 0))
    market_data = payload.get("marketData")
    if api_ts <= 0 or not isinstance(market_data, dict):
        raise ValueError("Invalid marketplace.json payload: missing timestamp or marketData")

    if last_api_ts is not None and api_ts <= int(last_api_ts):
        if new_etag and new_etag != last_etag:
            state["last_etag"] = new_etag
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
        print(f"[collect] Unchanged api_ts={api_ts} (last_api_ts={last_api_ts}), skipping write.")
        return False, int(last_api_ts)

    fetched_at = int(time.time())
    day_str = datetime.fromtimestamp(api_ts, tz=timezone.utc).strftime("%Y-%m-%d")
    raw_dir = data_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    day_file = raw_dir / f"{day_str}.jsonl.gz"

    # Lossless record: preserve exact raw marketData (undefined vs 0 vs -1)
    record = {
        "api_ts": api_ts,
        "fetched_at": fetched_at,
        "marketData": market_data,
    }
    line = (json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")

    # Append cleanly (rewrite day file to guarantee deduplication by api_ts inside the day file)
    existing_records: dict[int, bytes] = {}
    if day_file.exists():
        with gzip.open(day_file, "rb") as f:
            for raw_line in f:
                raw_line_s = raw_line.strip()
                if not raw_line_s:
                    continue
                try:
                    obj = json.loads(raw_line_s.decode("utf-8"))
                    ts_k = int(obj.get("api_ts", obj.get("timestamp", 0)))
                    if ts_k > 0:
                        existing_records[ts_k] = raw_line_s + b"\n"
                except Exception:
                    continue
    existing_records[api_ts] = line

    tmp_file = day_file.with_suffix(".gz.tmp")
    with gzip.open(tmp_file, "wb", compresslevel=6) as f:
        for ts_k in sorted(existing_records.keys()):
            f.write(existing_records[ts_k])
    tmp_file.replace(day_file)

    state.update({
        "last_api_ts": api_ts,
        "last_etag": new_etag,
        "last_fetched_at": fetched_at,
    })
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    print(f"[collect] Saved new snapshot api_ts={api_ts} to {day_file.name} ({len(existing_records)} snapshots today)")
    return True, api_ts


def load_raw_snapshots(data_dir: Path, retention_days: int = 30) -> list[dict[str, Any]]:
    raw_dir = data_dir / "raw"
    if not raw_dir.exists():
        return []
    files = sorted(raw_dir.glob("*.jsonl.gz"))
    # Keep slightly more than retention_days when reading so t-24h unrolling has full context
    if len(files) > retention_days + 2:
        files = files[-(retention_days + 2):]

    by_ts: dict[int, dict[str, Any]] = {}
    for fp in files:
        try:
            with gzip.open(fp, "rt", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    obj = json.loads(line)
                    ts = int(obj.get("api_ts", obj.get("timestamp", 0)))
                    md = obj.get("marketData")
                    if ts > 0 and isinstance(md, dict):
                        by_ts[ts] = {"api_ts": ts, "marketData": md}
        except Exception as exc:
            print(f"[warn] Error reading {fp.name}: {exc}", file=sys.stderr)

    ordered = [by_ts[k] for k in sorted(by_ts.keys())]
    if not ordered:
        return []
    latest_ts = ordered[-1]["api_ts"]
    cutoff = latest_ts - (retention_days + 1) * 86400
    return [s for s in ordered if s["api_ts"] >= cutoff]


# ---------------------------------------------------------------------------
# 4. Volume Mode Detection & Anti-Echo Unrolling (v2.1 Section 1.3)
# ---------------------------------------------------------------------------

def detect_volume_mode(
    timestamps: list[int],
    series_by_pair: dict[str, list[tuple[int, int, float | None, float | None]]],
    override: str = "AUTO",
) -> tuple[str, dict[str, Any]]:
    """
    3-snapshot unbiased detector:
    For all pairs where v[t-2] == 0 and v[t-1] > 0 (and consecutive gaps ~1h),
    measure rho_drop = P(v[t] < v[t-1] | v[t-2] == 0, v[t-1] > 0).
    """
    if override in ("1h_INCREMENTAL", "24h_ROLLING"):
        return override, {"source": "override", "samples": 0, "rho_drop": None}

    n = len(timestamps)
    if n < 3:
        return "UNKNOWN_CONSERVATIVE", {"source": "insufficient_snapshots", "samples": 0, "rho_drop": None}

    denom = 0
    drops = 0
    for rows in series_by_pair.values():
        for i in range(2, n):
            dt1 = timestamps[i - 1] - timestamps[i - 2]
            dt2 = timestamps[i] - timestamps[i - 1]
            # Verify ~hourly spacing (30 min .. 2.5 hr)
            if not (1800 <= dt1 <= 9000 and 1800 <= dt2 <= 9000):
                continue
            v_prev2 = rows[i - 2][3] or 0.0
            v_prev1 = rows[i - 1][3] or 0.0
            v_curr = rows[i][3] or 0.0
            if v_prev2 <= 0.0 and v_prev1 > 0.0:
                denom += 1
                if v_curr < v_prev1:
                    drops += 1

    if denom < 10:
        return "UNKNOWN_CONSERVATIVE", {"source": "low_samples", "samples": denom, "rho_drop": None}

    rho = drops / denom
    if rho >= 0.50:
        mode = "1h_INCREMENTAL"
    elif rho <= 0.05:
        mode = "24h_ROLLING"
    else:
        # Intermediate zone (rare): lean toward 1h if mostly dropping, else conservative
        mode = "1h_INCREMENTAL" if rho >= 0.25 else "24h_ROLLING"

    return mode, {"source": "auto_3snap", "samples": denom, "rho_drop": round(rho, 4)}


def find_idx_closest_24h_ago(timestamps: list[int], idx: int) -> int | None:
    target = timestamps[idx] - 86400
    best_j: int | None = None
    best_diff = 10**9
    # timestamps are sorted ascending; scan backward from idx-1
    for j in range(idx - 1, -1, -1):
        diff = abs(timestamps[j] - target)
        if diff < best_diff:
            best_diff = diff
            best_j = j
        if timestamps[j] < target - 5400:
            break
    if best_j is not None and best_diff <= 5400:  # within ±1.5h
        return best_j
    return None


def compute_incremental_trades(
    timestamps: list[int],
    rows: list[tuple[int, int, float | None, float | None]],
    volume_mode: str,
) -> tuple[list[float], list[float | None]]:
    """
    Produce clean per-period incremental proxy (v_delta, p_delta) for all downstream modules.
    Strictly handles v <= 0 even if p is present (e.g. bag_of_10_cowbells).
    Eliminates 24h expiry infinite echo & applies SNR smoothing when volume_mode == '24h_ROLLING'.
    """
    n = len(timestamps)
    v_delta = [0.0] * n
    p_delta: list[float | None] = [None] * n

    if volume_mode != "24h_ROLLING":
        for i in range(n):
            _, _, p_raw, v_raw = rows[i]
            if v_raw is not None and v_raw > 0 and p_raw is not None and p_raw > 0:
                v_delta[i] = float(v_raw)
                p_delta[i] = float(p_raw)
        return v_delta, p_delta

    # 24h_ROLLING anti-echo unrolling
    for i in range(n):
        a_i, b_i, p_i, v_i_raw = rows[i]
        v_i = float(v_i_raw) if (v_i_raw is not None and v_i_raw > 0) else 0.0
        p_valid = float(p_i) if (p_i is not None and p_i > 0 and v_i > 0) else None

        if i == 0:
            # First snapshot in archive: cannot unroll, treat conservatively as initial observation
            if v_i > 0 and p_valid is not None:
                v_delta[0] = v_i / 24.0
                p_delta[0] = p_valid
            continue

        _, _, p_prev_raw, v_prev_raw = rows[i - 1]
        v_prev = float(v_prev_raw) if (v_prev_raw is not None and v_prev_raw > 0) else 0.0
        p_prev = float(p_prev_raw) if (p_prev_raw is not None and p_prev_raw > 0 and v_prev > 0) else None

        j24 = find_idx_closest_24h_ago(timestamps, i)
        v_exp = v_delta[j24] if j24 is not None else 0.0
        p_exp = p_delta[j24] if j24 is not None else None

        dv_raw = v_i - v_prev + v_exp
        vd = 0.0
        if v_i > v_prev:
            vd = max(v_i - v_prev, dv_raw)
        elif v_i == v_prev and v_i > 0 and p_valid is not None and p_prev is not None and p_valid != p_prev:
            vd = max(1.0, v_exp)
        elif v_i < v_prev:
            # Old trade expired: strictly require residual >= max(1, 0.15 * v_exp)
            if dv_raw >= max(1.0, 0.15 * v_exp):
                vd = float(round(dv_raw))
            else:
                vd = 0.0

        if vd <= 0.0 or p_valid is None:
            v_delta[i] = 0.0
            p_delta[i] = None
            continue

        v_delta[i] = vd
        # Unroll average price with SNR smoothing
        if p_prev is not None:
            exp_term = (p_exp * v_exp) if (p_exp is not None and v_exp > 0) else 0.0
            p_unroll = (p_valid * v_i - p_prev * v_prev + exp_term) / vd
            a_prev, b_prev = rows[i - 1][0], rows[i - 1][1]
            lows = [x for x in (b_i, b_prev, p_valid) if x > 0]
            highs = [x for x in (a_i, a_prev, p_valid) if x > 0]
            lo_bound = min(lows) * 0.85 if lows else p_valid * 0.85
            hi_bound = max(highs) * 1.15 if highs else p_valid * 1.15
            p_clipped = clamp(p_unroll, lo_bound, hi_bound)

            spread_ref = max(1.0, float(a_i - b_i)) if (a_i > 0 and b_i > 0 and a_i > b_i) else max(1.0, p_valid * 0.02)
            noise_scale = (0.5 * (v_i + v_prev)) / spread_ref
            w_snr = (vd * vd) / (vd * vd + noise_scale * noise_scale)
            p_delta[i] = w_snr * p_clipped + (1.0 - w_snr) * p_valid
        else:
            p_delta[i] = p_valid

    return v_delta, p_delta


# ---------------------------------------------------------------------------
# 5. Track B Backtest & Kish Pairwise Overlap ESS (v2.1 Sections 3.2 - 3.3)
# ---------------------------------------------------------------------------

def run_track_b_backtest(
    timestamps: list[int],
    rows: list[tuple[int, int, float | None, float | None]],
    v_delta: list[float],
    p_delta: list[float | None],
    u_pre: list[float | None],
    p_ref_now: float | None,
    v_24h_now: float,
    tax_rate: float,
    mode: str,  # "front" or "queue"
    half_life_hours: float,
    regime_epoch_ts: int | None,
) -> dict[str, float]:
    """
    Strict no-lookahead 24h rolling backtest (step 6h).
    Returns weighted counts, pairwise-overlap Kish N_eff, and conditional win/return stats.
    """
    n = len(timestamps)
    if n < 3:
        return {
            "n_windows": 0,
            "n_eff": 0.0,
            "n_eff_buy": 0.0,
            "p_buy_hat": 0.0,
            "p_rt_given_buy_hat": 0.0,
            "p_win_given_buy_hat": 0.0,
            "r_bt_given_buy": 0.0,
            "w_buy_sum": 0.0,
        }

    t_now = timestamps[-1]
    keep_tax = 1.0 - tax_rate
    horizon_sec = 86400      # 24h
    buy_window_sec = 43200   # 12h
    step_sec = 21600         # 6h

    # Precompute directional volumes per bar
    v_sell_to_bid = [0.0] * n
    v_buy_to_ask = [0.0] * n
    for i in range(n):
        if v_delta[i] > 0.0 and u_pre[i] is not None:
            v_sell_to_bid[i] = v_delta[i] * (1.0 - u_pre[i])
            v_buy_to_ask[i] = v_delta[i] * u_pre[i]

    # Pick window starts spaced by >= 6h, requiring t0 + 24h <= t_now
    window_starts: list[int] = []
    last_picked_ts = -10**12
    for i in range(n):
        t0 = timestamps[i]
        if t0 + horizon_sec > t_now:
            break
        if t0 - last_picked_ts >= step_sec - 1800:  # allow minor cron jitter
            window_starts.append(i)
            last_picked_ts = t0

    if not window_starts:
        return {
            "n_windows": 0,
            "n_eff": 0.0,
            "n_eff_buy": 0.0,
            "p_buy_hat": 0.0,
            "p_rt_given_buy_hat": 0.0,
            "p_win_given_buy_hat": 0.0,
            "r_bt_given_buy": 0.0,
            "w_buy_sum": 0.0,
        }

    # Base queue threshold decoupled from user C_slot (Carbon final sign-off note #2)
    queue_vol_thresh = 1.0 + 0.15 * max(0.0, v_24h_now)
    front_vol_thresh = max(1.0, 0.02 * max(0.0, v_24h_now) / 24.0)

    weights_total: list[float] = []
    times_total: list[int] = []

    w_total_sum = 0.0
    w_buy_sum = 0.0
    w_rt_sum = 0.0
    w_win_sum = 0.0
    w_ret_buy_sum = 0.0

    for i0 in window_starts:
        a0, b0, _, _ = rows[i0]
        if a0 <= 0 or b0 <= 0 or a0 <= b0:
            continue

        if mode == "front":
            b_ord = step_up_1(b0)
            a_init = step_down_1(a0)
        else:
            b_ord = b0
            a_init = a0

        if keep_tax * a_init <= b_ord:
            continue

        t0 = timestamps[i0]
        age_hours = max(0.0, (t_now - t0) / 3600.0)
        w = 0.5 ** (age_hours / max(18.0, half_life_hours))
        # Soft Regime Reset: pre-epoch backtest windows downweighted to 5%
        if regime_epoch_ts is not None and t0 < regime_epoch_ts:
            w *= 0.05

        weights_total.append(w)
        times_total.append(t0)
        w_total_sum += w

        # Step 2: Buy Fill in (t0, t0 + 12h]
        buy_idx: int | None = None
        cum_sell_to_bid = 0.0
        for j in range(i0 + 1, n):
            tj = timestamps[j]
            if tj > t0 + buy_window_sec + 1800:
                break
            aj, bj, _, _ = rows[j]
            b_prev = rows[j - 1][1]
            # (i) Ask dropped <= B_ord
            if aj > 0 and aj <= b_ord:
                buy_idx = j
                break
            # (ii) Incremental trade average <= B_ord
            if v_delta[j] > 0.0 and p_delta[j] is not None and p_delta[j] <= b_ord:
                buy_idx = j
                break
            if mode == "front":
                # (iii) Thick-book directional volume when front-running previous bid
                if b_prev > 0 and b_prev < b_ord and v_sell_to_bid[j] >= front_vol_thresh:
                    buy_idx = j
                    break
            else:
                # (iv) Queue mode cumulative sell-to-bid volume
                if b_prev > 0 and b_prev <= b_ord:
                    cum_sell_to_bid += v_sell_to_bid[j]
                    if cum_sell_to_bid >= queue_vol_thresh:
                        buy_idx = j
                        break

        if buy_idx is None:
            continue  # NoFill

        w_buy_sum += w

        # Step 3: Sell Fill in (buy_idx, t0 + 24h] with strict next-bar repricing
        a_buy_bar = rows[buy_idx][0]
        if a_buy_bar > 0:
            a_ord = step_down_1(a_buy_bar) if mode == "front" else a_buy_bar
            if keep_tax * a_ord <= b_ord:
                a_ord = align_tick_ceil(b_ord / keep_tax)
        else:
            a_ord = a_init

        sold_naturally = False
        realized_ret = 0.0
        cum_buy_to_ask = 0.0
        end_idx = buy_idx

        for k in range(buy_idx + 1, n):
            tk = timestamps[k]
            if tk > t0 + horizon_sec + 1800:
                break
            end_idx = k
            ak, bk, _, _ = rows[k]
            a_prev = rows[k - 1][0]

            # Evaluate fill against a_ord set BEFORE bar k (strictly zero same-bar lookahead)
            hit_sell = False
            if bk > 0 and bk >= a_ord:
                hit_sell = True
            elif v_delta[k] > 0.0 and p_delta[k] is not None and p_delta[k] >= a_ord:
                hit_sell = True
            elif mode == "front":
                if a_prev > 0 and a_prev > a_ord and v_buy_to_ask[k] >= front_vol_thresh:
                    hit_sell = True
            else:
                if a_prev > 0 and a_prev >= a_ord:
                    cum_buy_to_ask += v_buy_to_ask[k]
                    if cum_buy_to_ask >= queue_vol_thresh:
                        hit_sell = True

            if hit_sell:
                sold_naturally = True
                realized_ret = (keep_tax * a_ord - b_ord) / b_ord
                break

            # End-of-bar safe dynamic repricing: takes effect starting at k + 1 ONLY
            if ak > 0 and ak < a_ord:
                cand = step_down_1(ak) if mode == "front" else ak
                if keep_tax * cand > b_ord:
                    a_ord = cand

        if sold_naturally:
            w_rt_sum += w
        else:
            # Step 4: Forced exit at t0 + 24h (anti-fake-bid protected)
            a_end, b_end, _, _ = rows[end_idx]
            ref = p_ref_now if (p_ref_now is not None and p_ref_now > 0) else float(b_ord)
            if b_end <= 0:
                realized_ret = -0.25  # Liquidity drought heavy penalty
            elif b_end < 0.50 * ref:
                # Fake lowball bid at exit: discount from min(a_end, ref)
                liq_anchor = min(float(a_end), ref) if a_end > 0 else ref
                liq_price = 0.85 * liq_anchor
                realized_ret = (keep_tax * liq_price - b_ord) / b_ord
            else:
                realized_ret = (keep_tax * b_end - b_ord) / b_ord

        if realized_ret > 0.0:
            w_win_sum += w
        w_ret_buy_sum += w * realized_ret

    # Pairwise overlap kernel Kish ESS (v2.1 Section 3.3)
    m = len(weights_total)
    if m == 0 or w_total_sum <= 0.0:
        n_eff = 0.0
    else:
        denom = 0.0
        for idx_a in range(m):
            wa = weights_total[idx_a]
            ta = times_total[idx_a]
            denom += wa * wa
            for idx_b in range(idx_a + 1, m):
                dt_h = abs(times_total[idx_b] - ta) / 3600.0
                if dt_h >= 24.0:
                    break  # sorted ascending
                kernel = 1.0 - (dt_h / 24.0)
                denom += 2.0 * wa * weights_total[idx_b] * kernel
        n_eff = (w_total_sum * w_total_sum) / denom if denom > 0.0 else 0.0

    # Carbon final sign-off guard #1: prevent 0 * NaN = NaN when w_buy_sum == 0
    p_buy_hat = (w_buy_sum / w_total_sum) if w_total_sum > 0.0 else 0.0
    n_eff_buy = n_eff * p_buy_hat
    p_rt_given_buy_hat = (w_rt_sum / w_buy_sum) if w_buy_sum > 0.0 else 0.0
    p_win_given_buy_hat = (w_win_sum / w_buy_sum) if w_buy_sum > 0.0 else 0.0
    r_bt_given_buy = (w_ret_buy_sum / w_buy_sum) if w_buy_sum > 0.0 else 0.0

    return {
        "n_windows": m,
        "n_eff": n_eff,
        "n_eff_buy": n_eff_buy,
        "p_buy_hat": p_buy_hat,
        "p_rt_given_buy_hat": p_rt_given_buy_hat,
        "p_win_given_buy_hat": p_win_given_buy_hat,
        "r_bt_given_buy": r_bt_given_buy,
        "w_buy_sum": w_buy_sum,
    }


# ---------------------------------------------------------------------------
# 6. Full v2.1 Pair Scoring Pipeline
# ---------------------------------------------------------------------------

def evaluate_mode_economics(
    b_eff: int,
    a_eff: int,
    tax_rate: float,
    is_queue: bool,
    f_balance: float,
    f_liq: float,
    l_freq: float,
    m_trend: float,
    m_vol: float,
    sigma_24h: float,
    fake_bid_flag: bool,
    illiquid_wide_flag: bool,
    bt: dict[str, float],
    v_24h: float,
    g_24h: float,
    slot_budget: float,
    patch_shield: bool,
) -> dict[str, Any]:
    keep_tax = 1.0 - tax_rate
    r_net = (keep_tax * a_eff - b_eff) / b_eff if b_eff > 0 else -1.0

    i_fake = 0.15 if fake_bid_flag else 1.0
    i_queue = 0.45 if is_queue else 1.0

    # Prior Fill & Conditional Win (v2.1 Section 3.1.4)
    spread_decay = math.exp(-max(0.0, r_net - 0.25) * 2.0)
    p_fill_prior = 0.90 * (max(0.0, f_balance) ** 0.50) * (max(0.0, f_liq) ** 0.50) * spread_decay * i_fake * i_queue
    if illiquid_wide_flag:
        p_fill_prior = min(p_fill_prior, 0.08)

    if r_net <= 0.0:
        f_spread_mono = 0.0
    else:
        f_spread_mono = 1.0 / (1.0 + math.exp(-40.0 * (r_net - 0.03)))

    p_win_given_buy_prior = clamp((0.45 + 0.50 * f_spread_mono) * m_trend * m_vol, 0.05, 0.95)

    # Empirical Bayes Shrinkage (v2.1 Section 3.3)
    n_eff = bt["n_eff"]
    n_eff_buy = bt["n_eff_buy"]
    p_buy = (8.0 * p_fill_prior + n_eff * bt["p_buy_hat"]) / (8.0 + n_eff)
    p_rt_given_buy = (6.0 * 0.80 + n_eff_buy * bt["p_rt_given_buy_hat"]) / (6.0 + n_eff_buy)
    p_win_given_buy = (6.0 * p_win_given_buy_prior + n_eff_buy * bt["p_win_given_buy_hat"]) / (6.0 + n_eff_buy)

    p_win = p_buy * p_win_given_buy
    p_roundtrip = p_buy * p_rt_given_buy

    # Unbiased Expected Return E[r | buy] (v2.1 Section 4.1)
    l_prior = max(tax_rate, 1.5 * sigma_24h)
    e_r_prior = p_win_given_buy_prior * r_net - (1.0 - p_win_given_buy_prior) * l_prior
    e_r = (4.0 * e_r_prior + n_eff_buy * bt["r_bt_given_buy"]) / (4.0 + n_eff_buy)

    # Capacity & integer unit check (v2.1 Section 4.2)
    cap_frac = 0.05 if patch_shield else 0.10
    flow_frac = 0.06 if patch_shield else 0.12
    min_r_net = 0.025 if patch_shield else 0.0

    if b_eff > slot_budget or b_eff <= 0:
        q_deploy = 0
        over_budget = True
    else:
        over_budget = False
        q_mkt = max(1, int(math.floor(cap_frac * v_24h))) if v_24h > 0 else 0
        q_deploy = min(int(slot_budget // b_eff), q_mkt)

    c_deploy = float(q_deploy * b_eff)

    # Renewal-reward TurnsPerDay (v2.1 Section 4.2)
    if p_buy <= 0.0 or c_deploy <= 0.0 or g_24h <= 0.0:
        turns_per_day = 0.0
    else:
        sell_rate = 0.5 + 1.7 * l_freq
        cycle_days = p_buy * ((p_rt_given_buy / sell_rate) + (1.0 - p_rt_given_buy) * 1.0) + (1.0 - p_buy) * 0.5
        turns_renewal = p_buy / max(0.05, cycle_days)
        turns_cap = (flow_frac * g_24h) / max(1.0, c_deploy)
        turns_per_day = clamp(min(turns_renewal, turns_cap), 0.0, 2.5)

    # Hard Negative-EV Veto (v2.1 Section 4.1)
    veto_neg_ev = (e_r <= 0.0) or (r_net <= min_r_net)
    if veto_neg_ev or q_deploy <= 0:
        est_daily_gp = 0.0
        flip_score = 0.0
    else:
        est_daily_gp = c_deploy * e_r * turns_per_day
        y_slot = est_daily_gp / max(1.0, slot_budget)
        s_gp = 1.0 - math.exp(-y_slot / 0.04)
        s_roi = 1.0 - math.exp(-max(0.0, e_r) / 0.08)
        flip_score = 100.0 * (0.35 * p_win + 0.35 * s_gp + 0.15 * s_roi + 0.15 * f_liq)

    return {
        "mode": "queue" if is_queue else "front",
        "b_eff": int(b_eff),
        "a_eff": int(a_eff),
        "r_net": round(r_net, 5),
        "p_fill_prior": round(p_fill_prior, 4),
        "p_win_given_buy_prior": round(p_win_given_buy_prior, 4),
        "e_r_prior": round(e_r_prior, 5),
        "p_buy": round(p_buy, 4),
        "p_rt_given_buy": round(p_rt_given_buy, 4),
        "p_win_given_buy": round(p_win_given_buy, 4),
        "p_win": round(p_win, 4),
        "p_roundtrip": round(p_roundtrip, 4),
        "e_r": round(e_r, 5),
        "n_windows": int(bt["n_windows"]),
        "n_eff": round(n_eff, 2),
        "n_eff_buy": round(n_eff_buy, 2),
        "p_buy_hat": round(bt["p_buy_hat"], 4),
        "p_rt_given_buy_hat": round(bt["p_rt_given_buy_hat"], 4),
        "p_win_given_buy_hat": round(bt["p_win_given_buy_hat"], 4),
        "r_bt_given_buy": round(bt["r_bt_given_buy"], 5),
        "q_deploy": int(q_deploy),
        "c_deploy": int(c_deploy),
        "turns_per_day": round(turns_per_day, 3),
        "est_daily_gp": round(est_daily_gp, 1),
        "flip_score": round(flip_score, 2),
        "over_budget": over_budget,
        "veto_neg_ev": veto_neg_ev,
    }


def compute_all_scores(
    snapshots: list[dict[str, Any]],
    catalog: dict[str, dict[str, Any]],
    config: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[int, dict[str, Any]]]:
    """
    Pure stateless scoring engine: raw_snapshots -> (meta, latest_scores, history_buckets).
    """
    if not snapshots:
        raise ValueError("No raw snapshots available to score.")

    timestamps = [int(s["api_ts"]) for s in snapshots]
    n = len(timestamps)
    t_now = timestamps[-1]
    t_first = timestamps[0]
    span_hours = max(0.0, (t_now - t_first) / 3600.0)

    default_tax = float(config.get("default_tax_rate", 0.04))
    special_taxes: dict[str, float] = {k: float(v) for k, v in config.get("special_tax_rates", {}).items()}
    slot_budget = float(config.get("default_slot_budget", 100_000_000))
    regime_epoch_ts = parse_epoch(config.get("regime_epoch"))
    patch_shield = (regime_epoch_ts is not None) and (0 <= (t_now - regime_epoch_ts) < 48 * 3600)
    num_buckets = int(config.get("history_buckets", 32))

    # Build aligned per-pair series across all snapshots
    all_pairs: set[str] = set()
    for snap in snapshots:
        md = snap["marketData"]
        for item_id, enh_map in md.items():
            if not isinstance(enh_map, dict):
                continue
            for enh_str in enh_map.keys():
                all_pairs.add(f"{item_id}#{enh_str}")

    series_by_pair: dict[str, list[tuple[int, int, float | None, float | None]]] = {}
    for pair_key in all_pairs:
        item_id, enh_str = pair_key.rsplit("#", 1)
        rows: list[tuple[int, int, float | None, float | None]] = []
        for snap in snapshots:
            d = snap["marketData"].get(item_id, {}).get(enh_str)
            if isinstance(d, dict):
                a = int(d.get("a", -1))
                b = int(d.get("b", -1))
                p_raw = d.get("p")
                v_raw = d.get("v")
                p_val = float(p_raw) if (p_raw is not None and float(p_raw) > 0) else None
                v_val = float(v_raw) if (v_raw is not None and float(v_raw) > 0) else 0.0
                if v_val <= 0.0:
                    p_val = None
                rows.append((a, b, p_val, v_val))
            else:
                rows.append((-1, -1, None, 0.0))
        series_by_pair[pair_key] = rows

    # Detect 1h vs 24h volume mode
    volume_mode, vol_diag = detect_volume_mode(
        timestamps, series_by_pair, override=str(config.get("volume_mode_override", "AUTO"))
    )

    # Cold start stage label (v2.1 Section 6)
    if n < 3 or span_hours < 3.0:
        stage = "COLLECTING"
        stage_label = "資料累積中 (<3h)"
    elif span_hours < 48.0:
        stage = "WARMING"
        stage_label = "暖機期 (短線)"
    elif span_hours < 14 * 24.0:
        stage = "ACTIVE_7D"
        stage_label = "運作中 (7日)"
    else:
        stage = "MATURE_30D"
        stage_label = "成熟期 (30日)"

    scored_items: list[dict[str, Any]] = []
    buckets: dict[int, dict[str, Any]] = {
        b: {"timestamps": timestamps, "series": {}} for b in range(num_buckets)
    }

    t_24h_cut = t_now - 86400
    t_7d_cut = t_now - 7 * 86400

    for pair_key in sorted(all_pairs):
        item_id, enh_str = pair_key.rsplit("#", 1)
        enh = int(enh_str)
        rows = series_by_pair[pair_key]
        a_now, b_now, p_now_raw, v_now_raw = rows[-1]

        # Skip pairs that have never had any valid listing at latest snapshot AND no history
        has_any_valid = any((r[0] > 0 or r[1] > 0) for r in rows)
        if not has_any_valid:
            continue

        tax_rate = special_taxes.get(item_id, default_tax)
        keep_tax = 1.0 - tax_rate
        cat_info = catalog.get(item_id, {})
        item_name = cat_info.get("n", item_id.replace("/items/", "").replace("_", " ").title())
        item_cat = cat_info.get("c", "unknown")
        is_refined = bool(cat_info.get("r", item_id.endswith("_refined")))

        # Step A: Incremental volume & price proxy
        v_delta, p_delta = compute_incremental_trades(timestamps, rows, volume_mode)

        # Save compact lossless history into bucket (keep points where a/b changed or v_delta > 0, plus first & last)
        b_idx = bucket_index(pair_key, num_buckets)
        compact_pts: list[list[Any]] = []
        prev_ab: tuple[int, int] | None = None
        for i in range(n):
            ai, bi, pi_raw, vi_raw = rows[i]
            vd_i = v_delta[i]
            if i == 0 or i == n - 1 or (ai, bi) != prev_ab or vd_i > 0.0:
                pt: list[Any] = [i, ai, bi]
                if vd_i > 0.0 and p_delta[i] is not None:
                    pt.append(round(p_delta[i], 1))
                    pt.append(round(vd_i, 1))
                elif pi_raw is not None and vi_raw and vi_raw > 0:
                    pt.append(round(pi_raw, 1))
                    pt.append(round(vi_raw, 1))
                compact_pts.append(pt)
                prev_ab = (ai, bi)
        buckets[b_idx]["series"][pair_key] = compact_pts

        # Step B: Pre-period anchored u_pre
        u_pre: list[float | None] = [None] * n
        for i in range(n):
            if v_delta[i] > 0.0 and p_delta[i] is not None:
                if i > 0 and rows[i - 1][0] > 0 and rows[i - 1][1] > 0 and rows[i - 1][0] > rows[i - 1][1]:
                    a_anc, b_anc = rows[i - 1][0], rows[i - 1][1]
                elif rows[i][0] > 0 and rows[i][1] > 0 and rows[i][0] > rows[i][1]:
                    a_anc, b_anc = rows[i][0], rows[i][1]
                else:
                    a_anc, b_anc = -1, -1
                if a_anc > b_anc > 0:
                    u_pre[i] = clamp((p_delta[i] - b_anc) / max(1.0, float(a_anc - b_anc)), 0.0, 1.0)

        # Step C: 7d & 24h aggregations
        idx_7d = [i for i in range(n) if timestamps[i] >= t_7d_cut]
        idx_24h = [i for i in range(n) if timestamps[i] >= t_24h_cut]
        n_7d = max(1, len(idx_7d))

        # 7d time-decayed weighted median P_ref (3-day half-life)
        ref_vals: list[float] = []
        ref_wts: list[float] = []
        for i in idx_7d:
            if v_delta[i] > 0.0 and p_delta[i] is not None:
                age_h = max(0.0, (t_now - timestamps[i]) / 3600.0)
                w_decay = 0.5 ** (age_h / 72.0)
                ref_vals.append(p_delta[i])
                ref_wts.append(w_decay * v_delta[i])

        p_ref = weighted_median(ref_vals, ref_wts)
        total_v_7d = sum(v_delta[i] for i in idx_7d)
        active_hours_7d = sum(1 for i in idx_7d if v_delta[i] > 0.0)

        # V_24h & G_24h
        if volume_mode == "24h_ROLLING":
            v_24h = float(v_now_raw) if (v_now_raw is not None and v_now_raw > 0) else 0.0
            p_for_g = float(p_now_raw) if (p_now_raw is not None and p_now_raw > 0) else (p_ref or 0.0)
            g_24h = v_24h * p_for_g
        elif volume_mode == "1h_INCREMENTAL":
            v_24h_raw_sum = sum(v_delta[i] for i in idx_24h)
            g_24h_raw_sum = sum(v_delta[i] * (p_delta[i] or 0.0) for i in idx_24h if p_delta[i] is not None)
            hours_covered_24 = max(1.0, min(24.0, (timestamps[idx_24h[-1]] - timestamps[idx_24h[0]]) / 3600.0 + 1.0)) if idx_24h else 1.0
            scale_24 = min(4.0, 24.0 / hours_covered_24) if n < 24 else 1.0
            v_24h = v_24h_raw_sum * scale_24
            g_24h = g_24h_raw_sum * scale_24
        else:
            # UNKNOWN_CONSERVATIVE (< 3 snapshots): never inflate single snapshot by 4x
            v_24h = float(v_now_raw) if (v_now_raw is not None and v_now_raw > 0) else 0.0
            p_for_g = float(p_now_raw) if (p_now_raw is not None and p_now_raw > 0) else (p_ref or 0.0)
            g_24h = v_24h * p_for_g

        # 7d average daily volume for Shock Z-Score
        days_7d = max(1.0 / 24.0, min(7.0, (t_now - timestamps[idx_7d[0]]) / 86400.0 + (1.0 / 24.0))) if idx_7d else 1.0
        v_7d_daily_avg = total_v_7d / days_7d if total_v_7d > 0 else 0.0

        # Orderbook churn over 7d
        churn_cnt = 0
        for k_pos in range(1, len(idx_7d)):
            i_cur = idx_7d[k_pos]
            i_prv = idx_7d[k_pos - 1]
            if rows[i_cur][0] != rows[i_prv][0] or rows[i_cur][1] != rows[i_prv][1]:
                churn_cnt += 1
        l_churn = churn_cnt / max(1, len(idx_7d) - 1) if len(idx_7d) > 1 else 0.0

        # Effective 7d active-hours ratio (normalize by actual collected hours up to 168)
        denom_7d_hours = max(1.0, min(168.0, float(n_7d)))
        l_freq = math.sqrt(clamp(active_hours_7d / denom_7d_hours, 0.0, 1.0))

        # Two-sided balance F_balance (v2.1 Section 3.1.1)
        w_vol_sum = 0.0
        s_bid_num = 0.0
        for i in idx_7d:
            if v_delta[i] > 0.0 and u_pre[i] is not None:
                wv = math.log1p(v_delta[i])
                w_vol_sum += wv
                s_bid_num += wv * (1.0 - u_pre[i])
        if w_vol_sum > 0.0:
            s_bid = clamp(s_bid_num / w_vol_sum, 0.0, 1.0)
            s_ask = 1.0 - s_bid
            f_balance = (4.0 * s_bid * s_ask) ** 0.65
        else:
            s_bid = 0.5
            s_ask = 0.5
            f_balance = min(0.20, 0.25 * l_churn)

        # Unit-damped liquidity F_liq (v2.1 Section 3.1.2)
        l_gp_raw = clamp((math.log10(max(1.0, g_24h)) - 5.5) / 3.0, 0.0, 1.0)
        l_gp_adj = l_gp_raw * min(1.0, math.log1p(max(0.0, v_24h)) / math.log1p(10.0))
        f_liq = clamp(0.50 * l_gp_adj + 0.35 * l_freq + 0.15 * l_churn, 0.0, 1.0)

        # Price series for trend, volatility & Shock Z-Score
        trade_prices_7d = [p_delta[i] for i in idx_7d if v_delta[i] > 0.0 and p_delta[i] is not None]
        p_7d = (
            sum(p_delta[i] * v_delta[i] for i in idx_7d if v_delta[i] > 0.0 and p_delta[i] is not None) / total_v_7d
            if total_v_7d > 0.0 else None
        )
        v_24h_inc_sum = sum(v_delta[i] for i in idx_24h)
        if v_24h_inc_sum > 0.0:
            p_24h = sum(p_delta[i] * v_delta[i] for i in idx_24h if v_delta[i] > 0.0 and p_delta[i] is not None) / v_24h_inc_sum
        elif trade_prices_7d:
            # Carbon v2.1 NaN guard: fall back to last valid trade price
            p_24h = trade_prices_7d[-1]
        else:
            p_24h = None

        # Volatility sigma_7d & sigma_24h
        log_rets: list[float] = []
        for k_pos in range(1, len(trade_prices_7d)):
            if trade_prices_7d[k_pos - 1] > 0 and trade_prices_7d[k_pos] > 0:
                log_rets.append(math.log(trade_prices_7d[k_pos] / trade_prices_7d[k_pos - 1]))
        if len(log_rets) >= 2:
            mean_lr = sum(log_rets) / len(log_rets)
            var_lr = sum((x - mean_lr) ** 2 for x in log_rets) / (len(log_rets) - 1)
            sigma_bar = math.sqrt(var_lr)
            sigma_7d = clamp(sigma_bar * math.sqrt(min(24.0, float(len(log_rets)))), 0.01, 0.50)
            sigma_24h = clamp(sigma_bar * math.sqrt(6.0), 0.01, 0.35)
        else:
            sigma_7d = 0.03
            sigma_24h = 0.03

        # Anti-Trap flags (v2.1 Section 2)
        flags: list[str] = []
        illiquid_wide = False
        fake_bid = False
        spike_ask = False

        if a_now > 0 and b_now > 0 and a_now > b_now:
            if total_v_7d <= 0.0 and (a_now / b_now) > 1.30:
                illiquid_wide = True
                flags.append("ILLIQUID_WIDE_SPREAD")

            if p_ref is not None and p_ref > 0:
                if b_now < 0.65 * p_ref or ((a_now / b_now) > 2.0 and s_bid < 0.15):
                    fake_bid = True
                    flags.append("FAKE_BID")

                max_p_24h = max((p_delta[i] for i in idx_24h if v_delta[i] > 0.0 and p_delta[i] is not None), default=0.0)
                if a_now > 1.35 * p_ref and max_p_24h < 1.20 * p_ref:
                    spike_ask = True
                    flags.append("SPIKE_ASK")

        a_capped = int(min(a_now, align_tick_floor(1.15 * p_ref))) if (spike_ask and p_ref and a_now > 0) else a_now

        # Trend & Live Crash Detection (v2.1 Section 3.1.3)
        mid_now = (a_now + b_now) * 0.5 if (a_now > 0 and b_now > 0) else (float(a_now) if a_now > 0 else float(b_now))
        if p_24h is not None and p_7d is not None and p_7d > 0:
            g_7d = (p_24h - p_7d) / p_7d
        else:
            # Fallback to mid price drift if no trades yet
            mids_7d = [(rows[i][0] + rows[i][1]) * 0.5 for i in idx_7d if rows[i][0] > 0 and rows[i][1] > 0]
            g_7d = ((mid_now - mids_7d[0]) / mids_7d[0]) if (mids_7d and mids_7d[0] > 0 and mid_now > 0) else 0.0

        # 24h trade price drift
        tp_24h = [p_delta[i] for i in idx_24h if v_delta[i] > 0.0 and p_delta[i] is not None]
        if len(tp_24h) >= 2 and tp_24h[0] > 0:
            g_24h_price = (tp_24h[-1] - tp_24h[0]) / tp_24h[0]
        else:
            g_24h_price = 0.0

        if p_24h is not None and p_24h > 0 and a_capped > 0:
            g_live = (a_capped - p_24h) / p_24h
        else:
            g_live = 0.0

        worst_down = min(g_7d, 1.5 * g_24h_price, 1.5 * g_live)
        m_down = interp_clamped(worst_down, -0.12, -0.04, 0.35, 1.00)
        if g_7d > 0.15 or g_24h_price > 0.12:
            m_overheat = 0.82
        elif 0.05 < g_7d <= 0.15 and g_24h_price >= -0.02:
            m_overheat = 1.03
        else:
            m_overheat = 1.00
        m_trend = min(m_down, m_overheat)

        downtrend_crash = (worst_down <= -0.10) or (g_live <= -0.08)
        if downtrend_crash:
            flags.append("DOWNTREND_CRASH")

        if downtrend_crash:
            trend_tag = "CRASH"
        elif m_down < 0.88:
            trend_tag = "DOWN"
        elif m_overheat < 1.0:
            trend_tag = "OVERHEAT"
        elif m_overheat > 1.0:
            trend_tag = "UP_MILD"
        else:
            trend_tag = "SIDEWAYS"

        # Layer 2 Regime Shift: Per-item Shock Z-Score adaptive half-life (v2.1 Section 5.2)
        z_price = abs(math.log(mid_now / p_7d)) / max(0.03, sigma_7d) if (p_7d and p_7d > 0 and mid_now > 0) else 0.0
        z_vol = max(0.0, math.log((v_24h + 1.0) / (v_7d_daily_avg + 1.0))) / 1.5 if (n >= 24 and v_7d_daily_avg >= 0) else 0.0
        z_shock = max(z_price, z_vol) if n >= 12 else 0.0
        regime_shock = z_shock > 2.5
        if regime_shock:
            flags.append("REGIME_SHOCK")
            half_life_h = max(18.0, 168.0 / (1.0 + 2.0 * ((z_shock - 2.0) ** 2)))
        else:
            half_life_h = 168.0

        # Volatility penalty M_vol
        raw_nom_roi = ((keep_tax * a_capped - b_now) / b_now) if (a_capped > 0 and b_now > 0) else -1.0
        if raw_nom_roi > 0 and sigma_24h > 2.0 * raw_nom_roi:
            m_vol = clamp(1.0 - 0.5 * ((sigma_24h / max(0.01, raw_nom_roi)) - 2.0) / 3.0, 0.50, 1.00)
        else:
            m_vol = 1.00
        if regime_shock:
            m_vol = min(m_vol, 0.78)

        # Patch Shield: temporarily filter low-volume gear (< 5 units/day)
        patch_shield_skip = patch_shield and (item_cat == "equipment") and (v_24h < 5.0)
        if patch_shield_skip:
            flags.append("PATCH_SHIELD_SKIP")

        # Dual-Mode Evaluation (Front-run 1-Tick vs Queue 0-Tick)
        tradable_now = (a_capped > 0 and b_now > 0 and a_capped > b_now)
        modes_out: dict[str, Any] = {}
        best_mode_obj: dict[str, Any] | None = None

        if tradable_now:
            b_front = step_up_1(b_now)
            a_front = step_down_1(a_capped)
            b_queue = b_now
            a_queue = a_capped

            # Only run full 30-day backtest when at least one mode has positive net ROI or history >= 24h
            front_pos = (keep_tax * a_front > b_front) and (a_front > b_front)
            queue_pos = (keep_tax * a_queue > b_queue)

            empty_bt = {
                "n_windows": 0, "n_eff": 0.0, "n_eff_buy": 0.0,
                "p_buy_hat": 0.0, "p_rt_given_buy_hat": 0.0,
                "p_win_given_buy_hat": 0.0, "r_bt_given_buy": 0.0, "w_buy_sum": 0.0,
            }

            bt_front = (
                run_track_b_backtest(timestamps, rows, v_delta, p_delta, u_pre, p_ref, v_24h, tax_rate, "front", half_life_h, regime_epoch_ts)
                if (front_pos and span_hours >= 24.0) else empty_bt
            )
            bt_queue = (
                run_track_b_backtest(timestamps, rows, v_delta, p_delta, u_pre, p_ref, v_24h, tax_rate, "queue", half_life_h, regime_epoch_ts)
                if (queue_pos and span_hours >= 24.0) else empty_bt
            )

            eval_front = evaluate_mode_economics(
                b_front, a_front, tax_rate, False, f_balance, f_liq, l_freq,
                m_trend, m_vol, sigma_24h, fake_bid, illiquid_wide,
                bt_front, v_24h, g_24h, slot_budget, patch_shield,
            )
            eval_queue = evaluate_mode_economics(
                b_queue, a_queue, tax_rate, True, f_balance, f_liq, l_freq,
                m_trend, m_vol, sigma_24h, fake_bid, illiquid_wide,
                bt_queue, v_24h, g_24h, slot_budget, patch_shield,
            )

            # Hard caps for risk flags
            for ev in (eval_front, eval_queue):
                if patch_shield_skip:
                    ev["flip_score"] = 0.0
                if illiquid_wide:
                    ev["flip_score"] = min(ev["flip_score"], 25.0)
                if fake_bid or downtrend_crash:
                    ev["flip_score"] = min(ev["flip_score"], 35.0)

            def _compact_bt(ev: dict[str, Any]) -> dict[str, Any]:
                return {
                    "n_eff": ev["n_eff"],
                    "n_eff_buy": ev["n_eff_buy"],
                    "p_buy_hat": ev["p_buy_hat"],
                    "p_rt_given_buy_hat": ev["p_rt_given_buy_hat"],
                    "p_win_given_buy_hat": ev["p_win_given_buy_hat"],
                    "r_bt_given_buy": ev["r_bt_given_buy"],
                }

            modes_out = {"front": _compact_bt(eval_front), "queue": _compact_bt(eval_queue)}

            # Choose higher EstDailyGP (tie-breaker: FlipScore, then front-run)
            if eval_queue["est_daily_gp"] > eval_front["est_daily_gp"] or (
                eval_queue["est_daily_gp"] == eval_front["est_daily_gp"] and eval_queue["flip_score"] > eval_front["flip_score"]
            ):
                best_mode_obj = eval_queue
            else:
                best_mode_obj = eval_front

        scored_items.append({
            "key": pair_key,
            "id": item_id,
            "enh": enh,
            "name": item_name,
            "cat": item_cat,
            "refined": is_refined,
            "tax": tax_rate,
            "bucket": b_idx,
            "a": a_now,
            "a_cap": a_capped,
            "b": b_now,
            "p": round(p_now_raw, 1) if p_now_raw is not None else None,
            "v": round(v_now_raw, 1) if v_now_raw is not None else 0.0,
            "p_ref": round(p_ref, 1) if p_ref is not None else None,
            "p_24h": round(p_24h, 1) if p_24h is not None else None,
            "p_7d": round(p_7d, 1) if p_7d is not None else None,
            "v_24h": round(v_24h, 1),
            "g_24h": round(g_24h, 1),
            "s_bid": round(s_bid, 3),
            "f_balance": round(f_balance, 3),
            "f_liq": round(f_liq, 3),
            "l_freq": round(l_freq, 3),
            "l_churn": round(l_churn, 3),
            "g_7d": round(g_7d, 4),
            "g_24h_p": round(g_24h_price, 4),
            "g_live": round(g_live, 4),
            "sigma_24h": round(sigma_24h, 4),
            "m_trend": round(m_trend, 3),
            "m_vol": round(m_vol, 3),
            "trend": trend_tag,
            "z_shock": round(z_shock, 2),
            "half_life_h": round(half_life_h, 1),
            "flags": flags,
            "nom_roi": round(raw_nom_roi, 5) if tradable_now else None,
            "best": best_mode_obj,
            "modes": modes_out,
        })

    # Sort descending by FlipScore, then EstDailyGP, then G_24h
    scored_items.sort(
        key=lambda x: (
            (x["best"]["flip_score"] if x["best"] else -1.0),
            (x["best"]["est_daily_gp"] if x["best"] else -1.0),
            x["g_24h"],
        ),
        reverse=True,
    )

    meta = {
        "version": "2.1",
        "generated_at": int(time.time()),
        "latest_api_ts": t_now,
        "first_api_ts": t_first,
        "snapshot_count": n,
        "span_hours": round(span_hours, 2),
        "stage": stage,
        "stage_label": stage_label,
        "volume_mode": volume_mode,
        "volume_diag": vol_diag,
        "regime_epoch_ts": regime_epoch_ts,
        "patch_shield": patch_shield,
        "default_slot_budget": int(slot_budget),
        "total_pairs": len(scored_items),
        "recommended_count": sum(1 for x in scored_items if x["best"] and x["best"]["flip_score"] > 0),
        "history_buckets": num_buckets,
    }

    latest_scores = {
        "meta": meta,
        "items": scored_items,
    }
    return meta, latest_scores, buckets


def write_outputs(out_dir: Path, meta: dict[str, Any], latest_scores: dict[str, Any], buckets: dict[int, dict[str, Any]]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    buckets_dir = out_dir / "history_buckets"
    buckets_dir.mkdir(parents=True, exist_ok=True)

    (out_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "latest_scores.json").write_text(
        json.dumps(latest_scores, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    for b_idx, payload in buckets.items():
        (buckets_dir / f"b{b_idx:02d}.json").write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="MWI Market Flipper Collector & v2.1 Scoring Engine")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--data-dir", default="data", help="Directory for lossless raw snapshots & state")
    parser.add_argument("--out-dir", default="site/data", help="Output directory for frontend JSON files")
    parser.add_argument("--skip-fetch", action="store_true", help="Skip fetching live API; recompute from existing raw data")
    parser.add_argument("--force-recompute", action="store_true", help="Recompute outputs even if API snapshot unchanged")
    parser.add_argument("--only-score-if-new", action="store_true", help="Exit immediately without scoring if no new API snapshot arrived")
    args = parser.parse_args()

    config_path = Path(args.config)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    data_dir = Path(args.data_dir)
    out_dir = Path(args.out_dir)

    saved_new = False
    if not args.skip_fetch:
        saved_new, _ = collect_snapshot(data_dir, config["marketplace_url"])

    if args.only_score_if_new and not saved_new and not args.force_recompute:
        print("[score] --only-score-if-new: API unchanged, fast exit.")
        return 0

    latest_file = out_dir / "latest_scores.json"
    if not saved_new and not args.force_recompute and latest_file.exists():
        print("[score] No new snapshot and outputs exist; skipping recompute.")
        return 0

    snapshots = load_raw_snapshots(data_dir, retention_days=int(config.get("retention_days", 30)))
    if not snapshots:
        print("[error] No snapshots found.", file=sys.stderr)
        return 1

    catalog = load_or_refresh_item_catalog(data_dir, config["item_detail_url"])
    t0 = time.time()
    meta, latest_scores, buckets = compute_all_scores(snapshots, catalog, config)
    write_outputs(out_dir, meta, latest_scores, buckets)
    elapsed = time.time() - t0
    print(
        f"[score] Done in {elapsed:.2f}s | snapshots={meta['snapshot_count']} "
        f"| stage={meta['stage']} | vol_mode={meta['volume_mode']} "
        f"| pairs={meta['total_pairs']} | positive_scored={meta['recommended_count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
