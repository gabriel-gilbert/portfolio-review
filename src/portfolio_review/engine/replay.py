"""Daily portfolio replay engine, market context builder, dynamic S0, and margin rate calibration."""
from collections import defaultdict
import datetime as dt
import math

from portfolio_review.market.benchmarks import build_benchmarks, get_benchmark_specs, required_benchmark_tickers
from portfolio_review.market.currency import (
    DEFAULT_MARGIN_RATES,
    FXEngine,
    get_currency_spec,
    required_fx_tickers,
)
from portfolio_review.market.fetch import Series
from portfolio_review.market.pricer import MarketPricer
from portfolio_review.market.resolver import SymbolRegistry
from portfolio_review.schema import normalize_ledger


def collect_ledger_metadata(ledger, registry):
    """Extract all symbols, currencies, opt_specs, exchanges, ISINs, and Yahoo tickers from ledger."""
    base_cur = ledger["meta"]["base_currency"]
    sym_currency = {}
    opt_specs = {}
    sym_meta = dict(ledger["meta"].get("symbol_meta") or {})
    currencies = {base_cur, "USD"}  # Always include USD for Page 2 correlation USD toggle & triangulation

    for sym, rec in (ledger.get("opening") or {}).get("positions", {}).items():
        sym_currency[sym] = rec["currency"]
        currencies.add(rec["currency"])
        if rec.get("asset_class") == "OPT" and rec.get("opt_spec"):
            opt_specs[sym] = dict(rec["opt_spec"])
            sym_currency.setdefault(rec["opt_spec"]["underlying"], rec["currency"])

    for cur in (ledger.get("opening") or {}).get("cash", {}):
        currencies.add(cur)

    for ev in ledger.get("events") or []:
        k = ev["kind"]
        if k == "trade":
            sym = ev["symbol"]
            cur = ev["currency"]
            sym_currency[sym] = cur
            currencies.add(cur)
            if ev.get("isin") or ev.get("exchange"):
                sm = sym_meta.setdefault(sym, {})
                if ev.get("isin"):
                    sm["isin"] = ev["isin"]
                if ev.get("exchange"):
                    sm["exchange"] = ev["exchange"]
            if ev.get("asset_class") == "OPT" and ev.get("opt_spec"):
                opt_specs[sym] = dict(ev["opt_spec"])
                sym_currency.setdefault(ev["opt_spec"]["underlying"], cur)
        elif k == "fx":
            currencies.add(ev["base_cur"])
            currencies.add(ev["quote_cur"])
            if ev.get("commission_cur"):
                currencies.add(ev["commission_cur"])
        elif k in ("deposit", "cashflow"):
            currencies.add(ev["currency"])

    for ca in ledger.get("corp_actions") or []:
        if ca.get("kind") == "rename":
            if ca["old_symbol"] in sym_currency:
                sym_currency.setdefault(ca["new_symbol"], sym_currency[ca["old_symbol"]])
            else:
                sym_currency.setdefault(ca["new_symbol"], base_cur)
        elif ca.get("kind") == "spinoff":
            p_cur = sym_currency.get(ca["parent_symbol"], base_cur)
            sym_currency.setdefault(ca["child_symbol"], ca.get("currency", p_cur))
        elif ca.get("kind") == "merger":
            c_m = ca.get("currency") or sym_currency.get(ca["old_symbol"], base_cur)
            currencies.add(c_m)
            if ca.get("new_symbol"):
                sym_currency.setdefault(ca["new_symbol"], c_m)
        elif ca.get("kind") == "delisting" and ca.get("currency"):
            currencies.add(ca["currency"])

    for ade in ledger.get("accrued_div_events") or []:
        if ade.get("currency"):
            currencies.add(ade["currency"])

    # Map every non-option symbol (+ option underlyings) to a Yahoo ticker
    symbol_to_ticker = {}
    all_underlyings = set()
    for sym in sorted(sym_currency.keys()):
        if sym in opt_specs:
            all_underlyings.add(opt_specs[sym]["underlying"])
        else:
            all_underlyings.add(sym)

    for sym in sorted(all_underlyings):
        sm = sym_meta.get(sym) or {}
        t = registry.yahoo_ticker(
            sym,
            exchange=sm.get("exchange", ""),
            currency=sym_currency.get(sym, ""),
            isin=sm.get("isin", ""),
        )
        symbol_to_ticker[sym] = t
        proxy_t, _, _ = registry.proxy_config(sym)
        if proxy_t:
            symbol_to_ticker.setdefault(proxy_t, proxy_t)

    return sym_currency, opt_specs, symbol_to_ticker, sorted(currencies)


