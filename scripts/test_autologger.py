#!/usr/bin/env python3
"""
Zero-dependency verification suite for MWI Cross-Device Auto-Logger & Dashboard Gist/FIFO Integration.

Verifies:
1. userscript/mwi-flip-autologger.user.js metadata, syntax balance, read-only guarantee, zero hardcoded secrets.
2. site/index.html HTML structure, zero duplicate DOM IDs, JS balance, preserved v2.2/Route A/trilingual features, Gist + FIFO integration.
3. Exact reference CRDT idempotent merge (commutativity, associativity, idempotency, partial fills across PC A + iPhone + PC B, ignoredIds LWW).
4. Exact FIFO settlement engine (per-unit floor tax 4% & 18% cowbell, multi-lot partial match, self-use & drop-sell isolation, enhancement separation).
"""

from __future__ import annotations

import json
import math
import re
import sys
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
USERSCRIPT_PATH = ROOT / "userscript" / "mwi-flip-autologger.user.js"
SITE_INDEX_PATH = ROOT / "site" / "index.html"

SPECIAL_TAX_HRIDS = {
    "/items/cowbell": 0.18,
    "/items/bag_of_10_cowbells": 0.18,
}


# =============================================================================
# JS Structural Lexer (handles strings, template literals, comments, regexes)
# =============================================================================
def check_js_balance(js_code: str, label: str) -> None:
    stack: list[tuple[str, int]] = []
    pairs = {"{": "}", "(": ")", "[": "]"}
    closing = {"}": "{", ")": "(", "]": "["}
    i, n = 0, len(js_code)
    line = 1
    in_single = in_double = in_line_comment = in_block_comment = False
    template_expr_depths: list[int] = []
    in_template = False
    prev_sig = ""

    def can_start_regex(prev: str) -> bool:
        return prev in ("", "(", "[", "{", ",", ";", ":", "=", "!", "&", "|", "?", "+", "-", "*", "%", "~", "^", "\n")

    while i < n:
        ch = js_code[i]
        nxt = js_code[i + 1] if i + 1 < n else ""

        if ch == "\n":
            line += 1
            if in_line_comment:
                in_line_comment = False
            i += 1
            continue

        if in_line_comment:
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue

        if in_single:
            if ch == "\\":
                i += 2
            elif ch == "'":
                in_single = False
                prev_sig = "'"
                i += 1
            else:
                i += 1
            continue

        if in_double:
            if ch == "\\":
                i += 2
            elif ch == '"':
                in_double = False
                prev_sig = '"'
                i += 1
            else:
                i += 1
            continue

        if in_template:
            if ch == "\\":
                i += 2
                continue
            if ch == "`":
                in_template = False
                prev_sig = "`"
                i += 1
                continue
            if ch == "$" and nxt == "{":
                in_template = False
                template_expr_depths.append(len(stack))
                stack.append(("{", line))
                prev_sig = "{"
                i += 2
                continue
            i += 1
            continue

        # Normal JS code
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "`":
            in_template = True
            i += 1
            continue

        # Regex literal detection
        if ch == "/" and can_start_regex(prev_sig):
            j = i + 1
            in_cls = False
            found_end = False
            while j < n and js_code[j] != "\n":
                rc = js_code[j]
                if rc == "\\":
                    j += 2
                    continue
                if rc == "[":
                    in_cls = True
                elif rc == "]":
                    in_cls = False
                elif rc == "/" and not in_cls:
                    found_end = True
                    j += 1
                    while j < n and js_code[j].isalpha():
                        j += 1
                    break
                j += 1
            if found_end:
                prev_sig = "/"
                i = j
                continue

        if ch in pairs:
            stack.append((ch, line))
            prev_sig = ch
        elif ch in closing:
            assert stack and stack[-1][0] == closing[ch], (
                f"{label}: Unmatched '{ch}' at line {line}; top={stack[-1] if stack else None}"
            )
            stack.pop()
            if ch == "}" and template_expr_depths and len(stack) == template_expr_depths[-1]:
                template_expr_depths.pop()
                in_template = True
                prev_sig = ""
            else:
                prev_sig = ch
        elif not ch.isspace():
            if ch.isalnum() or ch in ("_", "$"):
                # Check if previous token is return/case/throw/in/of/typeof/new
                m = re.match(r"[A-Za-z0-9_$]+", js_code[i:])
                word = m.group(0) if m else ch
                if word in ("return", "case", "throw", "in", "of", "typeof", "new", "else", "yield"):
                    prev_sig = "="
                else:
                    prev_sig = "a"
                i += len(word)
                continue
            prev_sig = ch
        i += 1

    assert not in_single and not in_double and not in_template and not in_block_comment, (
        f"{label}: Unclosed literal/comment at EOF"
    )
    assert not stack, f"{label}: Unclosed brackets at EOF: {stack[:5]}"


# =============================================================================
# Reference CRDT Merge & FIFO Engine (exact match to JS implementation)
# =============================================================================
def net_sale(price: float, tax: float) -> int:
    return math.floor(price * (1.0 - tax) + 1e-9)


def get_tax_rate(item_hrid: str) -> float:
    return SPECIAL_TAX_HRIDS.get(item_hrid, 0.04)


def is_filled_status(s: str) -> bool:
    low = (s or "").lower()
    return low == "filled" or low.endswith("/filled")


def min_pos(a: int, b: int) -> int:
    if a > 0 and b > 0:
        return min(a, b)
    return a if a > 0 else (b if b > 0 else 0)


def status_rank(s: str) -> int:
    low = (s or "").lower()
    if is_filled_status(low):
        return 4
    if "cancel" in low or "expir" in low:
        return 3
    if "closed_absent" in low:
        return 2
    if "active" in low:
        return 1
    return 0


def resolve_status(sa: str, sb: str, filled_qty: int, order_qty: int, cancelled: bool, terminal: bool) -> str:
    if order_qty > 0 and filled_qty >= order_qty:
        return "/market_listing_status/filled"
    if cancelled:
        return "/market_listing_status/cancelled"
    best = sb if status_rank(sb) > status_rank(sa) else sa
    if not best:
        best = "/market_listing_status/closed_absent" if terminal else "/market_listing_status/active"
    if terminal and status_rank(best) < 2:
        best = "/market_listing_status/closed_absent"
    return best


def normalize_fills(fills_list: list[dict], filled_qty: int, fallback_ts: int) -> list[dict]:
    by_qty: dict[int, int] = {}
    for f in fills_list or []:
        q = max(0, int(f.get("qty", 0)))
        ts = int(f.get("ts", 0))
        if q <= 0 or ts <= 0:
            continue
        if q not in by_qty or ts < by_qty[q]:
            by_qty[q] = ts
    max_f = max(0, int(filled_qty))
    if max_f > 0:
        max_seen = max(by_qty.keys(), default=0)
        if max_seen < max_f and fallback_ts > 0:
            if max_f not in by_qty or fallback_ts < by_qty[max_f]:
                by_qty[max_f] = fallback_ts
    if not by_qty:
        return []
    sorted_pts = [{"qty": q, "ts": by_qty[q]} for q in sorted(by_qty.keys())]
    kept_rev = []
    min_ts = math.inf
    for pt in reversed(sorted_pts):
        if pt["ts"] < min_ts:
            kept_rev.append(pt)
            min_ts = pt["ts"]
    kept_rev.reverse()
    return kept_rev


