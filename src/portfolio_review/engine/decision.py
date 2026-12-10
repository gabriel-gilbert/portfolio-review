"""Page 1 — Pure Portfolio-Freeze Counterfactual Decision Analysis Engine.

Evaluates every active trading day across 4 switchable base-currency counterfactuals:
  - 'ndx'  : Primary Growth Benchmark (e.g. QQQ TR / ANAV.DE / CNX1.L / synthesized)
  - 'spx'  : Broad Market Benchmark (e.g. SPY TR / SXR8.DE / CSP1.L / synthesized)
  - 'rf'   : Risk-Free Benchmark (e.g. SGOV TR / XEON.DE / CSH2.L / policy rate)
  - 'cash' : Uninvested Base Cash (0% return)

All currency values are expressed in `base_currency` (`*_base` fields) with exact
0-unit integer conservation via 1D LRR and 2D min-cost max-flow controlled rounding.
"""
from collections import defaultdict
import csv
import datetime as dt
import math
import random

from portfolio_review.engine.bridge import compute_daily_and_bridges
from portfolio_review.engine.replay import _apply_corp_action_pos_cash
from portfolio_review.engine.rounding import controlled_2d_round, lrr_round, round_exact_ints
from portfolio_review.market.currency import ACTIVE_DAY_PTS, fmt_money, fmt_pts

BKTS_7 = ("buy", "sale", "short", "opt", "intraday", "fx", "fees")
BKTS_5 = ("buy", "sale", "short", "opt", "intraday")


def _lab(d):
    if isinstance(d, str):
        d = dt.date.fromisoformat(d)
    return f"{d.strftime('%b')} {d.day}"


def _short_opt_label(sym, opt_specs, registry):
    if sym in opt_specs:
        o = opt_specs[sym]
        exp = dt.date.fromisoformat(o["expiry"]) if isinstance(o["expiry"], str) else o["expiry"]
        k_s = f"{float(o['strike']):g}"
        return f"{o['underlying']} {k_s}{o['right']} {exp.strftime('%d%b').title()}"
    return registry.display_name(sym, opt_specs=opt_specs)


def _build_dynamic_phases(moves, s0, end_date, phases_override=None):
    """Build chronological phase definitions [(label, start_iso, end_iso), ...]."""
    if phases_override:
        return [(p[0], p[1], p[2]) for p in phases_override]
    if not moves:
        return [(f"{_lab(s0)} – {_lab(end_date)}", s0.isoformat(), end_date.isoformat())]

    span_days = (end_date - s0).days
    if span_days > 548:
        years = sorted({m["d"][:4] for m in moves})
        return [(yr, f"{yr}-01-01", f"{yr}-12-31") for yr in years]

    n = len(moves)
    if n < 6:
        return [(f"{_lab(s0)} – {_lab(end_date)}", s0.isoformat(), end_date.isoformat())]

    i1 = n // 3
    i2 = (2 * n) // 3
    slices = [
        ("Early Period", moves[:i1]),
        ("Mid Period", moves[i1:i2]),
        ("Late Period", moves[i2:]),
    ]
    out = []
    for tag, grp in slices:
        if not grp:
            continue
        d0, d1 = grp[0]["d"], grp[-1]["d"]
        m0 = dt.date.fromisoformat(d0).strftime("%b")
        m1 = dt.date.fromisoformat(d1).strftime("%b")
        rng = m0 if m0 == m1 else f"{m0} – {m1}"
        out.append((f"{rng} ({tag})", d0, d1))
    return out


