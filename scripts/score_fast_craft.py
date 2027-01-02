#!/usr/bin/env python3
"""
MWI v2.6 Ultra-Fast Craft Radar (Python 3.12 stdlib only).

Follows Opus 5.6 Max's audited MVP specification (Sections 5 & 6) adapted to
David's ultra-fast production constraint (<= 5 min per batch & per night, paper
hourly wage >= 60M/h), while supporting `--opus-baseline` (15m/30m, 0 min_gph)
for exact golden-table and regression verification.

Reuses MWI tick ladder, per-unit floor tax, ETag fetcher, and lossless raw
snapshot loader directly from collect_and_score.py (zero duplicated tax/tick math).
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from collect_and_score import (  # noqa: E402
    align_tick_ceil,
    fetch_json_with_etag,
    load_raw_snapshots,
    min_profitable_sell,
    net_sale,
    step_up_1,
)

# ---------------------------------------------------------------------------
# Constants & Audited Parameters
# ---------------------------------------------------------------------------

COIN = "/items/coin"
MIN_MARGIN, MAX_DUMP_LOSS = 0.04, 0.05
SLOT, MIN_PAPER = 100_000_000, 1_000_000
BATCH_MIN, NIGHT_MIN, MAX_ITEMS = 5.0, 5.0, 5
MIN_GPH = 60_000_000
HAIRCUT = 0.7

NEW_ITEM_DAYS = 120
MIN_RECIPE_COUNT = 682
MIN_HIST_POINTS = 48
MAX_OUTPUT_ROWS = 30
RECIPE_REFRESH_SEC = 86400 * 3
DEFAULT_ACTION_DETAIL_URL = (
    "https://raw.githubusercontent.com/shykai/MWICombatSimulatorTest/"
    "testing/src/combatsimulator/data/actionDetailMap.json"
)

# Exact 62 items introduced in the 2026-12-24 patch (Opus Appendix A)
DEC24_NEW_ITEMS: tuple[str, ...] = tuple(
    f"/items/{slug}"
    for slug in (
        "advanced_talisman_core",
        "ancient_log",
        "ancient_lumber",
        "attunement_orb",
        "balance_rune",
        "basic_talisman_core",
        "binding_orb",
        "change_rune",
        "chaos_rune",
        "constellation_chest",
        "constellation_chest_key",
        "constellation_entry_key",
        "constellation_essence",
        "constellation_refinement_chest",
        "constellation_refinement_shard",
        "constellation_token",
        "creation_rune",
        "destruction_rune",
        "dracos_eye",
        "dragon_belt",
        "dragon_claw",
        "dragon_hide",
        "dragon_key_fragment",
        "dragon_leather",
        "dragon_scale",
        "dragon_scale_coffee",
        "elder_eye",
        "eternal_cheese",
        "eternal_milk",
        "ethereal_fabric",
        "ethereal_fiber",
        "exchange_orb",
        "expert_talisman_core",
        "explorers_boots",
        "explorers_boots_refined",
        "explorers_compass",
        "explorers_gloves",
        "explorers_gloves_refined",
        "explorers_hat",
        "explorers_hat_refined",
        "explorers_watch",
        "explorers_watch_refined",
        "focus_orb",
        "gemini_gloves",
        "gemini_gloves_refined",
        "gemini_sigil",
        "infinity_rune",
        "mutation_orb",
        "orions_belt",
        "orions_belt_refined",
        "orions_light",
        "orions_shield",
        "orions_shield_refined",
        "orions_star",
        "power_rune",
        "purity_rune",
        "reforging_orb",
        "reshaping_orb",
        "talisman_belt",
        "taurus_horn",
        "taurus_slasher",
        "taurus_slasher_refined",
    )
)
assert len(DEC24_NEW_ITEMS) == 62

DEFAULT_CRAFT_PROFILE: dict[str, Any] = {
    "levels": {
        "cheesesmithing": 119,
        "crafting": 126,
        "tailoring": 123,
        "cooking": 106,
        "brewing": 107,
    },
    "speed": 1.274,
    "efficiency": 0.5779,
    "artisan": 0.1129,
    "gourmet": 0.13548,
    "artisan_level": 5.645,
}


# ---------------------------------------------------------------------------
# 1. Core Audited Math Functions (Opus Section 5.2)
# ---------------------------------------------------------------------------

def unit_cost(
    inputs: dict[str, int | float],
    upgrade: str | None,
    price: Callable[[str], int | float | None],
    artisan: float,
    made: float = 1.0,
) -> float | None:
    """Cost per output unit. All inputs (including COIN) get (1 - artisan); upgrade is NEVER reduced."""
    total = 0.0
    for item, n in inputs.items():
        p = 1 if item == COIN else price(item)
        if not p or p <= 0:
            return None
        total += n * (1.0 - artisan) * p
    if upgrade:
        p = price(upgrade)
        if not p or p <= 0:
            return None
        total += p
    return total / made


def margins(
    cost: float,
    ask: int,
    bid: int,
    m2_hist: list[float],
    tax: float,
) -> tuple[float, float, float]:
    """Return (now_margin, med_4d_margin, dump_to_bid_margin)."""
    return (
        (net_sale(ask, tax) - cost) / cost,
        statistics.median(m2_hist) / cost,
        (net_sale(bid, tax) - cost) / cost,
    )


def passes(now: float, med: float, dump: float, is_new: bool) -> bool:
    """Audited 2-rule filter: mature item only, min(now, med) >= 4%, instant dump loss <= 5%."""
    return not is_new and min(now, med) >= MIN_MARGIN and dump >= -MAX_DUMP_LOSS


def batch_qty(
    vol_24h: float,
    vol_med_4d: float,
    craftable_24h: float,
    per_hour: float,
    cost: float,
    batch_min: float = BATCH_MIN,
    slot: float = SLOT,
) -> int:
    """Batch size bounded by 25% min(vol_24h, vol_med_4d, craftable_24h), time budget, and slot cap."""
    if cost <= 0 or per_hour <= 0:
        return 0
    return int(
        min(
            0.25 * min(vol_24h, vol_med_4d, craftable_24h),
            max(1.0, per_hour * batch_min / 60.0),
            slot / cost,
        )
    )


def go_price(cost: float, tax: float) -> int:
    """Lowest legal +0 tick guaranteeing >= MIN_MARGIN net return after integer floor tax."""
    target_net = cost * (1.0 + MIN_MARGIN)
    a = align_tick_ceil(target_net / (1.0 - tax), 0)
    while net_sale(a, tax) < target_net:
        a = step_up_1(a, 0)
    return a


def keep_price(cost: float, tax: float) -> int:
    """Lowest legal +0 tick strictly above breakeven cost after integer floor tax."""
    kp = min_profitable_sell(int(math.ceil(cost)), tax, 0)
    while net_sale(kp, tax) < cost:
        kp = step_up_1(kp, 0)
    return kp


def pick_tonight(
    rows: list[dict[str, Any]],
    night_min: float = NIGHT_MIN,
    max_items: int = MAX_ITEMS,
    min_paper: float = MIN_PAPER,
) -> list[dict[str, Any]]:
    """Greedy selection by paper profit descending within night_min and max_items."""
    out: list[dict[str, Any]] = []
    used = 0.0
    for r in sorted(rows, key=lambda r: -r["paper"]):
        if len(out) < max_items and r["paper"] >= min_paper and used + r["minutes"] <= night_min:
            out.append(r)
            used += r["minutes"]
    return out


# ---------------------------------------------------------------------------
# 2. Safe Recipe Sync, 120-Day New-Item Registry & Locale Loader
# ---------------------------------------------------------------------------

def extract_production_recipes(raw_action_map: Any) -> dict[str, dict[str, Any]] | None:
    """Parse actionDetailMap.json into compact production recipes; return None if invalid or < 682."""
    if not isinstance(raw_action_map, dict):
        return None
    recipes: dict[str, dict[str, Any]] = {}
    for hrid, detail in raw_action_map.items():
        if not isinstance(detail, dict):
            continue
        if detail.get("function") != "/action_functions/production":
            continue
        outs = detail.get("outputItems") or []
        if not isinstance(outs, list) or not outs:
            continue
        out0 = outs[0]
        if not isinstance(out0, dict) or not out0.get("itemHrid"):
            continue
        out_hrid = str(out0["itemHrid"])
        out_n = int(out0.get("count", 1) or 1)
        if out_n <= 0:
            continue
        in_map: dict[str, int] = {}
        for inp in detail.get("inputItems") or []:
            if isinstance(inp, dict) and inp.get("itemHrid") and inp.get("count"):
                c = int(inp["count"])
                if c > 0:
                    in_map[str(inp["itemHrid"])] = in_map.get(str(inp["itemHrid"]), 0) + c
        if not in_map and not detail.get("upgradeItemHrid"):
            continue
        skill = str(detail.get("type", "")).replace("/action_types/", "")
        lvl = int((detail.get("levelRequirement") or {}).get("level", 0) or 0)
        sec = round(float(detail.get("baseTimeCost", 0) or 0) / 1e9, 4)
        if not skill or sec <= 0:
            continue
        up = str(detail.get("upgradeItemHrid") or "")
        rec: dict[str, Any] = {
            "skill": skill,
            "lvl": lvl,
            "sec": sec,
            "out": out_hrid,
            "n": out_n,
            "in": dict(sorted(in_map.items())),
            "up": up,
        }
        recipes[str(hrid)] = rec

    if len(recipes) < MIN_RECIPE_COUNT:
        return None
    return dict(sorted(recipes.items()))


def load_or_refresh_recipes(
    data_dir: Path,
    action_detail_url: str,
    now_ts: int | None = None,
    force: bool = False,
    raw_override: Any | None = None,
) -> tuple[dict[str, dict[str, Any]], str]:
    """Load data/craft_recipes.json, refreshing every 3 days with >= 682 validation guard."""
    cache_path = data_dir / "craft_recipes.json"
    ts_now = int(now_ts if now_ts is not None else time.time())
    today_str = datetime.fromtimestamp(ts_now, tz=timezone.utc).strftime("%Y-%m-%d")

    old_recipes: dict[str, dict[str, Any]] = {}
    old_date = ""
    old_fetched = 0
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and isinstance(cached.get("recipes"), dict):
                old_recipes = cached["recipes"]
                old_date = str(cached.get("recipes_date") or "")
                old_fetched = int(cached.get("fetched_at") or 0)
        except Exception as exc:
            print(f"[warn] Failed reading existing craft_recipes.json: {exc}", file=sys.stderr)

    if raw_override is None and not force and len(old_recipes) >= MIN_RECIPE_COUNT:
        if ts_now - old_fetched < RECIPE_REFRESH_SEC:
            return old_recipes, old_date or today_str

    raw_map = raw_override
    if raw_map is None:
        try:
            _, raw_map, _ = fetch_json_with_etag(action_detail_url, timeout=25)
        except Exception as exc:
            print(f"[warn] Failed to fetch actionDetailMap: {exc}", file=sys.stderr)
            raw_map = None

    parsed = extract_production_recipes(raw_map) if raw_map is not None else None
    if parsed is None:
        if len(old_recipes) >= MIN_RECIPE_COUNT:
            print(
                f"[warn] Fetched recipes invalid or < {MIN_RECIPE_COUNT}; keeping existing craft_recipes.json ({old_date})",
                file=sys.stderr,
            )
            return old_recipes, old_date or today_str
        raise RuntimeError(f"Unable to load valid production recipes (>= {MIN_RECIPE_COUNT})")

    if parsed != old_recipes or not cache_path.exists():
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": 1,
            "fetched_at": ts_now,
            "recipes_date": today_str,
            "recipes": parsed,
        }
        cache_path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        return parsed, today_str

    return old_recipes, old_date or today_str


def load_or_update_first_seen(
    data_dir: Path,
    recipes: dict[str, dict[str, Any]],
    snaps: list[dict[str, Any]],
    catalog: dict[str, Any],
    today_utc: str,
) -> dict[str, str]:
    """Maintain data/craft_first_seen.json with 62 Dec-24 seed items and auto-tracking for future items."""
    fs_path = data_dir / "craft_first_seen.json"
    first_seen: dict[str, str] = {}
    existed = fs_path.exists()
    if existed:
        try:
            raw = json.loads(fs_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                first_seen = {str(k): str(v) for k, v in raw.items()}
        except Exception as exc:
            print(f"[warn] Failed reading craft_first_seen.json: {exc}", file=sys.stderr)
            existed = False

    changed = False
    for hrid in DEC24_NEW_ITEMS:
        if hrid not in first_seen:
            first_seen[hrid] = "2026-12-24"
            changed = True

    observed: set[str] = set()
    for hrid in catalog.keys():
        observed.add(str(hrid))
    for rec in recipes.values():
        observed.add(rec["out"])
        if rec.get("up"):
            observed.add(rec["up"])
        for g in rec.get("in", {}).keys():
            observed.add(g)
    if snaps:
        for hrid in (snaps[-1].get("marketData") or {}).keys():
            observed.add(str(hrid))
        if not existed:
            for s in snaps:
                for hrid in (s.get("marketData") or {}).keys():
                    observed.add(str(hrid))

    seed_date = "2026-01-01" if not existed else today_utc
    for hrid in sorted(observed):
        if not hrid or hrid == COIN:
            continue
        if hrid not in first_seen:
            first_seen[hrid] = seed_date
            changed = True

    if changed or not existed:
        fs_path.parent.mkdir(parents=True, exist_ok=True)
        fs_path.write_text(
            json.dumps(dict(sorted(first_seen.items())), ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
    return first_seen


def is_item_new(hrid: str, first_seen: dict[str, str], ref_date: date) -> bool:
    if hrid == COIN:
        return False
    seen_str = first_seen.get(hrid)
    if not seen_str:
        return True
    try:
        seen_date = date.fromisoformat(seen_str[:10])
    except ValueError:
        return True
    return (ref_date - seen_date).days < NEW_ITEM_DAYS


def load_locale_zh_tw(locale_path: Path) -> dict[str, str]:
    """Parse site/official-locale.js to map /items/<slug> -> official zh-TW name."""
    if not locale_path.exists():
        return {}
    try:
        txt = locale_path.read_text(encoding="utf-8")
        idx = txt.find("{")
        if idx < 0:
            return {}
        end = txt.rfind("}")
        if end < idx:
            return {}
        obj = json.loads(txt[idx : end + 1])
        items = obj.get("items") or {}
        out: dict[str, str] = {}
        for slug, arr in items.items():
            if isinstance(arr, list) and arr and arr[0]:
                out[f"/items/{slug}"] = str(arr[0])
        return out
    except Exception as exc:
        print(f"[warn] Failed parsing locale file {locale_path}: {exc}", file=sys.stderr)
        return {}


def item_zh_name(hrid: str, zh_map: dict[str, str], catalog: dict[str, Any]) -> str:
    if hrid in zh_map:
        return zh_map[hrid]
    cat = catalog.get(hrid)
    if isinstance(cat, dict) and cat.get("n"):
        return str(cat["n"])
    return hrid.replace("/items/", "").replace("_", " ").title()


# ---------------------------------------------------------------------------
# 3. Main Scoring Engine
# ---------------------------------------------------------------------------

def _snap_quote(md: dict[str, Any], hrid: str) -> tuple[int | None, int | None, float]:
    d = md.get(hrid)
    if not isinstance(d, dict):
        return None, None, 0.0
    d0 = d.get("0")
    if not isinstance(d0, dict):
        return None, None, 0.0
    a_raw = d0.get("a")
    b_raw = d0.get("b")
    v_raw = d0.get("v")
    a = int(a_raw) if isinstance(a_raw, (int, float)) and a_raw > 0 else None
    b = int(b_raw) if isinstance(b_raw, (int, float)) and b_raw > 0 else None
    v = float(v_raw) if isinstance(v_raw, (int, float)) and v_raw > 0 else 0.0
    return a, b, v


def score_fast_craft(
    snaps: list[dict[str, Any]],
    recipes: dict[str, dict[str, Any]],
    first_seen: dict[str, str],
    cfg: dict[str, Any],
    zh_map: dict[str, str],
    catalog: dict[str, Any],
    recipes_date: str,
    *,
    until: int | None = None,
    batch_min: float = BATCH_MIN,
    night_min: float = NIGHT_MIN,
    max_items: int = MAX_ITEMS,
    slot: float = SLOT,
    min_paper: float = MIN_PAPER,
    min_gph: float = MIN_GPH,
    enforce_batch_time: bool = True,
) -> dict[str, Any]:
    """Evaluate all production recipes against recent 96h snapshots and return compact payload."""
    if until is not None:
        snaps = [s for s in snaps if int(s["api_ts"]) <= until]
    if not snaps:
        raise ValueError("No market snapshots available for scoring")

    latest = snaps[-1]
    latest_ts = int(latest["api_ts"])
    ref_date = datetime.fromtimestamp(latest_ts, tz=timezone.utc).date()

    tax_default = float(cfg.get("default_tax_rate", 0.04))
    special_tax = cfg.get("special_tax_rates") or {}

    profile = {**DEFAULT_CRAFT_PROFILE, **(cfg.get("craft_profile") or {})}
    levels: dict[str, int] = {k: int(v) for k, v in (profile.get("levels") or {}).items()}
    speed = float(profile.get("speed", 1.274))
    efficiency = float(profile.get("efficiency", 0.5779))
    artisan_rate = float(profile.get("artisan", 0.1129))
    gourmet_rate = float(profile.get("gourmet", 0.13548))
    artisan_lvl = float(profile.get("artisan_level", 5.645))

    # Restrict to 96h window: (latest_ts - 96h, latest_ts]
    win_start = latest_ts - 96 * 3600
    snaps_96h = [s for s in snaps if int(s["api_ts"]) > win_start]

    # Pre-aggregate 4 non-overlapping 24h volume buckets across all items
    vol_buckets: dict[str, list[float]] = {}
    ask_series: list[dict[str, int]] = []
    for s in snaps_96h:
        age = latest_ts - int(s["api_ts"])
        b_idx = min(3, max(0, age // 86400))
        md = s.get("marketData") or {}
        asks_t: dict[str, int] = {}
        for hrid in md.keys():
            a, _, v = _snap_quote(md, hrid)
            if a is not None:
                asks_t[hrid] = a
            if v > 0.0:
                arr = vol_buckets.get(hrid)
                if arr is None:
                    arr = [0.0, 0.0, 0.0, 0.0]
                    vol_buckets[hrid] = arr
                arr[b_idx] += v
        ask_series.append(asks_t)

    latest_md = latest.get("marketData") or {}
    latest_mv = latest.get("marketValues") or {}

    def get_vols(hrid: str) -> tuple[float, float]:
        arr = vol_buckets.get(hrid)
        if not arr:
            return 0.0, 0.0
        return arr[0], statistics.median(arr)

    def latest_ask(hrid: str) -> int | None:
        a, _, _ = _snap_quote(latest_md, hrid)
        return a

    rows: list[dict[str, Any]] = []
    total_qualified_all_speeds = 0

    for rec in recipes.values():
        skill = rec["skill"]
        req_lvl = int(rec["lvl"])
        my_lvl = levels.get(skill, 0)
        if my_lvl < req_lvl:
            continue

        out_hrid = rec["out"]
        inputs: dict[str, int] = rec["in"]
        up_hrid: str = rec.get("up") or ""
        n_out = int(rec["n"])
        sec = float(rec["sec"])

        food = skill in ("cooking", "brewing")
        has_artisan = (not food) and (my_lvl >= req_lvl + artisan_lvl)
        artisan = artisan_rate if has_artisan else 0.0
        gourmet = gourmet_rate if food else 0.0
        made = n_out * (1.0 + gourmet)

        out_ask, out_bid, _ = _snap_quote(latest_md, out_hrid)
        if out_ask is None or out_bid is None:
            continue

        cost = unit_cost(inputs, up_hrid or None, latest_ask, artisan, made=made)
        if cost is None or cost <= 0:
            continue

        tax = float(special_tax.get(out_hrid, tax_default))

        # 96h historical M2 profit (using current tax rate)
        m2_hist: list[float] = []
        for asks_t in ask_series:
            a_t = asks_t.get(out_hrid)
            if not a_t:
                continue
            c_t = unit_cost(inputs, up_hrid or None, asks_t.get, artisan, made=made)
            if c_t is None:
                continue
            m2_hist.append(net_sale(a_t, tax) - c_t)

        if len(m2_hist) < MIN_HIST_POINTS:
            continue

        now_m, med_m, dump_m = margins(cost, out_ask, out_bid, m2_hist, tax)

        # 120-day new-item check across output, upgrade, and all non-coin inputs
        rec_items = [out_hrid, *inputs.keys()]
        if up_hrid:
            rec_items.append(up_hrid)
        rec_is_new = any(is_item_new(h, first_seen, ref_date) for h in rec_items if h != COIN)

        if not passes(now_m, med_m, dump_m, rec_is_new):
            continue

        # Volumes & ingredient craftable cap
        vol_24h, vol_med_4d = get_vols(out_hrid)
        eff_ing: dict[str, float] = {}
        for g, cnt in inputs.items():
            if g == COIN:
                continue
            eff_ing[g] = eff_ing.get(g, 0.0) + cnt * (1.0 - artisan) / made
        if up_hrid:
            eff_ing[up_hrid] = eff_ing.get(up_hrid, 0.0) + 1.0 / made

        craftable_24h = float("inf")
        for g, q_per_unit in eff_ing.items():
            gv24, gv4d = get_vols(g)
            craftable_24h = min(craftable_24h, min(gv24, gv4d) / q_per_unit)
        if not math.isfinite(craftable_24h):
            craftable_24h = max(vol_24h, vol_med_4d)

        excess_lvl = max(0.0, my_lvl - req_lvl - (artisan_lvl if has_artisan else 0.0))
        eff_mult = 1.0 + efficiency + excess_lvl * 0.01
        per_hour = (3600.0 / max(3.0, sec / (1.0 + speed))) * eff_mult * made

        small_margin = min(now_m, med_m)

        # Track Opus 15m baseline qualified count (helps monitor patch-to-calm regime shift)
        q_base = batch_qty(vol_24h, vol_med_4d, craftable_24h, per_hour, cost, batch_min=15.0, slot=slot)
        if q_base >= 1 and (small_margin * cost * q_base) >= min_paper:
            total_qualified_all_speeds += 1

        qty = batch_qty(vol_24h, vol_med_4d, craftable_24h, per_hour, cost, batch_min=batch_min, slot=slot)
        if qty < 1:
            continue

        minutes_exact = (qty / per_hour) * 60.0
        if enforce_batch_time and minutes_exact > batch_min:
            continue

        paper = small_margin * cost * qty
        if paper < min_paper:
            continue

        gph = paper / (minutes_exact / 60.0)
        if min_gph > 0.0 and gph < min_gph:
            continue

        # Official market value +10% warning (for ±10% price-band return awareness)
        slug = out_hrid.replace("/items/", "")
        mv_arr = latest_mv.get(slug) if isinstance(latest_mv, dict) else None
        mv0 = mv_arr[0] if isinstance(mv_arr, list) and len(mv_arr) > 0 and mv_arr[0] else None
        over_value = bool(mv0 and mv0 > 0 and out_ask > mv0 * 1.10)

        # Buy list: +5% variance buffer for Artisan-reduced inputs, exact qty for non-artisan / upgrade
        actions_needed = qty / made
        buy_list: list[list[Any]] = []
        coin_cost = 0
        if up_hrid:
            up_ask = latest_ask(up_hrid) or 0
            buy_list.append([item_zh_name(up_hrid, zh_map, catalog), int(math.ceil(actions_needed)), up_ask, True])
        for g, cnt in inputs.items():
            if g == COIN:
                coin_cost = int(math.ceil(cnt * actions_needed * (1.0 - artisan)))
                continue
            g_ask = latest_ask(g) or 0
            if artisan > 0.0:
                buy_q = int(math.ceil(cnt * actions_needed * (1.0 - artisan) * 1.05))
            else:
                buy_q = int(math.ceil(cnt * actions_needed))
            buy_list.append([item_zh_name(g, zh_map, catalog), buy_q, g_ask, False])

        rows.append(
            {
                "hrid": out_hrid,
                "name": item_zh_name(out_hrid, zh_map, catalog),
                "skill": skill,
                "tonight": False,
                "qty": qty,
                "minutes": round(minutes_exact, 1),
                "_minutes_exact": minutes_exact,
                "unit_cost": round(cost),
                "total_cost": round(cost * qty),
                "go_price": go_price(cost, tax),
                "keep_price": keep_price(cost, tax),
                "ask": out_ask,
                "bid": out_bid,
                "now": round(now_m, 4),
                "med": round(med_m, 4),
                "dump": round(dump_m, 4),
                "paper": round(paper),
                "expect": round(paper * HAIRCUT),
                "gph": round(gph),
                "over_value": over_value,
                "coin_cost": coin_cost,
                "buy": buy_list,
            }
        )

    rows.sort(key=lambda r: -r["paper"])
    rows_for_pick = [dict(r, minutes=r["_minutes_exact"]) for r in rows]
    picked = pick_tonight(rows_for_pick, night_min=night_min, max_items=max_items, min_paper=min_paper)
    picked_hrids = {r["hrid"] for r in picked}

    clean_rows: list[dict[str, Any]] = []
    for r in rows[:MAX_OUTPUT_ROWS]:
        r_out = {k: v for k, v in r.items() if not k.startswith("_")}
        r_out["tonight"] = r_out["hrid"] in picked_hrids
        clean_rows.append(r_out)

    return {
        "api_ts": latest_ts,
        "tax": tax_default,
        "count": len(rows),
        "total_qualified_all_speeds": total_qualified_all_speeds,
        "recipes_date": recipes_date,
        "params": {
            "slot": int(slot),
            "batch_min": batch_min,
            "night_min": night_min,
            "max_items": max_items,
            "min_gph": int(min_gph),
            "min_margin": MIN_MARGIN,
            "max_dump_loss": MAX_DUMP_LOSS,
            "haircut": HAIRCUT,
        },
        "rows": clean_rows,
    }


# ---------------------------------------------------------------------------
# 4. CLI Entrypoint
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MWI v2.6 Ultra-Fast Craft Radar")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--data-dir", required=True, help="Path to data directory (e.g. _data_branch/data)")
    parser.add_argument("--out", required=True, help="Output JSON path (e.g. site/data/latest_fast_craft.json)")
    parser.add_argument("--until", type=int, default=None, help="Only evaluate snapshots with api_ts <= until")
    parser.add_argument("--locale-file", default=None, help="Optional path to site/official-locale.js")
    parser.add_argument("--recipes-override", default=None, help="Optional local actionDetailMap.json path for testing")
    parser.add_argument("--opus-baseline", action="store_true", help="Run Opus 5.2 baseline (15m/30m, min_gph=0)")
    parser.add_argument("--batch-min", type=float, default=None, help="Override max minutes per batch")
    parser.add_argument("--night-min", type=float, default=None, help="Override max minutes per night")
    parser.add_argument("--min-gph", type=float, default=None, help="Override minimum paper GP/h")
    parser.add_argument("--slot", type=float, default=None, help="Override slot capital cap")
    args = parser.parse_args(argv)

    cfg_path = Path(args.config)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    data_dir = Path(args.data_dir)
    out_path = Path(args.out)

    retention_days = int(cfg.get("retention_days", 30))
    snaps = load_raw_snapshots(data_dir, retention_days=retention_days)
    if args.until is not None:
        snaps = [s for s in snaps if int(s["api_ts"]) <= args.until]
    if not snaps:
        print("[error] No raw snapshots found.", file=sys.stderr)
        return 1

    latest_ts = int(snaps[-1]["api_ts"])
    today_utc = datetime.fromtimestamp(latest_ts, tz=timezone.utc).strftime("%Y-%m-%d")

    catalog: dict[str, Any] = {}
    cat_path = data_dir / "item_catalog.json"
    if cat_path.exists():
        try:
            catalog = json.loads(cat_path.read_text(encoding="utf-8")).get("items") or {}
        except Exception:
            catalog = {}

    raw_override = None
    if args.recipes_override:
        try:
            raw_override = json.loads(Path(args.recipes_override).read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[warn] Failed parsing --recipes-override: {exc}", file=sys.stderr)
            raw_override = {}

    action_url = str(cfg.get("action_detail_url") or DEFAULT_ACTION_DETAIL_URL)
    recipes, recipes_date = load_or_refresh_recipes(
        data_dir,
        action_url,
        now_ts=latest_ts if args.until is not None else int(time.time()),
        raw_override=raw_override,
    )
    first_seen = load_or_update_first_seen(data_dir, recipes, snaps, catalog, today_utc)

    locale_path = Path(args.locale_file) if args.locale_file else (SCRIPT_DIR.parent / "site" / "official-locale.js")
    zh_map = load_locale_zh_tw(locale_path)

    if args.opus_baseline:
        batch_min = 15.0 if args.batch_min is None else args.batch_min
        night_min = 30.0 if args.night_min is None else args.night_min
        min_gph = 0.0 if args.min_gph is None else args.min_gph
        enforce_batch_time = False
    else:
        batch_min = BATCH_MIN if args.batch_min is None else args.batch_min
        night_min = NIGHT_MIN if args.night_min is None else args.night_min
        min_gph = MIN_GPH if args.min_gph is None else args.min_gph
        enforce_batch_time = True

    slot = SLOT if args.slot is None else args.slot

    payload = score_fast_craft(
        snaps,
        recipes,
        first_seen,
        cfg,
        zh_map,
        catalog,
        recipes_date,
        until=args.until,
        batch_min=batch_min,
        night_min=night_min,
        slot=slot,
        min_gph=min_gph,
        enforce_batch_time=enforce_batch_time,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    out_path.write_text(raw_json, encoding="utf-8")
    tonight_cnt = sum(1 for r in payload["rows"] if r["tonight"])
    print(
        f"[fast_craft] api_ts={payload['api_ts']} rows={len(payload['rows'])}/{payload['count']} "
        f"(all_speeds={payload['total_qualified_all_speeds']}, tonight={tonight_cnt}) "
        f"size={len(raw_json.encode('utf-8'))}B -> {out_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