def normalize_order(raw: dict) -> dict:
    oid = str(raw["id"]).strip()
    created_at = int(raw.get("createdAt", 0) or 0)
    first_seen_at = int(raw.get("firstSeenAt", created_at) or created_at)
    last_updated_at = max(first_seen_at, int(raw.get("lastUpdatedAt", first_seen_at) or first_seen_at))
    order_qty = max(0, int(raw.get("orderQty", 0)))
    raw_filled = max(0, int(raw.get("filledQty", 0)))
    fills = normalize_fills(raw.get("fills", []), raw_filled, int(raw.get("lastFilledAt", 0) or last_updated_at))
    filled_qty = max(raw_filled, fills[-1]["qty"]) if fills else raw_filled
    first_filled_at = fills[0]["ts"] if fills else (int(raw.get("firstFilledAt", last_updated_at)) if filled_qty > 0 else 0)
    last_filled_at = fills[-1]["ts"] if fills else (int(raw.get("lastFilledAt", last_updated_at)) if filled_qty > 0 else 0)
    cancelled = bool(raw.get("cancelled", False))
    terminal = bool(raw.get("terminal", False)) or cancelled or (order_qty > 0 and filled_qty >= order_qty) or status_rank(raw.get("status", "")) >= 2
    status = resolve_status(raw.get("status", ""), "", filled_qty, order_qty, cancelled, terminal)
    return {
        "id": oid,
        "charId": str(raw.get("charId", "")),
        "itemHrid": str(raw["itemHrid"]),
        "enh": max(0, min(20, int(raw.get("enh", 0)))),
        "isSell": bool(raw.get("isSell", False)),
        "price": float(raw.get("price", 0)),
        "orderQty": max(order_qty, filled_qty),
        "filledQty": filled_qty,
        "unclaimedItems": max(0, int(raw.get("unclaimedItems", 0))),
        "unclaimedCoins": max(0.0, float(raw.get("unclaimedCoins", 0))),
        "status": status,
        "terminal": terminal,
        "cancelled": cancelled,
        "createdAt": created_at,
        "firstSeenAt": first_seen_at,
        "lastUpdatedAt": last_updated_at,
        "firstFilledAt": first_filled_at,
        "lastFilledAt": last_filled_at,
        "fills": fills,
    }


def merge_orders(a_raw: dict | None, b_raw: dict | None) -> dict:
    if not a_raw:
        return normalize_order(b_raw)
    if not b_raw:
        return normalize_order(a_raw)
    a, b = normalize_order(a_raw), normalize_order(b_raw)
    newer = b if b["lastUpdatedAt"] > a["lastUpdatedAt"] else a
    filled_base = max(a["filledQty"], b["filledQty"])
    order_qty = max(a["orderQty"], b["orderQty"], filled_base)
    last_updated_at = max(a["lastUpdatedAt"], b["lastUpdatedAt"])
    fills = normalize_fills(a["fills"] + b["fills"], filled_base, last_updated_at)
    filled_qty = max(filled_base, fills[-1]["qty"]) if fills else filled_base
    first_filled_at = fills[0]["ts"] if fills else (
        min(a["firstFilledAt"], b["firstFilledAt"]) if (a["firstFilledAt"] > 0 and b["firstFilledAt"] > 0)
        else (a["firstFilledAt"] or b["firstFilledAt"])
    )
    last_filled_at = fills[-1]["ts"] if fills else max(a["lastFilledAt"], b["lastFilledAt"])
    cancelled = a["cancelled"] or b["cancelled"]
    terminal = a["terminal"] or b["terminal"] or cancelled or (order_qty > 0 and filled_qty >= order_qty)
    status = resolve_status(a["status"], b["status"], filled_qty, order_qty, cancelled, terminal)
    price = newer["price"]
    if price <= 0:
        price = max(a["price"], b["price"])
    elif a["lastUpdatedAt"] == b["lastUpdatedAt"]:
        price = max(a["price"], b["price"])
    unclaimed_items = min(a["unclaimedItems"], b["unclaimedItems"]) if a["lastUpdatedAt"] == b["lastUpdatedAt"] else newer["unclaimedItems"]
    unclaimed_coins = min(a["unclaimedCoins"], b["unclaimedCoins"]) if a["lastUpdatedAt"] == b["lastUpdatedAt"] else newer["unclaimedCoins"]
    return {
        "id": a["id"],
        "charId": a["charId"] or b["charId"],
        "itemHrid": a["itemHrid"] or b["itemHrid"],
        "enh": max(a["enh"], b["enh"]),
        "isSell": a["isSell"],
        "price": price,
        "orderQty": order_qty,
        "filledQty": filled_qty,
        "unclaimedItems": unclaimed_items,
        "unclaimedCoins": unclaimed_coins,
        "status": status,
        "terminal": terminal,
        "cancelled": cancelled,
        "createdAt": min_pos(a["createdAt"], b["createdAt"]),
        "firstSeenAt": min_pos(a["firstSeenAt"], b["firstSeenAt"]),
        "lastUpdatedAt": last_updated_at,
        "firstFilledAt": first_filled_at,
        "lastFilledAt": last_filled_at,
        "fills": fills,
    }


def merge_ignored_entry(a: dict | bool | None, b: dict | bool | None) -> dict:
    def norm(v):
        if v is None:
            return None
        if isinstance(v, bool):
            return {"ignored": v, "updatedAt": 0}
        return {"ignored": bool(v["ignored"]), "updatedAt": int(v.get("updatedAt", 0))}

    na, nb = norm(a), norm(b)
    if not na:
        return nb
    if not nb:
        return na
    if nb["updatedAt"] > na["updatedAt"]:
        return nb
    if na["updatedAt"] > nb["updatedAt"]:
        return na
    return {"ignored": na["ignored"] or nb["ignored"], "updatedAt": na["updatedAt"]}


def merge_ledgers(a: dict, b: dict) -> dict:
    out = {
        "schema": "mwi_flip_ledger_v1",
        "updatedAt": max(int(a.get("updatedAt", 0)), int(b.get("updatedAt", 0))),
        "characters": {},
        "orders": {},
        "ignoredIds": {},
    }
    for cid in sorted(set(a.get("characters", {})) | set(b.get("characters", {}))):
        ca, cb = a.get("characters", {}).get(cid), b.get("characters", {}).get(cid)
        if not ca:
            out["characters"][cid] = dict(cb)
        elif not cb:
            out["characters"][cid] = dict(ca)
        else:
            newer = cb if cb.get("lastSeenAt", 0) > ca.get("lastSeenAt", 0) else ca
            out["characters"][cid] = {
                "id": cid,
                "name": newer.get("name") or ca.get("name") or cb.get("name") or "",
                "lastSeenAt": max(ca.get("lastSeenAt", 0), cb.get("lastSeenAt", 0)),
            }
    for oid in sorted(set(a.get("orders", {})) | set(b.get("orders", {}))):
        out["orders"][oid] = merge_orders(a.get("orders", {}).get(oid), b.get("orders", {}).get(oid))
    for oid in sorted(set(a.get("ignoredIds", {})) | set(b.get("ignoredIds", {}))):
        out["ignoredIds"][oid] = merge_ignored_entry(a.get("ignoredIds", {}).get(oid), b.get("ignoredIds", {}).get(oid))
    return out


