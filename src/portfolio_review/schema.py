"""Canonical ledger.json schema definition, parsing helpers, overlay merge, and validator."""
from collections import defaultdict
import copy
import datetime as dt
import re

SCHEMA_VERSION = "1.0"
SUPPORTED_ASSET_CLASSES = {"STK", "OPT"}
UNSUPPORTED_ASSET_CLASSES = {"CRYPTO", "FUT", "FOP", "CFD", "BOND", "WAR", "BILL", "CMDTY"}
EVENT_KINDS = {"trade", "fx", "deposit", "cashflow"}
CASHFLOW_CATEGORIES = {
    "dividend",
    "wht",
    "interest_debit",
    "interest_credit",
    "interest_wht",
    "borrow_fee",
    "short_div",
    "other_fee",
    "tx_tax",
}
CORP_ACTION_KINDS = {"split", "rename", "spinoff", "merger", "delisting"}
FIDELITY_MODES = {"full_ledger", "trade_only"}
ACCOUNT_TYPES = {"margin", "cash"}
COST_BASIS_METHODS = {"WAC", "FIFO"}

_CRYPTO_PAIR_RE = re.compile(
    r"^(BTC|ETH|SOL|XRP|ADA|DOGE|LTC|BNB|AVAX|DOT|MATIC|LINK|UNI|SHIB|TON|SUI|USDT|USDC)"
    r"([-/\.](USD|EUR|GBP|CHF|JPY|CAD|AUD|USDT|USDC|BTC|ETH))$",
    re.IGNORECASE,
)

_IBKR_OPT_RE = re.compile(
    r"^([A-Za-z0-9._-]+)\s+(\d{2}[A-Za-z]{3}\d{2})\s+([0-9]+(?:\.[0-9]+)?)\s+([CP])$"
)
_OCC_OPT_RE = re.compile(
    r"^([A-Za-z0-9._-]{1,6})\s*(\d{2})(\d{2})(\d{2})([CP])(\d{8})$"
)


def parse_option_symbol(sym, multiplier=100.0):
    """Parse an IBKR ('AMAT 27NOV26 320 C') or OCC ('AAPL261127C00250000') option symbol.

    Returns canonical opt_spec dict or None if not parseable.
    """
    if not sym:
        return None
    s = sym.strip()
    m = _IBKR_OPT_RE.match(s)
    if m:
        u, ex_s, k_s, cp = m.groups()
        exp = dt.datetime.strptime(ex_s.upper(), "%d%b%y").date().isoformat()
        return {
            "underlying": u,
            "expiry": exp,
            "strike": float(k_s),
            "right": cp.upper(),
            "multiplier": float(multiplier),
        }
    m = _OCC_OPT_RE.match(s)
    if m:
        u, yy, mm, dd, cp, strike_raw = m.groups()
        exp = dt.date(2000 + int(yy), int(mm), int(dd)).isoformat()
        return {
            "underlying": u.strip(),
            "expiry": exp,
            "strike": int(strike_raw) / 1000.0,
            "right": cp.upper(),
            "multiplier": float(multiplier),
        }
    return None


def _is_iso_date(val):
    if not isinstance(val, str) or len(val) != 10:
        return False
    try:
        dt.date.fromisoformat(val)
        return True
    except ValueError:
        return False


def _validate_opt_spec(spec, ctx, errors):
    if not isinstance(spec, dict):
        errors.append(f"{ctx}: missing or non-dict opt_spec for OPT position/trade")
        return
    for req in ("underlying", "expiry", "strike", "right", "multiplier"):
        if req not in spec or spec[req] is None:
            errors.append(f"{ctx}: opt_spec missing required field '{req}'")
    if "expiry" in spec and spec["expiry"] is not None and not _is_iso_date(spec["expiry"]):
        errors.append(f"{ctx}: opt_spec.expiry '{spec['expiry']}' is not ISO YYYY-MM-DD")
    if "right" in spec and spec["right"] not in ("C", "P"):
        errors.append(f"{ctx}: opt_spec.right must be 'C' or 'P', got {spec['right']!r}")
    if "strike" in spec and spec["strike"] is not None:
        try:
            if float(spec["strike"]) <= 0:
                errors.append(f"{ctx}: opt_spec.strike must be > 0")
        except (TypeError, ValueError):
            errors.append(f"{ctx}: opt_spec.strike is not numeric")
    if "multiplier" in spec and spec["multiplier"] is not None:
        try:
            if float(spec["multiplier"]) <= 0:
                errors.append(f"{ctx}: opt_spec.multiplier must be > 0")
        except (TypeError, ValueError):
            errors.append(f"{ctx}: opt_spec.multiplier is not numeric")


