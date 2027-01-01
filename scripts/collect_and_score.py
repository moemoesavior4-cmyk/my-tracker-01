#!/usr/bin/env python3
"""
MWI Market Flipper — Lossless Collector & v2.3 Quantitative Scoring Engine.
Zero external dependencies (Python 3.10+ standard library only).

Upgraded to v2.3:
- est_daily_gp uses risk-adjusted e_r (instead of optimistic kappa * r_net) to avoid REGIME_SHOCK traps
- Immutable hourly raw storage (data/raw/YYYY-MM-DD/HH_<ts>.json.gz) + auto retention pruning (12x smaller git history, backward-compatible with legacy daily .jsonl.gz)
- Split outputs: latest_scores_0.json (+0 fast path) + latest_scores_enh.json (+1..+20 lazy load) + latest_scores.json (compat)
- Lagging marketValues fallback to vwap24 in price-conditional flow when ±10% band is OFF and |vwap24/mv - 1| > 15%
- Configurable veto_if_band_returns (default False while band OFF: emits BAND_RETURN_RISK warning instead of hard hiding) + BAND_CLAMPED tag when band ON
- min_profitable_sell() guarantees net_sale(a) > b (fixes 0-GP per-unit floor-tax trap)
- Exports turns_per_day / q_deploy in modes + Transmute recipe drops for live client recomputation
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# 1. Exact MWI Discrete Tick Ladder (+0: 1x, +1..+20: 5x) & Per-Unit Tax
# ---------------------------------------------------------------------------

def _base_step(p: int) -> int:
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


def get_mwi_step_up(p: int, enh: int = 0) -> int:
    p = int(p)
    if enh <= 0:
        return _base_step(p)
    if p < 100:
        return 1
    if p < 200:
        return 2
    if p < 400:
        return 5
    if p < 800:
        return 10
    if p < 1000:
        return 20
    return 5 * _base_step(p)


def step_up_1(p: int, enh: int = 0) -> int:
    p = max(1, int(p))
    s = get_mwi_step_up(p, enh)
    return (p // s + 1) * s


def step_down_1(p: int, enh: int = 0) -> int:
    q = int(p) - 1
    if q < 1:
        return 1
    s = get_mwi_step_up(q, enh)
    return max(1, (q // s) * s)


def align_tick_floor(x: float, enh: int = 0) -> int:
    v = int(math.floor(x))
    if v <= 1:
        return 1
    s = get_mwi_step_up(v, enh)
    return max(1, (v // s) * s)


def align_tick_ceil(x: float, enh: int = 0) -> int:
    v = align_tick_floor(x, enh)
    return v if v >= x else step_up_1(v, enh)


def net_sale(a: int, tax_rate: float) -> int:
    """MWI floors market tax per unit."""
    return math.floor(a * (1.0 - tax_rate) + 1e-9)


def min_profitable_sell(b: int, tax_rate: float, enh: int = 0) -> int:
    """Lowest legal tick `a` where net_sale(a, tax_rate) > b (strictly positive profit after integer floor tax)."""
    b = max(1, int(b))
    a = align_tick_ceil(b / (1.0 - tax_rate), enh)
    while net_sale(a, tax_rate) <= b:
        a = step_up_1(a, enh)
    return a


def front_share(tau_h: float, login_h: float) -> float:
    """Fraction of time an order remains at top of book under exponential undercut rate 1/tau_h."""
    tau_h = max(0.05, float(tau_h))
    login_h = max(0.05, float(login_h))
    x = login_h / tau_h
    return (1.0 - math.exp(-x)) / x


def band_limits(value: float, band: float, enh: int = 0, vendor: int = 0) -> tuple[int, int]:
    """MWI tradable price band [lo, hi] around official hourly market value."""
    hi = align_tick_ceil(value * (1.0 + band), enh)
    lo = align_tick_floor(value / (1.0 + band), enh)
    return max(int(vendor), step_down_1(lo, enh)), step_up_1(hi, enh)


# ---------------------------------------------------------------------------
# 2. Utilities & Regime Schedule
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


class Regimes:
    """band_schedule: [{"from": iso|unix, "band": 0.10 | null}, ...]; regime_epoch: hard cut."""

    def __init__(self, schedule: list[dict[str, Any]] | None, epoch: int | None):
        parsed = []
        for x in (schedule or []):
            t0 = parse_epoch(x.get("from"))
            if t0 is not None:
                b = x.get("band")
                parsed.append((t0, float(b) if b is not None else None))
        self.seg = sorted(parsed, key=lambda t: t[0])
        self.epoch = epoch or 0

    def at(self, ts: int) -> tuple[int, float | None]:
        cur: tuple[int, float | None] = (0, None) if not self.seg else (0, self.seg[0][1])
        for t0, b in self.seg:
            if ts >= t0:
                cur = (t0, b)
        return cur

    def same(self, t0: int, t1: int, now: int) -> bool:
        """True iff [t0, t1] is after regime_epoch, crosses no band switch, and matches today's band state."""
        a, b = self.at(t0), self.at(t1)
        return t0 >= self.epoch and a == b and b[1] == self.at(now)[1]


def build_flow_curve_and_query(
    ts: list[int],
    rows: list[tuple[int, int, float | None, float | None]],
    v_delta: list[float],
    u_pre: list[float | None],
    fair_fn,
    ok: list[bool],
    window: int = 48,
) -> tuple[list[list[float]], list[list[float]], int]:
    """
    Aggregate price-conditional directional flow over the last `window` same-state bars
    (strictly excluding first bar after any >90m gap).
    Returns compact sorted curves (ask_pts, bid_pts, hours) where each entry is [ratio, hourly_units]
    rounded onto 0.005 ratio bins so the frontend can evaluate exact price-conditional flow live!
    """
    ask_bins: dict[float, float] = {}
    bid_bins: dict[float, float] = {}
    hours = 0
    for k in range(len(ts) - 1, 0, -1):
        if not ok[k] or ts[k] - ts[k - 1] > 5400:
            continue
        if hours >= window:
            break
        hours += 1
        a0, b0 = rows[k - 1][0], rows[k - 1][1]
        if u_pre[k] is None or a0 <= 0 or b0 <= 0 or v_delta[k] <= 0.0:
            continue
        f0, _ = fair_fn(k - 1)
        if not f0 or f0 <= 0:
            continue
        ra = round((a0 / f0) * 200.0) / 200.0
        rb = round((b0 / f0) * 200.0) / 200.0
        va = v_delta[k] * u_pre[k]
        vb = v_delta[k] * (1.0 - u_pre[k])
        if va > 0.0:
            ask_bins[ra] = ask_bins.get(ra, 0.0) + va
        if vb > 0.0:
            bid_bins[rb] = bid_bins.get(rb, 0.0) + vb

    if hours == 0:
        return [], [], 0

    ask_pts = [[r, round(val / hours, 3)] for r, val in sorted(ask_bins.items())]
    bid_pts = [[r, round(val / hours, 3)] for r, val in sorted(bid_bins.items())]
    return ask_pts, bid_pts, hours


def price_conditional_flow(
    ts: list[int],
    rows: list[tuple[int, int, float | None, float | None]],
    v_delta: list[float],
    u_pre: list[float | None],
    fair_fn,
    a_eff: int,
    b_eff: int,
    ok: list[bool],
    window: int = 48,
    eps: float = 0.02,
) -> tuple[float, float, int]:
    la = lb = 0.0
    hours = 0
    for k in range(len(ts) - 1, 0, -1):
        if not ok[k] or ts[k] - ts[k - 1] > 5400:
            continue
        if hours >= window:
            break
        hours += 1
        a0, b0 = rows[k - 1][0], rows[k - 1][1]
        if u_pre[k] is None or a0 <= 0 or b0 <= 0:
            continue
        f0, f1 = fair_fn(k - 1)
        if not f0 or not f1:
            continue
        if a0 / f0 >= (1.0 - eps) * (a_eff / f1):
            la += v_delta[k] * u_pre[k]
        if b0 / f0 <= (1.0 + eps) * (b_eff / f1):
            lb += v_delta[k] * (1.0 - u_pre[k])
    return (la / hours, lb / hours, hours) if hours else (0.0, 0.0, 0)


