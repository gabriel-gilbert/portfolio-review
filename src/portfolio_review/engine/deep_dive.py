"""Page 2 — Deep Dive, Milestone-Exact Return Bridge, Risk Stats, Correlation Heatmap & Closed-Trade Habits."""
import bisect
from collections import defaultdict, deque
import datetime as dt
import math

from portfolio_review.engine.bridge import compute_daily_and_bridges
from portfolio_review.engine.rounding import lrr_round


def _build_theme_agg(pl_map, registry, opt_specs):
    eq = defaultdict(float)
    full = defaultdict(float)
    cnt = defaultdict(int)
    shared = defaultdict(int)
    syms = defaultdict(list)
    for k, v in pl_map.items():
        ths = registry.themes_of(k, opt_specs=opt_specs)
        n_th = len(ths)
        for th in ths:
            eq[th] += v / n_th
            full[th] += v
            cnt[th] += 1
            if n_th > 1:
                shared[th] += 1
            syms[th].append((k, round(v, 2), n_th))
    eq_out = {k: round(v, 2) for k, v in eq.items()}
    full_out = {k: round(v, 2) for k, v in full.items()}
    raw_sum = round(sum(pl_map.values()), 2)
    diff = round(raw_sum - sum(eq_out.values()), 2)
    if abs(diff) > 0 and eq_out:
        top_k = max(eq_out, key=lambda k: abs(eq_out[k]))
        eq_out[top_k] = round(eq_out[top_k] + diff, 2)
    meta_out = {
        k: {
            "n": cnt[k],
            "shared": shared[k],
            "eq": eq_out[k],
            "full": full_out[k],
            "top": [[s, pv, nt] for s, pv, nt in sorted(syms[k], key=lambda t: -abs(t[1]))[:5]],
        }
        for k in eq_out
    }
    return eq_out, full_out, meta_out


def _build_loc_agg(pl_map, registry, opt_specs):
    tot = defaultdict(float)
    cnt = defaultdict(int)
    syms = defaultdict(list)
    for k, v in pl_map.items():
        loc = registry.location_of(k, opt_specs=opt_specs)
        tot[loc] += v
        cnt[loc] += 1
        syms[loc].append((k, round(v, 2)))
    out_m = {k: round(v, 2) for k, v in tot.items()}
    raw_sum = round(sum(pl_map.values()), 2)
    diff = round(raw_sum - sum(out_m.values()), 2)
    if abs(diff) > 0 and out_m:
        top_k = max(out_m, key=lambda k: abs(out_m[k]))
        out_m[top_k] = round(out_m[top_k] + diff, 2)
    meta_out = {
        k: {
            "n": cnt[k],
            "eq": out_m[k],
            "full": out_m[k],
            "shared": 0,
            "top": [[s, pv, 1] for s, pv in sorted(syms[k], key=lambda t: -abs(t[1]))[:5]],
        }
        for k in out_m
    }
    return out_m, meta_out