def is_crypto_symbol(sym):
    """Detect spot cryptocurrency trading pairs (unsupported in v0.1)."""
    if not sym or not isinstance(sym, str):
        return False
    return bool(_CRYPTO_PAIR_RE.match(sym.strip()))


def normalize_ledger(ledger):
    """Return a clean copy of ledger with defaults filled and events sorted by date."""
    out = copy.deepcopy(ledger)
    out.setdefault("schema_version", SCHEMA_VERSION)
    meta = out.setdefault("meta", {})
    meta.setdefault("broker", "unknown")
    meta.setdefault("base_currency", "USD")
    meta["base_currency"] = str(meta["base_currency"]).upper()
    meta.setdefault("account_type", "margin")
    meta.setdefault("fidelity_mode", "full_ledger")
    meta.setdefault("cost_basis_method", "WAC")
    if meta["cost_basis_method"] == "CUMP":
        meta["cost_basis_method"] = "WAC"

    opening = out.setdefault("opening", {})
    opening.setdefault("positions", {})
    opening.setdefault("cash", {})

    for sym, rec in opening["positions"].items():
        ac = str(rec.get("asset_class", "STK")).upper()
        rec["asset_class"] = ac
        rec["currency"] = str(rec.get("currency", meta["base_currency"])).upper()
        if "multiplier" not in rec or rec["multiplier"] is None:
            rec["multiplier"] = 100.0 if ac == "OPT" else 1.0
        if ac == "OPT" and not rec.get("opt_spec"):
            parsed = parse_option_symbol(sym, multiplier=rec["multiplier"])
            if parsed:
                rec["opt_spec"] = parsed
        rec.setdefault("opt_spec", None)
        rec.setdefault("cost_basis", None)
        rec.setdefault("open_date", None)

    events = out.setdefault("events", [])
    for e in events:
        if e.get("kind") == "trade":
            ac = str(e.get("asset_class", "STK")).upper()
            e["asset_class"] = ac
            e["currency"] = str(e.get("currency", meta["base_currency"])).upper()
            if "multiplier" not in e or e["multiplier"] is None:
                e["multiplier"] = 100.0 if ac == "OPT" else 1.0
            if ac == "OPT" and not e.get("opt_spec"):
                parsed = parse_option_symbol(e.get("symbol", ""), multiplier=e["multiplier"])
                if parsed:
                    e["opt_spec"] = parsed
            e.setdefault("opt_spec", None)
            e.setdefault("commission", 0.0)
            e.setdefault("tax", 0.0)
            e.setdefault("codes", [])
        elif e.get("kind") == "fx":
            e["base_cur"] = str(e["base_cur"]).upper()
            e["quote_cur"] = str(e["quote_cur"]).upper()
            e.setdefault("commission_base", 0.0)
        elif e.get("kind") in ("deposit", "cashflow"):
            e["currency"] = str(e["currency"]).upper()

    events.sort(key=lambda x: (x.get("date", ""), x.get("timestamp") or ""))
    out.setdefault("corp_actions", [])
    out["corp_actions"].sort(key=lambda x: x.get("date", ""))
    out.setdefault("accrued_div_events", [])
    out.setdefault("marks", {"stk": {}, "opt": {}})
    out.setdefault("symbol_descriptions", {})
    out.setdefault("reconciliation", None)

    if not meta.get("start_date") and events:
        meta["start_date"] = events[0]["date"]
    if not meta.get("end_date"):
        cands = [e["date"] for e in events if e.get("date")]
        rec = out.get("reconciliation") or {}
        if rec.get("as_of"):
            cands.append(rec["as_of"])
        if cands:
            meta["end_date"] = max(cands)

    return out