# ---------------------------------------------------------------------------
# 3. Network Fetchers (ETag + Lossless Raw Storage with market_values.json)
# ---------------------------------------------------------------------------

def fetch_json_with_etag(url: str, etag: str | None = None, timeout: int = 25) -> tuple[int, dict[str, Any] | None, str | None]:
    headers = {
        "User-Agent": "MWI-Market-Flipper/2.3 (+https://github.com)",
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
            items = cached.get("items", {})
            sample_val = next(iter(items.values()), {}) if items else {}
            if (
                now - int(cached.get("fetched_at", 0)) < 86400 * 3
                and int(cached.get("schema", 0)) >= 2
                and items
                and "sp" in sample_val
            ):
                return items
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
                entry: dict[str, Any] = {
                    "n": detail.get("name", hrid.replace("/items/", "").replace("_", " ").title()),
                    "c": cat.replace("/item_categories/", ""),
                    "r": bool(hrid.endswith("_refined")),
                    "sp": int(detail.get("sellPrice", 0) or 0),
                }
                ad = detail.get("alchemyDetail")
                if isinstance(ad, dict):
                    sr = float(ad.get("transmuteSuccessRate") or 0.0)
                    dt_raw = ad.get("transmuteDropTable") or []
                    if sr > 0.0 and isinstance(dt_raw, list) and dt_raw:
                        dt_compact = []
                        for r in dt_raw:
                            if not isinstance(r, dict) or not r.get("itemHrid"):
                                continue
                            dr = float(r.get("dropRate") or 0.0)
                            if dr <= 0.0:
                                continue
                            cnt = 0.5 * (float(r.get("minCount", 1)) + float(r.get("maxCount", 1)))
                            dt_compact.append([r["itemHrid"], round(dr, 6), round(cnt, 4)])
                        if dt_compact:
                            entry["tm"] = [round(sr, 4), dt_compact]
                compact[hrid] = entry
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps({"schema": 2, "fetched_at": now, "items": compact}, ensure_ascii=False, separators=(",", ":")),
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


def prune_old_raw_snapshots(data_dir: Path, latest_api_ts: int, retention_days: int = 30) -> int:
    """Remove raw snapshot files/folders strictly older than (retention_days + 5) days to keep git data branch lean."""
    raw_dir = data_dir / "raw"
    if not raw_dir.exists() or latest_api_ts <= 0:
        return 0
    keep_days = max(7, int(retention_days) + 5)
    cutoff_day = datetime.fromtimestamp(latest_api_ts - keep_days * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
    removed = 0
    for entry in raw_dir.iterdir():
        name = entry.name
        day_prefix = name[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_prefix):
            continue
        if day_prefix < cutoff_day:
            try:
                if entry.is_dir() and name == day_prefix:
                    shutil.rmtree(entry)
                    removed += 1
                elif entry.is_file() and name == f"{day_prefix}.jsonl.gz":
                    entry.unlink()
                    removed += 1
            except Exception as exc:
                print(f"[warn] Failed to prune {entry}: {exc}", file=sys.stderr)
    return removed


def collect_snapshot(
    data_dir: Path,
    marketplace_url: str,
    market_values_url: str | None = None,
    retention_days: int = 30,
) -> tuple[bool, int | None]:
    """
    Fetch marketplace.json (with ETag) + market_values.json, deduplicate by official api_ts,
    and write an immutable hourly gzip file data/raw/YYYY-MM-DD/HH_<api_ts>.json.gz
    (eliminating 24x daily gzip rewrites in git history).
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

    # Fetch official hourly market_values.json; never lose marketplace snapshot if this fails
    mv_url = market_values_url or marketplace_url.replace("marketplace.json", "market_values.json")
    values = None
    values_version = None
    try:
        _, vp, _ = fetch_json_with_etag(mv_url)
        if isinstance(vp, dict):
            values = vp.get("marketItemValues")
            values_version = vp.get("marketValuesVersion")
    except Exception as exc:
        print(f"[warn] market_values.json failed: {exc}", file=sys.stderr)

    fetched_at = int(time.time())
    dt_utc = datetime.fromtimestamp(api_ts, tz=timezone.utc)
    day_str = dt_utc.strftime("%Y-%m-%d")
    hh_str = dt_utc.strftime("%H")
    day_dir = data_dir / "raw" / day_str
    day_dir.mkdir(parents=True, exist_ok=True)
    snap_file = day_dir / f"{hh_str}_{api_ts}.json.gz"

    record = {
        "api_ts": api_ts,
        "fetched_at": fetched_at,
        "marketData": market_data,
        "marketValues": values,
        "marketValuesVersion": values_version,
    }
    raw_bytes = (json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")

    tmp_file = snap_file.with_suffix(".gz.tmp")
    with gzip.open(tmp_file, "wb", compresslevel=6) as f:
        f.write(raw_bytes)
    tmp_file.replace(snap_file)

    pruned = prune_old_raw_snapshots(data_dir, api_ts, retention_days=retention_days)

    state.update({
        "last_api_ts": api_ts,
        "last_etag": new_etag,
        "last_fetched_at": fetched_at,
        "last_values_version": values_version,
    })
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    prune_note = f", pruned={pruned}" if pruned else ""
    print(f"[collect] Saved api_ts={api_ts} (values={'OK' if values else 'NONE'}) to {day_str}/{snap_file.name}{prune_note}")
    return True, api_ts


def load_raw_snapshots(data_dir: Path, retention_days: int = 30) -> list[dict[str, Any]]:
    """Load both legacy daily data/raw/YYYY-MM-DD.jsonl.gz and immutable hourly data/raw/YYYY-MM-DD/*.json.gz."""
    raw_dir = data_dir / "raw"
    if not raw_dir.exists():
        return []

    files_by_day: dict[str, list[Path]] = {}
    for fp in sorted(raw_dir.glob("*.jsonl.gz")):
        day_key = fp.name[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_key):
            files_by_day.setdefault(day_key, []).append(fp)
    for d in sorted(raw_dir.iterdir()):
        if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name):
            hourly = sorted(d.glob("*.json.gz"))
            if hourly:
                files_by_day.setdefault(d.name, []).extend(hourly)

    day_keys = sorted(files_by_day.keys())
    if len(day_keys) > retention_days + 2:
        day_keys = day_keys[-(retention_days + 2):]

    by_ts: dict[int, dict[str, Any]] = {}
    for dk in day_keys:
        for fp in files_by_day[dk]:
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
                            by_ts[ts] = {
                                "api_ts": ts,
                                "marketData": md,
                                "marketValues": obj.get("marketValues"),
                            }
            except Exception as exc:
                print(f"[warn] Error reading {fp}: {exc}", file=sys.stderr)

    ordered = [by_ts[k] for k in sorted(by_ts.keys())]
    if not ordered:
        return []
    latest_ts = ordered[-1]["api_ts"]
    cutoff = latest_ts - (retention_days + 1) * 86400
    return [s for s in ordered if s["api_ts"] >= cutoff]


# ---------------------------------------------------------------------------
# 4. Volume Mode Detection & Incremental Trade Extraction
# ---------------------------------------------------------------------------

def detect_volume_mode(
    timestamps: list[int],
    series_by_pair: dict[str, list[tuple[int, int, float | None, float | None]]],
    override: str = "AUTO",
) -> tuple[str, dict[str, Any]]:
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
        mode = "1h_INCREMENTAL" if rho >= 0.25 else "24h_ROLLING"

    return mode, {"source": "auto_3snap", "samples": denom, "rho_drop": round(rho, 4)}


def find_idx_closest_24h_ago(timestamps: list[int], idx: int) -> int | None:
    target = timestamps[idx] - 86400
    best_j: int | None = None
    best_diff = 10**9
    for j in range(idx - 1, -1, -1):
        diff = abs(timestamps[j] - target)
        if diff < best_diff:
            best_diff = diff
            best_j = j
        if timestamps[j] < target - 5400:
            break
    if best_j is not None and best_diff <= 5400:
        return best_j
    return None


def compute_incremental_trades(
    timestamps: list[int],
    rows: list[tuple[int, int, float | None, float | None]],
    volume_mode: str,
) -> tuple[list[float], list[float | None]]:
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

    for i in range(n):
        a_i, b_i, p_i, v_i_raw = rows[i]
        v_i = float(v_i_raw) if (v_i_raw is not None and v_i_raw > 0) else 0.0
        p_valid = float(p_i) if (p_i is not None and p_i > 0 and v_i > 0) else None
        if i == 0:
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
        elif v_i < v_prev and dv_raw >= max(1.0, 0.15 * v_exp):
            vd = float(round(dv_raw))

        if vd <= 0.0 or p_valid is None:
            continue

        v_delta[i] = vd
        if p_prev is not None:
            exp_term = (p_exp * v_exp) if (p_exp is not None and v_exp > 0) else 0.0
            p_unroll = (p_valid * v_i - p_prev * v_prev + exp_term) / vd
            a_prev, b_prev = rows[i - 1][0], rows[i - 1][1]
            lows = [x for x in (b_i, b_prev, p_valid) if x > 0]
            highs = [x for x in (a_i, a_prev, p_valid) if x > 0]
            lo_bound = min(lows) * 0.85 if lows else p_valid * 0.85
            hi_bound = max(highs) * 1.15 if highs else p_valid * 1.15
            p_clipped = clamp(p_unroll, lo_bound, hi_bound)
            spread_ref = max(1.0, float(a_i - b_i)) if (a_i > b_i > 0) else max(1.0, p_valid * 0.02)
            noise_scale = (0.5 * (v_i + v_prev)) / spread_ref
            w_snr = (vd * vd) / (vd * vd + noise_scale * noise_scale)
            p_delta[i] = w_snr * p_clipped + (1.0 - w_snr) * p_valid
        else:
            p_delta[i] = p_valid

    return v_delta, p_delta


# ---------------------------------------------------------------------------
# 5. Track B v2.2 — Quantity-Accumulating Zero-Lookahead Backtest
# ---------------------------------------------------------------------------

EMPTY_BT: dict[str, Any] = {
    "n_windows": 0,
    "n_eff": 0.0,
    "n_eff_buy": 0.0,
    "p_buy_hat": 0.0,
    "p_rt_given_buy_hat": 0.0,
    "p_win_given_buy_hat": 0.0,
    "r_bt_given_buy": 0.0,
    "w_buy_sum": 0.0,
    "kappa_hat": 0.70,
    "r_fail_hat": None,
}


def run_track_b_backtest(
    timestamps: list[int],
    rows: list[tuple[int, int, float | None, float | None]],
    v_delta: list[float],
    p_delta: list[float | None],
    u_pre: list[float | None],
    vwap24: list[float | None],
    tax_rate: float,
    mode: str,
    half_life_hours: float,
    regimes: Regimes,
    ok: list[bool],
    phi_eff: float,
    slot_budget: float,
    enh: int,
) -> dict[str, Any]:
    """
    Zero-lookahead 24h backtest (step 7h to rotate across all clock hours):
    - Drops any window crossing regime_epoch or band_schedule switches
    - Accumulates partial fill quantities against Q0 computed strictly at t0
    - Outputs dimensionless kappa_hat (fraction of initial r0 realized) and r_fail_hat
    """
    n = len(timestamps)
    if n < 8:
        return dict(EMPTY_BT)

    t_now = timestamps[-1]
    buy_h, hor, step = 43200, 86400, 7 * 3600
    v_sb = [0.0] * n
    v_ba = [0.0] * n
    cum = [0.0] * (n + 1)
    cnt = [0] * (n + 1)
    for i in range(n):
        cum[i + 1] = cum[i] + (v_delta[i] if ok[i] else 0.0)
        cnt[i + 1] = cnt[i] + (1 if ok[i] else 0)
        if v_delta[i] > 0.0 and u_pre[i] is not None:
            v_sb[i] = v_delta[i] * (1.0 - u_pre[i])
            v_ba[i] = v_delta[i] * u_pre[i]

    wts: list[float] = []
    tms: list[int] = []
    w_sum = w_buy = w_rt = k_sum = f_sum = 0.0
    last = -10**12
    lo_i = 0

    for i0 in range(n):
        t0 = timestamps[i0]
        if t0 + hor > t_now:
            break
        if t0 - last < step - 1800:
            continue
        if not regimes.same(t0, t0 + hor, t_now):
            continue
        last = t0

        while timestamps[lo_i] <= t0 - 86400:
            lo_i += 1
        bars = cnt[i0 + 1] - cnt[lo_i]
        if bars < 6:
            continue
        v24 = (cum[i0 + 1] - cum[lo_i]) * min(4.0, 24.0 / bars)
        a0, b0 = rows[i0][0], rows[i0][1]
        if not (a0 > b0 > 0):
            continue

        front = (mode == "front")
        b_ord = step_up_1(b0, enh) if front else b0
        a_init = step_down_1(a0, enh) if front else a0
        if net_sale(a_init, tax_rate) <= b_ord or b_ord > slot_budget:
            continue

        r0 = (net_sale(a_init, tax_rate) - b_ord) / b_ord
        q0 = min(int(slot_budget // b_ord), max(1, math.floor(0.10 * v24)))
        if q0 <= 0:
            continue

        w = 0.5 ** (max(0.0, (t_now - t0) / 3600.0) / max(18.0, half_life_hours))
        wts.append(w)
        tms.append(t0)
        w_sum += w

        # Buy phase: accumulate partial fills up to q0 within 12h
        got, bi = 0.0, None
        for j in range(i0 + 1, n):
            if timestamps[j] > t0 + buy_h + 1800:
                break
            aj, bp = rows[j][0], rows[j - 1][1]
            if 0 < aj <= b_ord:
                got = float(q0)
            elif v_delta[j] > 0.0 and p_delta[j] is not None and p_delta[j] <= b_ord:
                got += phi_eff * v_delta[j]
            elif 0 < bp <= b_ord:
                got += phi_eff * v_sb[j]
            bi = j
            if got >= q0:
                got = float(q0)
                break

        if bi is None or got < max(1.0, 0.05 * q0):
            continue

        f_fill = got / q0
        w_buy += w * f_fill

        # Sell phase: next-bar safe repricing + quantity accumulation up to got
        a_buy_bar = rows[bi][0]
        if a_buy_bar > 0:
            a_ord = step_down_1(a_buy_bar, enh) if front else a_buy_bar
            if net_sale(a_ord, tax_rate) <= b_ord:
                a_ord = min_profitable_sell(b_ord, tax_rate, enh)
        else:
            a_ord = a_init

        left, cash, end_idx = got, 0.0, bi
        for k in range(bi + 1, n):
            if timestamps[k] > t0 + hor + 1800:
                break
            end_idx = k
            ak, bk, ap = rows[k][0], rows[k][1], rows[k - 1][0]
            out = 0.0
            if bk >= a_ord:
                out = left
            elif v_delta[k] > 0.0 and p_delta[k] is not None and p_delta[k] >= a_ord:
                out = phi_eff * v_delta[k]
            elif ap >= a_ord:
                out = phi_eff * v_ba[k]
            out = min(left, out)
            left -= out
            cash += out * ((net_sale(a_ord, tax_rate) - b_ord) / b_ord)
            if left <= 1e-9:
                break
            # End-of-bar safe dynamic repricing (applies starting k + 1 ONLY)
            if 0 < ak < a_ord:
                cand = step_down_1(ak, enh) if front else ak
                if net_sale(cand, tax_rate) > b_ord:
                    a_ord = cand

        g_sold = 1.0 - (left / got)
        w_rt += w * f_fill * g_sold
        if g_sold > 0.0:
            avg_realized = cash / (got * g_sold)
            k_sum += w * f_fill * g_sold * clamp(avg_realized / r0, 0.0, 1.0)
        if g_sold < 1.0:
            a_e, b_e = rows[end_idx][0], rows[end_idx][1]
            ref_t0 = vwap24[i0] or float(b_ord)
            if b_e <= 0:
                rf = -0.25
            elif b_e < 0.50 * ref_t0:
                liq_anchor = min(float(a_e), ref_t0) if a_e > 0 else ref_t0
                rf = ((1.0 - tax_rate) * 0.85 * liq_anchor - b_ord) / b_ord
            else:
                rf = ((1.0 - tax_rate) * b_e - b_ord) / b_ord
            f_sum += w * f_fill * (1.0 - g_sold) * rf

    m = len(wts)
    if m == 0 or w_sum <= 0.0:
        return dict(EMPTY_BT)

    den = 0.0
    for x in range(m):
        den += wts[x] * wts[x]
        for y in range(x + 1, m):
            dt_h = (tms[y] - tms[x]) / 3600.0
            if dt_h >= 24.0:
                break
            den += 2.0 * wts[x] * wts[y] * (1.0 - dt_h / 24.0)

    n_eff = (w_sum * w_sum) / den if den > 0.0 else 0.0
    pb = w_buy / w_sum
    prt = (w_rt / w_buy) if w_buy > 0.0 else 0.0
    return {
        "n_windows": m,
        "n_eff": n_eff,
        "n_eff_buy": n_eff * pb,
        "p_buy_hat": pb,
        "p_rt_given_buy_hat": prt,
        "p_win_given_buy_hat": prt,
        "r_bt_given_buy": 0.0,
        "w_buy_sum": w_buy,
        "kappa_hat": (k_sum / w_rt) if w_rt > 0.0 else 0.70,
        "r_fail_hat": (f_sum / (w_buy - w_rt)) if (w_buy - w_rt) > 1e-9 else None,
    }


# ---------------------------------------------------------------------------
# 6. Full v2.2 Economic Evaluation & Scoring Pipeline
# ---------------------------------------------------------------------------

def evaluate_mode_economics(
    b_now: int,
    b_eff: int,
    a_eff: int,
    tax_rate: float,
    is_queue: bool,
    f_liq: float,
    m_trend: float,
    m_vol: float,
    sigma_24h: float,
    bt: dict[str, Any],
    v_24h: float,
    lam_a: float,
    lam_b: float,
    phi: float,
    login_h: float,
    slot_budget: float,
    patch_shield: bool,
    band_hi_if_returns: int | None = None,
    same_state_hours: int = 99,
    veto_band_return: bool = False,
) -> dict[str, Any]:
    r_band = (
        (net_sale(min(a_eff, band_hi_if_returns), tax_rate) - b_eff) / b_eff
        if (band_hi_if_returns is not None and b_eff > 0) else None
    )
    r_net = (net_sale(a_eff, tax_rate) - b_eff) / b_eff if b_eff > 0 else -1.0

    f_eff = phi * (0.45 if is_queue else 1.0)
    cap_frac = 0.05 if patch_shield else 0.10
    over_budget = (b_eff > slot_budget) or (b_eff <= 0)
    q_deploy = 0 if (over_budget or v_24h <= 0.0) else int(min(slot_budget // b_eff, max(1, math.floor(cap_frac * v_24h))))

    p_buy0 = (1.0 - math.exp(-f_eff * lam_b * 12.0 / q_deploy)) if (q_deploy > 0 and lam_b > 0.0) else 0.0
    p_sell0 = (1.0 - math.exp(-f_eff * lam_a * 12.0 / q_deploy)) if (q_deploy > 0 and lam_a > 0.0) else 0.0

    n_eff = float(bt["n_eff"])
    n_eff_buy = float(bt["n_eff_buy"])
    p_buy = (8.0 * p_buy0 + n_eff * bt["p_buy_hat"]) / (8.0 + n_eff)
    p_rt = ((6.0 * p_sell0 + n_eff_buy * bt["p_rt_given_buy_hat"]) / (6.0 + n_eff_buy)) * min(1.0, m_trend) * m_vol

    n_rt = n_eff_buy * bt["p_rt_given_buy_hat"]
    n_fail = n_eff_buy - n_rt
    kappa = (4.0 * 0.70 + n_rt * bt["kappa_hat"]) / (4.0 + n_rt)
    rf0 = ((1.0 - tax_rate) * b_now - b_eff) / b_eff - 0.5 * sigma_24h if b_eff > 0 else -0.25
    rf_hat = bt["r_fail_hat"] if bt["r_fail_hat"] is not None else rf0
    r_fail = (4.0 * rf0 + n_fail * rf_hat) / (4.0 + n_fail)

    p_win_given_buy = p_rt if r_net > 0.0 else 0.0
    p_win = p_buy * p_win_given_buy
    p_roundtrip = p_buy * p_rt
    e_r = min(r_net, p_rt * kappa * r_net + (1.0 - p_rt) * r_fail)

    min_r = 0.025 if patch_shield else 0.0
    veto = (
        (same_state_hours < 12)
        or (e_r <= 0.0)
        or (r_net <= min_r)
        or (veto_band_return and r_band is not None and r_band <= 0.0)
    )

    turns_per_day = 0.0
    est_daily_gp = 0.0
    flip_score = 0.0
    if q_deploy > 0 and lam_a > 0.0 and lam_b > 0.0:
        cycle_h = (q_deploy / (f_eff * lam_b)) + (q_deploy / (f_eff * lam_a)) + login_h
        turns_per_day = 24.0 / max(0.25, cycle_h)
    if not veto and q_deploy > 0 and turns_per_day > 0.0:
        # v2.3: Use risk-adjusted e_r (includes (1 - p_rt) * r_fail downside) instead of optimistic kappa * r_net
        est_daily_gp = turns_per_day * q_deploy * b_eff * e_r
        # Conservative lower confidence bound on P_win for ranking (Opus P1)
        p_win_lcb = max(0.0, p_win - 0.84 * math.sqrt(max(0.0, p_win * (1.0 - p_win)) / (6.0 + n_eff)))
        s_gp = 1.0 - math.exp(-(est_daily_gp / max(1.0, slot_budget)) / 0.04)
        s_roi = 1.0 - math.exp(-max(0.0, e_r) / 0.08)
        flip_score = 100.0 * (0.35 * p_win_lcb + 0.35 * s_gp + 0.15 * s_roi + 0.15 * f_liq)

    return {
        "mode": "queue" if is_queue else "front",
        "b_eff": int(b_eff),
        "a_eff": int(a_eff),
        "r_net": round(r_net, 5),
        "r_if_band_returns": round(r_band, 5) if r_band is not None else None,
        "p_buy": round(p_buy, 4),
        "p_rt_given_buy": round(p_rt, 4),
        "p_win_given_buy": round(p_win_given_buy, 4),
        "p_win": round(p_win, 4),
        "p_roundtrip": round(p_roundtrip, 4),
        "e_r": round(e_r, 5),
        "kappa": round(kappa, 3),
        "r_fail": round(r_fail, 4),
        "lam_a": round(lam_a, 2),
        "lam_b": round(lam_b, 2),
        "n_windows": int(bt["n_windows"]),
        "n_eff": round(n_eff, 2),
        "n_eff_buy": round(n_eff_buy, 2),
        "p_buy_hat": round(bt["p_buy_hat"], 4),
        "p_rt_given_buy_hat": round(bt["p_rt_given_buy_hat"], 4),
        "p_win_given_buy_hat": round(bt["p_win_given_buy_hat"], 4),
        "kappa_hat": round(bt["kappa_hat"], 4),
        "r_fail_hat": round(bt["r_fail_hat"], 4) if bt["r_fail_hat"] is not None else None,
        "r_bt_given_buy": 0.0,
        "q_deploy": int(q_deploy),
        "c_deploy": int(q_deploy * b_eff),
        "turns_per_day": round(turns_per_day, 3),
        "est_daily_gp": round(est_daily_gp, 1),
        "flip_score": round(flip_score, 2),
        "over_budget": over_budget,
        "veto_neg_ev": veto,
    }


# ---------------------------------------------------------------------------
# 6b. Route A: Alchemy Transmute Fundamental Anchor Engine (Read-Only Signal)
# ---------------------------------------------------------------------------

def _px0(md: dict[str, Any], mv: dict[str, Any], hrid: str) -> tuple[float, float, float]:
    """Return (ask, bid, mv0) for +0 of an item; 0.0 when unavailable."""
    d0 = (md.get(hrid) or {}).get("0") if isinstance(md, dict) else None
    a = float(d0.get("a", -1)) if isinstance(d0, dict) else -1.0
    b = float(d0.get("b", -1)) if isinstance(d0, dict) else -1.0
    arr = (mv or {}).get(hrid.replace("/items/", "")) if isinstance(mv, dict) else None
    m = float(arr[0]) if (isinstance(arr, list) and len(arr) > 0 and arr[0]) else 0.0
    return (a if a > 0 else 0.0), (b if b > 0 else 0.0), m


def _eval_transmute_snapshot(
    catalog: dict[str, dict[str, Any]],
    md: dict[str, Any],
    mv: dict[str, Any],
    default_tax: float,
    special_taxes: dict[str, float],
    alch_tea_mult: float,
    time_cost_per_act: float = 3400.0,
) -> dict[str, dict[str, Any]]:
    """
    Compute Philosopher's Stone Transmute breakeven floor (EV_bid) & ceiling (EV_ask)
    for high-value +0 gear (>= 1M).
    Small items / low-tier books / Coinify / Decompose are intentionally excluded because
    their margins are dominated by per-alchemist gear speed & Coinify-Essence opportunity cost (~3.4K GP/act).
    """
    pc_a, _, pc_m = _px0(md, mv, "/items/prime_catalyst")
    tc_a, _, tc_m = _px0(md, mv, "/items/catalyst_of_transmutation")
    pc_cost = pc_a or pc_m
    tc_cost = tc_a or tc_m

    cat_options = [
        ("None", alch_tea_mult, 0.0),
        ("TC", alch_tea_mult * 1.15, tc_cost),
        ("Prime", alch_tea_mult * 1.25, pc_cost),
    ]

    ps_hrid = "/items/philosophers_stone"
    ps_name = catalog.get(ps_hrid, {}).get("n", "Philosopher's Stone")
    out: dict[str, dict[str, Any]] = {}

    for hrid, info in catalog.items():
        tm = info.get("tm")
        if not tm or len(tm) < 2:
            continue
        sr = float(tm[0])
        dt = tm[1]
        if sr <= 0.0 or not dt:
            continue
        if not any(r[0] == ps_hrid for r in dt):
            continue

        sp = int(info.get("sp", 0) or 0)
        coin_fee = max(50, sp // 5)
        self_r = sum(float(r[1]) for r in dt if r[0] == hrid)

        other_ev_bid = 0.0
        other_ev_ask = 0.0
        for h_out, dr, avg_cnt in dt:
            if h_out == hrid:
                continue
            oa, ob, om = _px0(md, mv, h_out)
            tx = special_taxes.get(h_out, default_tax)
            pb = (ob if ob > 0 else (om or oa)) * (1.0 - tx)
            pa = oa if oa > 0 else (om or ob)
            other_ev_bid += float(dr) * float(avg_cnt) * pb
            other_ev_ask += float(dr) * float(avg_cnt) * pa

        if other_ev_bid <= 0.0:
            continue

        best_cat = "None"
        best_ev_bid = 0.0
        best_ev_ask = 0.0
        best_p = min(1.0, sr * alch_tea_mult)
        for cname, mult, ccost in cat_options:
            if cname != "None" and ccost <= 0:
                continue
            p_s = min(1.0, sr * mult)
            denom = max(1e-6, 1.0 - p_s * self_r)
            evb = (p_s * other_ev_bid - p_s * ccost - coin_fee - time_cost_per_act) / denom
            if evb > best_ev_bid:
                best_ev_bid = evb
                best_ev_ask = (p_s * other_ev_ask - p_s * ccost - coin_fee - time_cost_per_act) / denom
                best_cat = cname
                best_p = p_s

        if best_ev_bid < 1_000_000.0:
            continue

        drops_compact = [
            [h_out, round(float(dr) * float(avg_cnt), 6)]
            for h_out, dr, avg_cnt in dt
            if h_out != hrid
        ]
        out[hrid] = {
            "pool": "ps_stone",
            "label": "賢石接盤",
            "driver": ps_hrid,
            "driver_name": ps_name,
            "cat": best_cat,
            "p": round(best_p, 4),
            "ev_bid": round(best_ev_bid, 1),
            "ev_ask": round(max(best_ev_bid, best_ev_ask), 1),
            "is_book": False,
            "sr": round(sr, 4),
            "self_r": round(self_r, 6),
            "coin_fee": int(coin_fee),
            "tea_mult": round(alch_tea_mult, 5),
            "drops": drops_compact,
        }

    return out


def compute_transmute_anchors(
    catalog: dict[str, dict[str, Any]],
    snapshots: list[dict[str, Any]],
    default_tax: float,
    special_taxes: dict[str, float],
    alch_tea_mult: float = 1.04512,
) -> dict[str, dict[str, Any]]:
    """Compute live Transmute fundamental anchors + 24h driver EV change (Route A read-only)."""
    if not snapshots or not catalog:
        return {}
    snap_now = snapshots[-1]
    t_now = int(snap_now.get("api_ts") or snap_now.get("timestamp") or 0)
    now_map = _eval_transmute_snapshot(
        catalog, snap_now.get("marketData") or {}, snap_now.get("marketValues") or {},
        default_tax, special_taxes, alch_tea_mult
    )

    # Pick a reference snapshot 6h..24h ago for 24h driver shift detection
    prev_snap = None
    target_t = t_now - 86400
    best_dist = 10**12
    for s in snapshots[:-1]:
        ts_s = int(s.get("api_ts") or s.get("timestamp") or 0)
        age = t_now - ts_s
        if age < 6 * 3600:
            continue
        dist = abs(ts_s - target_t)
        if dist < best_dist:
            best_dist = dist
            prev_snap = s

    prev_map: dict[str, dict[str, Any]] = {}
    if prev_snap is not None:
        prev_map = _eval_transmute_snapshot(
            catalog, prev_snap.get("marketData") or {}, prev_snap.get("marketValues") or {},
            default_tax, special_taxes, alch_tea_mult
        )

    md_now = snap_now.get("marketData") or {}
    mv_now = snap_now.get("marketValues") or {}
    result: dict[str, dict[str, Any]] = {}
    for hrid, rec in now_map.items():
        a, b, m = _px0(md_now, mv_now, hrid)
        mid = 0.5 * (a + b) if (a > 0 and b > 0) else (m or a or b)
        if mid <= 0:
            continue
        ev_bid = rec["ev_bid"]
        ev_ask = rec["ev_ask"]
        ratio = mid / ev_bid if ev_bid > 0 else 999.0

        if rec["is_book"]:
            if mid <= 1.35 * ev_ask:
                anchored = True
                role = "floor"
            else:
                anchored = False
                role = "jackpot"
        else:
            if 0.65 <= ratio <= 1.30:
                anchored = True
                role = "floor"
            elif ratio > 1.30:
                anchored = False
                role = "above_ev"
            else:
                anchored = True
                role = "below_ev"

        if not (anchored or rec["is_book"] or rec["pool"] == "ps_stone" or ev_bid >= 0.45 * mid):
            continue

        prev_rec = prev_map.get(hrid)
        drv_chg = None
        if prev_rec and prev_rec["ev_bid"] > 0:
            drv_chg = round((ev_bid / prev_rec["ev_bid"]) - 1.0, 4)

        result[hrid] = {
            "pool": rec["pool"],
            "label": rec["label"],
            "driver": rec["driver"],
            "driver_name": rec["driver_name"],
            "cat": rec["cat"],
            "p": rec["p"],
            "ev_bid": ev_bid,
            "ev_ask": ev_ask,
            "anchored": anchored,
            "role": role,
            "drv_chg_24h": drv_chg,
            "sr": rec.get("sr"),
            "self_r": rec.get("self_r"),
            "coin_fee": rec.get("coin_fee"),
            "tea_mult": rec.get("tea_mult"),
            "drops": rec.get("drops"),
        }

    return result


def compute_all_scores(
    snapshots: list[dict[str, Any]],
    catalog: dict[str, dict[str, Any]],
    config: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[int, dict[str, Any]]]:
    """Pure stateless v2.2 scoring engine: raw_snapshots -> (meta, latest_scores, history_buckets)."""
    if not snapshots:
        raise ValueError("No raw snapshots available to score.")

    timestamps = [int(s["api_ts"]) for s in snapshots]
    n = len(timestamps)
    t_now = timestamps[-1]
    t_first = timestamps[0]
    span_hours = max(0.0, (t_now - t_first) / 3600.0)

    # Gap telemetry (Opus Section 1 & 2.1)
    expected_snapshots = int(round(span_hours)) + 1
    missing_hours = max(0, expected_snapshots - n)
    gap_timestamps = [timestamps[i] for i in range(1, n) if (timestamps[i] - timestamps[i - 1]) > 5400]

    default_tax = float(config.get("default_tax_rate", 0.04))
    special_taxes: dict[str, float] = {k: float(v) for k, v in config.get("special_tax_rates", {}).items()}
    slot_budget = float(config.get("default_slot_budget", 100_000_000))
    num_buckets = int(config.get("history_buckets", 32))
    login_h = float(config.get("login_interval_h", 4.0))
    tau_h = float(config.get("tau_undercut_h", 3.0))
    veto_if_band_returns = bool(config.get("veto_if_band_returns", False))
    phi = front_share(tau_h, login_h)

    regime_epoch_ts = parse_epoch(config.get("regime_epoch"))
    regimes = Regimes(config.get("band_schedule"), regime_epoch_ts)
    seg_from, band_now = regimes.at(t_now)
    last_switch = max(regime_epoch_ts or 0, seg_from)
    patch_shield = (last_switch > 0) and (0 <= (t_now - last_switch) < 48 * 3600)
    ok = [regimes.same(t - 3600, t, t_now) for t in timestamps]
    same_state_bar_count = sum(1 for x in ok if x)

    # Deviation monitor: fraction of +0 traded items where |p/val - 1| > 12% (detects when 10% band returns)
    dev_total = dev_gt12 = 0
    latest_md = snapshots[-1]["marketData"]
    latest_mv = snapshots[-1].get("marketValues") or {}
    if latest_mv:
        for item_id, enh_map in latest_md.items():
            d0 = enh_map.get("0") if isinstance(enh_map, dict) else None
            if not isinstance(d0, dict):
                continue
            v0 = d0.get("v")
            p0 = d0.get("p")
            if v0 and float(v0) > 0 and p0 and float(p0) > 0:
                mv_arr = latest_mv.get(item_id.replace("/items/", ""))
                if mv_arr and len(mv_arr) > 0 and mv_arr[0]:
                    dev_total += 1
                    if abs(float(p0) / float(mv_arr[0]) - 1.0) > 0.12:
                        dev_gt12 += 1
    pct_dev_gt12 = round(dev_gt12 / dev_total, 4) if dev_total > 0 else None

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

    volume_mode, vol_diag = detect_volume_mode(
        timestamps, series_by_pair, override=str(config.get("volume_mode_override", "AUTO"))
    )

    if same_state_bar_count < 12:
        stage = "COLLECTING"
        stage_label = f"同狀態累積中 ({same_state_bar_count}/12h)"
    elif same_state_bar_count < 48:
        stage = "WARMING"
        stage_label = "暖機期 (短線)"
    elif same_state_bar_count < 14 * 24:
        stage = "ACTIVE_7D"
        stage_label = "運作中 (7日)"
    else:
        stage = "MATURE_30D"
        stage_label = "成熟期 (30日)"

    alch_tea_mult = float(config.get("alchemy_tea_mult", 1.04512))
    tm_anchors = compute_transmute_anchors(catalog, snapshots, default_tax, special_taxes, alch_tea_mult)

    scored_items: list[dict[str, Any]] = []
    buckets: dict[int, dict[str, Any]] = {
        b: {"timestamps": timestamps, "series": {}} for b in range(num_buckets)
    }

    for pair_key in sorted(all_pairs):
        item_id, enh_str = pair_key.rsplit("#", 1)
        enh = int(enh_str)
        rows = series_by_pair[pair_key]
        a_now, b_now, p_now_raw, v_now_raw = rows[-1]

        if not any((r[0] > 0 or r[1] > 0) for r in rows):
            continue

        tax_rate = special_taxes.get(item_id, default_tax)
        keep_tax = 1.0 - tax_rate
        cat_info = catalog.get(item_id, {})
        item_name = cat_info.get("n", item_id.replace("/items/", "").replace("_", " ").title())
        item_cat = cat_info.get("c", "unknown")
        is_refined = bool(cat_info.get("r", item_id.endswith("_refined")))
        vendor_price = int(cat_info.get("sp", 0) or 0)

        v_delta, p_delta = compute_incremental_trades(timestamps, rows, volume_mode)

        # Save compact lossless history into bucket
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

        # Pre-period anchored u_pre
        u_pre: list[float | None] = [None] * n
        for i in range(n):
            if v_delta[i] > 0.0 and p_delta[i] is not None:
                if i > 0 and rows[i - 1][0] > rows[i - 1][1] > 0:
                    a_anc, b_anc = rows[i - 1][0], rows[i - 1][1]
                elif rows[i][0] > rows[i][1] > 0:
                    a_anc, b_anc = rows[i][0], rows[i][1]
                else:
                    a_anc, b_anc = -1, -1
                if a_anc > b_anc > 0:
                    u_pre[i] = clamp((p_delta[i] - b_anc) / max(1.0, float(a_anc - b_anc)), 0.0, 1.0)

        # Same-state bar indices (exact 168 / 24 bars, fixing v2.1 >= 25-bar bug)
        idx_7d = [i for i in range(n) if ok[i]][-168:]
        idx_24h = [i for i in range(n) if ok[i]][-24:]
        n_7d = max(1, len(idx_7d))

        # 7d time-decayed weighted median P_ref
        ref_vals: list[float] = []
        ref_wts: list[float] = []
        for i in idx_7d:
            if v_delta[i] > 0.0 and p_delta[i] is not None:
                age_h = max(0.0, (t_now - timestamps[i]) / 3600.0)
                ref_vals.append(p_delta[i])
                ref_wts.append((0.5 ** (age_h / 72.0)) * v_delta[i])
        p_ref = weighted_median(ref_vals, ref_wts)
        total_v_7d = sum(v_delta[i] for i in idx_7d)
        active_hours_7d = sum(1 for i in idx_7d if v_delta[i] > 0.0)

        # V_24h & G_24h (strictly same-state, exact 24 bars)
        if volume_mode == "24h_ROLLING":
            v_24h = float(v_now_raw) if (v_now_raw is not None and v_now_raw > 0) else 0.0
            p_for_g = float(p_now_raw) if (p_now_raw is not None and p_now_raw > 0) else (p_ref or 0.0)
            g_24h = v_24h * p_for_g
        elif volume_mode == "1h_INCREMENTAL":
            v_24h_raw_sum = sum(v_delta[i] for i in idx_24h)
            g_24h_raw_sum = sum(v_delta[i] * (p_delta[i] or 0.0) for i in idx_24h if p_delta[i] is not None)
            scale_24 = min(4.0, 24.0 / max(1, len(idx_24h)))
            v_24h = v_24h_raw_sum * scale_24
            g_24h = g_24h_raw_sum * scale_24
        else:
            v_24h = float(v_now_raw) if (v_now_raw is not None and v_now_raw > 0) else 0.0
            p_for_g = float(p_now_raw) if (p_now_raw is not None and p_now_raw > 0) else (p_ref or 0.0)
            g_24h = v_24h * p_for_g

        days_7d = max(1.0, len(idx_7d)) / 24.0
        v_7d_daily_avg = total_v_7d / days_7d if total_v_7d > 0 else 0.0

        churn_cnt = sum(
            1 for kp in range(1, len(idx_7d))
            if rows[idx_7d[kp]][0] != rows[idx_7d[kp - 1]][0] or rows[idx_7d[kp]][1] != rows[idx_7d[kp - 1]][1]
        )
        l_churn = churn_cnt / max(1, len(idx_7d) - 1) if len(idx_7d) > 1 else 0.0
        l_freq = math.sqrt(clamp(active_hours_7d / max(1.0, min(168.0, float(n_7d))), 0.0, 1.0))

        w_vol_sum = s_bid_num = 0.0
        for i in idx_7d:
            if v_delta[i] > 0.0 and u_pre[i] is not None:
                wv = math.log1p(v_delta[i])
                w_vol_sum += wv
                s_bid_num += wv * (1.0 - u_pre[i])
        if w_vol_sum > 0.0:
            s_bid = clamp(s_bid_num / w_vol_sum, 0.0, 1.0)
            f_balance = (4.0 * s_bid * (1.0 - s_bid)) ** 0.65
        else:
            s_bid = 0.5
            f_balance = min(0.20, 0.25 * l_churn)

        l_gp_raw = clamp((math.log10(max(1.0, g_24h)) - 5.5) / 3.0, 0.0, 1.0)
        l_gp_adj = l_gp_raw * min(1.0, math.log1p(max(0.0, v_24h)) / math.log1p(10.0))
        f_liq = clamp(0.50 * l_gp_adj + 0.35 * l_freq + 0.15 * l_churn, 0.0, 1.0)

        trade_prices_7d = [p_delta[i] for i in idx_7d if v_delta[i] > 0.0 and p_delta[i] is not None]
        p_7d = (
            sum(p_delta[i] * v_delta[i] for i in idx_7d if v_delta[i] > 0.0 and p_delta[i] is not None) / total_v_7d
            if total_v_7d > 0.0 else None
        )
        v_24h_inc_sum = sum(v_delta[i] for i in idx_24h)
        if v_24h_inc_sum > 0.0:
            p_24h = sum(p_delta[i] * v_delta[i] for i in idx_24h if v_delta[i] > 0.0 and p_delta[i] is not None) / v_24h_inc_sum
        elif trade_prices_7d:
            p_24h = trade_prices_7d[-1]
        else:
            p_24h = None

        # P0-8: Reference price series (official marketValues when >=6 bars, else mid; NEVER trade VWAP)
        mv_key = item_id.replace("/items/", "")
        ref_px: dict[int, float] = {}
        for i in idx_7d:
            arr = (snapshots[i].get("marketValues") or {}).get(mv_key)
            if arr and enh < len(arr) and arr[enh]:
                ref_px[i] = float(arr[enh])
        if len(ref_px) < 6:
            ref_px = {i: (rows[i][0] + rows[i][1]) * 0.5 for i in idx_7d if rows[i][0] > 0 and rows[i][1] > 0}

        log_rets = [math.log(ref_px[i] / ref_px[i - 1]) for i in idx_7d if (i in ref_px and (i - 1) in ref_px)]
        if len(log_rets) >= 2:
            mean_lr = sum(log_rets) / len(log_rets)
            var_lr = sum((x - mean_lr) ** 2 for x in log_rets) / (len(log_rets) - 1)
            sigma_bar = math.sqrt(var_lr)
            sigma_7d = clamp(sigma_bar * math.sqrt(min(24.0, float(len(log_rets)))), 0.01, 0.50)
            sigma_24h = clamp(sigma_bar * math.sqrt(24.0), 0.01, 0.35)
        else:
            sigma_7d = 0.03
            sigma_24h = 0.03

        # Anti-trap flags (with P1 5% volume threshold on SPIKE_ASK)
        flags: list[str] = []
        illiquid_wide = fake_bid = spike_ask = False
        if a_now > b_now > 0:
            if total_v_7d <= 0.0 and (a_now / b_now) > 1.30:
                illiquid_wide = True
                flags.append("ILLIQUID_WIDE_SPREAD")
            if p_ref is not None and p_ref > 0:
                if b_now < 0.65 * p_ref or ((a_now / b_now) > 2.0 and s_bid < 0.15):
                    fake_bid = True
                    flags.append("FAKE_BID")
                v_all_24 = sum(v_delta[i] for i in idx_24h)
                v_hi_24 = sum(v_delta[i] for i in idx_24h if p_delta[i] is not None and p_delta[i] >= 1.20 * p_ref)
                if a_now > 1.35 * p_ref and v_hi_24 < 0.05 * v_all_24:
                    spike_ask = True
                    flags.append("SPIKE_ASK")

        a_capped = int(min(a_now, align_tick_floor(1.15 * p_ref, enh))) if (spike_ask and p_ref and a_now > 0) else a_now

        # Reference-based Trend & Crash Detection
        px = [ref_px[i] for i in idx_7d if i in ref_px]
        px24 = [ref_px[i] for i in idx_24h if i in ref_px]
        px_med = sorted(px)[len(px) // 2] if px else 0.0
        g_7d = (px[-1] / px_med - 1.0) if (px and px_med > 0) else 0.0
        g_24h_price = (px24[-1] / px24[0] - 1.0) if (len(px24) >= 2 and px24[0] > 0) else 0.0
        g_live = ((a_capped - p_24h) / p_24h) if (p_24h is not None and p_24h > 0 and a_capped > 0) else 0.0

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
            trend_tag = "CRASH"
        elif m_down < 0.88:
            trend_tag = "DOWN"
        elif m_overheat < 1.0:
            trend_tag = "OVERHEAT"
        elif m_overheat > 1.0:
            trend_tag = "UP_MILD"
        else:
            trend_tag = "SIDEWAYS"

        z_price = abs(math.log(px[-1] / px_med)) / max(0.03, sigma_7d) if (px and px_med > 0) else 0.0
        z_vol = max(0.0, math.log((v_24h + 1.0) / (v_7d_daily_avg + 1.0))) / 1.5 if (n >= 24 and v_7d_daily_avg >= 0) else 0.0
        z_shock = max(z_price, z_vol) if n >= 12 else 0.0
        regime_shock = z_shock > 2.5
        if regime_shock:
            flags.append("REGIME_SHOCK")
            half_life_h = max(18.0, 168.0 / (1.0 + 2.0 * ((z_shock - 2.0) ** 2)))
        else:
            half_life_h = 168.0

        raw_nom_roi = ((net_sale(a_capped, tax_rate) - b_now) / b_now) if (a_capped > 0 and b_now > 0) else -1.0
        if raw_nom_roi > 0 and sigma_24h > 2.0 * raw_nom_roi:
            m_vol = clamp(1.0 - 0.5 * ((sigma_24h / max(0.01, raw_nom_roi)) - 2.0) / 3.0, 0.50, 1.00)
        else:
            m_vol = 1.00
        if regime_shock:
            m_vol = min(m_vol, 0.78)

        patch_shield_skip = patch_shield and (item_cat == "equipment") and (v_24h < 5.0)
        if patch_shield_skip:
            flags.append("PATCH_SHIELD_SKIP")

        # Route A: Read-only Alchemy Transmute Fundamental Anchor signals (+0 only, does NOT alter flip_score/veto)
        tm_info = tm_anchors.get(item_id) if enh == 0 else None
        if tm_info and tm_info.get("anchored"):
            drv_chg = tm_info.get("drv_chg_24h")
            if drv_chg is not None and drv_chg <= -0.04 and a_now > 0 and a_now > 1.03 * tm_info["ev_ask"]:
                flags.append("ANCHOR_DRIVER_DROP")
            if a_now > 0 and a_now <= 0.98 * tm_info["ev_bid"]:
                flags.append("ANCHOR_UNDERVALUED")

        # Official market value at latest snapshot
        value_now = None
        arr_now = latest_mv.get(mv_key)
        if arr_now and enh < len(arr_now) and arr_now[enh]:
            value_now = float(arr_now[enh])

        tradable_now = (a_capped > b_now > 0)
        modes_out: dict[str, Any] = {}
        best_mode_obj: dict[str, Any] | None = None
        flow_curve_out: dict[str, Any] | None = None

        if tradable_now:
            b_front, a_front = step_up_1(b_now, enh), step_down_1(a_capped, enh)
            b_q, a_q = b_now, a_capped
            lim = band_limits(value_now, band_now or 0.10, enh, vendor_price) if value_now else None
            if band_now is not None and lim is not None:
                b_front, b_q = max(b_front, lim[0]), max(b_q, lim[0])
                a_front, a_q = min(a_front, lim[1]), min(a_q, lim[1])

            # Rolling 24h VWAP strictly causal (no lookahead)
            vwap24: list[float | None] = []
            pv = vv = 0.0
            lo_i = 0
            for i in range(n):
                if v_delta[i] > 0.0 and p_delta[i] is not None:
                    pv += p_delta[i] * v_delta[i]
                    vv += v_delta[i]
                while timestamps[lo_i] <= timestamps[i] - 86400:
                    if v_delta[lo_i] > 0.0 and p_delta[lo_i] is not None:
                        pv -= p_delta[lo_i] * v_delta[lo_i]
                        vv -= v_delta[lo_i]
                    lo_i += 1
                vwap24.append((pv / vv) if vv > 1e-9 else None)

            emv: list[float | None] = [None] * n
            if value_now is not None:
                for i in range(max(0, n - 200), n):
                    arr_i = (snapshots[i].get("marketValues") or {}).get(mv_key)
                    if arr_i and enh < len(arr_i) and arr_i[enh]:
                        emv[i] = float(arr_i[enh])

            use_mv_for_flow = (emv[-1] is not None)
            if use_mv_for_flow and band_now is None and v_24h_inc_sum >= 5.0 and vwap24[-1] and emv[-1]:
                if abs(vwap24[-1] / emv[-1] - 1.0) > 0.15:
                    use_mv_for_flow = False

            def fair_fn(i: int, _e=emv, _v=vwap24, _use_mv=use_mv_for_flow) -> tuple[float | None, float | None]:
                if _use_mv and _e[i] and _e[-1]:
                    return _e[i], _e[-1]
                return _v[i], _v[-1]

            fair_now = (emv[-1] if (use_mv_for_flow and emv[-1]) else vwap24[-1])
            fc_basis = "mv" if (use_mv_for_flow and emv[-1]) else "vwap"
            ask_pts, bid_pts, fc_hours = build_flow_curve_and_query(timestamps, rows, v_delta, u_pre, fair_fn, ok)
            if fc_hours > 0 and fair_now and fair_now > 0:
                flow_curve_out = {"f": round(fair_now, 2), "h": fc_hours, "basis": fc_basis, "a": ask_pts, "b": bid_pts}

            evs: list[dict[str, Any]] = []
            for mode, b_e, a_e in (("front", b_front, a_front), ("queue", b_q, a_q)):
                la, lb, hrs = price_conditional_flow(timestamps, rows, v_delta, u_pre, fair_fn, a_e, b_e, ok)
                pos = (a_e > b_e) and (net_sale(a_e, tax_rate) > b_e)
                bt = (
                    run_track_b_backtest(
                        timestamps, rows, v_delta, p_delta, u_pre, vwap24, tax_rate, mode,
                        half_life_h, regimes, ok, phi * (0.45 if mode == "queue" else 1.0), slot_budget, enh
                    )
                    if (pos and span_hours >= 24.0) else dict(EMPTY_BT)
                )
                evs.append(
                    evaluate_mode_economics(
                        b_now, b_e, a_e, tax_rate, mode == "queue", f_liq, m_trend, m_vol, sigma_24h,
                        bt, v_24h, la, lb, phi, login_h, slot_budget, patch_shield,
                        lim[1] if (lim is not None and band_now is None) else None, hrs,
                        veto_band_return=veto_if_band_returns,
                    )
                )
            eval_front, eval_queue = evs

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
                    "kappa_hat": ev["kappa_hat"],
                    "r_fail_hat": ev["r_fail_hat"],
                    "lam_a": ev["lam_a"],
                    "lam_b": ev["lam_b"],
                    "turns_per_day": ev["turns_per_day"],
                    "q_deploy": ev["q_deploy"],
                }

            modes_out = {"front": _compact_bt(eval_front), "queue": _compact_bt(eval_queue)}

            if eval_queue["est_daily_gp"] > eval_front["est_daily_gp"] or (
                eval_queue["est_daily_gp"] == eval_front["est_daily_gp"] and eval_queue["flip_score"] > eval_front["flip_score"]
            ):
                best_mode_obj = eval_queue
            else:
                best_mode_obj = eval_front

            if best_mode_obj is not None:
                if band_now is not None and lim is not None:
                    b_raw = step_up_1(b_now, enh) if best_mode_obj["mode"] == "front" else b_now
                    a_raw = step_down_1(a_capped, enh) if best_mode_obj["mode"] == "front" else a_capped
                    if b_raw < lim[0] or a_raw > lim[1]:
                        flags.append("BAND_CLAMPED")
                elif band_now is None and best_mode_obj["r_if_band_returns"] is not None and best_mode_obj["r_if_band_returns"] <= 0.0:
                    flags.append("BAND_RETURN_RISK")

        scored_items.append({
            "key": pair_key,
            "id": item_id,
            "enh": enh,
            "name": item_name,
            "cat": item_cat,
            "refined": is_refined,
            "sp": vendor_price,
            "tax": tax_rate,
            "bucket": b_idx,
            "a": a_now,
            "a_cap": a_capped,
            "b": b_now,
            "mv": round(value_now, 1) if value_now is not None else None,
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
            "tm": tm_info,
            "nom_roi": round(raw_nom_roi, 5) if tradable_now else None,
            "fc": flow_curve_out,
            "best": best_mode_obj,
            "modes": modes_out,
        })

    scored_items.sort(
        key=lambda x: (
            (x["best"]["flip_score"] if x["best"] else -1.0),
            (x["best"]["est_daily_gp"] if x["best"] else -1.0),
            x["g_24h"],
        ),
        reverse=True,
    )

    meta = {
        "version": "2.3",
        "generated_at": int(time.time()),
        "latest_api_ts": t_now,
        "first_api_ts": t_first,
        "snapshot_count": n,
        "expected_snapshots": expected_snapshots,
        "missing_hours": missing_hours,
        "gap_count": len(gap_timestamps),
        "span_hours": round(span_hours, 2),
        "same_state_hours": same_state_bar_count,
        "stage": stage,
        "stage_label": stage_label,
        "volume_mode": volume_mode,
        "volume_diag": vol_diag,
        "regime_epoch_ts": regime_epoch_ts,
        "band_now": band_now,
        "band_since_ts": seg_from,
        "pct_deviating_gt_12pct": pct_dev_gt12,
        "has_market_values": bool(latest_mv),
        "patch_shield": patch_shield,
        "veto_if_band_returns": veto_if_band_returns,
        "split_scores": True,
        "default_slot_budget": int(slot_budget),
        "login_interval_h": login_h,
        "tau_undercut_h": tau_h,
        "total_pairs": len(scored_items),
        "recommended_count": sum(1 for x in scored_items if x["best"] and x["best"]["flip_score"] > 0),
        "anchored_count": sum(1 for x in scored_items if x.get("tm") and x["tm"].get("anchored")),
        "history_buckets": num_buckets,
    }

    return meta, {"meta": meta, "items": scored_items}, buckets


def write_outputs(out_dir: Path, meta: dict[str, Any], latest_scores: dict[str, Any], buckets: dict[int, dict[str, Any]]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    buckets_dir = out_dir / "history_buckets"
    buckets_dir.mkdir(parents=True, exist_ok=True)

    all_items = latest_scores.get("items") or []
    items_0 = [x for x in all_items if int(x.get("enh", 0)) == 0]
    items_enh = [x for x in all_items if int(x.get("enh", 0)) > 0]

    (out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "latest_scores_0.json").write_text(
        json.dumps({"meta": meta, "items": items_0}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    (out_dir / "latest_scores_enh.json").write_text(
        json.dumps({"meta": meta, "items": items_enh}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    # Keep combined latest_scores.json for backwards compatibility
    (out_dir / "latest_scores.json").write_text(
        json.dumps(latest_scores, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    for b_idx, payload in buckets.items():
        (buckets_dir / f"b{b_idx:02d}.json").write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="MWI Market Flipper Collector & v2.3 Scoring Engine")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--data-dir", default="data", help="Directory for lossless raw snapshots & state")
    parser.add_argument("--out-dir", default="site/data", help="Output directory for frontend JSON files")
    parser.add_argument("--skip-fetch", action="store_true", help="Skip fetching live API; recompute from existing raw data")
    parser.add_argument("--force-recompute", action="store_true", help="Recompute outputs even if API snapshot unchanged")
    parser.add_argument("--only-score-if-new", action="store_true", help="Exit immediately without scoring if no new API snapshot arrived")
    args = parser.parse_args()

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    data_dir = Path(args.data_dir)
    out_dir = Path(args.out_dir)

    saved_new = False
    if not args.skip_fetch:
        saved_new, _ = collect_snapshot(
            data_dir,
            config["marketplace_url"],
            config.get("market_values_url"),
            retention_days=int(config.get("retention_days", 30)),
        )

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
        f"[score] v2.3 Done in {elapsed:.2f}s | snaps={meta['snapshot_count']} (miss={meta['missing_hours']}) "
        f"| same_state={meta['same_state_hours']}h | band={meta['band_now']} | mv={meta['has_market_values']} "
        f"| pairs={meta['total_pairs']} | rec={meta['recommended_count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