def _run_cost_basis_ledger(ledger, ctx, state, cost_basis_method="WAC", use_historical_opening=False):
    """Run chronological WAC or FIFO closed-trade accounting with full corporate-action support.

    Returns (closed_rows, open_positions_state, orphan_tx_tax).
    """
    base_cur = ctx["base_cur"]
    pricer = ctx["pricer"]
    fx = ctx["fx"]
    sym_currency = ctx["sym_currency"]
    start_date = state["start_date"]
    end_date = state["end_date"]
    method = str(cost_basis_method or "WAC").upper()
    if method == "CUMP":
        method = "WAC"

    # FIFO stores deque of lots: [qty_signed, basis_base_signed, basis_loc_signed, open_ord, is_hist_opening]
    # WAC stores a single pooled lot per symbol in the same deque structure for unified corp-action handling!
    lots = defaultdict(deque)

    for sym, orec in (ledger.get("opening") or {}).get("positions", {}).items():
        q = float(orec["qty"])
        if abs(q) < 1e-9:
            continue
        cur = orec["currency"]
        mult = float(orec.get("multiplier", 1.0))
        if use_historical_opening and orec.get("cost_basis") is not None:
            # cost_basis convention: positive cost for long -> negative cashflow basis
            cb_loc = -abs(float(orec["cost_basis"])) if q > 0 else abs(float(orec["cost_basis"]))
            od = dt.date.fromisoformat(orec["open_date"]) if orec.get("open_date") else start_date
            fx_open = fx.rate(cur, start_date)
            lots[sym].append([q, cb_loc * fx_open, cb_loc, float(od.toordinal()), True])
        else:
            # Period basis seeded at START mark price so realized + unrealized == exact period P&L
            loc0 = -q * pricer.px(sym, start_date)
            lots[sym].append([q, loc0 * fx.rate(cur, start_date), loc0, float(start_date.toordinal()), False])

    # Interleave corp_actions (priority 0) and events (priority 1) chronologically
    timeline = []
    for ca in ledger.get("corp_actions") or []:
        d_obj = dt.date.fromisoformat(ca["date"])
        if start_date <= d_obj <= end_date:
            timeline.append((d_obj, 0, "ca", ca))
    for ev in ledger.get("events") or []:
        d_obj = dt.date.fromisoformat(ev["date"])
        if start_date <= d_obj <= end_date:
            timeline.append((d_obj, 1, "ev", ev))
    timeline.sort(key=lambda x: (x[0], x[1]))

    closed = []
    orphan_tx_tax = []

    def pool_wac(sym):
        """Merge all open lots of `sym` into a single WAC pool."""
        dq = lots[sym]
        if len(dq) <= 1:
            return
        tot_q = sum(l[0] for l in dq)
        tot_b = sum(l[1] for l in dq)
        tot_l = sum(l[2] for l in dq)
        tot_abs = sum(abs(l[0]) for l in dq)
        avg_ord = sum(abs(l[0]) * l[3] for l in dq) / tot_abs if tot_abs > 1e-9 else dq[0][3]
        any_hist = any(l[4] for l in dq)
        dq.clear()
        if abs(tot_q) > 1e-9:
            dq.append([tot_q, tot_b, tot_l, avg_ord, any_hist])

    for d_obj, _, typ, obj in timeline:
        d_ord = float(d_obj.toordinal())
        if typ == "ca":
            kind = obj["kind"]
            if kind == "split":
                sym = obj["symbol"]
                ratio = float(obj["ratio"])
                for l in lots[sym]:
                    l[0] *= ratio
            elif kind == "rename":
                old_s, new_s = obj["old_symbol"], obj["new_symbol"]
                while lots[old_s]:
                    lots[new_s].append(lots[old_s].popleft())
                if method == "WAC":
                    pool_wac(new_s)
            elif kind == "spinoff":
                p_s, c_s = obj["parent_symbol"], obj["child_symbol"]
                c_qty = float(obj["child_qty"])
                alloc = max(0.0, min(1.0, float(obj.get("cost_alloc_pct", 0.0))))
                alloc_b = 0.0
                alloc_l = 0.0
                for l in lots[p_s]:
                    db = l[1] * alloc
                    dl = l[2] * alloc
                    l[1] -= db
                    l[2] -= dl
                    alloc_b += db
                    alloc_l += dl
                if abs(c_qty) > 1e-9:
                    lots[c_s].append([c_qty, alloc_b, alloc_l, d_ord, False])
                    if method == "WAC":
                        pool_wac(c_s)
            elif kind == "merger":
                old_s = obj["old_symbol"]
                new_s = obj.get("new_symbol")
                s_ratio = float(obj.get("share_ratio") or 0.0)
                c_per = float(obj.get("cash_per_share") or 0.0)
                cur_m = obj.get("currency") or sym_currency.get(old_s, base_cur)
                f_m = fx.rate(cur_m, d_obj)
                if new_s and s_ratio > 0:
                    while lots[old_s]:
                        l = lots[old_s].popleft()
                        q_old = l[0]
                        if abs(c_per) > 1e-9:
                            cash_loc = q_old * c_per
                            l[1] += cash_loc * f_m
                            l[2] += cash_loc
                        l[0] = q_old * s_ratio
                        lots[new_s].append(l)
                    if method == "WAC":
                        pool_wac(new_s)
                else:
                    # Pure cash buyout -> close all lots
                    while lots[old_s]:
                        l = lots[old_s].popleft()
                        q_old = l[0]
                        cash_loc = q_old * c_per
                        cash_b = cash_loc * f_m
                        pnl_price = (cash_loc + l[2]) * f_m
                        pnl_b = cash_b + l[1]
                        closed.append({
                            "sym": old_s, "held_days": max(0.0, d_ord - l[3]), "cd": d_obj,
                            "qty": q_old, "pnl": pnl_b, "pnl_price": pnl_price, "pnl_fx": pnl_b - pnl_price,
                            "cost": abs(l[1]), "cur": cur_m, "hist_basis": l[4],
                        })
            elif kind == "delisting":
                sym = obj["symbol"]
                fp = float(obj.get("final_price") or 0.0)
                cur_d = obj.get("currency") or sym_currency.get(sym, base_cur)
                f_d = fx.rate(cur_d, d_obj)
                while lots[sym]:
                    l = lots[sym].popleft()
                    q_old = l[0]
                    cash_loc = q_old * fp
                    cash_b = cash_loc * f_d
                    pnl_price = (cash_loc + l[2]) * f_d
                    pnl_b = cash_b + l[1]
                    closed.append({
                        "sym": sym, "held_days": max(0.0, d_ord - l[3]), "cd": d_obj,
                        "qty": q_old, "pnl": pnl_b, "pnl_price": pnl_price, "pnl_fx": pnl_b - pnl_price,
                        "cost": abs(l[1]), "cur": cur_d, "hist_basis": l[4],
                    })
            continue

        # Regular event
        k = obj["kind"]
        if k == "cashflow" and obj["category"] == "tx_tax":
            sym = obj.get("symbol")
            amt_loc = float(obj["amount"])
            amt_b = amt_loc * fx.rate(obj["currency"], d_obj)
            if sym and lots[sym]:
                tot_abs = sum(abs(l[0]) for l in lots[sym])
                for l in lots[sym]:
                    w = abs(l[0]) / tot_abs if tot_abs > 1e-9 else 1.0 / len(lots[sym])
                    l[1] += amt_b * w
                    l[2] += amt_loc * w
            else:
                for c_row in reversed(closed):
                    if c_row["sym"] == sym:
                        c_row["pnl"] += amt_b
                        c_row["pnl_price"] += amt_b
                        break
                else:
                    orphan_tx_tax.append((d_obj.isoformat(), sym, amt_b))
            continue

        if k != "trade" or abs(float(obj["qty"])) < 1e-9:
            continue

        sym = obj["symbol"]
        q = float(obj["qty"])
        cur = obj["currency"]
        cash_loc = float(obj["proceeds"]) + float(obj.get("commission", 0.0)) + float(obj.get("tax", 0.0))
        f = fx.rate(cur, d_obj)
        cash_b = cash_loc * f

        if method == "WAC":
            pool_wac(sym)

        dq = lots[sym]
        q_rem = q
        cash_loc_rem = cash_loc
        cash_b_rem = cash_b

        while abs(q_rem) > 1e-9 and dq and (dq[0][0] > 0) != (q_rem > 0):
            lot = dq[0]
            m = min(abs(q_rem), abs(lot[0]))
            sgn = 1.0 if lot[0] > 0 else -1.0
            frac_lot = m / abs(lot[0])
            frac_tr = m / abs(q_rem)

            rel_b = frac_lot * lot[1]
            rel_loc = frac_lot * lot[2]
            tr_b = frac_tr * cash_b_rem
            tr_loc = frac_tr * cash_loc_rem

            pnl_price = (tr_loc + rel_loc) * f
            pnl_b = tr_b + rel_b
            pnl_fx = pnl_b - pnl_price
            held_days = max(0.0, d_ord - lot[3])

            closed.append({
                "sym": sym, "held_days": held_days, "cd": d_obj,
                "qty": m * sgn, "pnl": pnl_b, "pnl_price": pnl_price, "pnl_fx": pnl_fx,
                "cost": abs(rel_b), "cur": cur, "hist_basis": lot[4],
            })

            lot[0] -= m * sgn
            lot[1] -= rel_b
            lot[2] -= rel_loc
            if abs(lot[0]) < 1e-9:
                dq.popleft()

            q_rem += m * sgn
            cash_b_rem -= tr_b
            cash_loc_rem -= tr_loc

        if abs(q_rem) > 1e-9:
            dq.append([q_rem, cash_b_rem, cash_loc_rem, d_ord, False])
            if method == "WAC":
                pool_wac(sym)

    open_state = {}
    for sym, dq in lots.items():
        if dq:
            open_state[sym] = {
                "qty": sum(l[0] for l in dq),
                "basis_base": sum(l[1] for l in dq),
                "basis_loc": sum(l[2] for l in dq),
            }
    return closed, open_state, orphan_tx_tax