def compute_decision_analysis(ctx, state, phases_override=None):
    """Run the full 4-counterfactual Pure Portfolio-Freeze analysis engine.

    Returns (decision_payload_dict, internal_artifacts_dict).
    """
    ledger = ctx["ledger"]
    base_cur = ctx["base_cur"]
    cur_spec = ctx["cur_spec"]
    registry = ctx["registry"]
    pricer = ctx["pricer"]
    fx = ctx["fx"]
    benchmarks = ctx["benchmarks"]
    sym_currency = ctx["sym_currency"]
    opt_specs = ctx["opt_specs"]

    days = state["days"]
    s0 = state["s0"]
    open_end = s0
    start_date = state["start_date"]
    end_date = state["end_date"]
    stmt_end = state["stmt_end"]
    nav = state["nav"]
    dep = state["dep"]
    implied_dep = state["implied_dep"]
    units = state["units"]
    uprice = state["uprice"]
    rates = state["margin_rates"]
    trade_only = state["trade_only"]
    is_cash_account = state["is_cash_account"]

    rec = ledger.get("reconciliation") or {}
    st_accr_int = rec.get("accrued_interest_by_cur") or {}

    n_days = len(days)
    day_idx = {d: i for i, d in enumerate(days)}
    idx_end = n_days - 1
    u0 = uprice[s0] if abs(uprice[s0]) > 1e-12 else 1.0
    active_thresh_base = float(cur_spec["active_day_thresh"])

    def is_opt_ev(e):
        return e.get("asset_class") == "OPT" or e.get("symbol") in opt_specs

    def fmt_b(x, signed=True):
        return fmt_money(x, cur_spec, signed=signed)

    # Precompute fast daily FX and price arrays
    all_curs = sorted(set(ctx["currencies"]) | set(sym_currency.values()) | {base_cur})
    fx_arr = {c: [fx.rate(c, d) for d in days] for c in all_curs}
    all_syms = sorted(set(sym_currency.keys()))
    px_arr = {s: [pricer.px(s, d) for d in days] for s in all_syms}

    # Stock-split share basis: a position frozen on day i and valued on a later day j must count the shares a
    # holder receives from splits in (i, j]. split_g[s][i] = product of split ratios effective after days[i]
    # (through end_date); px_adj is on the final share basis, so q_i * split_g[s][i] * px_adj[s][j] is correct.
    split_g = {}
    end_iso = end_date.isoformat()
    for s, sps in (getattr(pricer, "split_events", None) or {}).items():
        if s not in px_arr:
            continue
        g_s = []
        for d in days:
            d_iso = d.isoformat()
            f = 1.0
            for sd, ratio in sps:
                if d_iso < sd <= end_iso:
                    f *= float(ratio)
            g_s.append(f)
        if any(abs(f - 1.0) > 1e-12 for f in g_s):
            split_g[s] = g_s
    px_adj = {s: ([v / split_g[s][i] for i, v in enumerate(arr)] if s in split_g else arr) for s, arr in px_arr.items()}

    def g_at(s, i):
        return split_g[s][i] if s in split_g else 1.0

    def to_end_basis(pos_m, i):
        return {s: q * g_at(s, i) for s, q in pos_m.items() if abs(q) > 1e-9}

    # Index events chronologically
    ev_by_day = defaultdict(list)
    for idx, ev in enumerate(ledger.get("events") or []):
        d_obj = dt.date.fromisoformat(ev["date"])
        if start_date <= d_obj <= end_date:
            ev_by_day[d_obj].append((idx, ev))

    ca_by_day = state["ca_by_day"]
    accr_div_by_day = state["accr_div_by_day"]

    # Pro-rata weighted-average option lot matching (seeded with any opening options!)
    opt_lots = {}
    open_lots_by_sym = defaultdict(list)
    event_opt_role = {}
    lot_counter = 0
    opening_opt_lot_ids = set()

    for sym, orec in (ledger.get("opening") or {}).get("positions", {}).items():
        if orec.get("asset_class") == "OPT" and abs(float(orec["qty"])) > 1e-9:
            lot_counter += 1
            q0 = float(orec["qty"])
            mult = float(orec.get("multiplier", (opt_specs.get(sym) or {}).get("multiplier", 100.0)))
            mp = float(orec.get("mark_price", 0.0))
            open_proc = -q0 * mp * mult
            lot = {
                "id": lot_counter,
                "sym": sym,
                "cur": orec["currency"],
                "open_date": start_date,
                "open_idx": -1,
                "qty_orig": q0,
                "qty_rem": q0,
                "open_proc": open_proc,
                "open_comm": 0.0,
                "open_cash": open_proc,
                "exits": [],
            }
            opt_lots[lot_counter] = lot
            open_lots_by_sym[sym].append(lot)
            opening_opt_lot_ids.add(lot_counter)

    for d in days:
        for idx, e in ev_by_day.get(d, []):
            if e["kind"] != "trade" or not is_opt_ev(e) or abs(float(e["qty"])) < 1e-9:
                continue
            sym = e["symbol"]
            cur = e["currency"]
            qty = float(e["qty"])
            proceeds = float(e["proceeds"])
            comm = float(e.get("commission", 0.0)) + float(e.get("tax", 0.0))
            codes = set(e.get("codes") or [])
            is_exp = "Ep" in codes
            is_ex_as = ("Ex" in codes) or ("A" in codes)
            # Physically-settled exercise/assignment: intrinsic value moves into the same-day underlying stock leg.
            # (Cash-settled exercises carry intrinsic in their own proceeds, so no transfer applies.)
            has_ex_stock_leg = is_ex_as and sym in opt_specs and any(
                e2["kind"] == "trade" and not is_opt_ev(e2) and e2["symbol"] == opt_specs[sym]["underlying"]
                for _, e2 in ev_by_day.get(d, [])
            )
            lot_list = open_lots_by_sym[sym]
            q_rem = qty
            opened_ids = []
            matched_closes = []

            if abs(q_rem) > 1e-9 and lot_list and (lot_list[0]["qty_rem"] > 0) != (q_rem > 0):
                tot_open = sum(abs(l["qty_rem"]) for l in lot_list)
                m_tot = min(abs(q_rem), tot_open)
                sgn_close = 1.0 if q_rem > 0 else -1.0
                for lot in list(lot_list):
                    m = m_tot * (abs(lot["qty_rem"]) / tot_open)
                    frac = m / abs(qty)
                    exit_proc = frac * proceeds
                    exit_comm = frac * comm
                    intr_transfer_cur = 0.0
                    if is_ex_as and sym in opt_specs and has_ex_stock_leg:
                        o = opt_specs[sym]
                        sp = pricer.stock_px(o["underlying"], d)
                        intr_val = max(0.0, (sp - o["strike"]) if o["right"] == "C" else (o["strike"] - sp))
                        mult_o = float(o.get("multiplier", 100.0))
                        intr_transfer_cur = intr_val * mult_o * m * (1.0 if lot["qty_orig"] > 0 else -1.0)
                    lot["exits"].append({
                        "date": d,
                        "qty": m * sgn_close,
                        "proc": exit_proc,
                        "comm": exit_comm,
                        "cash": exit_proc + exit_comm,
                        "cur": cur,
                        "is_exp": is_exp,
                        "is_ex_as": is_ex_as,
                        "intr_transfer_cur": intr_transfer_cur,
                        "close_idx": idx,
                    })
                    matched_closes.append({
                        "lot_id": lot["id"],
                        "open_date": lot["open_date"],
                        "qty": m * sgn_close,
                        "exit_proc": exit_proc,
                        "exit_comm": exit_comm,
                        "exit_cash": exit_proc + exit_comm,
                        "open_cash_share": lot["open_cash"] * (m / abs(lot["qty_orig"])),
                        "cur": cur,
                        "is_exp": is_exp,
                        "is_ex_as": is_ex_as,
                        "intr_transfer_cur": intr_transfer_cur,
                        "sym": sym,
                    })
                    lot["qty_rem"] += m * sgn_close
                    if abs(lot["qty_rem"]) < 1e-9:
                        lot["qty_rem"] = 0.0
                        lot_list.remove(lot)
                q_rem -= m_tot * sgn_close

            if abs(q_rem) > 1e-9:
                frac = abs(q_rem) / abs(qty)
                lot_counter += 1
                lot = {
                    "id": lot_counter,
                    "sym": sym,
                    "cur": cur,
                    "open_date": d,
                    "open_idx": idx,
                    "qty_orig": q_rem,
                    "qty_rem": q_rem,
                    "open_proc": frac * proceeds,
                    "open_comm": frac * comm,
                    "open_cash": frac * (proceeds + comm),
                    "exits": [],
                }
                opt_lots[lot_counter] = lot
                lot_list.append(lot)
                opened_ids.append(lot_counter)

            role = "open" if (opened_ids and not matched_closes) else ("close" if (matched_closes and not opened_ids) else "flip")
            event_opt_role[idx] = {"role": role, "opened_ids": opened_ids, "matched_closes": matched_closes}

    def sched_exits_for_lots(lot_ids, min_date, inclusive=True):
        out = []
        for lid in lot_ids:
            lot = opt_lots[lid]
            for x in lot["exits"]:
                if (x["date"] >= min_date) if inclusive else (x["date"] > min_date):
                    # Exercise/assignment exits are valued at intrinsic (handed to the underlying stock leg)
                    x_cash = x["cash"] + (x["intr_transfer_cur"] if x["is_ex_as"] else 0.0)
                    out.append((day_idx[x["date"]], lot["sym"], x["qty"], x_cash, x["cur"]))
        return out

    # Daily portfolio state replay (matching replay.py to < 1e-6!)
    pos = defaultdict(float)
    for sym, orec in (ledger.get("opening") or {}).get("positions", {}).items():
        pos[sym] = float(orec["qty"])
    cash = defaultdict(float)
    for cur, amt in (ledger.get("opening") or {}).get("cash", {}).items():
        cash[cur] = float(amt)

    accr_div = defaultdict(float)
    accr_int = defaultdict(float)
    accr_by_mo = defaultdict(float)
    active_lot_ids = set(opening_opt_lot_ids)
    day_states = {}

    for d in days:
        di = day_idx[d]
        if d > start_date and not trade_only and not is_cash_account:
            prev_d = d - dt.timedelta(days=1)
            prev_i = di - 1
            prev_mo = prev_d.strftime("%Y-%m")
            smv = defaultdict(float)
            for s, q in pos.items():
                if q < -1e-9:
                    smv[sym_currency[s]] += -q * px_arr[s][prev_i]
            for c in set(cash.keys()) | set(smv.keys()):
                fc = cash[c] - smv[c]
                if fc < 0:
                    inc = -fc * rates.get(c, 0.0) / 365.0
                    accr_int[c] += inc
                    accr_by_mo[(c, prev_mo)] += inc

        for ca in ca_by_day.get(d, []):
            _apply_corp_action_pos_cash(ca, pos, cash, base_cur)

        for ade in accr_div_by_day.get(d, []):
            accr_div[ade["currency"]] += float(ade["amount"])

        evs = ev_by_day.get(d, [])
        for idx, e in evs:
            if e["kind"] == "cashflow" and e["category"] != "tx_tax":
                cur = e["currency"]
                cash[cur] += float(e["amount"])
                if e["category"] == "interest_debit":
                    prior_mo = (d.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
                    cleared = accr_by_mo.pop((cur, prior_mo), 0.0)
                    accr_int[cur] = max(0.0, accr_int[cur] - cleared)

        if d == stmt_end and st_accr_int and not trade_only and not is_cash_account:
            send_mo = stmt_end.strftime("%Y-%m")
            for c in set(accr_int.keys()) | set(st_accr_int.keys()):
                val_owed = max(0.0, -float(st_accr_int.get(c, 0.0)))
                accr_int[c] = val_owed
                accr_by_mo[(c, send_mo)] = val_owed

        dep_today = 0.0
        for idx, e in evs:
            if e["kind"] == "deposit":
                amt = float(e["amount"])
                cash[e["currency"]] += amt
                dep_today += amt * fx_arr[e["currency"]][di]

        # In trade_only mode, inject implied deposits BEFORE trades so before_cash covers today's buy cleanly
        if trade_only and implied_dep[d] > 1e-9:
            # Replicate exact per-currency cash top-up needed after today's trades
            tmp_cash = dict(cash)
            for idx, e in evs:
                if e["kind"] == "trade":
                    c_e = e["currency"]
                    tmp_cash[c_e] = tmp_cash.get(c_e, 0.0) + float(e["proceeds"]) + float(e.get("commission", 0.0)) + float(e.get("tax", 0.0))
                elif e["kind"] == "fx":
                    tmp_cash[e["base_cur"]] = tmp_cash.get(e["base_cur"], 0.0) + float(e["base_qty"])
                    tmp_cash[e["quote_cur"]] = tmp_cash.get(e["quote_cur"], 0.0) + float(e["quote_proceeds"])
                    cc = e.get("commission_cur") or base_cur
                    tmp_cash[cc] = tmp_cash.get(cc, 0.0) + float(e.get("commission_base", 0.0))
                elif e["kind"] == "cashflow" and e["category"] == "tx_tax":
                    tmp_cash[e["currency"]] = tmp_cash.get(e["currency"], 0.0) + float(e["amount"])
            for c_k, v_k in tmp_cash.items():
                if v_k < -1e-6:
                    needed = -v_k
                    cash[c_k] += needed
                    dep_today += needed * fx_arr[c_k][di]

        before_pos = {s: q for s, q in pos.items() if abs(q) > 1e-9}
        before_cash = dict(cash)
        before_accr_div = dict(accr_div)
        before_accr_int = dict(accr_int)
        before_lots = set(active_lot_ids)

        day_trades_ev = []
        day_fx_ev = []
        day_tx_tax_ev = []
        has_stock_trade = has_fx = has_opt_open = has_opt_close = False

        for idx, e in evs:
            k = e["kind"]
            if k == "fx":
                cash[e["base_cur"]] += float(e["base_qty"])
                cash[e["quote_cur"]] += float(e["quote_proceeds"])
                comm_cur = e.get("commission_cur") or base_cur
                cash[comm_cur] += float(e.get("commission_base", 0.0))
                day_fx_ev.append((idx, e))
                has_fx = True
            elif k == "trade":
                pos[e["symbol"]] += float(e["qty"])
                cash[e["currency"]] += float(e["proceeds"]) + float(e.get("commission", 0.0)) + float(e.get("tax", 0.0))
                day_trades_ev.append((idx, e))
                if is_opt_ev(e):
                    role = event_opt_role.get(idx)
                    if role:
                        if role["opened_ids"]:
                            has_opt_open = True
                            active_lot_ids.update(role["opened_ids"])
                        if role["matched_closes"]:
                            has_opt_close = True
                else:
                    has_stock_trade = True
            elif k == "cashflow" and e["category"] == "tx_tax":
                cash[e["currency"]] += float(e["amount"])
                day_tx_tax_ev.append((idx, e))

        v_chk, _ = pricer.value(pos, cash, d, accr_div=accr_div, accr_int=accr_int)
        assert abs(v_chk - nav[d]) < 1e-4, f"NAV replay drift on {d}: {v_chk} vs {nav[d]}"

        day_states[d] = {
            "d": d,
            "before_pos": before_pos,
            "before_cash": before_cash,
            "before_accr_div": before_accr_div,
            "before_accr_int": before_accr_int,
            "before_lots": before_lots,
            "after_pos": {s: q for s, q in pos.items() if abs(q) > 1e-9},
            "after_cash": dict(cash),
            "after_accr_div": dict(accr_div),
            "after_accr_int": dict(accr_int),
            "after_lots": set(active_lot_ids),
            "dep_today": dep_today,
            "trades_ev": day_trades_ev,
            "fx_ev": day_fx_ev,
            "tx_tax_ev": day_tx_tax_ev,
            "has_stock_trade": has_stock_trade,
            "has_fx": has_fx,
            "has_opt_open": has_opt_open,
            "has_opt_close": has_opt_close,
            "has_deposit": abs(dep_today) > 1e-9,
        }

    event_days = [
        d
        for d in days
        if d >= s0
        and (
            day_states[d]["has_stock_trade"]
            or day_states[d]["has_fx"]
            or day_states[d]["has_opt_open"]
            or day_states[d]["has_opt_close"]
            or day_states[d]["has_deposit"]
        )
    ]
    if open_end not in event_days and open_end <= end_date:
        event_days.append(open_end)
        event_days.sort()

    for d in event_days:
        ds = day_states[d]
        if d > open_end and (ds["has_stock_trade"] or ds["has_fx"] or ds["has_opt_open"]):
            assert d.weekday() < 5, f"Weekend move day {d} ({d.strftime('%a')})"

    # Benchmark-invariant Dividends, Borrow, Short-div & Paid Fees (S0 -> END)
    div_paid_f = 0.0
    borrow_f = 0.0
    short_div_f = 0.0
    fees_paid_f = 0.0
    for ev in ledger.get("events") or []:
        dd = dt.date.fromisoformat(ev["date"])
        if dd <= s0 or dd > end_date:
            continue
        di_e = day_idx[dd]
        k_e = ev["kind"]
        if k_e == "trade":
            fees_paid_f += (float(ev.get("commission", 0.0)) + float(ev.get("tax", 0.0))) * fx_arr[ev["currency"]][di_e]
        elif k_e == "fx":
            cc = ev.get("commission_cur") or base_cur
            fees_paid_f += float(ev.get("commission_base", 0.0)) * fx_arr[cc][di_e]
        elif k_e == "cashflow":
            cat = ev["category"]
            v_pay = float(ev["amount"]) * fx_arr[ev["currency"]][di_e]
            if cat == "tx_tax":
                fees_paid_f += v_pay
            elif cat == "borrow_fee":
                borrow_f += v_pay
            elif cat == "short_div":
                short_div_f += v_pay
            elif cat in ("dividend", "wht"):
                div_paid_f += v_pay

    end_accr_div_f = sum(a * fx_arr[c][idx_end] for c, a in day_states[end_date]["after_accr_div"].items())
    s0_accr_div_f = sum(a * fx_arr[c][idx_end] for c, a in day_states[s0]["after_accr_div"].items())
    div_base_f = div_paid_f + (end_accr_div_f - s0_accr_div_f)
    borrow_total_f = borrow_f + short_div_f
    fees_paid_i = round(fees_paid_f)

    # Precompute benchmark-independent shared day snapshots & option exit-timing audit
    shared_days = []
    opt_exits_grouped = defaultdict(lambda: {"realized_base": 0.0, "vs_expiry_base": 0.0, "qty": 0.0})
    move_counter_s = 0
    has_any_options = bool(opt_lots)

    def make_holdings_and_lev(ds, d):
        _, parts_aft = pricer.value(ds["after_pos"], ds["after_cash"], d)
        gross_aft = sum(abs(v) for v in parts_aft.values())
        lev_aft = gross_aft / nav[d] if abs(nav[d]) > 1e-9 else 0.0

        v_bef, parts_bef = pricer.value(
            ds["before_pos"],
            ds["before_cash"],
            d,
            accr_div=ds["before_accr_div"],
            accr_int=ds["before_accr_int"],
        )
        gross_bef = sum(abs(v) for v in parts_bef.values())
        net_bef = sum(parts_bef.values())
        pre_lev = gross_bef / v_bef if abs(v_bef) > 1e-9 else 0.0
        pre_net_lev = net_bef / v_bef if abs(v_bef) > 1e-9 else 0.0

        hlist = []
        for sym, q in sorted(ds["after_pos"].items(), key=lambda x: -abs(parts_aft.get(x[0], 0.0))):
            val_b = parts_aft.get(sym, 0.0)
            hlist.append({
                "sym": sym,
                "label": _short_opt_label(sym, opt_specs, registry),
                "theme": registry.theme_of(sym, opt_specs=opt_specs),
                "qty": round(q, 3),
                "val_base": round(val_b),
                "w_pct": round(val_b / nav[d] * 100.0, 1) if abs(nav[d]) > 1e-9 else 0.0,
            })
        return hlist, round(lev_aft, 2), round(pre_lev, 2), round(pre_net_lev, 2)

    for d in event_days:
        ds = day_states[d]
        if d <= open_end:
            kind = "opening"
        elif ds["has_stock_trade"] or ds["has_fx"] or ds["has_opt_open"]:
            kind = "move"
            move_counter_s += 1
        elif ds["has_opt_close"]:
            kind = "opt_event"
        else:
            kind = "deposit"

        di = day_idx[d]
        for idx, e in ds["trades_ev"]:
            if not is_opt_ev(e):
                continue
            role = event_opt_role.get(idx)
            if not role or not role["matched_closes"]:
                continue
            sym = e["symbol"]
            for mc in role["matched_closes"]:
                cur = mc["cur"]
                k_opt = "opt_expire" if mc["is_exp"] else "opt_close"
                exit_cash_eff = mc["exit_cash"] + (mc["intr_transfer_cur"] if mc["is_ex_as"] else 0.0)
                real_b = mc["open_cash_share"] * fx_arr[cur][day_idx[mc["open_date"]]] + exit_cash_eff * fx_arr[cur][di]
                if mc["is_exp"]:
                    vs_exp = 0.0
                else:
                    q_open_signed = -mc["qty"]
                    exp_d = dt.date.fromisoformat(opt_specs[sym]["expiry"]) if sym in opt_specs else end_date
                    d_settle = min(exp_d, end_date)
                    end_v_cur = q_open_signed * pricer.px(sym, d_settle)
                    vs_exp = (exit_cash_eff - end_v_cur) * fx_arr[cur][di]
                gk_o = (d.isoformat(), _short_opt_label(sym, opt_specs, registry), k_opt)
                opt_exits_grouped[gk_o]["realized_base"] += real_b
                opt_exits_grouped[gk_o]["vs_expiry_base"] += vs_exp
                opt_exits_grouped[gk_o]["qty"] += abs(mc["qty"])

        hlist, lev, pre_lev, pre_net_lev = make_holdings_and_lev(ds, d)
        shared_days.append({
            "d": d.isoformat(),
            "kind": kind,
            "move_num": (move_counter_s if kind == "move" else None),
            "nav": round(nav[d]),
            "lev": lev,
            "pre_lev": pre_lev,
            "pre_net_lev": pre_net_lev,
            "dep": round(ds["dep_today"]),
            "holdings": hlist,
        })

    opt_exits_audit = [
        {
            "d": k[0],
            "label": k[1],
            "kind": k[2],
            "realized_base": round(v["realized_base"]),
            "vs_expiry_base": (0 if k[2] == "opt_expire" else round(v["vs_expiry_base"])),
        }
        for k, v in sorted(opt_exits_grouped.items())
    ]

    ds_end = day_states[end_date]
    hlist_e, lev_e, pre_lev_e, pre_net_lev_e = make_holdings_and_lev(ds_end, end_date)
    shared_days.append({
        "d": end_date.isoformat(),
        "kind": "end",
        "move_num": None,
        "nav": round(nav[end_date]),
        "lev": lev_e,
        "pre_lev": pre_lev_e,
        "pre_net_lev": pre_net_lev_e,
        "dep": 0,
        "holdings": hlist_e,
    })

    # ---------- Benchmark evaluator (Pure Portfolio-Freeze engine)
    def run_benchmark(b_key, b_name, b_ticker, b_at, cash_ref=None):
        b_arr = [b_at(d) for d in days]
        b_s0, b_end = b_arr[day_idx[s0]], b_arr[idx_end]
        b_ret_end = (b_end / b_s0 - 1.0) if abs(b_s0) > 1e-12 else 0.0

        bench_units = {}
        cum_dep = {}
        bu = 0.0
        cd_sum = 0.0
        for d in days:
            di = day_idx[d]
            if d < s0:
                bench_units[d] = 0.0
                cum_dep[d] = 0.0
            elif d == s0:
                cd_sum = nav[s0]
                bu = nav[s0] / b_arr[di]
                bench_units[d], cum_dep[d] = bu, cd_sum
            else:
                if abs(dep[d]) > 1e-9:
                    cd_sum += dep[d]
                    bu += dep[d] / b_arr[di]
                bench_units[d], cum_dep[d] = bu, cd_sum

        def park_positive_free_cash(p_sim, c_sim, u_b, t_idx, cost_by_cur=None):
            # p_sim quantities are on the final share basis (see to_end_basis)
            if b_key == "cash":
                return u_b
            smv = {}
            for s, q in p_sim.items():
                if q < -1e-9:
                    cs = sym_currency[s]
                    smv[cs] = smv.get(cs, 0.0) + (-q) * px_adj[s][t_idx]
            pos_fc = {}
            pos_b = 0.0
            neg_b = 0.0
            for c in set(c_sim.keys()) | set(smv.keys()):
                fc = c_sim.get(c, 0.0) - smv.get(c, 0.0)
                if fc > 1e-9:
                    pos_fc[c] = fc
                    pos_b += fc * fx_arr[c][t_idx]
                elif fc < -1e-9:
                    neg_b += (-fc) * fx_arr[c][t_idx]
            net_b = pos_b - neg_b
            if net_b > 1e-9 and pos_b > 1e-9:
                alpha = net_b / pos_b
                u_b += net_b / b_arr[t_idx]
                for c, fc in pos_fc.items():
                    c_sim[c] = c_sim.get(c, 0.0) - alpha * fc
                    if cost_by_cur is not None:
                        cost_by_cur[c] = cost_by_cur.get(c, 0.0) + alpha * fc * fx_arr[c][t_idx]
            elif net_b < -1e-9 and u_b > 1e-12:
                need = -net_b
                sell_b = min(u_b * b_arr[t_idx], need)
                u_b -= sell_b / b_arr[t_idx]
                c_sim[base_cur] = c_sim.get(base_cur, 0.0) + sell_b
                if cost_by_cur is not None:
                    cost_by_cur[base_cur] = cost_by_cur.get(base_cur, 0.0) - sell_b
            return u_b

        def path_carry_and_value(pos_m, cash_m, sched_exits, idx_d, idx_t, accr_div_m=None, accr_int_m=None):
            p_sim = to_end_basis(pos_m, idx_d)
            c_sim = {c: a for c, a in cash_m.items() if abs(a) > 1e-12}
            future_by_day = defaultdict(list)
            for ti, sym, qd, cd, cur in sched_exits:
                if ti > idx_t:
                    continue
                if ti == idx_d:
                    p_sim[sym] = p_sim.get(sym, 0.0) + qd
                    if abs(p_sim[sym]) < 1e-9:
                        p_sim.pop(sym, None)
                    c_sim[cur] = c_sim.get(cur, 0.0) + cd
                elif ti > idx_d:
                    future_by_day[ti].append((sym, qd, cd, cur))

            c_raw = dict(c_sim)
            for ti in sorted(future_by_day):
                for _, _, cd, cur in future_by_day[ti]:
                    c_raw[cur] = c_raw.get(cur, 0.0) + cd

            u_b = park_positive_free_cash(p_sim, c_sim, 0.0, idx_d)
            u_b_cost = u_b * b_arr[idx_d]
            intr_local = {}
            short_syms = [s for s, q in p_sim.items() if q < -1e-9]

            for ti in range(idx_d + 1, idx_t + 1):
                if not trade_only and not is_cash_account:
                    prev_i = ti - 1
                    if short_syms:
                        smv = {}
                        for s in short_syms:
                            q = p_sim[s]
                            cs = sym_currency[s]
                            smv[cs] = smv.get(cs, 0.0) + (-q) * px_adj[s][prev_i]
                        for c in set(c_sim.keys()) | set(smv.keys()):
                            fc = c_sim.get(c, 0.0) - smv.get(c, 0.0)
                            if fc < -1e-9:
                                intr_local[c] = intr_local.get(c, 0.0) + (-fc) * rates.get(c, 0.0) / 365.0
                    else:
                        for c, a in c_sim.items():
                            if a < -1e-9:
                                intr_local[c] = intr_local.get(c, 0.0) + (-a) * rates.get(c, 0.0) / 365.0

                if ti in future_by_day:
                    for sym, qd, cd, cur in future_by_day[ti]:
                        p_sim[sym] = p_sim.get(sym, 0.0) + qd
                        if abs(p_sim[sym]) < 1e-9:
                            p_sim.pop(sym, None)
                        c_sim[cur] = c_sim.get(cur, 0.0) + cd
                    short_syms = [s for s, q in p_sim.items() if q < -1e-9]
                    u_prev = u_b
                    u_b = park_positive_free_cash(p_sim, c_sim, u_b, ti)
                    u_b_cost += (u_b - u_prev) * b_arr[ti]

            v_pos = sum(q * px_adj[s][idx_t] * fx_arr[sym_currency[s]][idx_t] for s, q in p_sim.items())
            v_raw_cash = sum(a * fx_arr[c][idx_t] for c, a in c_raw.items())
            v_fin_cash = sum(a * fx_arr[c][idx_t] for c, a in c_sim.items())
            v_bench = u_b * b_arr[idx_t]
            v_intr = sum(a * fx_arr[c][idx_t] for c, a in intr_local.items())
            v_accr_div = sum(a * fx_arr[c][idx_t] for c, a in (accr_div_m or {}).items())
            v_accr_int = sum(a * fx_arr[c][idx_t] for c, a in (accr_int_m or {}).items())

            v_raw_t = v_pos + v_raw_cash + v_accr_div - v_accr_int
            pure_carry = (v_bench - u_b_cost) - v_intr
            park_fx = (u_b_cost + v_fin_cash) - v_raw_cash
            net_carry = pure_carry + park_fx
            return v_raw_t + net_carry, v_raw_t, net_carry

        carry_memo = {}

        def path_carry_parts(pos_m, cash_m, sched_exits, idx_d, idx_t, want_by_cur=False):
            if not want_by_cur:
                short_key = tuple(sorted((s, round(q, 8)) for s, q in pos_m.items() if q < -1e-9))
                cash_key = tuple(sorted((c, round(a, 8)) for c, a in cash_m.items() if abs(a) > 1e-12))
                sched_key = tuple(sorted(sched_exits)) if sched_exits else ()
                mkey = (idx_d, idx_t, short_key, cash_key, sched_key)
                if mkey in carry_memo:
                    return carry_memo[mkey]

            p_sim = to_end_basis(pos_m, idx_d)
            c_sim = {c: a for c, a in cash_m.items() if abs(a) > 1e-12}
            future_by_day = None
            if sched_exits:
                future_by_day = defaultdict(list)
                for ti, sym, qd, cd, cur in sched_exits:
                    if ti > idx_t:
                        continue
                    if ti == idx_d:
                        p_sim[sym] = p_sim.get(sym, 0.0) + qd
                        if abs(p_sim[sym]) < 1e-9:
                            p_sim.pop(sym, None)
                        c_sim[cur] = c_sim.get(cur, 0.0) + cd
                    elif ti > idx_d:
                        future_by_day[ti].append((sym, qd, cd, cur))
                if not future_by_day:
                    future_by_day = None

            c_raw = dict(c_sim)
            if future_by_day:
                for ti in sorted(future_by_day):
                    for _, _, cd, cur in future_by_day[ti]:
                        c_raw[cur] = c_raw.get(cur, 0.0) + cd

            cost_by_cur = {} if want_by_cur else None
            u_b = park_positive_free_cash(p_sim, c_sim, 0.0, idx_d, cost_by_cur=cost_by_cur)
            u_b_cost = u_b * b_arr[idx_d]
            short_syms = [s for s, q in p_sim.items() if q < -1e-9]
            intr_local = {}

            if not future_by_day and not short_syms:
                nd = idx_t - idx_d
                if nd > 0 and not trade_only and not is_cash_account:
                    for c, a in c_sim.items():
                        if a < -1e-9:
                            intr_local[c] = (-a) * rates.get(c, 0.0) * nd / 365.0
            else:
                for ti in range(idx_d + 1, idx_t + 1):
                    if not trade_only and not is_cash_account:
                        prev_i = ti - 1
                        if short_syms:
                            smv = {}
                            for s in short_syms:
                                q = p_sim[s]
                                cs = sym_currency[s]
                                smv[cs] = smv.get(cs, 0.0) + (-q) * px_adj[s][prev_i]
                            for c in set(c_sim.keys()) | set(smv.keys()):
                                fc = c_sim.get(c, 0.0) - smv.get(c, 0.0)
                                if fc < -1e-9:
                                    intr_local[c] = intr_local.get(c, 0.0) + (-fc) * rates.get(c, 0.0) / 365.0
                        else:
                            for c, a in c_sim.items():
                                if a < -1e-9:
                                    intr_local[c] = intr_local.get(c, 0.0) + (-a) * rates.get(c, 0.0) / 365.0
                    if future_by_day and ti in future_by_day:
                        for sym, qd, cd, cur in future_by_day[ti]:
                            p_sim[sym] = p_sim.get(sym, 0.0) + qd
                            if abs(p_sim[sym]) < 1e-9:
                                p_sim.pop(sym, None)
                            c_sim[cur] = c_sim.get(cur, 0.0) + cd
                        short_syms = [s for s, q in p_sim.items() if q < -1e-9]
                        u_prev = u_b
                        u_b = park_positive_free_cash(p_sim, c_sim, u_b, ti, cost_by_cur=cost_by_cur)
                        u_b_cost += (u_b - u_prev) * b_arr[ti]

            v_raw_cash = sum(a * fx_arr[c][idx_t] for c, a in c_raw.items())
            v_fin_cash = sum(a * fx_arr[c][idx_t] for c, a in c_sim.items())
            v_bench = u_b * b_arr[idx_t]
            v_intr = sum(a * fx_arr[c][idx_t] for c, a in intr_local.items())
            pure_carry = (v_bench - u_b_cost) - v_intr
            park_fx = (u_b_cost + v_fin_cash) - v_raw_cash
            if want_by_cur:
                pbc = {}
                for c in set(cost_by_cur.keys()) | set(c_sim.keys()) | set(c_raw.keys()):
                    v_c = cost_by_cur.get(c, 0.0) + (c_sim.get(c, 0.0) - c_raw.get(c, 0.0)) * fx_arr[c][idx_t]
                    if abs(v_c) > 1e-12:
                        pbc[c] = v_c
                return pure_carry, park_fx, pbc
            carry_memo[mkey] = (pure_carry, park_fx)
            return pure_carry, park_fx

        def path_carry_fast(pos_m, cash_m, sched_exits, idx_d, idx_t):
            return path_carry_parts(pos_m, cash_m, sched_exits, idx_d, idx_t)[0]

        def attribute_move(ds, idx_t=idx_end):
            d_obj = ds["d"]
            idx_d = day_idx[d_obj]
            before_pos = ds["before_pos"]
            sched_before = sched_exits_for_lots(ds["before_lots"], d_obj, inclusive=True)
            base_pos = defaultdict(float, before_pos)
            base_cash = defaultdict(float, ds["before_cash"])
            base_sched = []
            for ti, sym, qd, cd, cur in sched_before:
                if ti == idx_d:
                    base_pos[sym] += qd
                    if abs(base_pos[sym]) < 1e-9:
                        base_pos.pop(sym, None)
                    base_cash[cur] += cd
                elif ti > idx_d:
                    base_sched.append((ti, sym, qd, cd, cur))

            legs = []
            ex_as_stock_transfer = defaultdict(float)
            for idx_e, e in ds["trades_ev"]:
                if is_opt_ev(e):
                    role = event_opt_role.get(idx_e)
                    if role:
                        for mc in role["matched_closes"]:
                            if mc["is_ex_as"] and abs(mc["intr_transfer_cur"]) > 1e-9 and mc["sym"] in opt_specs:
                                # Local-currency intrinsic: the stock leg is booked at strike + intrinsic (= market)
                                ex_as_stock_transfer[opt_specs[mc["sym"]]["underlying"]] += mc["intr_transfer_cur"]

            # 1. Stock legs
            stk_by_sym = defaultdict(list)
            for idx_e, e in ds["trades_ev"]:
                if not is_opt_ev(e):
                    stk_by_sym[e["symbol"]].append(e)

            fee_cash_by_cur = defaultdict(float)
            for sym in sorted(stk_by_sym.keys()):
                elist = stk_by_sym[sym]
                cur = elist[0]["currency"]
                fx_d = fx_arr[cur][idx_d]
                fx_t = fx_arr[cur][idx_t]
                comm_tot = sum(float(e.get("commission", 0.0)) + float(e.get("tax", 0.0)) for e in elist)
                if abs(comm_tot) > 1e-12:
                    fee_cash_by_cur[cur] += comm_tot
                q_buy = sum(float(e["qty"]) for e in elist if float(e["qty"]) > 0)
                p_buy = sum(float(e["proceeds"]) for e in elist if float(e["qty"]) > 0)
                q_sell = sum(-float(e["qty"]) for e in elist if float(e["qty"]) < 0)
                p_sell = sum(float(e["proceeds"]) for e in elist if float(e["qty"]) < 0)
                # Exercise/assignment: the stock leg is booked at strike + intrinsic (market value), matching the
                # option exit valued at intrinsic in the freeze counterfactual (sched_exits_for_lots).
                xfer = ex_as_stock_transfer.get(sym, 0.0)
                q_net = q_buy - q_sell
                q_rt = min(q_buy, q_sell)
                if q_rt > 1e-9:
                    cash_rt = q_rt * (p_buy / q_buy + p_sell / q_sell)
                    p_net = (p_buy + p_sell) - cash_rt
                    if abs(q_net) <= 1e-9:
                        cash_rt -= xfer
                    legs.append({
                        "bucket": "intraday", "sym": sym, "pos_d": {}, "cash_d": {cur: cash_rt},
                        "sched_add": [], "dv_ex": cash_rt * fx_t, "fx_shift": cash_rt * (fx_t - fx_d), "lot_id": None,
                    })
                else:
                    p_net = p_buy + p_sell
                if abs(q_net) > 1e-9:
                    q0 = before_pos.get(sym, 0.0)
                    px_t_b = px_adj[sym][idx_t] * g_at(sym, idx_d) * fx_t  # day-d shares valued at idx_t

                    def add_l(bkt, dq, dp):
                        legs.append({
                            "bucket": bkt, "sym": sym, "pos_d": {sym: dq}, "cash_d": {cur: dp},
                            "sched_add": [], "dv_ex": dq * px_t_b + dp * fx_t,
                            "fx_shift": dp * (fx_t - fx_d), "lot_id": None,
                        })

                    if q_net > 0:
                        if q0 >= -1e-9:
                            add_l("buy", q_net, p_net - xfer)
                        elif q0 + q_net <= 1e-9:
                            add_l("short", q_net, p_net - xfer)
                        else:
                            u_p = p_net / q_net
                            add_l("short", -q0, u_p * (-q0))
                            add_l("buy", q0 + q_net, u_p * (q0 + q_net) - xfer)
                    else:
                        if q0 <= 1e-9:
                            add_l("short", q_net, p_net - xfer)
                        elif q0 + q_net >= -1e-9:
                            add_l("sale", q_net, p_net - xfer)
                        else:
                            u_p = p_net / q_net
                            add_l("sale", -q0, u_p * (-q0))
                            add_l("short", q0 + q_net, u_p * (q0 + q_net) - xfer)

            for idx_e, e in ds["tx_tax_ev"]:
                fee_cash_by_cur[e["currency"]] += float(e["amount"])

            # 2. Option open legs (commissions cleanly separated into Fees)
            for idx_e, e in ds["trades_ev"]:
                if not is_opt_ev(e):
                    continue
                role = event_opt_role.get(idx_e)
                if not role:
                    continue
                for lid in role["opened_ids"]:
                    lot = opt_lots[lid]
                    sym, cur = lot["sym"], lot["cur"]
                    fx_d = fx_arr[cur][idx_d]
                    fx_t = fx_arr[cur][idx_t]
                    proc_d = lot["open_proc"]
                    comm_d = lot["open_comm"]
                    fut_proc = []
                    fut_comm = []
                    q_end = lot["qty_orig"]
                    exit_proc_sum = 0.0
                    exit_comm_sum = 0.0
                    fx_shift_opt = lot["open_proc"] * (fx_t - fx_d)
                    fx_shift_fee = lot["open_comm"] * (fx_t - fx_d)
                    for x in lot["exits"]:
                        ti_x = day_idx[x["date"]]
                        if ti_x > idx_t:
                            continue
                        # Exercise/assignment exits are worth their intrinsic (handed to the underlying stock leg)
                        x_proc = x["proc"] + (x["intr_transfer_cur"] if x["is_ex_as"] else 0.0)
                        q_end += x["qty"]
                        exit_proc_sum += x_proc
                        exit_comm_sum += x["comm"]
                        fx_x = fx_arr[cur][ti_x]
                        fx_shift_opt += x_proc * (fx_t - fx_x)
                        fx_shift_fee += x["comm"] * (fx_t - fx_x)
                        if ti_x == idx_d:
                            proc_d += x_proc
                            comm_d += x["comm"]
                        else:
                            fut_proc.append((ti_x, sym, x["qty"], x_proc, cur))
                            if abs(x["comm"]) > 1e-12:
                                fut_comm.append((ti_x, sym, 0.0, x["comm"], cur))
                    q_d = lot["qty_orig"] + sum(x["qty"] for x in lot["exits"] if day_idx[x["date"]] == idx_d)
                    dv_opt = (
                        (lot["open_proc"] + exit_proc_sum) * fx_t
                        + (q_end * px_arr[sym][idx_t] * fx_t if abs(q_end) > 1e-9 else 0.0)
                    )
                    legs.append({
                        "bucket": "opt", "sym": sym,
                        "pos_d": ({sym: q_d} if abs(q_d) > 1e-9 else {}),
                        "cash_d": {cur: proc_d}, "sched_add": fut_proc,
                        "dv_ex": dv_opt, "fx_shift": fx_shift_opt, "lot_id": lid,
                    })
                    if abs(lot["open_comm"]) > 1e-12 or abs(exit_comm_sum) > 1e-12:
                        legs.append({
                            "bucket": "fees", "sym": sym, "pos_d": {},
                            "cash_d": {cur: comm_d}, "sched_add": fut_comm,
                            "dv_ex": (lot["open_comm"] + exit_comm_sum) * fx_t,
                            "fx_shift": fx_shift_fee, "lot_id": None,
                        })

            # 3. FX conversions (merged into one net FX leg for Shapley)
            fx_merged = defaultdict(lambda: [0.0, 0.0])
            fx_cash_tot = defaultdict(float)
            fx_dv_tot = 0.0
            for idx_e, e in ds["fx_ev"]:
                bc, qc = e["base_cur"], e["quote_cur"]
                bq, qp = float(e["base_qty"]), float(e["quote_proceeds"])
                fx_merged[(bc, qc)][0] += bq
                fx_merged[(bc, qc)][1] += qp
                fx_cash_tot[bc] += bq
                fx_cash_tot[qc] += qp
                fx_dv_tot += bq * fx_arr[bc][idx_t] + qp * fx_arr[qc][idx_t]
                comm_b = float(e.get("commission_base", 0.0))
                if abs(comm_b) > 1e-12:
                    cc = e.get("commission_cur") or base_cur
                    fee_cash_by_cur[cc] += comm_b
            fx_pair_meta = []
            for (bc, qc), (qt, pr) in sorted(fx_merged.items()):
                dv_p = qt * fx_arr[bc][idx_t] + pr * fx_arr[qc][idx_t]
                notional_p = abs(qt) * fx_arr[bc][idx_d]
                fx_pair_meta.append((f"{bc}.{qc}", dv_p, notional_p))
            if fx_pair_meta:
                legs.append({
                    "bucket": "fx", "sym": "FX", "pos_d": {}, "cash_d": dict(fx_cash_tot),
                    "sched_add": [], "dv_ex": fx_dv_tot, "fx_shift": 0.0, "lot_id": None,
                    "fx_pairs": fx_pair_meta,
                })

            # 4. Fees merged per currency
            for cur, amt in sorted(fee_cash_by_cur.items()):
                if abs(amt) > 1e-12:
                    fx_d = fx_arr[cur][idx_d]
                    fx_t = fx_arr[cur][idx_t]
                    legs.append({
                        "bucket": "fees", "sym": f"FEES.{cur}", "pos_d": {}, "cash_d": {cur: amt},
                        "sched_add": [], "dv_ex": amt * fx_t, "fx_shift": amt * (fx_t - fx_d), "lot_id": None,
                    })

            # 4b. Pair same-day trade-funding FX with same-day trades for carry allocation ONLY
            for lg in legs:
                lg["carry_cash_d"] = dict(lg["cash_d"])
            fx_lgs = [lg for lg in legs if lg["bucket"] == "fx"]
            non_fx_lgs = [lg for lg in legs if lg["bucket"] != "fx"]
            if fx_lgs and non_fx_lgs:
                fx_lg = fx_lgs[0]
                for c in sorted(set(fx_lg["carry_cash_d"].keys())):
                    if c == base_cur:
                        continue
                    fx_c = fx_lg["carry_cash_d"].get(c, 0.0)
                    tr_c = sum(lg["carry_cash_d"].get(c, 0.0) for lg in non_fx_lgs)
                    if fx_c * tr_c < -1e-9:
                        sgn_tr = 1.0 if tr_c > 0 else -1.0
                        same_lgs = [lg for lg in non_fx_lgs if lg["carry_cash_d"].get(c, 0.0) * sgn_tr > 1e-9]
                        tot_same = sum(abs(lg["carry_cash_d"].get(c, 0.0)) for lg in same_lgs)
                        if tot_same > 1e-9:
                            matched_abs = min(abs(tr_c), abs(fx_c))
                            matched_c = -sgn_tr * matched_abs
                            matched_base = matched_c * fx_arr[c][idx_d]
                            fx_lg["carry_cash_d"][c] = fx_lg["carry_cash_d"].get(c, 0.0) - matched_c
                            fx_lg["carry_cash_d"][base_cur] = fx_lg["carry_cash_d"].get(base_cur, 0.0) + matched_base
                            for lg in same_lgs:
                                w = abs(lg["carry_cash_d"].get(c, 0.0)) / tot_same
                                lg["carry_cash_d"][c] = lg["carry_cash_d"].get(c, 0.0) + w * matched_c
                                lg["carry_cash_d"][base_cur] = lg["carry_cash_d"].get(base_cur, 0.0) - w * matched_base

            # 5. Exact Shapley carry allocation with O(n) linear fast-path
            n = len(legs)
            dc_shap = [0.0] * n
            if n > 0:
                has_any_sched = bool(base_sched) or any(lg["sched_add"] for lg in legs)
                has_any_short = any(q < -1e-9 for q in base_pos.values()) or any(
                    (base_pos.get(s, 0.0) + min(0.0, dq)) < -1e-9 for lg in legs for s, dq in lg["pos_d"].items()
                )
                is_linear = False
                if not has_any_sched and not has_any_short:
                    pos_add = defaultdict(float)
                    neg_add = defaultdict(float)
                    for lg in legs:
                        for c, a in lg["carry_cash_d"].items():
                            if a > 0:
                                pos_add[c] += a
                            else:
                                neg_add[c] += a
                    all_c = set(base_cash.keys()) | set(pos_add.keys()) | set(neg_add.keys())
                    if all((base_cash.get(c, 0.0) + pos_add[c]) <= 1e-9 for c in all_c):
                        is_linear = True
                    elif all((base_cash.get(c, 0.0) + neg_add[c]) >= -1e-9 for c in all_c):
                        is_linear = True

                if is_linear or n == 1:
                    p_cur = defaultdict(float, base_pos)
                    c_cur = defaultdict(float, base_cash)
                    sc_cur = list(base_sched)
                    prev_c = path_carry_fast(p_cur, c_cur, sc_cur, idx_d, idx_t)
                    for i in range(n):
                        for s, dq in legs[i]["pos_d"].items():
                            p_cur[s] += dq
                            if abs(p_cur[s]) < 1e-9:
                                p_cur.pop(s, None)
                        for c, a in legs[i]["carry_cash_d"].items():
                            c_cur[c] += a
                        if legs[i]["sched_add"]:
                            sc_cur.extend(legs[i]["sched_add"])
                        nxt_c = path_carry_fast(p_cur, c_cur, sc_cur, idx_d, idx_t)
                        dc_shap[i] = nxt_c - prev_c
                        prev_c = nxt_c
                elif n <= 8:
                    val_mask = {}
                    for mask in range(1 << n):
                        p_cur = defaultdict(float, base_pos)
                        c_cur = defaultdict(float, base_cash)
                        sc_cur = list(base_sched)
                        for i in range(n):
                            if mask & (1 << i):
                                for s, dq in legs[i]["pos_d"].items():
                                    p_cur[s] += dq
                                    if abs(p_cur[s]) < 1e-9:
                                        p_cur.pop(s, None)
                                for c, a in legs[i]["carry_cash_d"].items():
                                    c_cur[c] += a
                                if legs[i]["sched_add"]:
                                    sc_cur.extend(legs[i]["sched_add"])
                        val_mask[mask] = path_carry_fast(p_cur, c_cur, sc_cur, idx_d, idx_t)
                    fact = [math.factorial(k) for k in range(n + 1)]
                    fn = float(fact[n])
                    for i in range(n):
                        bit = 1 << i
                        acc_s = 0.0
                        for mask in range(1 << n):
                            if mask & bit:
                                continue
                            k_sz = mask.bit_count()
                            w = (fact[k_sz] * fact[n - 1 - k_sz]) / fn
                            acc_s += w * (val_mask[mask | bit] - val_mask[mask])
                        dc_shap[i] = acc_s
                else:
                    rng = random.Random(d_obj.toordinal() * 10007 + n)
                    n_pairs = 64
                    ord_base = list(range(n))

                    def run_ord(order):
                        p_cur = defaultdict(float, base_pos)
                        c_cur = defaultdict(float, base_cash)
                        sc_cur = list(base_sched)
                        prev_c = path_carry_fast(p_cur, c_cur, sc_cur, idx_d, idx_t)
                        for idx_l in order:
                            lg = legs[idx_l]
                            for s, dq in lg["pos_d"].items():
                                p_cur[s] += dq
                                if abs(p_cur[s]) < 1e-9:
                                    p_cur.pop(s, None)
                            for c, a in lg["carry_cash_d"].items():
                                c_cur[c] += a
                            if lg["sched_add"]:
                                sc_cur.extend(lg["sched_add"])
                            nxt_c = path_carry_fast(p_cur, c_cur, sc_cur, idx_d, idx_t)
                            dc_shap[idx_l] += nxt_c - prev_c
                            prev_c = nxt_c

                    for _ in range(n_pairs):
                        perm = ord_base[:]
                        rng.shuffle(perm)
                        run_ord(perm)
                        run_ord(perm[::-1])
                    sc_mc = 1.0 / (2.0 * n_pairs)
                    dc_shap = [x * sc_mc for x in dc_shap]

            # 6. Base-currency FX transfer + parked-foreign-cash FX neutralization delta
            _, park_fx_bef, pbc_bef = path_carry_parts(base_pos, base_cash, base_sched, idx_d, idx_t, want_by_cur=True)
            aft_sched = sched_exits_for_lots(ds["after_lots"], d_obj, inclusive=False)
            _, park_fx_aft, pbc_aft = path_carry_parts(
                ds["after_pos"], ds["after_cash"], aft_sched, idx_d, idx_t, want_by_cur=True
            )
            d_park_fx = park_fx_aft - park_fx_bef

            split_base = {b: 0.0 for b in BKTS_7}
            per_sym_leg_base = defaultdict(float)
            opt_open_base_by_lid = {}
            net_fx_by_cur = defaultdict(float)
            for c in set(pbc_aft.keys()) | set(pbc_bef.keys()):
                d_c = pbc_aft.get(c, 0.0) - pbc_bef.get(c, 0.0)
                if abs(d_c) > 1e-12:
                    net_fx_by_cur[c] += d_c

            split_base["fx"] += d_park_fx
            for i, lg in enumerate(legs):
                val = lg["dv_ex"] + dc_shap[i]
                fxs = lg["fx_shift"]
                adj_val = val - fxs
                split_base[lg["bucket"]] += adj_val
                if abs(fxs) > 1e-12:
                    split_base["fx"] += fxs
                    f_curs = [c for c in lg["cash_d"] if c != base_cur]
                    c_key = f_curs[0] if f_curs else base_cur
                    net_fx_by_cur[c_key] += fxs
                if lg["bucket"] == "fx" and "fx_pairs" in lg:
                    tot_not = sum(p_not for _, _, p_not in lg["fx_pairs"]) or 1.0
                    for p_sym, p_dv, p_not in lg["fx_pairs"]:
                        bc, qc = p_sym.split(".")
                        leg_v = p_dv + dc_shap[i] * (p_not / tot_not)
                        c_key = bc if bc != base_cur else qc
                        net_fx_by_cur[c_key] += leg_v
                elif lg["bucket"] != "fees":
                    per_sym_leg_base[(lg["bucket"], lg["sym"])] += adj_val
                if lg["lot_id"] is not None:
                    opt_open_base_by_lid[lg["lot_id"]] = adj_val

            assert abs(sum(net_fx_by_cur.values()) - split_base["fx"]) < 1e-6, (
                f"FX currency decomposition mismatch on {d_obj}: {sum(net_fx_by_cur.values())} vs {split_base['fx']}"
            )
            return split_base, dict(per_sym_leg_base), opt_open_base_by_lid, dict(net_fx_by_cur)

        def eval_full(pos_m, cash_m, lot_ids, accr_div_m, accr_int_m, d_obj, inclusive_exits, bench_u_d):
            sched = sched_exits_for_lots(lot_ids, d_obj, inclusive=inclusive_exits)
            v_adj, _, _ = path_carry_and_value(
                pos_m, cash_m, sched, day_idx[d_obj], idx_end, accr_div_m=accr_div_m, accr_int_m=accr_int_m
            )
            denom = units[d_obj] * u0
            if abs(denom) < 1e-9:
                denom = 1.0
            f_val = v_adj / denom - 1.0
            return {
                "v_adj": v_adj,
                "denom": denom,
                "eval_pts": (f_val - b_ret_end) * 100.0,
                "eval_base": v_adj - bench_u_d * b_end,
            }

        tl_b = []
        sale_b1 = {}
        sym_agg = defaultdict(lambda: {
            "sym": "", "label": "", "theme": "", "detail": "", "loc": "",
            "buy": 0.0, "sale": 0.0, "short": 0.0, "opt": 0.0, "intraday": 0.0,
            "tot_base": 0.0, "tot_pts": 0.0, "vol_base": 0.0,
        })
        prev_eval_pts = prev_eval_base = None
        unr_open_b = unr_open_p = 0.0
        unr_moves_b = unr_moves_p = 0.0
        unr_ext_b = unr_ext_p = 0.0
        unr_split_b = {b: 0.0 for b in BKTS_7}
        unr_split_p = {b: 0.0 for b in BKTS_7}

        for d in event_days:
            ds = day_states[d]
            di = day_idx[d]
            if d <= open_end:
                kind = "opening"
            elif ds["has_stock_trade"] or ds["has_fx"] or ds["has_opt_open"]:
                kind = "move"
            elif ds["has_opt_close"]:
                kind = "opt_event"
            else:
                kind = "deposit"

            bef = eval_full(
                ds["before_pos"], ds["before_cash"], ds["before_lots"],
                ds["before_accr_div"], ds["before_accr_int"], d, True, bench_units[d],
            )
            aft = eval_full(
                ds["after_pos"], ds["after_cash"], ds["after_lots"],
                ds["after_accr_div"], ds["after_accr_int"], d, False, bench_units[d],
            )

            act_d = uprice[d] / u0 - 1.0
            bd_ret = b_arr[di] / b_s0 - 1.0
            live_pts = (act_d - bd_ret) * 100.0
            live_base = nav[d] - bench_units[d] * b_arr[di]

            if prev_eval_pts is None:
                ext_pts = aft["eval_pts"]
                ext_base = aft["eval_base"]
                score_pts = 0.0
                score_base = 0.0
                split_base = {b: 0.0 for b in BKTS_7}
                per_sym_leg_base = {}
                opt_open_base_by_lid = {}
                net_fx_by_cur = {}
                unr_open_b = aft["eval_base"]
                unr_open_p = aft["eval_pts"]
            elif kind == "move":
                ext_pts = bef["eval_pts"] - prev_eval_pts
                ext_base = bef["eval_base"] - prev_eval_base
                score_pts = aft["eval_pts"] - bef["eval_pts"]
                score_base = aft["eval_base"] - bef["eval_base"]
                split_base, per_sym_leg_base, opt_open_base_by_lid, net_fx_by_cur = attribute_move(ds, idx_end)
                assert abs(sum(split_base.values()) - score_base) < 0.02, (
                    f"Per-day leg conservation fail {b_key} {d}: sum={sum(split_base.values()):.4f} vs score={score_base:.4f}"
                )
                for (lg_bkt, lg_sym), lg_val in per_sym_leg_base.items():
                    if lg_bkt == "sale":
                        sale_b1[f"{d.isoformat()}|{lg_sym}"] = lg_val
                unr_moves_b += score_base
                unr_moves_p += score_pts
                unr_ext_b += ext_base
                unr_ext_p += ext_pts
            else:
                ext_pts = aft["eval_pts"] - prev_eval_pts
                ext_base = aft["eval_base"] - prev_eval_base
                score_pts = 0.0
                score_base = 0.0
                split_base = {b: 0.0 for b in BKTS_7}
                per_sym_leg_base = {}
                opt_open_base_by_lid = {}
                net_fx_by_cur = {}
                unr_ext_b += ext_base
                unr_ext_p += ext_pts

            split_pts = {k_: (v_ / aft["denom"]) * 100.0 for k_, v_ in split_base.items()}
            if kind == "move":
                for bk in BKTS_7:
                    unr_split_b[bk] += split_base[bk]
                    unr_split_p[bk] += split_pts[bk]

            trades_info = []
            stk_by_sym = defaultdict(list)
            for idx_e, e in ds["trades_ev"]:
                if not is_opt_ev(e):
                    stk_by_sym[e["symbol"]].append(e)
            for sym, elist in stk_by_sym.items():
                cur = elist[0]["currency"]
                qb = sum(float(e["qty"]) for e in elist if float(e["qty"]) > 0)
                qs = sum(-float(e["qty"]) for e in elist if float(e["qty"]) < 0)
                q_net = qb - qs
                base_vol = sum(abs(float(e["proceeds"])) * fx_arr[cur][di] for e in elist)
                q0 = ds["before_pos"].get(sym, 0.0)
                gk = registry.base_sym(sym, opt_specs=opt_specs)
                a = sym_agg[gk]
                a["sym"] = gk
                a["label"] = registry.display_name(gk, opt_specs=opt_specs)
                a["theme"] = registry.theme_of(sym, opt_specs=opt_specs)
                a["detail"] = registry.type_of(sym, opt_specs=opt_specs)
                a["loc"] = registry.location_of(sym, opt_specs=opt_specs)
                a["vol_base"] += base_vol
                if min(qb, qs) > 1e-9:
                    imp_i = per_sym_leg_base.get(("intraday", sym), 0.0)
                    imp_ip = (imp_i / aft["denom"]) * 100.0
                    trades_info.append({
                        "kind": "intraday", "sym": sym, "code": sym,
                        "label": f"{_short_opt_label(sym, opt_specs, registry)} (intraday)",
                        "qty": round(min(qb, qs), 2), "impact_base": round(imp_i), "impact_pts": round(imp_ip, 2),
                    })
                    a["intraday"] += imp_i
                    a["tot_base"] += imp_i
                    a["tot_pts"] += imp_ip
                if abs(q_net) > 1e-9:
                    if q_net > 0:
                        tk = "buy" if q0 >= -1e-9 else "cover"
                        imp = per_sym_leg_base.get(("buy", sym), 0.0) + per_sym_leg_base.get(("short", sym), 0.0)
                    else:
                        tk = "short" if q0 <= 1e-9 else "sell"
                        imp = per_sym_leg_base.get(("sale", sym), 0.0) + per_sym_leg_base.get(("short", sym), 0.0)
                    imp_p = (imp / aft["denom"]) * 100.0
                    trades_info.append({
                        "kind": tk, "sym": sym, "code": sym,
                        "label": _short_opt_label(sym, opt_specs, registry),
                        "qty": round(q_net, 2), "impact_base": round(imp), "impact_pts": round(imp_p, 2),
                    })
                    a["buy"] += per_sym_leg_base.get(("buy", sym), 0.0)
                    a["sale"] += per_sym_leg_base.get(("sale", sym), 0.0)
                    a["short"] += per_sym_leg_base.get(("short", sym), 0.0)
                    a["tot_base"] += imp
                    a["tot_pts"] += imp_p

            for idx_e, e in ds["trades_ev"]:
                if not is_opt_ev(e):
                    continue
                role = event_opt_role.get(idx_e)
                if not role:
                    continue
                sym = e["symbol"]
                gk = registry.base_sym(sym, opt_specs=opt_specs)
                if role["opened_ids"]:
                    imp = sum(opt_open_base_by_lid.get(lid, 0.0) for lid in role["opened_ids"])
                    imp_p = (imp / aft["denom"]) * 100.0
                    q_op = sum(opt_lots[lid]["qty_orig"] for lid in role["opened_ids"])
                    olbl = _short_opt_label(sym, opt_specs, registry)
                    trades_info.append({
                        "kind": "opt_open", "sym": sym, "code": olbl, "label": olbl,
                        "qty": round(q_op, 2), "impact_base": round(imp), "impact_pts": round(imp_p, 2),
                    })
                    a = sym_agg[gk]
                    a["sym"] = gk
                    a["label"] = registry.display_name(gk, opt_specs=opt_specs)
                    a["theme"] = registry.theme_of(sym, opt_specs=opt_specs)
                    a["detail"] = registry.type_of(sym, opt_specs=opt_specs)
                    a["loc"] = registry.location_of(sym, opt_specs=opt_specs)
                    a["opt"] += imp
                    a["tot_base"] += imp
                    a["tot_pts"] += imp_p
                if role["matched_closes"]:
                    q_cl = sum(mc["qty"] for mc in role["matched_closes"])
                    olbl = _short_opt_label(sym, opt_specs, registry)
                    trades_info.append({
                        "kind": "opt_close", "sym": sym, "code": olbl, "label": olbl,
                        "qty": round(q_cl, 2), "impact_base": 0, "impact_pts": 0.0,
                    })

            fx_pair_by_cur = {}
            for idx_e, e in ds["fx_ev"]:
                pair = f"{e['base_cur']}/{e['quote_cur']}"
                c_key = e["base_cur"] if e["base_cur"] != base_cur else e["quote_cur"]
                fx_pair_by_cur[c_key] = pair

            smv_bef = defaultdict(float)
            for s_, q_ in ds["before_pos"].items():
                if q_ < -1e-9:
                    smv_bef[sym_currency[s_]] += -q_ * px_arr[s_][di]
            free_bef_base = sum(
                (ds["before_cash"].get(c_, 0.0) - smv_bef.get(c_, 0.0)) * fx_arr[c_][di]
                for c_ in set(ds["before_cash"].keys()) | set(smv_bef.keys())
            )
            hurdle_lbl = f"1× {b_name}" if (free_bef_base > 1e-9 or trade_only or is_cash_account) else "Margin debit rate"

            if kind == "opening":
                coach = f"Starting position ({_lab(s0)} close): baseline vs. 1× {b_name} ({fmt_b(ext_base)} / {fmt_pts(ext_pts)} % pts)."
            elif kind == "deposit":
                fl_lbl = "deposit" if ds["dep_today"] >= 0 else "withdrawal"
                coach = f"External {fl_lbl} of {fmt_b(abs(ds['dep_today']), signed=False)} enters 1× {b_name} counterfactual (unscored; external {fmt_pts(ext_pts)} % pts)."
            elif kind == "opt_event":
                coach = "Option close/expiry — P&L credited on entry day (pro-rata weighted-average matching)."
            else:
                coach = ""

            tl_b.append({
                "d": d.isoformat(),
                "kind": kind,
                "eval": round(aft["eval_pts"], 3),
                "eval_base": round(aft["eval_base"]),
                "live": round(live_pts, 3),
                "live_base": round(live_base),
                "score": round(score_pts, 3),
                "score_base": round(score_base),
                "score_raw": score_pts,
                "score_base_raw": score_base,
                "split_base_raw": dict(split_base),
                "net_fx_by_cur": dict(net_fx_by_cur),
                "fx_pair_by_cur": dict(fx_pair_by_cur),
                "has_fx_ev": bool(ds["fx_ev"]),
                "aft_denom": aft["denom"],
                "hurdle_lbl": hurdle_lbl,
                "external": round(ext_pts, 3),
                "external_base": round(ext_base),
                "split": {k_: round(v_, 3) for k_, v_ in split_pts.items()},
                "split_base": {b: 0 for b in BKTS_7},
                "trades": trades_info,
                "coach": coach,
            })
            prev_eval_pts, prev_eval_base = aft["eval_pts"], aft["eval_base"]

        # Final END reconciliation node
        act_e = uprice[end_date] / u0 - 1.0
        final_pts = (act_e - b_ret_end) * 100.0
        final_base = nav[end_date] - bench_units[end_date] * b_end
        ext_e_p = final_pts - (prev_eval_pts or 0.0)
        ext_e_b = final_base - (prev_eval_base or 0.0)
        unr_ext_b += ext_e_b
        unr_ext_p += ext_e_p
        zsp = {b: 0.0 for b in BKTS_7}
        tl_b.append({
            "d": end_date.isoformat(),
            "kind": "end",
            "eval": round(final_pts, 3),
            "eval_base": round(final_base),
            "live": round(final_pts, 3),
            "live_base": round(final_base),
            "score": 0.0,
            "score_base": 0,
            "score_raw": 0.0,
            "score_base_raw": 0.0,
            "external": round(ext_e_p, 3),
            "external_base": round(ext_e_b),
            "split": zsp,
            "split_base": {k_: 0 for k_ in zsp},
            "trades": [],
            "coach": f"Final close reconciliation on {_lab(end_date)} ({fmt_b(ext_e_b)} / {fmt_pts(ext_e_p)} % pts).",
        })

        err_unr_p = (unr_open_p + unr_moves_p + unr_ext_p) - final_pts
        err_unr_b = (unr_open_b + unr_moves_b + unr_ext_b) - final_base
        assert abs(err_unr_p) < 0.01, f"{b_key} pts conservation drift: {err_unr_p}"
        assert abs(err_unr_b) < 0.1, f"{b_key} base conservation drift: {err_unr_b}"

        # Deposit-into-margin external separation
        dep_margin_gap_f = 0.0
        for d in event_days:
            ds = day_states[d]
            if d <= open_end or not ds["has_deposit"]:
                continue
            di = day_idx[d]
            pre_dep_cash = dict(ds["before_cash"])
            for idx_e, e in ev_by_day.get(d, []):
                if e["kind"] == "deposit":
                    pre_dep_cash[e["currency"]] = pre_dep_cash.get(e["currency"], 0.0) - float(e["amount"])
            if trade_only and implied_dep[d] > 1e-9:
                # In trade-only mode, implied deposit exactly offsets trade cash outflow (0 margin gap)
                continue
            v_with, _, _ = path_carry_and_value(
                ds["before_pos"], ds["before_cash"],
                sched_exits_for_lots(ds["before_lots"], d, True), di, idx_end,
                accr_div_m=ds["before_accr_div"], accr_int_m=ds["before_accr_int"],
            )
            v_without, _, _ = path_carry_and_value(
                ds["before_pos"], pre_dep_cash,
                sched_exits_for_lots(ds["before_lots"], d, True), di, idx_end,
                accr_div_m=ds["before_accr_div"], accr_int_m=ds["before_accr_int"],
            )
            dep_margin_gap_f += (v_with - v_without) - ds["dep_today"] * (b_end / b_arr[di])

        if cash_ref is None:
            int_trueup_f = unr_ext_b - div_base_f - borrow_total_f - dep_margin_gap_f
            cash_dep_timing_f = dep_margin_gap_f
        else:
            int_trueup_f = cash_ref["int_trueup_f"]
            cash_dep_timing_f = unr_ext_b - div_base_f - borrow_total_f - int_trueup_f

        borrow_int_f = borrow_total_f + int_trueup_f

        # Exact zero-drift integer waterfall
        open_b_i = round(unr_open_b)
        fin_b_i = round(final_base)
        moves_b_i = round(unr_moves_b)
        ext_b_i = fin_b_i - open_b_i - moves_b_i

        act_ints = round_exact_ints(unr_split_b, moves_b_i)
        div_b_i = round(div_base_f)
        borrow_int_b_i = round(borrow_int_f)
        cash_dep_b_i = ext_b_i - div_b_i - borrow_int_b_i
        ext_ints = {"div": div_b_i, "cash_dep": cash_dep_b_i, "borrow_int": borrow_int_b_i}
        borrow_b_i = round(borrow_f)
        short_div_b_i = round(short_div_f)
        int_trueup_b_i = borrow_int_b_i - borrow_b_i - short_div_b_i

        # 2D controlled rounding on move days x 7 buckets (locking margin-only days identical to 'cash')
        moves_b = [t for t in tl_b if t["kind"] == "move"]
        cash_raw_map = cash_ref.get("move_raw_by_d", {}) if cash_ref else {}
        cash_int_map = cash_ref.get("move_int_by_d", {}) if cash_ref else {}

        locked_idx = set()
        if cash_raw_map:
            for i, t in enumerate(moves_b):
                cr = cash_raw_map.get(t["d"])
                if cr and all(abs(t["split_base_raw"][bk] - cr[bk]) < 1e-4 for bk in BKTS_7):
                    locked_idx.add(i)

        free_idx = [i for i in range(len(moves_b)) if i not in locked_idx]
        day_row_targets = [0] * len(moves_b)
        day_mat_r = [[0] * 7 for _ in range(len(moves_b))]
        locked_col_sums = [0] * 7
        locked_row_sum = 0
        for i in locked_idx:
            d_k = moves_b[i]["d"]
            sc_lk, sp_lk = cash_int_map[d_k]
            day_row_targets[i] = sc_lk
            day_mat_r[i] = [sp_lk[bk] for bk in BKTS_7]
            locked_row_sum += sc_lk
            for ci, bk in enumerate(BKTS_7):
                locked_col_sums[ci] += sp_lk[bk]

        if free_idx:
            free_row_tgts = lrr_round([moves_b[i]["score_base_raw"] for i in free_idx], target=moves_b_i - locked_row_sum)
            free_col_tgts = [act_ints[bk] - locked_col_sums[ci] for ci, bk in enumerate(BKTS_7)]
            free_mat = [[moves_b[i]["split_base_raw"][bk] for bk in BKTS_7] for i in free_idx]
            free_mat_r = controlled_2d_round(free_mat, free_row_tgts, free_col_tgts)
            for fi, r_tgt, r_cells in zip(free_idx, free_row_tgts, free_mat_r):
                day_row_targets[fi] = r_tgt
                day_mat_r[fi] = r_cells

        move_raw_by_d = {t["d"]: dict(t["split_base_raw"]) for t in moves_b} if cash_ref is None else None
        move_int_by_d = {} if cash_ref is None else None

        bkt_l = [
            ("buy", "buys"), ("sale", "sales"), ("short", "shorts"), ("opt", "options"),
            ("intraday", "intraday"), ("fx", "FX on cash/debt"), ("fees", "fees"),
        ]
        for t, r_tgt, r_cells in zip(moves_b, day_row_targets, day_mat_r):
            t["score_base"] = r_tgt
            t["split_base"] = dict(zip(BKTS_7, r_cells))
            if move_int_by_d is not None:
                move_int_by_d[t["d"]] = (r_tgt, dict(t["split_base"]))
            fx_int = t["split_base"]["fx"]
            nf_map = {c: v for c, v in t["net_fx_by_cur"].items() if abs(v) >= 0.5}
            if not nf_map and (fx_int != 0 or t["has_fx_ev"]):
                if t["net_fx_by_cur"]:
                    best_c = max(t["net_fx_by_cur"], key=lambda c: abs(t["net_fx_by_cur"][c]))
                    nf_map = {best_c: t["net_fx_by_cur"][best_c]}
                else:
                    nf_map = {"FX": float(fx_int)}
            if nf_map and (fx_int != 0 or t["has_fx_ev"]):
                fx_cur_ints = round_exact_ints(nf_map, fx_int)
                emitted_fx = False
                for c_k, c_val in sorted(fx_cur_ints.items(), key=lambda kv: -abs(kv[1])):
                    if c_val == 0 and not (t["has_fx_ev"] and c_k in t["fx_pair_by_cur"]):
                        continue
                    pair_lbl = t["fx_pair_by_cur"].get(c_k)
                    lbl_fx = f"FX {pair_lbl} (net)" if pair_lbl else (f"FX {c_k} (net)" if c_k != "FX" else "FX cash/debt (net)")
                    t["trades"].append({
                        "kind": "fx", "sym": pair_lbl or c_k, "code": pair_lbl or c_k,
                        "label": lbl_fx, "qty": 0,
                        "impact_base": c_val, "impact_pts": round((c_val / t["aft_denom"]) * 100.0, 2),
                    })
                    emitted_fx = True
                if not emitted_fx and fx_int != 0:
                    t["trades"].append({
                        "kind": "fx", "sym": "FX", "code": "FX", "label": "FX cash/debt (net)", "qty": 0,
                        "impact_base": fx_int, "impact_pts": round((fx_int / t["aft_denom"]) * 100.0, 2),
                    })
            assert sum(x["impact_base"] for x in t["trades"] if x["kind"] == "fx") == fx_int
            top2 = sorted([x for x in t["trades"] if x["kind"] != "opt_close"], key=lambda x: -abs(x["impact_base"]))[:2]
            top_s = "; ".join(f"{x['label']} ({fmt_b(x['impact_base'])})" for x in top2) or "small adjustment"
            nz = [f"{nm} {fmt_b(t['split_base'][bk])}" for bk, nm in bkt_l if abs(t["split_base"][bk]) >= max(1.0, active_thresh_base * 0.1)]
            t["coach"] = (
                f"{fmt_b(t['score_base'])} ({fmt_pts(t['score_raw'])} % pts) [hurdle: {t['hurdle_lbl']}]: {top_s}."
                + (f" Split: {', '.join(nz)}." if nz else "")
            )

        div_paid_i, div_accr_i = lrr_round([div_paid_f, end_accr_div_f - s0_accr_div_f], target=div_b_i)
        fee_carry_i = act_ints["fees"] - fees_paid_i
        wf_base = [
            {"label": f"Start ({_lab(s0)})", "val": open_b_i, "kind": "base"},
            {"label": "Stock buys", "val": act_ints["buy"], "kind": "delta"},
            {"label": "Stock sales", "val": act_ints["sale"], "kind": "delta"},
            {"label": "Shorts", "val": act_ints["short"], "kind": "delta"},
            {"label": "Options", "val": act_ints["opt"], "kind": "delta"},
            {"label": "Intraday", "val": act_ints["intraday"], "kind": "delta"},
            {"label": "FX cash/debt", "val": act_ints["fx"], "kind": "delta"},
            {
                "label": "Fees (incl. carry)", "val": act_ints["fees"], "kind": "delta",
                "detail": f"Paid {fmt_b(fees_paid_i)} · carry to {_lab(end_date)} {fmt_b(fee_carry_i)}",
            },
            {
                "label": "Dividends", "val": ext_ints["div"], "kind": "delta",
                "detail": f"Paid net {fmt_b(div_paid_i)} · Accrued {fmt_b(div_accr_i)}",
            },
            {
                "label": "Cash/Dep time", "val": ext_ints["cash_dep"], "kind": "ext",
                "detail": f"External cashflows vs. 1× {b_name} & positive-cash overnight timing",
            },
            {
                "label": "Borrow & int.", "val": ext_ints["borrow_int"], "kind": "ext",
                "detail": f"Short borrow {fmt_b(borrow_b_i)} · short div {fmt_b(short_div_b_i)} · interest & fee true-up {fmt_b(int_trueup_b_i)}",
            },
            {"label": f"Final ({_lab(end_date)})", "val": fin_b_i, "kind": "total"},
        ]
        assert sum(x["val"] for x in wf_base[:-1]) == wf_base[-1]["val"]
        assert sum(act_ints.values()) == moves_b_i

        denom_end = units[end_date] * u0
        if abs(denom_end) < 1e-9:
            denom_end = 1.0
        div_p = round((div_base_f / denom_end) * 100.0, 2)
        bor_p = round((borrow_int_f / denom_end) * 100.0, 2)
        cdt_p = round((cash_dep_timing_f / denom_end) * 100.0, 2)
        act_p = {bk: round(unr_split_p[bk], 2) for bk in BKTS_7}
        open_p_r = round(unr_open_p, 2)
        fin_p_r = round(final_pts, 2)
        twr_scale_p = round(fin_p_r - open_p_r - sum(act_p.values()) - div_p - cdt_p - bor_p, 2)
        wf_pts = [
            {"label": f"Start ({_lab(s0)})", "val": open_p_r, "kind": "base"},
            {"label": "Stock buys", "val": act_p["buy"], "kind": "delta"},
            {"label": "Stock sales", "val": act_p["sale"], "kind": "delta"},
            {"label": "Shorts", "val": act_p["short"], "kind": "delta"},
            {"label": "Options", "val": act_p["opt"], "kind": "delta"},
            {"label": "Intraday", "val": act_p["intraday"], "kind": "delta"},
            {"label": "FX cash/debt", "val": act_p["fx"], "kind": "delta"},
            {"label": "Fees (incl. carry)", "val": act_p["fees"], "kind": "delta"},
            {"label": "Dividends", "val": div_p, "kind": "delta"},
            {"label": "Cash/Dep time", "val": cdt_p, "kind": "ext"},
            {"label": "Borrow & int.", "val": bor_p, "kind": "ext"},
            {
                "label": "TWR scaling*", "val": twr_scale_p, "kind": "ext",
                "detail": f"Time-weighted dilution from external deposits/withdrawals vs. {_lab(s0)} lump sum",
            },
            {"label": f"Final ({_lab(end_date)})", "val": fin_p_r, "kind": "total"},
        ]

        # Dual Efficiency, Hit Rate & Payoff
        def calc_stats(ml):
            pp = sum(x["score_raw"] for x in ml if x["score_raw"] > 0)
            ap = sum(abs(x["score_raw"]) for x in ml)
            pb = sum(x["score_base_raw"] for x in ml if x["score_base_raw"] > 0)
            ab = sum(abs(x["score_base_raw"]) for x in ml)
            am_p = [x["score_raw"] for x in ml if abs(x["score_raw"]) >= ACTIVE_DAY_PTS]
            am_b = [x["score_base_raw"] for x in ml if abs(x["score_base_raw"]) >= active_thresh_base]
            wp = [v for v in am_p if v > 0]
            lp = [-v for v in am_p if v < 0]
            wb = [v for v in am_b if v > 0]
            lb = [-v for v in am_b if v < 0]
            return {
                "eff_pts": round(pp / ap, 4) if ap > 0 else 0.5,
                "eff_base": round(pb / ab, 4) if ab > 0 else 0.5,
                "hit_pts": round(len(wp) / len(am_p), 4) if am_p else 0.5,
                "hit_base": round(len(wb) / len(am_b), 4) if am_b else 0.5,
                "hit_w_pts": len(wp),
                "hit_n_pts": len(am_p),
                "hit_w_base": len(wb),
                "hit_n_base": len(am_b),
                "payoff_pts": round((sum(wp) / len(wp)) / (sum(lp) / len(lp)), 3) if (wp and lp) else 1.0,
                "payoff_base": round((sum(wb) / len(wb)) / (sum(lb) / len(lb)), 3) if (wb and lb) else 1.0,
            }

        ov = calc_stats(moves_b)
        phase_defs = _build_dynamic_phases(moves_b, s0, end_date, phases_override=phases_override)
        ph_mls = [(pname, d0s, d1s, [x for x in moves_b if d0s <= x["d"] <= d1s]) for pname, d0s, d1s in phase_defs]
        ph_mls = [x for x in ph_mls if x[3]]
        ph_base_ints = lrr_round([sum(x["score_base_raw"] for x in ml) for _, _, _, ml in ph_mls], target=moves_b_i) if ph_mls else []
        phases = []
        for (pname, d0s, d1s, ml), ph_b_i in zip(ph_mls, ph_base_ints):
            st_m = calc_stats(ml)
            phases.append({
                "name": pname, "start": d0s, "end": d1s, "n": len(ml),
                "score": round(sum(x["score_raw"] for x in ml), 2),
                "score_base": ph_b_i,
                "eff": st_m["eff_pts"], "eff_pts": st_m["eff_pts"], "eff_base": st_m["eff_base"],
                "hit": st_m["hit_pts"], "hit_pts": st_m["hit_pts"], "hit_base": st_m["hit_base"],
                "hit_w_pts": st_m["hit_w_pts"], "hit_n_pts": st_m["hit_n_pts"],
                "hit_w_base": st_m["hit_w_base"], "hit_n_base": st_m["hit_n_base"],
            })

        by_mo = defaultdict(list)
        pre_lev_by_d = {sd["d"]: sd["pre_lev"] for sd in shared_days if sd["kind"] != "end"}
        pre_net_by_d = {sd["d"]: sd["pre_net_lev"] for sd in shared_days if sd["kind"] != "end"}
        for x in moves_b:
            by_mo[x["d"][:7]].append(x)
        multi_yr = len({mo[:4] for mo in by_mo}) > 1
        monthly = []
        for mo in sorted(by_mo):
            ml = by_mo[mo]
            st_m = calc_stats(ml)
            mo_dt = dt.date.fromisoformat(mo + "-01")
            monthly.append({
                "mo": mo,
                "label": mo_dt.strftime("%b '%y") if multi_yr else mo_dt.strftime("%b"),
                "n": len(ml),
                "score_pts": round(sum(x["score_raw"] for x in ml), 2),
                "score_base": sum(x["score_base"] for x in ml),
                "eff": st_m["eff_pts"], "eff_pts": st_m["eff_pts"], "eff_base": st_m["eff_base"],
                "avg_lev": round(sum(pre_lev_by_d[x["d"]] for x in ml) / len(ml), 2),
                "buy_base": sum(x["split_base"]["buy"] for x in ml),
                "sale_base": sum(x["split_base"]["sale"] for x in ml),
                "short_base": sum(x["split_base"]["short"] for x in ml),
                "opt_base": sum(x["split_base"]["opt"] for x in ml),
                "intraday_base": sum(x["split_base"]["intraday"] for x in ml),
                "fx_base": sum(x["split_base"]["fx"] for x in ml),
                "fees_base": sum(x["split_base"]["fees"] for x in ml),
            })

        win = 20
        rolling_eff = []
        for i in range(len(moves_b)):
            lo = max(0, i - win + 1)
            wm = moves_b[lo:i + 1]
            st_w = calc_stats(wm)
            rolling_eff.append({
                "d": moves_b[i]["d"], "move_num": i + 1, "n": len(wm),
                "eff_pts": st_w["eff_pts"], "eff_base": st_w["eff_base"],
            })

        def lev_bucket(lv):
            if lv < 1.15:
                return "Cash / 1× (< 1.15×)"
            if lv < 1.80:
                return "Moderate Margin (1.15–1.80×)"
            return "High Margin (≥ 1.80×)"

        lev_map = defaultdict(list)
        for x in moves_b:
            lev_map[lev_bucket(pre_lev_by_d[x["d"]])].append(x)
        by_leverage = []
        for bn in ("Cash / 1× (< 1.15×)", "Moderate Margin (1.15–1.80×)", "High Margin (≥ 1.80×)"):
            ml = lev_map[bn]
            if not ml:
                continue
            st_l = calc_stats(ml)
            by_leverage.append({
                "bucket": bn, "n": len(ml),
                "score_pts": round(sum(x["score_raw"] for x in ml), 2),
                "score_base": sum(x["score_base"] for x in ml),
                "eff": st_l["eff_pts"], "eff_pts": st_l["eff_pts"], "eff_base": st_l["eff_base"],
                "hit": st_l["hit_pts"], "hit_pts": st_l["hit_pts"], "hit_base": st_l["hit_base"],
                "hit_w_pts": st_l["hit_w_pts"], "hit_n_pts": st_l["hit_n_pts"],
                "hit_w_base": st_l["hit_w_base"], "hit_n_base": st_l["hit_n_base"],
                "avg_lev": round(sum(pre_lev_by_d[x["d"]] for x in ml) / len(ml), 2),
                "avg_net_lev": round(sum(pre_net_by_d[x["d"]] for x in ml) / len(ml), 2),
            })

        sym_sorted = sorted(sym_agg.values(), key=lambda z: z["tot_base"])
        by_symbol = []
        if sym_sorted:
            sym_col_targets = [act_ints[bk] for bk in BKTS_5]
            sym_row_targets = lrr_round([x["tot_base"] for x in sym_sorted], target=sum(sym_col_targets))
            sym_mat = [[x[bk] for bk in BKTS_5] for x in sym_sorted]
            sym_mat_r = controlled_2d_round(sym_mat, sym_row_targets, sym_col_targets)
            for x, tot_i, c_vals in zip(sym_sorted, sym_row_targets, sym_mat_r):
                by_symbol.append({
                    "sym": x["sym"], "label": x["label"], "theme": x["theme"],
                    "detail": x["detail"], "loc": x["loc"],
                    "buy": c_vals[0], "sale": c_vals[1], "short": c_vals[2],
                    "opt": c_vals[3], "intraday": c_vals[4],
                    "tot_base": tot_i, "tot_pts": round(x["tot_pts"], 2), "vol_base": round(x["vol_base"]),
                })

        # Zero-FX-drift check on parked positive foreign cash when running RF benchmark
        rf_zero_fx_drift_ok = True
        if b_key == "rf" and len(days) > 2:
            test_cur = "EUR" if base_cur == "USD" else "USD"
            if test_cur in fx_arr:
                ti_mid = max(day_idx[s0], len(days) // 2)
                v_sim, _, _ = path_carry_and_value({}, {test_cur: 10000.0}, [], ti_mid, idx_end)
                v_exp = 10000.0 * fx_arr[test_cur][ti_mid] * (b_arr[idx_end] / b_arr[ti_mid])
                rf_zero_fx_drift_ok = abs(v_sim - v_exp) < 1e-4

        raw_move_scores = [(t["score_raw"], t["score_base_raw"]) for t in moves_b]

        for t in tl_b:
            for rk in (
                "score_raw", "score_base_raw", "split_base_raw", "net_fx_by_cur",
                "fx_pair_by_cur", "has_fx_ev", "aft_denom", "hurdle_lbl",
            ):
                t.pop(rk, None)

        bench_val_end = round(bench_units[end_date] * b_end)
        return {
            "key": b_key,
            "name": b_name,
            "ticker": b_ticker,
            "bench_ret": round(b_ret_end, 5),
            "bench_val_end": bench_val_end,
            "rf_zero_fx_drift_ok": rf_zero_fx_drift_ok,
            "raw_move_scores": raw_move_scores,
            "summary": {
                "open_eval": open_p_r, "open_eval_base": open_b_i,
                "sum_moves": round(unr_moves_p, 2), "sum_moves_base": moves_b_i,
                "sum_ext": round(unr_ext_p, 2), "sum_ext_base": ext_b_i,
                "final_eval": fin_p_r, "final_eval_base": fin_b_i,
                "decision_eff": ov["eff_pts"], "decision_eff_pts": ov["eff_pts"], "decision_eff_base": ov["eff_base"],
                "active_hit": ov["hit_pts"], "active_hit_pts": ov["hit_pts"], "active_hit_base": ov["hit_base"],
                "hit_w_pts": ov["hit_w_pts"], "hit_n_pts": ov["hit_n_pts"],
                "hit_w_base": ov["hit_w_base"], "hit_n_base": ov["hit_n_base"],
                "hit_thresh_base": int(round(active_thresh_base)), "hit_thresh_pts": ACTIVE_DAY_PTS,
                "payoff_ratio": ov["payoff_pts"], "payoff_pts": ov["payoff_pts"], "payoff_base": ov["payoff_base"],
                "phases": phases,
                "n_moves": len(moves_b),
            },
            "ext_breakdown": {
                "div_base": ext_ints["div"],
                "cash_dep_base": ext_ints["cash_dep"],
                "borrow_base": borrow_b_i,
                "short_div_base": short_div_b_i,
                "int_trueup_base": int_trueup_b_i,
                "borrow_int_base": ext_ints["borrow_int"],
                "fees_paid_base": fees_paid_i,
                "int_trueup_f": int_trueup_f,
                "move_raw_by_d": move_raw_by_d,
                "move_int_by_d": move_int_by_d,
            },
            "sale_b1": sale_b1,
            "waterfall_base": wf_base,
            "waterfall_pts": wf_pts,
            "monthly": monthly,
            "rolling_eff": rolling_eff,
            "by_leverage": by_leverage,
            "by_symbol": by_symbol,
            "timeline": tl_b,
        }

    # Run 'cash' FIRST to establish benchmark-invariant interest true-up, then ndx/spx/rf
    b_meta = benchmarks.metadata()
    cf = {}
    cf["cash"] = run_benchmark(
        "cash", b_meta["cash"]["name"], b_meta["cash"]["ticker_label"], lambda d: 1.0, cash_ref=None
    )
    cash_ref = cf["cash"]["ext_breakdown"]
    for b_key in ("ndx", "spx", "rf"):
        cf[b_key] = run_benchmark(
            b_key,
            b_meta[b_key]["name"],
            b_meta[b_key]["ticker_label"],
            lambda d, k=b_key: benchmarks.at(k, d),
            cash_ref=cash_ref,
        )

    cf = {k: cf[k] for k in ("ndx", "spx", "rf", "cash")}
    rf_zero_fx_ok = cf["rf"].pop("rf_zero_fx_drift_ok", True)
    raw_move_scores_ndx = cf["ndx"].pop("raw_move_scores", [])
    for k in ("spx", "rf", "cash"):
        cf[k].pop("raw_move_scores", None)
        cf[k].pop("rf_zero_fx_drift_ok", None)

    # First continuous margin-only invariant trade date across all 4 counterfactuals
    move_indices = [i for i, sd in enumerate(shared_days) if sd["kind"] == "move"]
    margin_inv_date = None
    for pos_i in range(len(move_indices)):
        tail_idx = move_indices[pos_i:]
        if all(len({cf[k]["timeline"][ti]["score_base"] for k in ("ndx", "spx", "rf", "cash")}) == 1 for ti in tail_idx):
            margin_inv_date = shared_days[move_indices[pos_i]]["d"]
            break
    margin_inv_label = _lab(dt.date.fromisoformat(margin_inv_date)) if margin_inv_date else _lab(end_date)

    sale_b1_by_cf = {k: cf[k].pop("sale_b1") for k in ("ndx", "spx")}
    for k in ("rf", "cash"):
        cf[k].pop("sale_b1", None)
    for k in cf:
        cf[k]["ext_breakdown"].pop("int_trueup_f", None)
        cf[k]["ext_breakdown"].pop("move_raw_by_d", None)
        cf[k]["ext_breakdown"].pop("move_int_by_d", None)

    _, ser_b, br_ndx, br_spx = compute_daily_and_bridges(ctx, state)
    l3 = ser_b[-1]
    picks_vs_lev = {
        "act": round(l3["act"], 5),
        "pick_1x": round(l3["pick"], 5),
        "nq": round(l3["nq"], 5),
        "spx": round(l3["spx"], 5),
        "lev_drag": round(br_ndx["leverage"], 5),
        "fin_drag": round(br_ndx["financing"], 5),
        "sel_alpha": round(br_ndx["selection"], 5),
        "sel_alpha_spx": round(br_spx["selection"], 5),
        "lev_plus_fin": round(l3["act"] - l3["pick"], 5),
        "nav": round(l3["nav"]),
        "bench": round(l3["bench"]),
        "bench_spx": round(l3["bench_spx"]),
        "dep": round(l3["dep"]),
    }

    payload = {
        "start": s0.isoformat(),
        "end": end_date.isoformat(),
        "currency": cur_spec,
        "benchmarks": b_meta,
        "trade_only": trade_only,
        "has_options": has_any_options,
        "has_bs_option_marks": bool(pricer.bs_estimated_options),
        "margin_invariant_from": margin_inv_date,
        "margin_invariant_label": margin_inv_label,
        "picks_vs_lev": picks_vs_lev,
        "sale_b1": sale_b1_by_cf,
        "opt_timing": {
            "rows": opt_exits_audit,
            "tot_realized_base": sum(x["realized_base"] for x in opt_exits_audit),
            "tot_vs_expiry_base": sum(x["vs_expiry_base"] for x in opt_exits_audit),
        },
        "shared_days": shared_days,
        "cf": cf,
        "summary": cf["ndx"]["summary"],
    }

    internals = {
        "day_states": day_states,
        "event_days": event_days,
        "opt_lots": opt_lots,
        "event_opt_role": event_opt_role,
        "fx_arr": fx_arr,
        "px_arr": px_arr,
        "day_idx": day_idx,
        "raw_move_scores_ndx": raw_move_scores_ndx,
        "rf_zero_fx_drift_ok": rf_zero_fx_ok,
        "bridge_series": ser_b,
        "bridge_ndx": br_ndx,
        "bridge_spx": br_spx,
    }
    return payload, internals


def export_decision_csv(decision_payload, csv_path):
    """Export multi-counterfactual daily decision ledger CSV with exact row conservation."""
    cur_code = decision_payload["currency"]["code"].lower()
    cf = decision_payload["cf"]
    shared_days = decision_payload["shared_days"]
    m_idx = [i for i, sd in enumerate(shared_days) if sd["kind"] == "move"]

    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow([
            "date", f"nav_{cur_code}", "pre_gross_lev_x", "post_gross_lev_x", "trades",
            f"vs_ndx_{cur_code}", "vs_ndx_pts", f"vs_spx_{cur_code}", "vs_spx_pts",
            f"vs_rf_{cur_code}", "vs_rf_pts", f"vs_cash_{cur_code}", "vs_cash_pts",
            f"ndx_buys_{cur_code}", f"ndx_sales_{cur_code}", f"ndx_shorts_{cur_code}",
            f"ndx_opt_{cur_code}", f"ndx_intraday_{cur_code}", f"ndx_fx_{cur_code}", f"ndx_fees_{cur_code}",
        ])
        for i in m_idx:
            sd = shared_days[i]
            t_ndx = cf["ndx"]["timeline"][i]
            t_spx = cf["spx"]["timeline"][i]
            t_rf = cf["rf"]["timeline"][i]
            t_cash = cf["cash"]["timeline"][i]
            trs = "; ".join(
                x["label"] if x["kind"] == "fx" else f"{x['qty']:+g} {x['code']}"
                for x in t_ndx["trades"]
            )
            sp = t_ndx["split_base"]
            assert sum(sp[b] for b in BKTS_7) == t_ndx["score_base"]
            w.writerow([
                sd["d"], sd["nav"], sd["pre_lev"], sd["lev"], trs,
                t_ndx["score_base"], t_ndx["score"], t_spx["score_base"], t_spx["score"],
                t_rf["score_base"], t_rf["score"], t_cash["score_base"], t_cash["score"],
                sp["buy"], sp["sale"], sp["short"], sp["opt"], sp["intraday"], sp["fx"], sp["fees"],
            ])