def merge_overlay_events(ledger, overlay_events, overlay_info=None):
    """Merge post-statement overlay trades/FX strictly after reconciliation.as_of.

    Never double-counts events on or before the statement end date.
    Returns (merged_ledger, added_count, ignored_count).
    """
    out = normalize_ledger(ledger)
    rec = out.get("reconciliation") or {}
    cutoff = rec.get("as_of")
    added = 0
    ignored = 0
    added_dates = set()

    for ev in overlay_events:
        d_s = ev.get("date", "")
        if cutoff and d_s <= cutoff:
            ignored += 1
            continue
        ev_c = copy.deepcopy(ev)
        ev_c["overlay"] = True
        out["events"].append(ev_c)
        added += 1
        if d_s:
            added_dates.add(d_s)

    if added > 0:
        out["events"].sort(key=lambda x: (x.get("date", ""), x.get("timestamp") or ""))
        max_d = max(added_dates)
        if not out["meta"].get("end_date") or max_d > out["meta"]["end_date"]:
            out["meta"]["end_date"] = max_d
        overlays = out["meta"].setdefault("overlays", [])
        meta_entry = dict(overlay_info or {})
        meta_entry["n"] = added
        meta_entry["dates"] = sorted(added_dates)
        overlays.append(meta_entry)

    return normalize_ledger(out), added, ignored


def _replay_positions_and_cash(ledger, as_of=None):
    """Lightweight deterministic ledger replay for schema validation (no pricing needed)."""
    base_cur = ledger["meta"]["base_currency"]
    pos = defaultdict(float)
    cash = defaultdict(float)
    for sym, rec in ledger.get("opening", {}).get("positions", {}).items():
        pos[sym] += float(rec["qty"])
    for cur, amt in ledger.get("opening", {}).get("cash", {}).items():
        cash[cur] += float(amt)

    # Interleave corporate actions and events chronologically by date
    timeline = []
    for ca in ledger.get("corp_actions", []):
        if as_of and ca["date"] > as_of:
            continue
        timeline.append((ca["date"], 0, "ca", ca))
    for ev in ledger.get("events", []):
        if as_of and ev["date"] > as_of:
            continue
        timeline.append((ev["date"], 1, "ev", ev))
    timeline.sort(key=lambda x: (x[0], x[1]))

    min_cash = defaultdict(lambda: float("inf"))
    for cur, amt in cash.items():
        min_cash[cur] = min(min_cash[cur], amt)

    for _, _, typ, obj in timeline:
        if typ == "ca":
            kind = obj["kind"]
            if kind == "split":
                sym = obj["symbol"]
                ratio = float(obj["ratio"])
                if abs(pos.get(sym, 0.0)) > 1e-9:
                    pos[sym] *= ratio
            elif kind == "rename":
                old_s, new_s = obj["old_symbol"], obj["new_symbol"]
                if abs(pos.get(old_s, 0.0)) > 1e-9:
                    pos[new_s] += pos.pop(old_s)
            elif kind == "spinoff":
                pos[obj["child_symbol"]] += float(obj["child_qty"])
            elif kind == "merger":
                old_s = obj["old_symbol"]
                q_old = pos.pop(old_s, 0.0)
                if abs(q_old) > 1e-9:
                    if obj.get("new_symbol") and obj.get("share_ratio"):
                        pos[obj["new_symbol"]] += q_old * float(obj["share_ratio"])
                    if obj.get("cash_per_share"):
                        cur = obj.get("currency", base_cur)
                        cash[cur] += q_old * float(obj["cash_per_share"])
            elif kind == "delisting":
                sym = obj["symbol"]
                q_old = pos.pop(sym, 0.0)
                if abs(q_old) > 1e-9 and obj.get("final_price"):
                    cur = obj.get("currency", base_cur)
                    cash[cur] += q_old * float(obj["final_price"])
        else:
            k = obj["kind"]
            if k == "trade":
                pos[obj["symbol"]] += float(obj["qty"])
                cash[obj["currency"]] += (
                    float(obj["proceeds"]) + float(obj.get("commission", 0.0)) + float(obj.get("tax", 0.0))
                )
            elif k == "fx":
                cash[obj["base_cur"]] += float(obj["base_qty"])
                cash[obj["quote_cur"]] += float(obj["quote_proceeds"])
                comm_cur = obj.get("commission_cur") or base_cur
                cash[comm_cur] += float(obj.get("commission_base", 0.0))
            elif k == "deposit":
                cash[obj["currency"]] += float(obj["amount"])
            elif k == "cashflow":
                cash[obj["currency"]] += float(obj["amount"])
        for cur, amt in cash.items():
            if amt < min_cash[cur]:
                min_cash[cur] = amt

    clean_pos = {s: q for s, q in pos.items() if abs(q) > 1e-6}
    clean_cash = {c: a for c, a in cash.items() if abs(a) > 1e-6}
    return clean_pos, clean_cash, dict(min_cash)