def compute_deep_dive(ctx, state, decision_payload, cost_basis_method=None):
    """Compute Page 2 (Deep Dive & Return Bridge) payload."""
    ledger = ctx["ledger"]
    base_cur = ctx["base_cur"]
    cur_spec = ctx["cur_spec"]
    registry = ctx["registry"]
    pricer = ctx["pricer"]
    fx = ctx["fx"]
    benchmarks = ctx["benchmarks"]
    sym_currency = ctx["sym_currency"]
    opt_specs = ctx["opt_specs"]

    start_date = state["start_date"]
    s0 = state["s0"]
    end_date = state["end_date"]
    stmt_end = state["stmt_end"]
    nav = state["nav"]
    dep = state["dep"]
    snaps = state["snaps"]
    accr_int_s = state["accr_int"]
    accr_div_s = state["accr_div"]
    trade_only = state["trade_only"]

    cb_method = str(cost_basis_method or ledger["meta"].get("cost_basis_method") or "WAC").upper()
    if cb_method == "CUMP":
        cb_method = "WAC"

    snap_d = [s["date"] for s in snaps]

    def hold_at(d):
        i = bisect.bisect_right(snap_d, d) - 1
        return snaps[i] if i >= 0 else {"pos": {}, "cash": {}}

    days, out, bridge, bridge_spx = compute_daily_and_bridges(ctx, state)

    # Risk metrics: weekday-to-weekday compounded returns, CAGR Sharpe & standard Sortino vs RF series
    out_wk = [p for p in out if dt.date.fromisoformat(p["d"]).weekday() < 5]
    if len(out_wk) < 2:
        out_wk = out
    d_start_wk = dt.date.fromisoformat(out_wk[0]["d"])
    d_end_wk = dt.date.fromisoformat(out_wk[-1]["d"])
    yrs = max(1.0 / 365.25, (d_end_wk - s0).days / 365.25)
    rf_ser = benchmarks.series["rf"]
    rf_tot = (rf_ser.at(d_end_wk) / rf_ser.at(s0) - 1.0) if abs(rf_ser.at(s0)) > 1e-12 else 0.0
    rf_ann = (1.0 + rf_tot) ** (1.0 / yrs) - 1.0
    n_wk = max(1, len(out_wk) - 1)
    ann_freq = n_wk / yrs
    rf_d = (1.0 + rf_ann) ** (1.0 / ann_freq) - 1.0

    def risk_stats(key):
        eq = [(p["d"], 1.0 + p[key]) for p in out_wk]
        rets = [eq[i][1] / eq[i - 1][1] - 1.0 for i in range(1, len(eq)) if eq[i - 1][1] > 1e-9]
        n = len(rets)
        tot = (eq[-1][1] / eq[0][1] - 1.0) if eq[0][1] > 1e-9 else 0.0
        cagr = ((1.0 + tot) ** (1.0 / yrs) - 1.0) if (1.0 + tot) > 1e-9 else -1.0
        mu = sum(rets) / n if n else 0.0
        vol = math.sqrt(sum((r - mu) ** 2 for r in rets) / max(1, n - 1)) * math.sqrt(ann_freq) if n > 1 else 0.0
        dvol = math.sqrt(sum(min(0.0, r - rf_d) ** 2 for r in rets) / max(1, n)) * math.sqrt(ann_freq) if n else 0.0
        sharpe = (cagr - rf_ann) / vol if vol > 1e-6 else 0.0
        sortino = (cagr - rf_ann) / dvol if dvol > 1e-6 else 0.0
        pk = eq[0][1]
        mdd = 0.0
        mdd_d = eq[0][0]
        for d_s, v in eq:
            if v > pk:
                pk = v
            dd = (v / pk - 1.0) if pk > 1e-9 else 0.0
            if dd < mdd:
                mdd = dd
                mdd_d = d_s
        return {
            "mdd": round(mdd, 4),
            "mdd_d": mdd_d,
            "vol": round(vol, 4),
            "dvol": round(dvol, 4),
            "cagr": round(cagr, 4),
            "sharpe": round(sharpe, 2),
            "sortino": round(sortino, 2),
        }

    risk = {
        "rf_ann": round(rf_ann, 5),
        "actual": risk_stats("act"),
        "pick": risk_stats("pick"),
        "nq": risk_stats("nq"),
        "spx": risk_stats("spx"),
    }

    # Rolling annualized volatility (Section 05): exactly the same weekday returns & annualization as
    # risk_stats above, so a window spanning every return reproduces the Risk table's Ann. Vol.
    # Values are rounded to 0.1% so displayed gaps (actual - benchmark) and their split
    # (1x picks - benchmark) + (actual - 1x picks) add up exactly on screen.
    vol_windows = (21, 63)

    def _wk_rets(key):
        rets = [None]
        for i in range(1, len(out_wk)):
            prev = 1.0 + out_wk[i - 1][key]
            rets.append((1.0 + out_wk[i][key]) / prev - 1.0 if prev > 1e-9 else None)
        return rets

    def _ann_vol(xs):
        n = len(xs)
        if n < 2:
            return 0.0
        mu = sum(xs) / n
        return math.sqrt(sum((r - mu) ** 2 for r in xs) / (n - 1)) * math.sqrt(ann_freq)

    wk_rets = {k: _wk_rets(k) for k in ("act", "pick", "nq", "spx")}
    vol_roll = {
        "d": [p["d"] for p in out_wk],
        "windows": list(vol_windows),
        "full": {k: round(_ann_vol([r for r in rs if r is not None]), 4) for k, rs in wk_rets.items()},
    }
    for w in vol_windows:
        cols = {}
        for k, rs in wk_rets.items():
            col = []
            for i in range(len(rs)):
                win = [r for r in rs[max(1, i - w + 1):i + 1] if r is not None] if i >= w else []
                col.append(round(_ann_vol(win), 3) if len(win) == w else None)
            cols[k] = col
        vol_roll[f"w{w}"] = cols

    ext_dep_since_s0 = sum(dep[d] for d in days)
    prior_nav_s0 = nav[s0] - dep[s0]
    meta = {
        "start": s0.isoformat(),
        "end": end_date.isoformat(),
        "ext_dep": round(ext_dep_since_s0, 2),
        "prior_nav": round(prior_nav_s0, 2),
        "rf_ann": round(rf_ann, 5),
        "n_wk": n_wk,
        "cost_basis_method": cb_method,
        "trade_only": trade_only,
    }

    # Section 4A: Exact Base-Currency Period P&L by source (START -> END, exact telescoping identity)
    base_pl = defaultdict(float)
    base_opt_pl = defaultdict(float)
    for sym, orec in (ledger.get("opening") or {}).get("positions", {}).items():
        q = float(orec["qty"])
        if abs(q) > 1e-9:
            key = registry.base_sym(sym, opt_specs=opt_specs)
            v0 = q * pricer.px(sym, start_date) * fx.rate(sym_currency[sym], start_date)
            base_pl[key] -= v0
            if sym in opt_specs:
                base_opt_pl[key] -= v0

    # Account for cash-out corporate actions (merger cash / delisting cash) into stock P&L
    for ca in ledger.get("corp_actions") or []:
        d_ca = dt.date.fromisoformat(ca["date"])
        if not (start_date <= d_ca <= end_date):
            continue
        if ca["kind"] == "merger" and ca.get("cash_per_share"):
            s_prev = hold_at(d_ca - dt.timedelta(days=1))
            q_old = s_prev["pos"].get(ca["old_symbol"], 0.0)
            if abs(q_old) > 1e-9:
                c_m = ca.get("currency") or sym_currency.get(ca["old_symbol"], base_cur)
                key = registry.base_sym(ca["old_symbol"], opt_specs=opt_specs)
                base_pl[key] += q_old * float(ca["cash_per_share"]) * fx.rate(c_m, d_ca)
        elif ca["kind"] == "delisting" and ca.get("final_price"):
            s_prev = hold_at(d_ca - dt.timedelta(days=1))
            q_old = s_prev["pos"].get(ca["symbol"], 0.0)
            if abs(q_old) > 1e-9:
                c_d = ca.get("currency") or sym_currency.get(ca["symbol"], base_cur)
                key = registry.base_sym(ca["symbol"], opt_specs=opt_specs)
                base_pl[key] += q_old * float(ca["final_price"]) * fx.rate(c_d, d_ca)

    fx_conv_spread = 0.0
    fx_conv_comm = 0.0
    base_div_paid = 0.0
    base_int_paid = 0.0
    base_fees = 0.0
    tot_dep_ytd = sum(state["implied_dep"].values())
    tot_comm_paid = 0.0
    tot_tx_tax_paid = 0.0

    for ev in ledger.get("events") or []:
        d = dt.date.fromisoformat(ev["date"])
        if not (start_date <= d <= end_date):
            continue
        k = ev["kind"]
        if k == "trade":
            sym = ev["symbol"]
            f = fx.rate(ev["currency"], d)
            comm_b = float(ev.get("commission", 0.0)) * f
            tax_b = float(ev.get("tax", 0.0)) * f
            cf_b = (float(ev["proceeds"]) + float(ev.get("commission", 0.0)) + float(ev.get("tax", 0.0))) * f
            tot_comm_paid += -comm_b
            tot_tx_tax_paid += -tax_b
            key = registry.base_sym(sym, opt_specs=opt_specs)
            base_pl[key] += cf_b
            if sym in opt_specs:
                base_opt_pl[key] += cf_b
        elif k == "fx":
            fx_conv_spread += (
                float(ev["base_qty"]) * fx.rate(ev["base_cur"], d)
                + float(ev["quote_proceeds"]) * fx.rate(ev["quote_cur"], d)
            )
            cc = ev.get("commission_cur") or base_cur
            c_b = float(ev.get("commission_base", 0.0)) * fx.rate(cc, d)
            fx_conv_comm += c_b
            tot_comm_paid += -c_b
        elif k == "deposit":
            tot_dep_ytd += float(ev["amount"]) * fx.rate(ev["currency"], d)
        elif k == "cashflow":
            v = float(ev["amount"]) * fx.rate(ev["currency"], d)
            cat = ev["category"]
            if cat == "tx_tax":
                key = registry.base_sym(ev.get("symbol") or "", opt_specs=opt_specs)
                base_pl[key] += v
                tot_tx_tax_paid += -v
            elif cat == "other_fee":
                base_fees += v
            elif cat in ("interest_debit", "interest_credit", "interest_wht", "borrow_fee", "short_div"):
                base_int_paid += v
            elif cat in ("dividend", "wht"):
                base_div_paid += v

    s_end = hold_at(end_date)
    for sym, q in s_end["pos"].items():
        if abs(q) > 1e-9:
            mv_b = float(q) * pricer.px(sym, end_date) * fx.rate(sym_currency[sym], end_date)
            key = registry.base_sym(sym, opt_specs=opt_specs)
            base_pl[key] += mv_b
            if sym in opt_specs:
                base_opt_pl[key] += mv_b

    # Daily cash/debt FX drift from START to END
    cash_fx_by_cur = defaultdict(float)
    prev_d_ytd = start_date
    for n_d in range(1, (end_date - start_date).days + 1):
        d_ytd = start_date + dt.timedelta(days=n_d)
        s_p = hold_at(prev_d_ytd)
        for c, a in s_p["cash"].items():
            if c != base_cur and abs(a) > 1e-9:
                cash_fx_by_cur[c] += a * (fx.rate(c, d_ytd) - fx.rate(c, prev_d_ytd))
        prev_d_ytd = d_ytd

    cash_fx_drift = sum(cash_fx_by_cur.values())
    base_fx_tot = cash_fx_drift + fx_conv_spread + fx_conv_comm
    accr_div_end_b = sum(a * fx.rate(c, end_date) for c, a in accr_div_s.get(end_date, {}).items())
    accr_int_end_b = -sum(a * fx.rate(c, end_date) for c, a in accr_int_s.get(end_date, {}).items())
    base_div_tot = base_div_paid + accr_div_end_b
    base_int_tot = base_int_paid + accr_int_end_b

    stocks = sorted(
        (
            [
                k,
                round(v, 2),
                round(base_opt_pl.get(k, 0.0), 2),
                registry.theme_of(k, opt_specs=opt_specs),
                registry.display_name(k, opt_specs=opt_specs),
                list(registry.themes_of(k, opt_specs=opt_specs)),
                registry.type_of(k, opt_specs=opt_specs),
                registry.location_of(k, opt_specs=opt_specs),
            ]
            for k, v in base_pl.items()
        ),
        key=lambda x: x[1],
    )
    themes, themes_full, theme_meta = _build_theme_agg(base_pl, registry, opt_specs)
    locations, loc_meta = _build_loc_agg(base_pl, registry, opt_specs)
    other = {
        "fx": round(base_fx_tot, 2),
        "fx_drift": round(cash_fx_drift, 2),
        "fx_conv": round(fx_conv_spread + fx_conv_comm, 2),
        "fx_by_cur": {c: round(v) for c, v in cash_fx_by_cur.items()},
        "interest": round(base_int_tot, 2),
        "div": round(base_div_tot, 2),
        "fees": round(base_fees, 2),
    }

    # Optional Section 4B: Broker-reported Local MTM (when provided by adapter, e.g. IBKR Activity CSV)
    rec = ledger.get("reconciliation") or {}
    broker_mtm_rows = rec.get("broker_mtm_rows") or []
    stmt_totals = rec.get("statement_totals") or {}
    has_broker_mtm = bool(broker_mtm_rows and stmt_totals)
    stocks_broker = []
    themes_broker = {}
    themes_broker_full = {}
    theme_meta_broker = {}
    locations_broker = {}
    loc_meta_broker = {}
    other_broker = None

    if has_broker_mtm:
        bystock_ib = []
        fxpl_ib = 0.0
        for row in broker_mtm_rows:
            if row["asset_class"] == "FX":
                fxpl_ib += float(row["pl_ex_div"])
            else:
                bystock_ib.append({
                    "sym": row["symbol"],
                    "pl": float(row["pl_ex_div"]),
                    "opt": row["asset_class"] == "OPT",
                    "name": row.get("name", ""),
                })
        fxpl_ib += float(stmt_totals.get("other_fx", 0.0))

        int_wht_ib = 0.0
        short_div_ib = 0.0
        for ev in ledger.get("events") or []:
            if ev["kind"] == "cashflow":
                dd = dt.date.fromisoformat(ev["date"])
                if dd <= stmt_end:
                    if ev["category"] == "interest_wht":
                        int_wht_ib += float(ev["amount"]) * fx.rate(ev["currency"], dd)
                    elif ev["category"] == "short_div":
                        short_div_ib += float(ev["amount"]) * fx.rate(ev["currency"], dd)

        if end_date > stmt_end:
            s_s = hold_at(stmt_end)
            evp = [
                (dt.date.fromisoformat(e["date"]), e)
                for e in (ledger.get("events") or [])
                if e["kind"] == "trade" and stmt_end < dt.date.fromisoformat(e["date"]) <= end_date
            ]
            day_pl = 0.0
            for sym in set(s_s["pos"]) | {e["symbol"] for _, e in evp}:
                q_s = s_s["pos"].get(sym, 0.0)
                q_e = s_end["pos"].get(sym, 0.0)
                flow = sum((float(e["proceeds"]) + float(e.get("commission", 0.0))) * fx.rate(e["currency"], d_) for d_, e in evp if e["symbol"] == sym)
                pl_s = (
                    q_e * pricer.px(sym, end_date) * fx.rate(sym_currency[sym], end_date)
                    + flow
                    - q_s * pricer.px(sym, stmt_end) * fx.rate(sym_currency[sym], stmt_end)
                )
                bystock_ib.append({"sym": sym, "pl": pl_s, "opt": sym in opt_specs, "name": ""})
                day_pl += pl_s
            nav_s = pricer.value(s_s["pos"], s_s["cash"], stmt_end)[0]
            nav_e = pricer.value(s_end["pos"], s_end["cash"], end_date)[0]
            fxpl_ib += (nav_e - nav_s) - day_pl

        merged_ib = defaultdict(lambda: {"pl": 0.0, "opt_pl": 0.0})
        for b in bystock_ib:
            key = registry.base_sym(b["sym"], opt_specs=opt_specs)
            m = merged_ib[key]
            m["pl"] += b["pl"]
            if b["opt"]:
                m["opt_pl"] += b["pl"]

        stocks_broker = sorted(
            (
                [
                    k, round(v["pl"], 2), round(v["opt_pl"], 2),
                    registry.theme_of(k, opt_specs=opt_specs),
                    registry.display_name(k, opt_specs=opt_specs),
                    list(registry.themes_of(k, opt_specs=opt_specs)),
                    registry.type_of(k, opt_specs=opt_specs),
                    registry.location_of(k, opt_specs=opt_specs),
                ]
                for k, v in merged_ib.items()
            ),
            key=lambda x: x[1],
        )
        pl_ib_map = {k: v["pl"] for k, v in merged_ib.items()}
        themes_broker, themes_broker_full, theme_meta_broker = _build_theme_agg(pl_ib_map, registry, opt_specs)
        locations_broker, loc_meta_broker = _build_loc_agg(pl_ib_map, registry, opt_specs)
        other_broker = {
            "fx": round(fxpl_ib, 2),
            "interest": round(
                float(stmt_totals.get("interest", 0.0))
                + float(stmt_totals.get("change_accr_int", 0.0))
                + int_wht_ib
                + short_div_ib,
                2,
            ),
            "div": round(
                float(stmt_totals.get("dividends", 0.0))
                + float(stmt_totals.get("wht", 0.0))
                + float(stmt_totals.get("change_accr_div", 0.0))
                - int_wht_ib
                - short_div_ib,
                2,
            ),
            "fees": round(float(stmt_totals.get("other_fees", 0.0)), 2),
        }

    # Section 6: Closed Trades (Period basis for exact P&L conservation + optional Historical basis if provided)
    closed_period, open_period, orphan_tx_tax = _run_cost_basis_ledger(
        ledger, ctx, state, cost_basis_method=cb_method, use_historical_opening=False
    )
    has_hist_opening = any(
        orec.get("cost_basis") is not None
        for orec in (ledger.get("opening") or {}).get("positions", {}).values()
    )
    closed_hist = None
    if has_hist_opening:
        closed_hist, _, _ = _run_cost_basis_ledger(
            ledger, ctx, state, cost_basis_method=cb_method, use_historical_opening=True
        )

    def _agg_closed(rows_c):
        agg = defaultdict(lambda: {"pnl": 0.0, "pnl_price": 0.0, "pnl_fx": 0.0, "cost": 0.0, "qd": 0.0, "q": 0.0, "qty": 0.0, "hist": False})
        for c in rows_c:
            a = agg[(c["sym"], c["cd"])]
            a["pnl"] += c["pnl"]
            a["pnl_price"] += c["pnl_price"]
            a["pnl_fx"] += c["pnl_fx"]
            a["cost"] += c["cost"]
            a["qd"] += abs(c["qty"]) * c["held_days"]
            a["q"] += abs(c["qty"])
            a["qty"] += c["qty"]
            a["hist"] = a["hist"] or bool(c.get("hist_basis"))
        return agg

    agg_p = _agg_closed(closed_period)
    agg_h = _agg_closed(closed_hist) if closed_hist is not None else {}

    p1_sale_ndx = (decision_payload.get("sale_b1") or {}).get("ndx") or {}
    p1_sale_spx = (decision_payload.get("sale_b1") or {}).get("spx") or {}
    matched_p1_keys = set()

    trades = []
    for (sym, cd), a in agg_p.items():
        days_h = a["qd"] / a["q"] if a["q"] > 1e-9 else 0.0
        k_sale = f"{cd.isoformat()}|{sym}"
        is_net_sale = (sym not in opt_specs) and (k_sale in p1_sale_ndx)
        if is_net_sale:
            matched_p1_keys.add(k_sale)
            kept_diff = -float(p1_sale_ndx[k_sale])
            kept_diff_spx = -float(p1_sale_spx[k_sale])
        else:
            kept_diff = 0.0
            kept_diff_spx = 0.0

        row_t = {
            "sym": sym,
            "cd": cd.isoformat(),
            "days": days_h,
            "pnl": a["pnl"],
            "pnl_price": a["pnl_price"],
            "pnl_fx": a["pnl_fx"],
            "ret": (a["pnl"] / a["cost"]) if a["cost"] > 1e-9 else 0.0,
            "opt": sym in opt_specs,
            "long": a["qty"] > 0,
            "is_net_sale": is_net_sale,
            "kept_diff": kept_diff,
            "kept_diff_spx": kept_diff_spx,
            "theme": registry.theme_of(sym, opt_specs=opt_specs),
            "basis_mode": "period",
        }
        if (sym, cd) in agg_h and agg_h[(sym, cd)]["hist"]:
            ah = agg_h[(sym, cd)]
            row_t["hist_pnl"] = ah["pnl"]
            row_t["hist_ret"] = (ah["pnl"] / ah["cost"]) if ah["cost"] > 1e-9 else 0.0
            row_t["hist_days"] = (ah["qd"] / ah["q"]) if ah["q"] > 1e-9 else days_h
            row_t["basis_mode"] = "historical_available"
        trades.append(row_t)

    # Dynamic breakdown of paid + accrued interest, borrow & short-div for Costs table
    paid_deb = 0.0
    paid_bor = 0.0
    paid_shdiv = 0.0
    paid_crd_net = 0.0
    for ev in ledger.get("events") or []:
        if ev["kind"] != "cashflow":
            continue
        dd = dt.date.fromisoformat(ev["date"])
        if not (start_date <= dd <= end_date):
            continue
        amt_b = -float(ev["amount"]) * fx.rate(ev["currency"], dd)
        cat = ev["category"]
        if cat == "interest_debit":
            paid_deb += amt_b
        elif cat == "borrow_fee":
            paid_bor += amt_b
        elif cat == "short_div":
            paid_shdiv += amt_b
        elif cat in ("interest_credit", "interest_wht"):
            paid_crd_net += amt_b

    base_int_cost = -base_int_tot
    d_b, b_b, sd_b, c_b = lrr_round(
        [paid_deb + (-accr_int_end_b), paid_bor, paid_shdiv, paid_crd_net],
        target=round(base_int_cost),
    )
    costs = {
        "commissions": round(tot_comm_paid, 2),
        "fx_comm": round(-fx_conv_comm),
        "txfees": round(tot_tx_tax_paid, 2),
        "interest": round(base_int_cost, 2),
        "other": round(-base_fees, 2),
        "interest_detail": {"debit": d_b, "borrow": b_b, "short_div": sd_b, "credit": c_b},
    }
    if has_broker_mtm and other_broker is not None:
        ib_int_cost = -other_broker["interest"]
        d_ib, b_ib, sd_ib, c_ib = lrr_round(
            [ib_int_cost - paid_bor - paid_shdiv - paid_crd_net, paid_bor, paid_shdiv, paid_crd_net],
            target=round(ib_int_cost),
        )
        costs["interest_broker"] = round(ib_int_cost, 2)
        costs["other_broker"] = round(-float(stmt_totals.get("other_fees", 0.0)), 2)
        costs["interest_detail_broker"] = {"debit": d_ib, "borrow": b_ib, "short_div": sd_ib, "credit": c_ib}
        if "commissions" in stmt_totals and end_date == stmt_end:
            costs["commissions"] = round(-float(stmt_totals["commissions"]), 2)
        if "tx_fees" in stmt_totals and end_date == stmt_end:
            costs["txfees"] = round(-float(stmt_totals["tx_fees"]), 2)

    # Page 1 bridge metadata for Section 4 callout
    def _wf_val(cf_key, label_prefix):
        for row in decision_payload["cf"][cf_key]["waterfall_base"]:
            if row["label"].startswith(label_prefix):
                return row["val"]
        return 0

    p1_fx_ndx = _wf_val("ndx", "FX cash/debt")
    p1_fx_cash = _wf_val("cash", "FX cash/debt")
    p1_fx_comm = round(-fx_conv_comm)
    meta["p1_bridge"] = {
        "fx_ndx": p1_fx_ndx,
        "fx_cash": p1_fx_cash,
        "fx_comm": p1_fx_comm,
        "fx_diff_ndx": round(p1_fx_ndx - base_fx_tot - p1_fx_comm),
        "fx_diff_cash": round(p1_fx_cash - base_fx_tot - p1_fx_comm),
        "ndx_gap": decision_payload["cf"]["ndx"]["summary"]["final_eval_base"],
        "cash_net_pl": decision_payload["cf"]["cash"]["summary"]["final_eval_base"],
    }

    # Section 3: Current Holdings Stock Correlation Dataset (Base / Local / USD toggles)
    _, parts_end = pricer.value(s_end["pos"], s_end["cash"], end_date)
    nav_end_v = nav[end_date] if abs(nav[end_date]) > 1e-9 else 1.0
    held_syms = [
        s for s, q in s_end["pos"].items()
        if abs(q) > 1e-9 and s not in opt_specs and (s in pricer.series or s in pricer.stk_marks)
    ]
    tot_held_v = sum(abs(parts_end[s]) for s in held_syms) or 1.0

    # Dynamic theme ordering by aggregate portfolio exposure weight (zero personal theme hardcoding)
    theme_weight = defaultdict(float)
    for s in held_syms:
        p0 = registry.themes_of(s, opt_specs=opt_specs)[0]
        theme_weight[p0] += abs(parts_end[s])
    theme_rank = {th: i for i, (th, _) in enumerate(sorted(theme_weight.items(), key=lambda kv: (-kv[1], kv[0])))}

    corr_items = []
    for s in held_syms:
        p0 = registry.themes_of(s, opt_specs=opt_specs)[0]
        v_e = parts_end[s]
        corr_items.append({
            "sym": s,
            "label": registry.display_name(s, opt_specs=opt_specs),
            "group": p0,
            "g_ord": theme_rank.get(p0, 99),
            "themes": list(registry.themes_of(s, opt_specs=opt_specs)),
            "detail": registry.type_of(s, opt_specs=opt_specs),
            "loc": registry.location_of(s, opt_specs=opt_specs),
            "cur": sym_currency.get(s, base_cur),
            "val_base": round(v_e),
            "w_nav": round(v_e / nav_end_v, 5),
            "w_port": round(v_e / tot_held_v, 5),
            "is_bench": False,
        })
    corr_items.sort(key=lambda x: (x["g_ord"], x["group"], -abs(x["val_base"])))

    b_meta = benchmarks.metadata()
    corr_items.append({
        "sym": "__BENCH_NDX__", "label": b_meta["ndx"]["name"], "group": "Benchmark", "g_ord": 999,
        "themes": ["Benchmark"], "detail": "", "loc": "Benchmark",
        "cur": base_cur, "val_base": 0, "w_nav": 0.0, "w_port": 0.0, "is_bench": True, "bench_key": "ndx",
    })
    corr_items.append({
        "sym": "__BENCH_SPX__", "label": b_meta["spx"]["name"], "group": "Benchmark", "g_ord": 999,
        "themes": ["Benchmark"], "detail": "", "loc": "Benchmark",
        "cur": base_cur, "val_base": 0, "w_nav": 0.0, "w_port": 0.0, "is_bench": True, "bench_key": "spx",
    })

    # Common correlation start date across held stocks & benchmarks
    first_dates = [benchmarks.series["ndx"].first_date(), benchmarks.series["spx"].first_date()]
    for s in held_syms:
        if s in pricer.series and pricer.series[s].has():
            first_dates.append(pricer.series[s].first_date())
        else:
            first_dates.append(start_date.isoformat())
    start_c = max(dt.date.fromisoformat(fd) for fd in first_dates if fd)
    if start_c > end_date:
        start_c = s0
    corr_dates = []
    dd_c = start_c
    while dd_c <= end_date:
        if dd_c.weekday() < 5:
            corr_dates.append(dd_c)
        dd_c += dt.timedelta(days=1)

    corr_px = {}
    for item in corr_items:
        s = item["sym"]
        if s == "__BENCH_NDX__":
            corr_px[s] = [round(benchmarks.at("ndx", dd), 4) for dd in corr_dates]
        elif s == "__BENCH_SPX__":
            corr_px[s] = [round(benchmarks.at("spx", dd), 4) for dd in corr_dates]
        else:
            corr_px[s] = [round(pricer.split_adjusted_stock_px(s, dd), 4) for dd in corr_dates]

    corr_curs = sorted({x["cur"] for x in corr_items if x["cur"] != base_cur} | ({"USD"} if base_cur != "USD" else set()))
    corr_fx = {c: [round(fx.rate(c, dd), 7) for dd in corr_dates] for c in corr_curs}
    corr_payload = {
        "end": end_date.isoformat(),
        "base_cur": base_cur,
        "gross": round(tot_held_v / nav_end_v, 4),
        "dates": [dd.isoformat() for dd in corr_dates],
        "items": corr_items,
        "px": corr_px,
        "fx": corr_fx,
    }

    # Opening NAV strictly before any events on start_date (prevents double-counting Day-1 deposits!)
    open_pos_map = {s: float(r["qty"]) for s, r in (ledger.get("opening") or {}).get("positions", {}).items()}
    open_cash_map = {c: float(a) for c, a in (ledger.get("opening") or {}).get("cash", {}).items()}
    opening_nav_before_events, _ = pricer.value(open_pos_map, open_cash_map, start_date)

    # Period-P&L conservation telemetry for guardrails
    realized_period = sum(t["pnl"] for t in trades)
    unrealized_period = sum(
        st_s["qty"] * pricer.px(s, end_date) * fx.rate(sym_currency[s], end_date) + st_s["basis_base"]
        for s, st_s in open_period.items()
        if abs(st_s["qty"]) > 1e-9
    )

    payload = {
        "currency": cur_spec,
        "benchmarks": b_meta,
        "trade_only": trade_only,
        "has_options": decision_payload.get("has_options", False),
        "has_broker_mtm": has_broker_mtm,
        "has_historical_opening_basis": has_hist_opening,
        "meta": meta,
        "series": out,
        "bridge": bridge,
        "bridge_spx": bridge_spx,
        "risk": risk,
        "vol_roll": vol_roll,
        "corr": corr_payload,
        "stocks": stocks,
        "themes": themes,
        "themes_full": themes_full,
        "theme_meta": theme_meta,
        "locations": locations,
        "loc_meta": loc_meta,
        "other": other,
        "stocks_broker": stocks_broker,
        "themes_broker": themes_broker,
        "themes_broker_full": themes_broker_full,
        "theme_meta_broker": theme_meta_broker,
        "locations_broker": locations_broker,
        "loc_meta_broker": loc_meta_broker,
        "other_broker": other_broker,
        "trades": trades,
        "costs": costs,
        "checks_meta": {
            "mod_ytd": round(nav[end_date] - opening_nav_before_events - tot_dep_ytd, 4),
            "sec4_sum": round(sum(themes.values()) + other["fx"] + other["div"] + other["interest"] + other["fees"], 4),
            "sec4_stk_tot": round(sum(themes.values()), 4),
            "realized_period": round(realized_period, 4),
            "unrealized_period": round(unrealized_period, 4),
            "matched_p1_sale_keys": len(matched_p1_keys),
            "expected_p1_sale_keys": len(p1_sale_ndx),
            "orphan_tx_tax": orphan_tx_tax,
            "open_period_pos": {s: round(v["qty"], 5) for s, v in open_period.items() if abs(v["qty"]) > 1e-6},
            "end_pos": {s: round(q, 5) for s, q in s_end["pos"].items() if abs(q) > 1e-6},
        },
    }
    return payload