def parse_remote_gist_file_strict(file_entry: dict | None, raw_fetch_result: tuple[int, str] | None = None) -> tuple[dict, bool]:
    """Reference P0-2 parser: MUST abort (raise ValueError) on truncated failure, corrupted JSON, or unsupported schema."""
    empty = {"schema": "mwi_flip_ledger_v1", "updatedAt": 0, "characters": {}, "orders": {}, "ignoredIds": {}}
    if not file_entry:
        return empty, False
    content_str = file_entry.get("content", "") if isinstance(file_entry.get("content"), str) else ""
    if file_entry.get("truncated"):
        if not file_entry.get("raw_url"):
            raise ValueError("GIST_TRUNCATED_NO_RAW_URL")
        if raw_fetch_result is None:
            raise ValueError("GIST_TRUNCATED_FETCH_FAILED")
        status, raw_text = raw_fetch_result
        if status < 200 or status >= 300 or not (raw_text or "").strip():
            raise ValueError(f"GIST_TRUNCATED_FETCH_FAILED_{status}")
        content_str = raw_text
    if not content_str.strip():
        return empty, False
    try:
        parsed = json.loads(content_str)
    except Exception as exc:
        raise ValueError("GIST_CORRUPTED_JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("GIST_UNRECOGNIZED_JSON")
    if len(parsed) == 0:
        return empty, False
    if parsed.get("schema") == "mwi_flip_ledger_v1":
        return parsed, True
    raise ValueError("GIST_UNSUPPORTED_SCHEMA")


def compute_fifo_settlement(ledger: dict) -> dict:
    orders = ledger.get("orders", {})
    ignored_map = ledger.get("ignoredIds", {})

    def is_ignored(oid: str) -> bool:
        e = ignored_map.get(oid)
        if e is None:
            return False
        return e if isinstance(e, bool) else bool(e.get("ignored", False))

    active_orders = []
    ignored_orders = []
    events_by_bucket: dict[str, list[dict]] = {}

    for oid, o_raw in orders.items():
        o = normalize_order({**o_raw, "id": oid})
        key = f"{o['itemHrid']}#{o['enh']}"
        bucket_key = f"{o['charId'] or '_'}|{key}"
        if is_ignored(oid):
            ignored_orders.append({**o, "key": key, "bucketKey": bucket_key})
            continue
        if not o["terminal"]:
            active_orders.append({**o, "key": key, "bucketKey": bucket_key})
        if o["filledQty"] > 0:
            fills = normalize_fills(o["fills"], o["filledQty"], o["lastFilledAt"] or o["lastUpdatedAt"] or o["createdAt"])
            prev_q = 0
            chunks = []
            for f in fills:
                dq = f["qty"] - prev_q
                if dq > 0:
                    chunks.append({"qty": dq, "ts": f["ts"]})
                prev_q = f["qty"]
            if prev_q < o["filledQty"]:
                chunks.append({"qty": o["filledQty"] - prev_q, "ts": o["lastFilledAt"] or o["lastUpdatedAt"] or o["createdAt"]})
            events_by_bucket.setdefault(bucket_key, [])
            for ch in chunks:
                events_by_bucket[bucket_key].append({
                    "orderId": o["id"],
                    "charId": o["charId"],
                    "itemHrid": o["itemHrid"],
                    "enh": o["enh"],
                    "key": key,
                    "bucketKey": bucket_key,
                    "isSell": o["isSell"],
                    "price": o["price"],
                    "qty": ch["qty"],
                    "ts": ch["ts"],
                    "createdAt": o["createdAt"],
                })

    raw_matches = []
    open_lots = []
    unmatched_sells = []

    for bucket_key, evs in events_by_bucket.items():
        evs.sort(key=lambda e: (e["ts"], 1 if e["isSell"] else 0, e["createdAt"], e["orderId"]))
        buy_q: list[dict] = []
        for ev in evs:
            if not ev["isSell"]:
                buy_created = min(ev["createdAt"], ev["ts"]) if ev["createdAt"] > 0 else ev["ts"]
                buy_q.append({
                    "orderId": ev["orderId"],
                    "charId": ev["charId"],
                    "itemHrid": ev["itemHrid"],
                    "enh": ev["enh"],
                    "key": ev["key"],
                    "bucketKey": bucket_key,
                    "buyPrice": ev["price"],
                    "remainingQty": ev["qty"],
                    "buyTs": ev["ts"],
                    "buyCreatedAt": buy_created,
                })
            else:
                rem = ev["qty"]
                tax = get_tax_rate(ev["itemHrid"])
                net_unit = net_sale(ev["price"], tax)
                while rem > 0 and buy_q:
                    lot = buy_q[0]
                    take = min(rem, lot["remainingQty"])
                    cost = lot["buyPrice"] * take
                    net_sell = net_unit * take
                    profit = (net_unit - lot["buyPrice"]) * take
                    hold_h = max(0.0, (ev["ts"] - lot["buyTs"]) / 3_600_000.0)
                    cycle_h = max(hold_h, (ev["ts"] - (lot["buyCreatedAt"] or lot["buyTs"])) / 3_600_000.0)
                    raw_matches.append({
                        "buyOrderId": lot["orderId"],
                        "sellOrderId": ev["orderId"],
                        "charId": ev["charId"],
                        "key": ev["key"],
                        "bucketKey": bucket_key,
                        "qty": take,
                        "buyPrice": lot["buyPrice"],
                        "sellPrice": ev["price"],
                        "tax": tax,
                        "netSellUnit": net_unit,
                        "costGP": cost,
                        "netSellGP": net_sell,
                        "profitGP": profit,
                        "roi": (net_unit - lot["buyPrice"]) / lot["buyPrice"] if lot["buyPrice"] > 0 else 0.0,
                        "buyCreatedAt": lot["buyCreatedAt"],
                        "buyTs": lot["buyTs"],
                        "sellTs": ev["ts"],
                        "holdHours": hold_h,
                        "cycleHours": cycle_h,
                    })
                    lot["remainingQty"] -= take
                    rem -= take
                    if lot["remainingQty"] <= 0:
                        buy_q.pop(0)
                if rem > 0:
                    unmatched_sells.append({
                        "orderId": ev["orderId"],
                        "charId": ev["charId"],
                        "key": ev["key"],
                        "bucketKey": bucket_key,
                        "price": ev["price"],
                        "qty": rem,
                        "ts": ev["ts"],
                    })
        for lot in buy_q:
            if lot["remainingQty"] > 0:
                open_lots.append(lot)

    # Coalesce partial-fill slices sharing (buyOrderId, sellOrderId)
    coalesced: dict[tuple[str, str], dict] = {}
    for m in raw_matches:
        ck = (m["buyOrderId"], m["sellOrderId"])
        if ck not in coalesced:
            coalesced[ck] = {**m, "_holdNum": m["holdHours"] * m["qty"], "_cycleNum": m["cycleHours"] * m["qty"]}
        else:
            ex = coalesced[ck]
            ex["qty"] += m["qty"]
            ex["costGP"] += m["costGP"]
            ex["netSellGP"] += m["netSellGP"]
            ex["profitGP"] += m["profitGP"]
            ex["buyCreatedAt"] = min_pos(ex["buyCreatedAt"], m["buyCreatedAt"])
            ex["buyTs"] = min(ex["buyTs"], m["buyTs"])
            ex["sellTs"] = max(ex["sellTs"], m["sellTs"])
            ex["_holdNum"] += m["holdHours"] * m["qty"]
            ex["_cycleNum"] += m["cycleHours"] * m["qty"]
            ex["holdHours"] = ex["_holdNum"] / max(1, ex["qty"])
            ex["cycleHours"] = ex["_cycleNum"] / max(1, ex["qty"])
            ex["roi"] = ex["profitGP"] / ex["costGP"] if ex["costGP"] > 0 else 0.0
    matched = [{k: v for k, v in item.items() if not k.startswith("_")} for item in coalesced.values()]

    return {
        "activeOrders": active_orders,
        "openLots": open_lots,
        "matchedFlips": matched,
        "unmatchedSells": unmatched_sells,
        "ignoredOrders": ignored_orders,
    }


# =============================================================================
# Test Cases
# =============================================================================
def test_userscript_static_and_security() -> None:
    assert USERSCRIPT_PATH.exists(), f"Missing {USERSCRIPT_PATH}"
    src = USERSCRIPT_PATH.read_text(encoding="utf-8")

    # Metadata checks (P0-3: production live server ONLY, NO test.milkywayidle.com)
    header_m = re.search(r"// ==UserScript==(.*?)// ==/UserScript==", src, re.S)
    assert header_m, "Missing ==UserScript== header block"
    hdr = header_m.group(1)
    assert "test.milkywayidle.com" not in hdr, "P0-3 VIOLATION: test.milkywayidle.com MUST NOT be in @match!"
    for req in [
        "@run-at       document-start",
        "@match        https://www.milkywayidle.com/*",
        "@grant        GM_xmlhttpRequest",
        "@grant        GM_getValue",
        "@grant        GM_setValue",
        "@grant        unsafeWindow",
        "@connect      api.github.com",
    ]:
        # Allow flexible whitespace between directive and value
        key, val = req.split(None, 1)
        assert re.search(rf"//\s*{re.escape(key)}\s+{re.escape(val)}(?=\s|$)", hdr, re.M), f"Missing header directive: {key} {val}"

    # JS syntax balance
    check_js_balance(src, "userscript")

    # Security: zero hardcoded real GitHub tokens or Gist IDs
    assert not re.search(r"ghp_[A-Za-z0-9]{20,}", src), "Hardcoded classic PAT found in userscript!"
    assert not re.search(r"github_pat_[A-Za-z0-9_]{20,}", src), "Hardcoded fine-grained PAT found in userscript!"
    assert not re.search(r"console\.(log|info|warn|error|debug)\s*\([^)]*(token|Authorization)", src, re.I), (
        "Console logging of token/Authorization detected!"
    )

    # P0-1: Zero dynamic interpolation in ANY innerHTML assignment in userscript
    assert not re.search(r"uiRefs\.meta\.innerHTML", src), "P0-1 VIOLATION: uiRefs.meta must not use innerHTML!"
    for m_ih in re.finditer(r"innerHTML\s*=\s*([^;]+);", src, re.S):
        rhs = m_ih.group(1)
        assert "${" not in rhs and "lastErrorMsg" not in rhs and "currentCharName" not in rhs, (
            f"P0-1 VIOLATION: dynamic interpolation in userscript innerHTML: {rhs[:80]}"
        )

    # P0-2: Truncated / corrupted / unsupported schema abort guards
    for abort_code in [
        "GIST_TRUNCATED_NO_RAW_URL",
        "GIST_TRUNCATED_FETCH_FAILED_",
        "GIST_CORRUPTED_JSON",
        "GIST_UNSUPPORTED_SCHEMA",
    ]:
        assert abort_code in src, f"P0-2 VIOLATION: missing abort guard {abort_code} in userscript"

    # P0-3: Reject test server WebSocket URLs
    assert "api-test." in src and "test.milkywayidle" in src, "P0-3 VIOLATION: missing test-server WS rejection!"

    # P1-1: Never mirror PAT to localStorage when GM_setValue succeeds
    storage_set_m = re.search(r"function storageSet\s*\([^)]*\)\s*\{(.*?)\n  \}", src, re.S)
    assert storage_set_m and "return;" in storage_set_m.group(1), "P1-1 VIOLATION: storageSet must return after GM_setValue!"

    # P1-2 & P2: Exact UTF-8 keepalive limit & omit data on null body
    assert "utf8ByteLength" in src and "60000" in src, "P1-2 VIOLATION: missing exact UTF-8 60KB keepalive guard!"
    assert "if (body != null) req.data = body;" in src, "P2 VIOLATION: gmXhr must omit data when body == null!"

    # P1-4: iOS Safari mobile polish (16px input, dvh scroll, safe-area-inset-right)
    assert "font-size: 16px;" in src and "100dvh" in src and "safe-area-inset-right" in src, (
        "P1-4 VIOLATION: missing iPhone Safari mobile CSS hardening!"
    )

    # P1-6: Pure deterministic normalizeOrder (no Date.now() inside normalizeOrder) & cfgEpoch guard
    norm_us_m = re.search(r"function normalizeOrder\s*\([^)]*\)\s*\{(.*?)\n  \}", src, re.S)
    assert norm_us_m and "Date.now" not in norm_us_m.group(1), "P1-6 VIOLATION: Date.now() inside userscript normalizeOrder!"
    assert "cfgEpoch" in src, "P1-6 VIOLATION: missing cfgEpoch mid-flight guard in userscript!"

    # P2: Exact filled status suffix check (not .includes('filled'))
    assert "isFilledStatus" in src and ".includes('filled')" not in src, "P2 VIOLATION: loose .includes('filled') found!"

    # 100% Read-Only passive WS guarantees
    assert "MessageEvent" in src and "WeakSet" in src and "milkywayidle" in src, "Missing passive WS hook components"
    assert "init_character_data" in src and "market_listings_updated" in src, "Missing MWI WS message types"
    assert "endMarketListings" in src and "myMarketListings" in src, "Missing MWI listing fields"
    assert not re.search(r"\.\s*send\s*\(", src), "FORBIDDEN: .send( call found in read-only userscript!"
    assert not re.search(r"\.\s*click\s*\(", src), "FORBIDDEN: .click() call found in read-only userscript!"

    # Dual transport, dual storage, mobile lifecycle, CRDT v2 schema (with v1 read compat)
    for token in [
        "GM_xmlhttpRequest", "fetch", "GM_getValue", "GM_setValue", "localStorage",
        "visibilitychange", "pagehide", "mwi_flip_ledger_v2", "mwi_flip_ledger_v1", "mwi_flip_ledger.json",
        "REDACTED_ID", "canonicalSemanticKey", "mergeLedgers", "prunedIds", "PRUNE_AGE_AGGRESSIVE_MS",
    ]:
        assert token in src, f"Missing expected userscript symbol: {token}"

    # No 萬/億 gold units
    assert "萬" not in src and "億" not in src, "Forbidden gold unit (萬/億) in userscript!"
    print("[PASS] 1. Userscript header (prod-only), JS balance, P0/P1/P2 hardening & 100% read-only hook OK")


def test_site_index_html_and_preservation() -> None:
    assert SITE_INDEX_PATH.exists(), f"Missing {SITE_INDEX_PATH}"
    html = SITE_INDEX_PATH.read_text(encoding="utf-8")

    # Parse HTML and verify zero duplicate DOM IDs
    ids: list[str] = []
    scripts: list[str] = []
    tag_stack: list[str] = []
    void_tags = {"meta", "link", "input", "br", "hr", "img", "source", "area", "base", "col", "embed", "param", "track", "wbr"}

    class StrictChecker(HTMLParser):
        def __init__(self):
            super().__init__()
            self.in_script = False
            self.cur_script: list[str] = []

        def handle_starttag(self, tag, attrs):
            attr_dict = dict(attrs)
            if "id" in attr_dict and attr_dict["id"]:
                ids.append(attr_dict["id"])
            if tag == "script":
                self.in_script = True
                self.cur_script = []
            if tag not in void_tags:
                tag_stack.append(tag)

        def handle_endtag(self, tag):
            if tag == "script":
                self.in_script = False
                scripts.append("".join(self.cur_script))
            if tag not in void_tags:
                assert tag_stack and tag_stack[-1] == tag, f"Mismatched closing tag </{tag}>; open={tag_stack[-5:]}"
                tag_stack.pop()

        def handle_data(self, data):
            if self.in_script:
                self.cur_script.append(data)

    parser = StrictChecker()
    parser.feed(html)
    assert not tag_stack, f"Unclosed HTML tags at EOF: {tag_stack}"

    dup_ids = {k: v for k, v in Counter(ids).items() if v > 1}
    assert not dup_ids, f"Duplicate DOM IDs in site/index.html: {dup_ids}"

    # Verify JS balance inside inline <script> blocks
    inline_scripts = [s for s in scripts if s.strip()]
    assert len(inline_scripts) >= 1, "No inline script found in site/index.html"
    for idx, sc in enumerate(inline_scripts):
        check_js_balance(sc, f"site/index.html script#{idx}")

    # Zero hardcoded GitHub secrets
    assert not re.search(r"ghp_[A-Za-z0-9]{20,}", html), "Hardcoded classic PAT found in site/index.html!"
    assert not re.search(r"github_pat_[A-Za-z0-9_]{20,}", html), "Hardcoded fine-grained PAT found in site/index.html!"

    # Preserved existing features (v2.3: manual localStorage journal removed in favor of 100% Gist auto-ledger)
    for required_existing in [
        "selLang", "btnGlossary", "selMaxPoolShare", "official-locale.js",
        "locItemName", "ANCHOR_DRIVER_DROP", "btnExportJournal",
        "getExitPlaybook", "noindex, nofollow",
    ]:
        assert required_existing in html, f"Regressed existing feature in site/index.html: {required_existing}"

    # Verify manual journal legacy elements are cleanly removed
    for removed_legacy in [
        "openPositionsGrid", "closedJournalBody", "btnImportJournal",
        "LS_JOURNAL", "addJournalEntry", "mTrackBtn",
    ]:
        assert removed_legacy not in html, f"Legacy manual journal artifact still present in site/index.html: {removed_legacy}"

    # New Gist + FIFO integration & v2.3 hardening markers
    for required_new in [
        "gistSyncPanel", "inpGistId", "inpGistToken", "btnGistConnect",
        "btnGistSyncNow", "btnGistCompact", "btnGistDisconnect", "chkAutoCalib", "autoKpiBar",
        "chkHideLootSells", "chkHideDustLots", "btnBatchIgnoreLoot",
        "autoOpenGrid", "autoMatchedBody", "autoUnmatchedDetails", "autoUnmatchedBody",
        "mwi_flip_ledger_v2", "mwi_flip_ledger_v1", "mwi_flip_ledger.json", "computeFifoSettlement",
        "mergeLedgers", "compactLedger", "canonicalSemanticKey", "setGistOrderIgnored",
        "computeAutoTauFromLedger", "promptOverrideOrderFilled", "minProfitableSell",
        "ensureEnhancedLoaded", "computeLiveTransmute", "LS_PREFS",
        "BAND_RETURN_RISK", "BAND_CLAMPED", "prunedIds", "closedAbsentOrders", "matchedSellIds",
        "PRUNE_AGE_AGGRESSIVE_MS", "function escHtml", "escHtml(dispName)", "escHtml(ao.id)",
        "escHtml(r.dispName)", "gistCfgEpoch", "isFilledStatus",
        "pointer: coarse", "bySellOrder", "cycleHours", "buyCreatedAt",
    ]:
        assert required_new in html, f"Missing new Gist/FIFO/v2.3 symbol in site/index.html: {required_new}"

    # P0-2: Truncated & corrupted JSON abort checks in site/index.html
    assert "Gist 檔案已截斷且缺少 raw_url" in html and "遠端 Gist JSON 格式損毀" in html and "遠端 Gist schema 版本不支援" in html, (
        "P0-2 VIOLATION: missing truncated/corrupted/schema abort guards in site/index.html!"
    )

    # P1-6: Pure deterministic normalizeOrder (no Date.now() inside normalizeOrder)
    script_all = "\n".join(inline_scripts)
    norm_site_m = re.search(r"function normalizeOrder\s*\([^)]*\)\s*\{(.*?)\n  \}", script_all, re.S)
    assert norm_site_m and "Date.now" not in norm_site_m.group(1), "P1-6 VIOLATION: Date.now() inside site normalizeOrder!"

    # P2: Exact filled status suffix check (not .includes('filled'))
    assert ".includes('filled')" not in script_all, "P2 VIOLATION: loose .includes('filled') in site/index.html!"

    # P0-1: Escaped err.message in loadCloudData catch + renders auto-ledger on failure
    assert "讀取雲端資料失敗：${escHtml(" in script_all, "P0-1 VIOLATION: unescaped err.message in loadCloudData!"

    # v1.3 userscript compaction, prunedIds tombstones, multi-tab merge & passive undercut radar symbols
    us_src_check = USERSCRIPT_PATH.read_text(encoding="utf-8")
    for us_v13_sym in [
        "prunedBeforeTs", "prunedIds", "compactLedger", "repriceSamples", "overrides",
        "SCRIPT_VERSION = '1.3.3'", "mwi_flip_ledger_v2",
        "computeUndercutAlerts", "refreshMarketSnapshot", "MARKET_URL", "hold_below_cost", "spread_shrunk", "ZH_TW_ITEMS", "CustomEvent", "shouldPruneOrder", "PRUNE_IGNORED_NORMAL_MS",
        "credentials: 'omit'",
    ]:
        assert us_v13_sym in us_src_check, f"Missing v1.3 userscript symbol: {us_v13_sym}"

    # Every document.getElementById(...) in site/index.html MUST reference an existing DOM id
    id_set = set(ids)
    referenced_ids = set(re.findall(r"document\.getElementById\(\s*['\"]([^'\"]+)['\"]\s*\)", script_all))
    missing_dom_ids = sorted(referenced_ids - id_set)
    assert not missing_dom_ids, f"Dead getElementById references in site/index.html: {missing_dom_ids}"

    # Verify userscript internal UI selectors match its injected DOM IDs
    us_src = USERSCRIPT_PATH.read_text(encoding="utf-8")
    us_ids = set(re.findall(r'\bid="([^"]+)"', us_src)) | set(re.findall(r"\.id\s*=\s*'([^']+)'", us_src))
    us_qids = set(re.findall(r"querySelector\(\s*'#([^']+)'\s*\)", us_src))
    missing_us_ids = sorted(us_qids - us_ids)
    assert not missing_us_ids, f"Dead querySelector IDs in userscript: {missing_us_ids}"

    print(f"[PASS] 2. site/index.html HTML valid, 0 duplicate IDs ({len(ids)} unique, 0 dead refs), P0/P1/P2 hardened OK")


def test_crdt_multidevice_merge_laws() -> None:
    t0 = 1_798_700_000_000
    h = 3_600_000

    # Device A (PC 1): sees order 100 filled 30 at t0 + 10m; stale reconnect sees 30 at t0 + 40m
    dev_a = {
        "schema": "mwi_flip_ledger_v1",
        "updatedAt": t0 + 40 * 60_000,
        "characters": {"1": {"id": "1", "name": "David", "lastSeenAt": t0 + 40 * 60_000}},
        "orders": {
            "100": {
                "id": "100", "charId": "1", "itemHrid": "/items/ethereal_fabric", "enh": 0,
                "isSell": False, "price": 100_000, "orderQty": 100, "filledQty": 30,
                "status": "/market_listing_status/active", "terminal": False, "cancelled": False,
                "createdAt": t0, "firstSeenAt": t0 + 1000, "lastUpdatedAt": t0 + 10 * 60_000,
                "fills": [{"qty": 30, "ts": t0 + 10 * 60_000}, {"qty": 30, "ts": t0 + 40 * 60_000}],
            }
        },
        "ignoredIds": {},
    }

    # Device B (iPhone Safari Stay): wakes up at t0 + 25m seeing 70 filled
    dev_b = {
        "schema": "mwi_flip_ledger_v1",
        "updatedAt": t0 + 25 * 60_000,
        "characters": {"1": {"id": "1", "name": "David", "lastSeenAt": t0 + 25 * 60_000}},
        "orders": {
            "100": {
                "id": "100", "charId": "1", "itemHrid": "/items/ethereal_fabric", "enh": 0,
                "isSell": False, "price": 100_000, "orderQty": 100, "filledQty": 70,
                "status": "/market_listing_status/active", "terminal": False, "cancelled": False,
                "createdAt": t0, "firstSeenAt": t0 + 25 * 60_000, "lastUpdatedAt": t0 + 25 * 60_000,
                "fills": [{"qty": 70, "ts": t0 + 25 * 60_000}],
            },
            "200": {
                "id": "200", "charId": "1", "itemHrid": "/items/milk", "enh": 0,
                "isSell": False, "price": 50, "orderQty": 5000, "filledQty": 5000,
                "status": "/market_listing_status/filled", "terminal": True, "cancelled": False,
                "createdAt": t0, "firstSeenAt": t0, "lastUpdatedAt": t0 + 5 * 60_000,
                "fills": [{"qty": 5000, "ts": t0 + 5 * 60_000}],
            },
        },
        "ignoredIds": {},
    }

    # Device C (PC 2 + HTML Dashboard): sees 100/100 filled at t0 + 1h AND user ignores self-use order #200
    dev_c = {
        "schema": "mwi_flip_ledger_v1",
        "updatedAt": t0 + h,
        "characters": {"1": {"id": "1", "name": "David", "lastSeenAt": t0 + h}},
        "orders": {
            "100": {
                "id": "100", "charId": "1", "itemHrid": "/items/ethereal_fabric", "enh": 0,
                "isSell": False, "price": 100_000, "orderQty": 100, "filledQty": 100,
                "status": "/market_listing_status/filled", "terminal": True, "cancelled": False,
                "createdAt": t0, "firstSeenAt": t0 + h, "lastUpdatedAt": t0 + h,
                "fills": [{"qty": 100, "ts": t0 + h}],
            }
        },
        "ignoredIds": {
            "200": {"ignored": True, "updatedAt": t0 + h + 5000}
        },
    }

    # Check commutativity, associativity, and idempotency across all merge orders
    m_ab_c = merge_ledgers(merge_ledgers(dev_a, dev_b), dev_c)
    m_a_bc = merge_ledgers(dev_a, merge_ledgers(dev_b, dev_c))
    m_ca_b = merge_ledgers(merge_ledgers(dev_c, dev_a), dev_b)
    m_idem = merge_ledgers(m_ab_c, m_ab_c)

    assert m_ab_c == m_a_bc == m_ca_b == m_idem, "CRDT commutativity / associativity / idempotency violated!"

    o100 = m_ab_c["orders"]["100"]
    assert o100["filledQty"] == 100
    assert o100["terminal"] is True
    assert o100["status"] == "/market_listing_status/filled"
    assert o100["fills"] == [
        {"qty": 30, "ts": t0 + 10 * 60_000},
        {"qty": 70, "ts": t0 + 25 * 60_000},
        {"qty": 100, "ts": t0 + h},
    ], f"Unexpected Pareto fills: {o100['fills']}"
    assert o100["firstFilledAt"] == t0 + 10 * 60_000
    assert o100["lastFilledAt"] == t0 + h

    # Verify stale delayed device seeing qty=30 at t0 + 2h is eliminated by Pareto frontier!
    stale_dev = {
        "schema": "mwi_flip_ledger_v1",
        "updatedAt": t0 + 2 * h,
        "orders": {
            "100": {
                "id": "100", "charId": "1", "itemHrid": "/items/ethereal_fabric", "enh": 0,
                "isSell": False, "price": 100_000, "orderQty": 100, "filledQty": 30,
                "status": "/market_listing_status/active", "terminal": False, "cancelled": False,
                "createdAt": t0, "firstSeenAt": t0 + 2 * h, "lastUpdatedAt": t0 + 2 * h,
                "fills": [{"qty": 30, "ts": t0 + 2 * h}],
            }
        },
        "ignoredIds": {},
    }
    m_after_stale = merge_ledgers(m_ab_c, stale_dev)
    assert m_after_stale["orders"]["100"]["filledQty"] == 100
    assert m_after_stale["orders"]["100"]["fills"] == o100["fills"], "Stale observation polluted Pareto fills!"

    # Verify ignoredIds LWW preservation & restore override
    assert m_after_stale["ignoredIds"]["200"]["ignored"] is True
    restore_dash = {
        "schema": "mwi_flip_ledger_v1",
        "updatedAt": t0 + 3 * h,
        "orders": {},
        "ignoredIds": {"200": {"ignored": False, "updatedAt": t0 + 3 * h}},
    }
    m_restored = merge_ledgers(m_after_stale, restore_dash)
    assert m_restored["ignoredIds"]["200"]["ignored"] is False
    # Re-merging older ignored state must NOT undo newer restore!
    assert merge_ledgers(m_restored, dev_c)["ignoredIds"]["200"]["ignored"] is False

    print("[PASS] 3. CRDT commutativity, associativity, idempotency, Pareto fills & ignoredIds LWW OK")


def test_fifo_settlement_tax_and_isolation() -> None:
    t0 = 1_798_700_000_000
    h = 3_600_000

    ledger = {
        "schema": "mwi_flip_ledger_v1",
        "updatedAt": t0 + 10 * h,
        "orders": {
            # 1. Early dungeon drop sell BEFORE any buy -> MUST go to unmatchedSells, NOT match later buy!
            "s_drop": {
                "id": "s_drop", "itemHrid": "/items/ethereal_fabric", "enh": 0, "isSell": True,
                "price": 120_000, "orderQty": 25, "filledQty": 25, "terminal": True,
                "createdAt": t0, "lastUpdatedAt": t0 + 1 * h,
                "fills": [{"qty": 25, "ts": t0 + 1 * h}],
            },
            # 2. Multi-lot FIFO: Buy Lot 1 (40 @ 100K at t+2h) + Buy Lot 2 (60 @ 110K at t+3h)
            "b_lot1": {
                "id": "b_lot1", "itemHrid": "/items/ethereal_fabric", "enh": 0, "isSell": False,
                "price": 100_000, "orderQty": 40, "filledQty": 40, "terminal": True,
                "createdAt": t0 + 2 * h, "lastUpdatedAt": t0 + 2 * h,
                "fills": [{"qty": 40, "ts": t0 + 2 * h}],
            },
            "b_lot2": {
                "id": "b_lot2", "itemHrid": "/items/ethereal_fabric", "enh": 0, "isSell": False,
                "price": 110_000, "orderQty": 60, "filledQty": 60, "terminal": True,
                "createdAt": t0 + 3 * h, "lastUpdatedAt": t0 + 3 * h,
                "fills": [{"qty": 60, "ts": t0 + 3 * h}],
            },
            # 3. Sell 70 @ 130K at t+6h -> matches 40 from b_lot1 (4h hold) + 30 from b_lot2 (3h hold), leaves 30 open!
            "s_flip": {
                "id": "s_flip", "itemHrid": "/items/ethereal_fabric", "enh": 0, "isSell": True,
                "price": 130_000, "orderQty": 70, "filledQty": 70, "terminal": True,
                "createdAt": t0 + 5 * h, "lastUpdatedAt": t0 + 6 * h,
                "fills": [{"qty": 70, "ts": t0 + 6 * h}],
            },
            # 4. Exact per-unit integer floor tax (4%): buy 100, sell 107 x 50 -> floor(107*0.96)=102 -> +2*50 = +100 GP
            "b_floor": {
                "id": "b_floor", "itemHrid": "/items/wheat", "enh": 0, "isSell": False,
                "price": 100, "orderQty": 50, "filledQty": 50, "terminal": True,
                "createdAt": t0 + 1 * h, "lastUpdatedAt": t0 + 1 * h,
                "fills": [{"qty": 50, "ts": t0 + 1 * h}],
            },
            "s_floor": {
                "id": "s_floor", "itemHrid": "/items/wheat", "enh": 0, "isSell": True,
                "price": 107, "orderQty": 50, "filledQty": 50, "terminal": True,
                "createdAt": t0 + 2 * h, "lastUpdatedAt": t0 + 2 * h,
                "fills": [{"qty": 50, "ts": t0 + 2 * h}],
            },
            # 5. Cowbell 18% per-unit floor tax: buy 1,000,000, sell 1,250,001 x 3 -> floor(1250001*0.82)=1,025,000 -> +75,000 GP
            "b_cow": {
                "id": "b_cow", "itemHrid": "/items/bag_of_10_cowbells", "enh": 0, "isSell": False,
                "price": 1_000_000, "orderQty": 3, "filledQty": 3, "terminal": True,
                "createdAt": t0 + 1 * h, "lastUpdatedAt": t0 + 1 * h,
                "fills": [{"qty": 3, "ts": t0 + 1 * h}],
            },
            "s_cow": {
                "id": "s_cow", "itemHrid": "/items/bag_of_10_cowbells", "enh": 0, "isSell": True,
                "price": 1_250_001, "orderQty": 3, "filledQty": 3, "terminal": True,
                "createdAt": t0 + 4 * h, "lastUpdatedAt": t0 + 4 * h,
                "fills": [{"qty": 3, "ts": t0 + 4 * h}],
            },
            # 6. Enhancement separation: buy +0 ring, sell +5 ring -> MUST NOT match!
            "b_ring0": {
                "id": "b_ring0", "itemHrid": "/items/celestial_ring", "enh": 0, "isSell": False,
                "price": 5_000_000, "orderQty": 1, "filledQty": 1, "terminal": True,
                "createdAt": t0 + 1 * h, "lastUpdatedAt": t0 + 1 * h,
                "fills": [{"qty": 1, "ts": t0 + 1 * h}],
            },
            "s_ring5": {
                "id": "s_ring5", "itemHrid": "/items/celestial_ring", "enh": 5, "isSell": True,
                "price": 12_000_000, "orderQty": 1, "filledQty": 1, "terminal": True,
                "createdAt": t0 + 2 * h, "lastUpdatedAt": t0 + 2 * h,
                "fills": [{"qty": 1, "ts": t0 + 2 * h}],
            },
            # 7. Ignored self-use cooking milk purchase -> excluded from openLots & activeOrders
            "b_self_use": {
                "id": "b_self_use", "itemHrid": "/items/milk", "enh": 0, "isSell": False,
                "price": 40, "orderQty": 1000, "filledQty": 1000, "terminal": True,
                "createdAt": t0 + 1 * h, "lastUpdatedAt": t0 + 1 * h,
                "fills": [{"qty": 1000, "ts": t0 + 1 * h}],
            },
        },
        "ignoredIds": {
            "b_self_use": {"ignored": True, "updatedAt": t0 + 5 * h}
        },
    }

    res = compute_fifo_settlement(ledger)

    # Check unmatched sells: s_drop (25) + s_ring5 (1)
    u_ids = {u["orderId"]: u["qty"] for u in res["unmatchedSells"]}
    assert u_ids == {"s_drop": 25, "s_ring5": 1}, f"Unexpected unmatchedSells: {u_ids}"

    # Check open lots: 30 remaining of b_lot2 + 1 of b_ring0 (b_self_use MUST be excluded!)
    open_map = {l["orderId"]: l["remainingQty"] for l in res["openLots"]}
    assert open_map == {"b_lot2": 30, "b_ring0": 1}, f"Unexpected openLots: {open_map}"
    assert [ig["id"] for ig in res["ignoredOrders"]] == ["b_self_use"]

    # Check matched flips exact math
    by_pair = {(m["buyOrderId"], m["sellOrderId"]): m for m in res["matchedFlips"]}
    assert len(by_pair) == 4, f"Expected 4 matched slices, got {len(by_pair)}"

    # Ethereal fabric Lot 1: 40 @ 100K -> 130K, netUnit = floor(130000*0.96) = 124,800 -> +24,800*40 = +992,000 GP, 4.0h
    m1 = by_pair[("b_lot1", "s_flip")]
    assert m1["qty"] == 40 and m1["profitGP"] == 992_000 and abs(m1["holdHours"] - 4.0) < 1e-9

    # Ethereal fabric Lot 2: 30 @ 110K -> 130K, netUnit = 124,800 -> +14,800*30 = +444,000 GP, 3.0h
    m2 = by_pair[("b_lot2", "s_flip")]
    assert m2["qty"] == 30 and m2["profitGP"] == 444_000 and abs(m2["holdHours"] - 3.0) < 1e-9

    # Wheat exact per-unit floor tax: +100 GP (not +136 GP!)
    m_w = by_pair[("b_floor", "s_floor")]
    assert m_w["netSellUnit"] == 102 and m_w["profitGP"] == 100

    # Cowbell 18% per-unit floor tax: floor(1250001*0.82) = 1,025,000 -> +75,000 GP
    m_c = by_pair[("b_cow", "s_cow")]
    assert m_c["tax"] == 0.18 and m_c["netSellUnit"] == 1_025_000 and m_c["profitGP"] == 75_000

    print("[PASS] 4. FIFO matching, 4% & 18% per-unit floor tax, drop-sell/self-use/enh isolation OK")


def test_p0_p1_edge_cases() -> None:
    t0 = 1_798_800_000_000
    h = 3_600_000

    # 1. P0-2: Truncated + failed raw_url, corrupted JSON, unsupported future schema MUST abort (never overwrite!)
    for bad_case, raw_res in [
        ({"truncated": True, "content": "{partial"}, None),
        ({"truncated": True, "raw_url": "https://gist.githubusercontent.com/x", "content": "{partial"}, (500, "")),
        ({"truncated": True, "raw_url": "https://gist.githubusercontent.com/x", "content": "{partial"}, (200, "   ")),
        ({"truncated": False, "content": "{corrupted json!!!"}, None),
        ({"truncated": False, "content": '["not_an_object"]'}, None),
        ({"truncated": False, "content": '{"schema":"mwi_flip_ledger_v2","orders":{}}'}, None),
    ]:
        raised = False
        try:
            parse_remote_gist_file_strict(bad_case, raw_res)
        except ValueError:
            raised = True
        assert raised, f"P0-2 VIOLATION: did not abort on unsafe remote payload: {bad_case}"

    # Valid empty {} or whitespace initializes cleanly; valid truncated raw_url succeeds
    _, had_empty = parse_remote_gist_file_strict({"truncated": False, "content": "{}"})
    assert had_empty is False
    parsed_trunc, had_trunc = parse_remote_gist_file_strict(
        {"truncated": True, "raw_url": "https://gist.githubusercontent.com/ok", "content": "{cut"},
        (200, '{"schema":"mwi_flip_ledger_v1","orders":{"1":{"id":"1"}}}'),
    )
    assert had_trunc is True and "1" in parsed_trunc["orders"]

    # 2. P1-6: normalize_order determinism when createdAt is absent
    o_a = normalize_order({"id": "det1", "itemHrid": "/items/milk", "price": 50, "orderQty": 10, "filledQty": 0})
    o_b = normalize_order({"id": "det1", "itemHrid": "/items/milk", "price": 50, "orderQty": 10, "filledQty": 0})
    assert o_a == o_b and o_a["createdAt"] == 0 and o_a["firstSeenAt"] == 0
    # Merging missing createdAt (0) with valid positive createdAt preserves positive timestamp!
    o_pos = normalize_order({"id": "det1", "itemHrid": "/items/milk", "price": 50, "orderQty": 10, "createdAt": t0})
    assert merge_orders(o_a, o_pos)["createdAt"] == t0 and merge_orders(o_pos, o_a)["createdAt"] == t0

    # 3. P2: Exact filled status suffix check ("unfilled" MUST NOT rank as filled!)
    assert status_rank("/market_listing_status/filled") == 4
    assert status_rank("/market_listing_status/unfilled") == 0

    # 4. P1-5: Multi-character FIFO isolation (char 1 buy MUST NOT match char 2 sell!)
    multi_char_ledger = {
        "schema": "mwi_flip_ledger_v1",
        "orders": {
            "c1_buy": {
                "id": "c1_buy", "charId": "char_1", "itemHrid": "/items/ethereal_fabric", "enh": 0, "isSell": False,
                "price": 100_000, "orderQty": 10, "filledQty": 10, "terminal": True,
                "createdAt": t0, "lastUpdatedAt": t0 + h, "fills": [{"qty": 10, "ts": t0 + h}],
            },
            "c2_sell": {
                "id": "c2_sell", "charId": "char_2", "itemHrid": "/items/ethereal_fabric", "enh": 0, "isSell": True,
                "price": 130_000, "orderQty": 10, "filledQty": 10, "terminal": True,
                "createdAt": t0 + 2 * h, "lastUpdatedAt": t0 + 2 * h, "fills": [{"qty": 10, "ts": t0 + 2 * h}],
            },
        },
        "ignoredIds": {},
    }
    mc_res = compute_fifo_settlement(multi_char_ledger)
    assert len(mc_res["matchedFlips"]) == 0, "P1-5 VIOLATION: cross-character buy/sell matched!"
    assert len(mc_res["openLots"]) == 1 and len(mc_res["unmatchedSells"]) == 1

    # 5. Partial-fill coalescing (qty-weighted holdHours & cycleHours) + Mid-chain ignoredIds toggle!
    chain_ledger = {
        "schema": "mwi_flip_ledger_v1",
        "orders": {
            # Buy created at t0, fills 40 at t+1h, fills 60 at t+2h (total 100 @ 100K)
            "b1": {
                "id": "b1", "charId": "1", "itemHrid": "/items/ethereal_fabric", "enh": 0, "isSell": False,
                "price": 100_000, "orderQty": 100, "filledQty": 100, "terminal": True,
                "createdAt": t0, "lastUpdatedAt": t0 + 2 * h,
                "fills": [{"qty": 40, "ts": t0 + 1 * h}, {"qty": 100, "ts": t0 + 2 * h}],
            },
            # Second buy lot (100 @ 105K at t+2.5h)
            "b2": {
                "id": "b2", "charId": "1", "itemHrid": "/items/ethereal_fabric", "enh": 0, "isSell": False,
                "price": 105_000, "orderQty": 100, "filledQty": 100, "terminal": True,
                "createdAt": t0 + int(2.5 * h), "lastUpdatedAt": t0 + int(2.5 * h),
                "fills": [{"qty": 100, "ts": t0 + int(2.5 * h)}],
            },
            # Sell fills 50 at t+4h, fills 50 at t+6h (total 100 @ 120K)
            "s1": {
                "id": "s1", "charId": "1", "itemHrid": "/items/ethereal_fabric", "enh": 0, "isSell": True,
                "price": 120_000, "orderQty": 100, "filledQty": 100, "terminal": True,
                "createdAt": t0 + 3 * h, "lastUpdatedAt": t0 + 6 * h,
                "fills": [{"qty": 50, "ts": t0 + 4 * h}, {"qty": 100, "ts": t0 + 6 * h}],
            },
        },
        "ignoredIds": {},
    }
    res_chain = compute_fifo_settlement(chain_ledger)
    assert len(res_chain["matchedFlips"]) == 1, "Partial fills of (b1, s1) must coalesce into 1 row!"
    fl = res_chain["matchedFlips"][0]
    # 40*(4-1)=120, 10*(4-2)=20, 50*(6-2)=200 -> weighted hold = 340/100 = 3.4h
    # cycle from b1.createdAt=t0: 50*(4-0)=200, 50*(6-0)=300 -> weighted cycle = 500/100 = 5.0h
    assert fl["buyOrderId"] == "b1" and fl["qty"] == 100
    assert abs(fl["holdHours"] - 3.4) < 1e-9, f"Expected holdHours 3.4, got {fl['holdHours']}"
    assert abs(fl["cycleHours"] - 5.0) < 1e-9, f"Expected cycleHours 5.0, got {fl['cycleHours']}"
    assert fl["profitGP"] == (115_200 - 100_000) * 100

    # Mid-chain ignoredIds toggle: ignore b1 -> s1 automatically re-routes to b2!
    chain_ledger["ignoredIds"]["b1"] = {"ignored": True, "updatedAt": t0 + 7 * h}
    res_rerouted = compute_fifo_settlement(chain_ledger)
    assert len(res_rerouted["matchedFlips"]) == 1
    fl2 = res_rerouted["matchedFlips"][0]
    assert fl2["buyOrderId"] == "b2" and fl2["sellOrderId"] == "s1" and fl2["qty"] == 100
    assert fl2["profitGP"] == (115_200 - 105_000) * 100
    assert len(res_rerouted["openLots"]) == 0

    print("[PASS] 5. P0-2 abort guards, deterministic normalizeOrder, multi-char isolation, coalescing & mid-chain ignore OK")


def test_v12_compaction_and_overrides() -> None:
    """Verify v1.2 CRDT compaction (prunedBeforeTs + repriceSamples top-K) and overrides LWW laws."""
    t0 = 1_798_700_000_000
    h = 3_600_000

    def norm_samples(lst):
        by_id = {}
        for s in lst:
            sid = s["id"]
            if sid not in by_id or (s["ts"], s["lifeSec"]) < (by_id[sid]["ts"], by_id[sid]["lifeSec"]):
                by_id[sid] = s
        return sorted(by_id.values(), key=lambda x: (-x["ts"], -int(x["id"]) if x["id"].isdigit() else x["id"]))[:150]

    def merge_ov(a, b):
        if not a:
            return b
        if not b:
            return a
        if b["updatedAt"] > a["updatedAt"]:
            return b
        if a["updatedAt"] > b["updatedAt"]:
            return a
        return {"filledQty": max(a["filledQty"], b["filledQty"]), "updatedAt": a["updatedAt"]}

    # 1. top-K repriceSamples join-semilattice check
    s_a = [{"id": str(i), "ts": t0 + i * 1000, "lifeSec": 300} for i in range(1, 120)]
    s_b = [{"id": str(i), "ts": t0 + i * 1000, "lifeSec": 300} for i in range(80, 210)]
    s_c = [{"id": str(i), "ts": t0 + i * 1000, "lifeSec": 300} for i in range(150, 260)]
    m_ab_c = norm_samples(norm_samples(s_a + s_b) + s_c)
    m_a_bc = norm_samples(s_a + norm_samples(s_b + s_c))
    assert len(m_ab_c) == 150 and m_ab_c == m_a_bc, "repriceSamples top-K associativity failed!"

    # 2. overrides LWW check
    ov1 = {"filledQty": 18, "updatedAt": t0 + h}
    ov2 = {"filledQty": 20, "updatedAt": t0 + 2 * h}
    assert merge_ov(ov1, ov2) == ov2 and merge_ov(ov2, ov1) == ov2
    assert merge_ov(ov1, {"filledQty": 19, "updatedAt": t0 + h})["filledQty"] == 19

    print("[PASS] 6. v1.2 CRDT compaction (repriceSamples top-K) & overrides LWW laws OK")


def main() -> int:
    test_userscript_static_and_security()
    test_site_index_html_and_preservation()
    test_crdt_multidevice_merge_laws()
    test_fifo_settlement_tax_and_isolation()
    test_p0_p1_edge_cases()
    test_v12_compaction_and_overrides()
    print("ALL 6/6 AUTOLOGGER TEST SUITES PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