def build_market_context(
    ledger,
    provider,
    registry=None,
    end_date=None,
    benchmark_overrides=None,
    use_adjclose=True,
    extra_splits=None,
    active_day_thresh=None,
):
    """Fetch/load prices and construct FXEngine, BenchmarkSet, and MarketPricer."""
    ledger = normalize_ledger(ledger)
    base_cur = ledger["meta"]["base_currency"]
    if registry is None:
        registry = SymbolRegistry(
            descriptions=ledger.get("symbol_descriptions"),
            renames=ledger["meta"].get("renames"),
        )
    else:
        for k, v in (ledger.get("symbol_descriptions") or {}).items():
            registry.descriptions.setdefault(k, v)
        for k, v in (ledger["meta"].get("renames") or {}).items():
            registry.renames.setdefault(k, v)

    sym_currency, opt_specs, symbol_to_ticker, currencies = collect_ledger_metadata(ledger, registry)
    bench_specs = get_benchmark_specs(base_cur, overrides=benchmark_overrides)
    bench_tickers = required_benchmark_tickers(bench_specs)
    fx_tickers = required_fx_tickers(base_cur, currencies)

    all_tickers = sorted(set(symbol_to_ticker.values()) | set(bench_tickers) | set(fx_tickers))
    start_iso = ledger["meta"]["start_date"]
    rec = ledger.get("reconciliation") or {}
    end_iso = end_date or ledger["meta"].get("end_date") or rec.get("as_of") or dt.date.today().isoformat()

    bundle = provider.fetch_many(all_tickers, start_iso, end_iso)

    fx_series = {t: Series(m) for t, m in bundle.close.items() if t.endswith("=X") and m}
    fx_engine = FXEngine(
        base_cur=base_cur,
        series_map=fx_series,
        broker_fx_close=rec.get("fx_close"),
        broker_as_of=rec.get("as_of"),
    )

    benchmarks = build_benchmarks(
        base_cur=base_cur,
        bundle=bundle,
        fx_engine=fx_engine,
        start_date=start_iso,
        end_date=end_iso,
        overrides=benchmark_overrides,
        use_adjclose=use_adjclose,
    )

    pricer = MarketPricer(
        ledger=ledger,
        bundle=bundle,
        registry=registry,
        fx_engine=fx_engine,
        symbol_to_ticker=symbol_to_ticker,
        opt_specs=opt_specs,
        sym_currency=sym_currency,
        extra_splits=extra_splits,
    )

    # Determine effective analysis end_date if not explicitly pinned
    eff_end = dt.date.fromisoformat(end_iso)
    if end_date is None and not rec.get("as_of"):
        # Cap to latest completed market session available in benchmarks
        b_last = benchmarks.series["ndx"].last_date()
        if b_last:
            eff_end = min(eff_end, dt.date.fromisoformat(b_last))

    cur_spec = get_currency_spec(base_cur, active_day_thresh=active_day_thresh)

    return {
        "ledger": ledger,
        "base_cur": base_cur,
        "cur_spec": cur_spec,
        "registry": registry,
        "bundle": bundle,
        "fx": fx_engine,
        "benchmarks": benchmarks,
        "pricer": pricer,
        "sym_currency": sym_currency,
        "opt_specs": opt_specs,
        "symbol_to_ticker": symbol_to_ticker,
        "currencies": currencies,
        "start_date": dt.date.fromisoformat(start_iso),
        "end_date": eff_end,
        "stmt_end": dt.date.fromisoformat(rec["as_of"]) if rec.get("as_of") else eff_end,
    }


