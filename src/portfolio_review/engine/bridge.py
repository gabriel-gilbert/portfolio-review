"""Shared daily benchmark series & milestone-exact Carino Return Bridge computation."""
import bisect
from collections import defaultdict
import datetime as dt
import math


def compute_daily_and_bridges(ctx, state):
    """Compute daily series (S0 -> END) and milestone-exact primary/broad Carino Return Bridges.

    Guarantees exact additivity:
      - bench + selection == 1x picks
      - 1x picks + leverage + financing == actual
    """
    ledger = ctx["ledger"]
    pricer = ctx["pricer"]
    fx = ctx["fx"]
    registry = ctx["registry"]
    opt_specs = ctx["opt_specs"]
    benchmarks = ctx["benchmarks"]

    s0 = state["s0"]
    end_date = state["end_date"]
    nav = state["nav"]
    dep = state["dep"]
    snaps = state["snaps"]
    accr_int_s = state["accr_int"]

    days = [s0 + dt.timedelta(days=n) for n in range((end_date - s0).days + 1)]

    # Posted interest & borrow financing cashflows (matches IBKR Interest section cleanly)
    intpost = defaultdict(float)
    for ev in ledger.get("events") or []:
        if ev["kind"] == "cashflow" and ev["category"] in ("interest_debit", "interest_credit", "borrow_fee"):
            dd = dt.date.fromisoformat(ev["date"])
            if s0 <= dd <= end_date:
                intpost[dd] += float(ev["amount"]) * fx.rate(ev["currency"], dd)

    snap_d = [s["date"] for s in snaps]

    def hold_at(d):
        i = bisect.bisect_right(snap_d, d) - 1
        return snaps[i] if i >= 0 else {"pos": {}, "cash": {}}

    daily = []
    for d in days:
        s = hold_at(d)
        _, parts = pricer.value(s["pos"], s["cash"], d)
        v = nav[d]
        gmv = sum(abs(x) for x in parts.values())
        net_mv = sum(x for x in parts.values())
        eff_mv = sum(
            x * registry.leverage_factor(sym, opt_specs=opt_specs)
            for sym, x in parts.items()
        )
        accr_int_b = sum(a * fx.rate(c, d) for c, a in accr_int_s.get(d, {}).items())
        daily.append({
            "d": d,
            "nav": v,
            "gmv": gmv,
            "net_mv": net_mv,
            "eff_mv": eff_mv,
            "accr_int_b": accr_int_b,
        })

    ndx_ser = benchmarks.series["ndx"]
    spx_ser = benchmarks.series["spx"]
    d0 = daily[0]
    nav0 = d0["nav"] if abs(d0["nav"]) > 1e-9 else 1.0
    cumdep = d0["nav"]
    units_ndx = d0["nav"] / ndx_ser.at(s0)
    units_spx = d0["nav"] / spx_ser.at(s0)
    g_act = 1.0
    g_pick = 1.0
    g_pick_gross = 1.0

    out = [{
        "d": s0.isoformat(),
        "nav": d0["nav"],
        "bench": d0["nav"],
        "bench_spx": d0["nav"],
        "dep": cumdep,
        "act": 0.0,
        "pick": 0.0,
        "pick_gross": 0.0,
        "nq": 0.0,
        "spx": 0.0,
        "lev": d0["gmv"] / nav0,
        "net_lev": d0["net_mv"] / nav0,
        "eff_lev": d0["eff_mv"] / nav0,
    }]

    log_lev = 0.0
    log_fin = 0.0
    prev = d0
    for x in daily[1:]:
        d = x["d"]
        dp = dep[d]
        cumdep += dp
        b_ndx_d = ndx_ser.at(d)
        b_spx_d = spx_ser.at(d)
        units_ndx += dp / b_ndx_d
        units_spx += dp / b_spx_d

        base = prev["nav"] + dp
        pnl = x["nav"] - prev["nav"] - dp
        r_act = (pnl / base) if abs(base) > 1e-9 else 0.0

        fin_d = intpost.get(d, 0.0) - (x["accr_int_b"] - prev["accr_int_b"])
        pnl_ex_int = pnl - fin_d
        denom_net = max(abs(prev["eff_mv"]), abs(base), 1e-9)
        denom_gross = max(prev["gmv"], abs(base), 1e-9)
        r_pick = pnl_ex_int / denom_net
        r_pick_g = pnl_ex_int / denom_gross
        r_ex_int = (pnl_ex_int / base) if abs(base) > 1e-9 else 0.0

        l_act = math.log(max(1e-6, 1.0 + r_act))
        l_ex = math.log(max(1e-6, 1.0 + r_ex_int))
        l_pk = math.log(max(1e-6, 1.0 + r_pick))
        log_lev += (l_ex - l_pk)
        log_fin += (l_act - l_ex)

        g_act *= 1.0 + r_act
        g_pick *= 1.0 + r_pick
        g_pick_gross *= 1.0 + r_pick_g

        nav_d = x["nav"] if abs(x["nav"]) > 1e-9 else 1.0
        out.append({
            "d": d.isoformat(),
            "nav": x["nav"],
            "bench": units_ndx * b_ndx_d,
            "bench_spx": units_spx * b_spx_d,
            "dep": cumdep,
            "act": g_act - 1.0,
            "pick": g_pick - 1.0,
            "pick_gross": g_pick_gross - 1.0,
            "nq": b_ndx_d / ndx_ser.at(s0) - 1.0,
            "spx": b_spx_d / spx_ser.at(s0) - 1.0,
            "lev": x["gmv"] / nav_d,
            "net_lev": x["net_mv"] / nav_d,
            "eff_lev": x["eff_mv"] / nav_d,
        })
        prev = x

    nq_tot = out[-1]["nq"]
    spx_tot = out[-1]["spx"]
    pick_tot = g_pick - 1.0
    act_tot = g_act - 1.0
    sel_lin = pick_tot - nq_tot
    sel_spx = pick_tot - spx_tot
    lf_lin = act_tot - pick_tot
    lf_log = log_lev + log_fin
    k_lf = (lf_lin / lf_log) if abs(lf_log) > 1e-12 else (1.0 + pick_tot)
    lev_lin = k_lf * log_lev
    fin_lin = lf_lin - lev_lin

    bridge = {
        "nq": round(nq_tot, 5),
        "selection": round(sel_lin, 5),
        "leverage": round(lev_lin, 5),
        "financing": round(fin_lin, 5),
        "actual": round(act_tot, 5),
    }
    bridge_spx = {
        "spx": round(spx_tot, 5),
        "selection": round(sel_spx, 5),
        "leverage": round(lev_lin, 5),
        "financing": round(fin_lin, 5),
        "actual": round(act_tot, 5),
    }
    return days, out, bridge, bridge_spx