def validate_ledger(ledger):
    """Validate a canonical ledger.json dict.

    Returns (errors: list[str], warnings: list[str], summary: dict).
    """
    errors = []
    warnings = []

    if not isinstance(ledger, dict):
        return ["Ledger root must be a JSON object"], [], {}

    meta = ledger.get("meta")
    if not isinstance(meta, dict):
        errors.append("Missing required 'meta' object")
        return errors, warnings, {}

    base_cur = str(meta.get("base_currency", "")).upper()
    if len(base_cur) != 3 or not base_cur.isalpha():
        errors.append(f"meta.base_currency must be a 3-letter ISO-4217 code, got {base_cur!r}")

    acct_type = meta.get("account_type", "margin")
    if acct_type not in ACCOUNT_TYPES:
        errors.append(f"meta.account_type must be one of {sorted(ACCOUNT_TYPES)}, got {acct_type!r}")

    fid_mode = meta.get("fidelity_mode", "full_ledger")
    if fid_mode not in FIDELITY_MODES:
        errors.append(f"meta.fidelity_mode must be one of {sorted(FIDELITY_MODES)}, got {fid_mode!r}")

    cb_method = meta.get("cost_basis_method", "WAC")
    if cb_method not in COST_BASIS_METHODS and cb_method != "CUMP":
        errors.append(f"meta.cost_basis_method must be one of {sorted(COST_BASIS_METHODS)}, got {cb_method!r}")

    for df in ("start_date", "end_date"):
        if meta.get(df) and not _is_iso_date(meta[df]):
            errors.append(f"meta.{df} must be ISO YYYY-MM-DD, got {meta[df]!r}")
    if meta.get("start_date") and meta.get("end_date") and _is_iso_date(meta["start_date"]) and _is_iso_date(meta["end_date"]):
        if meta["start_date"] > meta["end_date"]:
            errors.append(f"meta.start_date ({meta['start_date']}) > meta.end_date ({meta['end_date']})")

    # Opening positions & cash
    opening = ledger.get("opening") or {}
    if not isinstance(opening, dict):
        errors.append("'opening' must be an object")
        opening = {}
    for sym, rec in (opening.get("positions") or {}).items():
        ctx = f"opening.positions[{sym!r}]"
        if not isinstance(rec, dict):
            errors.append(f"{ctx}: must be an object")
            continue
        ac = str(rec.get("asset_class", "STK")).upper()
        if ac in UNSUPPORTED_ASSET_CLASSES or is_crypto_symbol(sym):
            errors.append(
                f"{ctx}: unsupported asset class '{ac}' / spot crypto '{sym}' (not supported in v0.1)"
            )
        elif ac not in SUPPORTED_ASSET_CLASSES:
            errors.append(f"{ctx}: unknown asset_class {ac!r}")
        if "qty" not in rec:
            errors.append(f"{ctx}: missing 'qty'")
        if "currency" not in rec or len(str(rec["currency"])) != 3:
            errors.append(f"{ctx}: missing or invalid 'currency'")
        if "mark_price" not in rec or rec["mark_price"] is None:
            errors.append(f"{ctx}: missing required 'mark_price'")
        if rec.get("open_date") is not None and not _is_iso_date(rec["open_date"]):
            errors.append(f"{ctx}: invalid open_date {rec['open_date']!r}")
        if ac == "OPT":
            _validate_opt_spec(rec.get("opt_spec"), ctx, errors)

    # Corporate actions
    for idx, ca in enumerate(ledger.get("corp_actions") or []):
        ctx = f"corp_actions[{idx}]"
        if not isinstance(ca, dict):
            errors.append(f"{ctx}: must be an object")
            continue
        if not _is_iso_date(ca.get("date")):
            errors.append(f"{ctx}: invalid or missing ISO date")
        kind = ca.get("kind")
        if kind not in CORP_ACTION_KINDS:
            errors.append(f"{ctx}: unsupported kind {kind!r} (expected one of {sorted(CORP_ACTION_KINDS)})")
            continue
        if kind == "split":
            if not ca.get("symbol") or ca.get("ratio") is None or float(ca["ratio"]) <= 0:
                errors.append(f"{ctx}: split requires 'symbol' and positive 'ratio'")
        elif kind == "rename":
            if not ca.get("old_symbol") or not ca.get("new_symbol"):
                errors.append(f"{ctx}: rename requires 'old_symbol' and 'new_symbol'")
        elif kind == "spinoff":
            if not ca.get("parent_symbol") or not ca.get("child_symbol") or ca.get("child_qty") is None:
                errors.append(f"{ctx}: spinoff requires 'parent_symbol', 'child_symbol', 'child_qty'")
        elif kind == "merger":
            if not ca.get("old_symbol"):
                errors.append(f"{ctx}: merger requires 'old_symbol'")
        elif kind == "delisting":
            if not ca.get("symbol"):
                errors.append(f"{ctx}: delisting requires 'symbol'")

    # Events
    events = ledger.get("events")
    if not isinstance(events, list):
        errors.append("Missing required 'events' list")
        return errors, warnings, {}

    seen_exact = defaultdict(int)
    n_trades = n_fx = n_dep = n_cf = 0
    for idx, ev in enumerate(events):
        ctx = f"events[{idx}]"
        if not isinstance(ev, dict):
            errors.append(f"{ctx}: must be an object")
            continue
        d_s = ev.get("date")
        if not _is_iso_date(d_s):
            errors.append(f"{ctx}: invalid or missing ISO date {d_s!r}")
            continue
        d_obj = dt.date.fromisoformat(d_s)
        kind = ev.get("kind")
        if kind not in EVENT_KINDS:
            errors.append(f"{ctx}: unknown kind {kind!r}")
            continue

        if kind == "trade":
            n_trades += 1
            sym = ev.get("symbol", "")
            ac = str(ev.get("asset_class", "STK")).upper()
            if ac in UNSUPPORTED_ASSET_CLASSES or is_crypto_symbol(sym):
                errors.append(
                    f"{ctx}: unsupported asset class '{ac}' or spot crypto symbol '{sym}' "
                    f"(spot crypto, futures, CFDs, and bonds are not supported in v0.1)"
                )
            elif ac not in SUPPORTED_ASSET_CLASSES:
                errors.append(f"{ctx}: unknown asset_class {ac!r}")
            for req in ("symbol", "currency", "qty", "price", "proceeds"):
                if req not in ev or ev[req] is None:
                    errors.append(f"{ctx}: trade missing '{req}'")
            if d_obj.weekday() >= 5:
                errors.append(
                    f"{ctx}: trade on weekend date {d_s} ({sym}) — shift overnight/Sunday sessions "
                    f"to the next weekday or verify whether this is a 24/7 crypto asset"
                )
            qty = float(ev.get("qty", 0.0))
            proceeds = float(ev.get("proceeds", 0.0))
            codes = set(ev.get("codes") or [])
            if abs(qty) > 1e-9 and abs(proceeds) > 1e-6:
                if qty > 0 and proceeds > 0 and "Ep" not in codes:
                    warnings.append(f"{ctx}: buy trade ({sym} qty={qty}) has positive proceeds={proceeds}")
                elif qty < 0 and proceeds < 0 and "Ep" not in codes:
                    warnings.append(f"{ctx}: sell trade ({sym} qty={qty}) has negative proceeds={proceeds}")
            if ac == "OPT":
                _validate_opt_spec(ev.get("opt_spec"), ctx, errors)
            sig = (d_s, ev.get("timestamp"), sym, round(qty, 6), round(proceeds, 4))
            seen_exact[sig] += 1

        elif kind == "fx":
            n_fx += 1
            for req in ("base_cur", "quote_cur", "base_qty", "quote_proceeds"):
                if req not in ev or ev[req] is None:
                    errors.append(f"{ctx}: fx event missing '{req}'")
            if d_obj.weekday() >= 5:
                errors.append(f"{ctx}: FX conversion on weekend date {d_s} — shift Sunday evening FX to Monday")

        elif kind == "deposit":
            n_dep += 1
            if not ev.get("currency") or ev.get("amount") is None:
                errors.append(f"{ctx}: deposit missing 'currency' or 'amount'")

        elif kind == "cashflow":
            n_cf += 1
            cat = ev.get("category")
            if cat not in CASHFLOW_CATEGORIES:
                errors.append(f"{ctx}: unknown cashflow category {cat!r}")
            if not ev.get("currency") or ev.get("amount") is None:
                errors.append(f"{ctx}: cashflow missing 'currency' or 'amount'")

    dups = [sig for sig, cnt in seen_exact.items() if cnt > 1 and sig[1] is not None]
    if dups:
        warnings.append(f"Found {len(dups)} identical duplicate timestamped trade row(s), e.g. {dups[0]}")

    summary = {
        "n_events": len(events),
        "n_trades": n_trades,
        "n_fx": n_fx,
        "n_deposits": n_dep,
        "n_cashflows": n_cf,
        "n_corp_actions": len(ledger.get("corp_actions") or []),
    }

    if errors:
        return errors, warnings, summary

    # Replay check against reconciliation snapshot (when provided)
    rec = ledger.get("reconciliation")
    as_of = rec.get("as_of") if isinstance(rec, dict) else None
    rep_pos, rep_cash, min_cash = _replay_positions_and_cash(ledger, as_of=as_of)
    summary["replayed_positions"] = len(rep_pos)
    summary["replayed_cash_currencies"] = sorted(rep_cash.keys())

    if fid_mode == "full_ledger" and isinstance(rec, dict):
        rec_pos = rec.get("positions")
        if isinstance(rec_pos, dict):
            pos_mism = {}
            for s in set(rep_pos) | set(rec_pos):
                a = rep_pos.get(s, 0.0)
                b = float(rec_pos.get(s, 0.0))
                if abs(a - b) > 1e-4:
                    pos_mism[s] = (round(a, 4), round(b, 4))
            if pos_mism:
                errors.append(f"Position mismatch vs reconciliation.as_of={as_of}: {pos_mism}")
        rec_cash = rec.get("cash")
        if isinstance(rec_cash, dict):
            cash_mism = {}
            for c in set(rep_cash) | set(rec_cash):
                a = rep_cash.get(c, 0.0)
                b = float(rec_cash.get(c, 0.0))
                # Currency-agnostic tolerance: 0.05 in major units (or 10.0 in JPY/KRW)
                tol = 10.0 if c in ("JPY", "KRW") else 0.05
                if abs(a - b) > tol:
                    cash_mism[c] = (round(a, 2), round(b, 2))
            if cash_mism:
                errors.append(f"Cash mismatch vs reconciliation.as_of={as_of}: {cash_mism}")

    if fid_mode == "full_ledger" and acct_type == "cash":
        deep_neg = {c: round(v, 2) for c, v in min_cash.items() if v < (-50000.0 if c in ("JPY", "KRW") else -500.0)}
        if deep_neg:
            warnings.append(
                f"Cash account went deeply negative ({deep_neg}) — check for missing deposit rows "
                f"or switch meta.fidelity_mode to 'trade_only'"
            )

    return errors, warnings, summary