def _detect_s0(days, nav, dep, ev_by_day, opening_pos, start_date):
    """Auto-detect analysis start date S0: first date with meaningful funded NAV or opening holdings."""
    max_nav = max((nav[d] for d in days), default=0.0)
    if max_nav <= 0:
        return start_date
    # If opening portfolio is already meaningfully funded (>= 5% of peak NAV and >= 100 base units), start at START
    if nav[start_date] >= max(100.0, 0.05 * max_nav) and (opening_pos or nav[start_date] > 0):
        return start_date
    # Otherwise, pick the first day NAV reaches >= 5% of peak NAV (e.g. first real funding deposit)
    thresh = max(100.0, 0.05 * max_nav)
    for d in days:
        if nav[d] >= thresh:
            return d
    # Fallback: first day with any trade or deposit
    for d in days:
        if ev_by_day.get(d):
            return d
    return start_date


def _apply_corp_action_pos_cash(ca, pos, cash, base_cur):
    kind = ca["kind"]
    if kind == "split":
        sym = ca["symbol"]
        ratio = float(ca["ratio"])
        if abs(pos.get(sym, 0.0)) > 1e-9:
            pos[sym] *= ratio
            return True
    elif kind == "rename":
        old_s, new_s = ca["old_symbol"], ca["new_symbol"]
        if abs(pos.get(old_s, 0.0)) > 1e-9:
            pos[new_s] += pos.pop(old_s)
            return True
    elif kind == "spinoff":
        pos[ca["child_symbol"]] += float(ca["child_qty"])
        return True
    elif kind == "merger":
        old_s = ca["old_symbol"]
        q_old = pos.pop(old_s, 0.0)
        if abs(q_old) > 1e-9:
            if ca.get("new_symbol") and ca.get("share_ratio"):
                pos[ca["new_symbol"]] += q_old * float(ca["share_ratio"])
            if ca.get("cash_per_share"):
                cur = ca.get("currency", base_cur)
                cash[cur] += q_old * float(ca["cash_per_share"])
            return True
    elif kind == "delisting":
        sym = ca["symbol"]
        q_old = pos.pop(sym, 0.0)
        if abs(q_old) > 1e-9:
            if ca.get("final_price"):
                cur = ca.get("currency", base_cur)
                cash[cur] += q_old * float(ca["final_price"])
            return True
    return False


def _run_daily_pass(
    days,
    start_date,
    stmt_end,
    base_cur,
    ledger,
    pricer,
    fx,
    sym_currency,
    rates,
    ev_by_day,
    ca_by_day,
    accr_div_by_day,
    st_accr_int,
    trade_only=False,
    is_cash_account=False,
    debit_cutoff_by_cur=None,
):
    pos = defaultdict(float)
    for sym, rec in (ledger.get("opening") or {}).get("positions", {}).items():
        pos[sym] = float(rec["qty"])
    cash = defaultdict(float)
    for cur, amt in (ledger.get("opening") or {}).get("cash", {}).items():
        cash[cur] = float(amt)

    accr_div = defaultdict(float)
    accr_int = defaultdict(float)
    accr_by_mo = defaultdict(float)
    debit_day_sum = defaultdict(float)

    nav = {}
    dep = {}
    implied_dep = {}
    snaps = []
    accr_div_series = {}
    accr_int_series = {}
    pos_s = {}
    cash_s = {}
    accr_div_s = {}
    accr_int_s = {}

    for d in days:
        # 1. Accrue 1 day of collateral-adjusted debit interest on previous close balances
        if d > start_date and not trade_only and not is_cash_account:
            prev_d = d - dt.timedelta(days=1)
            prev_mo = prev_d.strftime("%Y-%m")
            short_mv = defaultdict(float)
            for s, q in pos.items():
                if q < -1e-9:
                    short_mv[sym_currency[s]] += -q * pricer.px(s, prev_d)
            for c in set(cash.keys()) | set(short_mv.keys()):
                free_c = cash[c] - short_mv[c]
                if free_c < 0:
                    r_c = rates.get(c, 0.0)
                    inc = -free_c * r_c / 365.0
                    accr_int[c] += inc
                    accr_by_mo[(c, prev_mo)] += inc
                    cutoff_d = (debit_cutoff_by_cur or {}).get(c)
                    if cutoff_d is None or prev_d <= cutoff_d:
                        debit_day_sum[c] += -free_c

        changed = False
        dp = 0.0
        imp_dp = 0.0

        for ca in ca_by_day.get(d, []):
            if _apply_corp_action_pos_cash(ca, pos, cash, base_cur):
                changed = True

        for ade in accr_div_by_day.get(d, []):
            accr_div[ade["currency"]] += float(ade["amount"])
            changed = True

        for ev in ev_by_day.get(d, []):
            k = ev["kind"]
            if k == "fx":
                cash[ev["base_cur"]] += float(ev["base_qty"])
                cash[ev["quote_cur"]] += float(ev["quote_proceeds"])
                comm_cur = ev.get("commission_cur") or base_cur
                cash[comm_cur] += float(ev.get("commission_base", 0.0))
                changed = True
            elif k == "trade":
                pos[ev["symbol"]] += float(ev["qty"])
                cash[ev["currency"]] += (
                    float(ev["proceeds"]) + float(ev.get("commission", 0.0)) + float(ev.get("tax", 0.0))
                )
                changed = True
            elif k == "deposit":
                amt = float(ev["amount"])
                cash[ev["currency"]] += amt
                dp += amt * fx.rate(ev["currency"], d)
                changed = True
            elif k == "cashflow":
                cur = ev["currency"]
                amt = float(ev["amount"])
                cash[cur] += amt
                changed = True
                if ev["category"] == "interest_debit":
                    prior_mo = (d.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
                    cleared = accr_by_mo.pop((cur, prior_mo), 0.0)
                    accr_int[cur] = max(0.0, accr_int[cur] - cleared)

        # Trade-only mode: inject implied external funding whenever cash dips negative
        if trade_only:
            for c in list(cash.keys()):
                if cash[c] < -1e-6:
                    needed = -cash[c]
                    cash[c] = 0.0
                    flow_base = needed * fx.rate(c, d)
                    dp += flow_base
                    imp_dp += flow_base
                    changed = True

        # Anchor accrued debit interest at statement end (SEND) to broker's exact ending accrual balance
        if d == stmt_end and st_accr_int and not trade_only and not is_cash_account:
            send_mo = stmt_end.strftime("%Y-%m")
            for c in set(accr_int.keys()) | set(st_accr_int.keys()):
                val_owed = max(0.0, -float(st_accr_int.get(c, 0.0)))
                accr_int[c] = val_owed
                accr_by_mo[(c, send_mo)] = val_owed

        v, _ = pricer.value(pos, cash, d, accr_div=accr_div, accr_int=accr_int)
        nav[d] = v
        dep[d] = dp
        implied_dep[d] = imp_dp
        accr_div_series[d] = {c: a for c, a in accr_div.items() if abs(a) > 1e-6}
        accr_int_series[d] = {c: a for c, a in accr_int.items() if abs(a) > 1e-6}

        if d == stmt_end:
            pos_s = {s: q for s, q in pos.items() if abs(q) > 1e-9}
            cash_s = dict(cash)
            accr_div_s = dict(accr_div)
            accr_int_s = dict(accr_int)

        if changed or d == start_date:
            snaps.append({
                "date": d,
                "pos": {s: q for s, q in pos.items() if abs(q) > 1e-9},
                "cash": {c: a for c, a in cash.items() if abs(a) > 0.01},
                "accr_div": {c: a for c, a in accr_div.items() if abs(a) > 1e-6},
                "accr_int": {c: a for c, a in accr_int.items() if abs(a) > 1e-6},
            })

    return {
        "nav": nav,
        "dep": dep,
        "implied_dep": implied_dep,
        "snaps": snaps,
        "accr_div": accr_div_series,
        "accr_int": accr_int_series,
        "debit_day_sum": dict(debit_day_sum),
        "pos_s": pos_s,
        "cash_s": cash_s,
        "accr_div_s": accr_div_s,
        "accr_int_s": accr_int_s,
    }


def run_replay(ctx, s0_override=None, rate_override=None):
    """Run exact daily portfolio replay, dynamic S0 detection, margin calibration, and reconciliation."""
    ledger = ctx["ledger"]
    base_cur = ctx["base_cur"]
    pricer = ctx["pricer"]
    fx = ctx["fx"]
    sym_currency = ctx["sym_currency"]
    start_date = ctx["start_date"]
    end_date = ctx["end_date"]
    stmt_end = ctx["stmt_end"]

    trade_only = ledger["meta"].get("fidelity_mode") == "trade_only"
    is_cash_account = ledger["meta"].get("account_type") == "cash"
    rec = ledger.get("reconciliation") or {}
    st_accr_int = rec.get("accrued_interest_by_cur") or {}

    days = [start_date + dt.timedelta(days=n) for n in range((end_date - start_date).days + 1)]

    ev_by_day = defaultdict(list)
    paid_deb_by_cur = defaultdict(float)
    last_deb_cutoff = {}
    for ev in ledger.get("events") or []:
        d_obj = dt.date.fromisoformat(ev["date"])
        if d_obj > end_date:
            continue
        ev_by_day[d_obj].append(ev)
        if ev["kind"] == "cashflow" and ev["category"] == "interest_debit":
            c = ev["currency"]
            paid_deb_by_cur[c] += -float(ev["amount"])
            prior_mo_end = d_obj.replace(day=1) - dt.timedelta(days=1)
            if c not in last_deb_cutoff or prior_mo_end > last_deb_cutoff[c]:
                last_deb_cutoff[c] = prior_mo_end

    ca_by_day = defaultdict(list)
    for ca in ledger.get("corp_actions") or []:
        d_obj = dt.date.fromisoformat(ca["date"])
        if d_obj <= end_date:
            ca_by_day[d_obj].append(ca)

    accr_div_by_day = defaultdict(list)
    for ade in ledger.get("accrued_div_events") or []:
        d_obj = dt.date.fromisoformat(ade["date"])
        if d_obj <= end_date:
            accr_div_by_day[d_obj].append(ade)

    # Determine margin debit interest rates (explicit override vs auto-calibrated vs policy fallback)
    if trade_only or is_cash_account:
        margin_rates = {}
        r_eff = {}
    elif rate_override is not None:
        margin_rates = {k.upper(): float(v) for k, v in rate_override.items()}
        r_eff = dict(margin_rates)
    else:
        # Pass 1 with fallback rates to measure collateral-adjusted debit-days cleanly
        init_rates = dict(DEFAULT_MARGIN_RATES)
        p1 = _run_daily_pass(
            days, start_date, stmt_end, base_cur, ledger, pricer, fx, sym_currency,
            init_rates, ev_by_day, ca_by_day, accr_div_by_day, st_accr_int,
            trade_only=False, is_cash_account=False, debit_cutoff_by_cur=last_deb_cutoff,
        )
        r_eff = {}
        margin_rates = dict(DEFAULT_MARGIN_RATES)
        for c, paid in paid_deb_by_cur.items():
            deb_days = p1["debit_day_sum"].get(c, 0.0)
            if paid > 0 and deb_days > 1e-6:
                est = paid / (deb_days / 365.0)
                est_clamped = max(0.005, min(0.25, est))
                r_eff[c] = est
                margin_rates[c] = est_clamped

    # Final daily replay pass with chosen margin rates
    res = _run_daily_pass(
        days, start_date, stmt_end, base_cur, ledger, pricer, fx, sym_currency,
        margin_rates, ev_by_day, ca_by_day, accr_div_by_day, st_accr_int,
        trade_only=trade_only, is_cash_account=is_cash_account, debit_cutoff_by_cur=last_deb_cutoff,
    )
    nav = res["nav"]
    dep = res["dep"]

    # If rate_override was used, still compute empirical r_eff for reporting
    if rate_override is not None and not trade_only and not is_cash_account:
        r_eff = {
            c: paid_deb_by_cur[c] / (res["debit_day_sum"][c] / 365.0)
            for c in paid_deb_by_cur
            if res["debit_day_sum"].get(c, 0.0) > 1e-6
        }

    # TWR & fund units
    twr = {}
    units = {}
    uprice = {}
    g = 1.0
    pv = None
    U = nav[start_date]
    u = 1.0
    units[start_date] = U
    uprice[start_date] = u
    for d in days:
        if pv is not None:
            denom = pv + dep[d]
            if abs(denom) > 1e-9:
                g *= nav[d] / denom
            if abs(u) > 1e-12:
                U += dep[d] / u
            if abs(U) > 1e-9:
                u = nav[d] / U
            units[d] = U
            uprice[d] = u
        twr[d] = g - 1.0
        pv = nav[d]

    # Dynamic S0 detection (or explicit override)
    if s0_override is not None:
        s0 = dt.date.fromisoformat(s0_override) if isinstance(s0_override, str) else s0_override
    else:
        s0 = _detect_s0(days, nav, dep, ev_by_day, (ledger.get("opening") or {}).get("positions", {}), start_date)

    # Reconciliation against broker snapshot on stmt_end (when full_ledger & snapshot present)
    pos_mism = {}
    cash_mism = {}
    nav_stmt = rec.get("nav_total")
    rec_pos = rec.get("positions")
    rec_cash = rec.get("cash")
    if not trade_only and isinstance(rec_pos, dict):
        for s in set(res["pos_s"]) | set(rec_pos):
            a = res["pos_s"].get(s, 0.0)
            b = float(rec_pos.get(s, 0.0))
            if abs(a - b) > 1e-6:
                pos_mism[s] = (round(a, 4), round(b, 4))
    if not trade_only and isinstance(rec_cash, dict):
        for c, ib_val in rec_cash.items():
            mod_val = res["cash_s"].get(c, 0.0)
            if abs((mod_val - float(ib_val)) * fx.rate(c, stmt_end)) > 0.02:
                cash_mism[c] = (round(mod_val, 4), round(float(ib_val), 4))

    accr_div_base = sum(a * fx.rate(c, stmt_end) for c, a in res["accr_div_s"].items())
    accr_int_base = -sum(a * fx.rate(c, stmt_end) for c, a in res["accr_int_s"].items())
    nav_model_stmt = nav.get(stmt_end, nav[end_date])
    recon = {
        "as_of": stmt_end.isoformat(),
        "nav_model": nav_model_stmt,
        "nav_stmt": float(nav_stmt) if nav_stmt is not None else None,
        "accr_div_model": accr_div_base,
        "accr_div_stmt": rec.get("accrued_div_total"),
        "accr_int_model": accr_int_base,
        "accr_int_stmt": rec.get("accrued_int_total"),
        "twr_model": twr.get(stmt_end, twr[end_date]),
        "twr_stmt": rec.get("broker_twr"),
        "pos_mismatch": pos_mism,
        "cash_mismatch": cash_mism,
        "n_pos": len(rec_pos) if isinstance(rec_pos, dict) else len(res["pos_s"]),
        "nav_end": nav[end_date],
        "twr_end": twr[end_date],
        "trade_only": trade_only,
        "implied_deposits_total": sum(res["implied_dep"].values()),
    }

    return {
        "days": days,
        "s0": s0,
        "start_date": start_date,
        "end_date": end_date,
        "stmt_end": stmt_end,
        "nav": nav,
        "dep": dep,
        "implied_dep": res["implied_dep"],
        "twr": twr,
        "units": units,
        "uprice": uprice,
        "snaps": res["snaps"],
        "accr_div": res["accr_div"],
        "accr_int": res["accr_int"],
        "margin_rates": margin_rates,
        "r_eff": r_eff,
        "recon": recon,
        "trade_only": trade_only,
        "is_cash_account": is_cash_account,
        "ev_by_day": dict(ev_by_day),
        "ca_by_day": dict(ca_by_day),
        "accr_div_by_day": dict(accr_div_by_day),
    }
