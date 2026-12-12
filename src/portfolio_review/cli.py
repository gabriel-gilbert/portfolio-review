"""Command-line interface for Portfolio Review (`python -m portfolio_review`)."""
import argparse
import datetime as dt
import json
import os
import sys

from portfolio_review.adapters import detect_adapter, get_adapter
from portfolio_review.adapters.generic_csv import load_overlay_events
from portfolio_review.engine.decision import compute_decision_analysis, export_decision_csv
from portfolio_review.engine.deep_dive import compute_deep_dive
from portfolio_review.engine.replay import build_market_context, run_replay
from portfolio_review.guardrails import run_guardrails
from portfolio_review.market.currency import fmt_money, fmt_pct, fmt_pts
from portfolio_review.market.fetch import CompositePriceProvider, LocalPriceProvider, YahooProvider
from portfolio_review.market.resolver import SymbolRegistry
from portfolio_review.render.renderer import render_page, render_report
from portfolio_review.schema import merge_overlay_events, normalize_ledger, validate_ledger


def _lab(d):
    if isinstance(d, str):
        d = dt.date.fromisoformat(d)
    return f"{d.strftime('%b')} {d.day}"


# KeyError messages raised when market prices or FX rates are missing (benchmarks, pricer, currency).
_MISSING_DATA_PREFIXES = (
    "Missing price data",
    "Missing USD price data",
    "Missing FX rate",
    "No Yahoo prices",
    "No positive broker marks",
)


def missing_market_data_message(ex, fetch_errors):
    """Readable explanation for a build stopped by missing market data, or None if `ex` is unrelated."""
    what = str(ex.args[0]) if ex.args else str(ex)
    if not what.startswith(_MISSING_DATA_PREFIXES):
        return None
    lines = [f"ERROR: build stopped, market data is missing. {what}"]
    if fetch_errors:
        lines.append(f"Yahoo Finance downloads failed for {len(fetch_errors)} ticker(s):")
        for t, err in sorted(fetch_errors.items())[:5]:
            lines.append(f"  {t}: {err}")
        if len(fetch_errors) > 5:
            lines.append(f"  ... and {len(fetch_errors) - 5} more")
    if any("CERTIFICATE_VERIFY_FAILED" in e or "certificate verify failed" in e for e in fetch_errors.values()):
        lines += [
            "Python could not verify Yahoo Finance's TLS certificate: its list of trusted certificates is missing.",
            "How to fix (any one of):",
            '  - python.org Python on macOS: run "Install Certificates.command" in /Applications/Python 3.x/',
            "  - point Python at the system list:  SSL_CERT_FILE=/etc/ssl/cert.pem python3 -m portfolio_review build ...",
            "  - run offline with your own prices:  --prices <file.csv|json> --skip-fetch",
        ]
    else:
        lines += [
            "How to fix: check your internet connection and ticker symbols (workspace/symbols.json),",
            "or run offline with your own prices:  --prices <file.csv|json> --skip-fetch",
        ]
    return "\n".join(lines)


def _build_info_md(ctx, state, decision_payload, deep_dive_payload, out_files):
    cur_spec = ctx["cur_spec"]
    pricer = ctx["pricer"]
    rc = state["recon"]
    s0 = state["s0"]
    end_d = state["end_date"]
    send_d = state["stmt_end"]
    now = dt.datetime.now().astimezone()

    last_s = deep_dive_payload["series"][-1]
    br = deep_dive_payload["bridge"]
    ds = decision_payload["summary"]
    b_ndx = decision_payload["benchmarks"]["ndx"]
    b_rf = decision_payload["benchmarks"]["rf"]

    def fm(x, signed=True):
        return fmt_money(x, cur_spec, signed=signed)

    if state["trade_only"]:
        recon_line = (
            f"Trade-only mode: rebuilt NAV {fm(rc['nav_end'], False)} "
            f"(implied external funding {fm(rc['implied_deposits_total'], False)}; cash balances & margin interest not exported)"
        )
    elif rc.get("nav_stmt") is not None:
        pos_s = "all match" if not rc["pos_mismatch"] else f"MISMATCH {rc['pos_mismatch']}"
        cash_s = "all match" if not rc["cash_mismatch"] else f"MISMATCH {rc['cash_mismatch']}"
        recon_line = (
            f"NAV {fm(rc['nav_model'], False)} rebuilt vs {fm(rc['nav_stmt'], False)} statement "
            f"(on {send_d.isoformat()}) · positions {pos_s} · cash {cash_s}"
        )
    else:
        recon_line = f"Rebuilt NAV {fm(rc['nav_end'], False)} across {rc['n_pos']} open positions"

    notes = []
    if decision_payload.get("has_options"):
        notes.append(
            "- **Option valuations between trades:** Yahoo Finance does not provide historical option chains. "
            "Daily option marks between broker trade dates are Black-Scholes estimates calibrated to the nearest broker trade mark's implied volatility."
        )
    if pricer.interpolated_symbols:
        notes.append(
            f"- **Mark-interpolated symbols (missing/early market history):** {', '.join(sorted(pricer.interpolated_symbols))}"
        )
    if pricer.proxy_symbols:
        pairs = ", ".join(f"{k} -> {v}" for k, v in sorted(pricer.proxy_symbols.items()))
        notes.append(f"- **Proxy-priced symbols:** {pairs}")
    if pricer.currency_warnings:
        for w in pricer.currency_warnings:
            notes.append(f"- **Currency warning:** {w}")
    if b_rf.get("mode") == "policy_rate":
        rf_pct = float(b_rf.get("rate", deep_dive_payload["meta"].get("rf_ann", 0.03))) * 100.0
        notes.append(
            f"- **Risk-free benchmark (static policy-rate fallback):** Using a constant **{rf_pct:.2f}%/yr** fallback for {cur_spec['code']} "
            "(built-in live overnight/T-Bill ETF presets cover USD, EUR, GBP, CAD, AUD, and HKD). "
            "For multi-year historical precision in other currencies, override `benchmarks.rf` in `workspace/config.json` with a local money-market ETF ticker or period policy rate."
        )
    if state["trade_only"]:
        notes.append(
            "- **Trade-only fidelity:** Deposits/cash balances were not present in the broker export, so implied funding flows were reconstructed from trade outflows and margin interest was disabled."
        )
    overlays = ctx["ledger"]["meta"].get("overlays") or []
    if overlays:
        ov_str = "; ".join(f"{os.path.basename(o.get('file', 'overlay'))} ({o.get('n', 0)} events)" for o in overlays)
        notes.append(f"- **Post-statement overlay events merged:** {ov_str}")

    uncl = ctx["registry"].unclassified_symbols(
        [s[0] for s in deep_dive_payload["stocks"]], opt_specs=ctx["opt_specs"]
    )
    if uncl:
        notes.append(
            f"- **Unclassified symbols (add to `workspace/symbols.json` for richer theme/location charts):** {', '.join(uncl)}"
        )

    notes_block = "\n## Methodology & Data Notes\n" + "\n".join(notes) + "\n" if notes else ""
    files_block = "\n".join(f"- `{f}`" for f in out_files)

    return (
        f"# Portfolio Review — {now.strftime('%a')} {_lab(now.date())}, {now.year} {now.strftime('%H:%M %Z')}\n\n"
        f"| | |\n|---|---|\n"
        f"| Analysis period | **{_lab(s0)}, {s0.year} → {_lab(end_d)}, {end_d.year}** |\n"
        f"| Base currency | **{cur_spec['code']} ({cur_spec['symbol']})** |\n"
        f"| Primary benchmark | **{b_ndx['name']}** (`{b_ndx['ticker_label']}`) |\n"
        f"| Risk-free benchmark | **{b_rf['name']}** (`{b_rf['ticker_label']}`) |\n"
        f"| Cost basis method | **{deep_dive_payload['meta']['cost_basis_method']}** |\n"
        f"| Statement reconciliation | {recon_line} |\n\n"
        f"## Headline Numbers\n"
        f"- Ending net assets ({end_d.isoformat()}): **{fm(last_s['nav'], False)}** · time-weighted return since {_lab(s0)}: **{fmt_pct(last_s['act'])}** · {b_ndx['name']} same period: **{fmt_pct(last_s['nq'])}**\n"
        f"- Same cashflows in 1× {b_ndx['name']}: **{fm(last_s['bench'], False)}** (gap **{fm(last_s['nav'] - last_s['bench'])}**)\n"
        f"- Return Bridge: {b_ndx['name']} {fmt_pct(br['nq'])} + selection {fmt_pts(br['selection'] * 100)} % pts + leverage {fmt_pts(br['leverage'] * 100)} % pts + financing {fmt_pts(br['financing'] * 100)} % pts = **{fmt_pct(br['actual'])}** (1× picks: {fmt_pct(last_s['pick'])})\n"
        f"- Decision Analysis (Portfolio-Freeze vs. 1× {b_ndx['name']}): active decisions **{fm(ds['sum_moves_base'])}** · efficiency **{ds['decision_eff_base'] * 100:.1f}% ({cur_spec['code']}) / {ds['decision_eff_pts'] * 100:.1f}% (% pts)** across **{ds['n_moves']}** active days\n"
        f"{notes_block}\n"
        f"## Generated Files\n{files_block}\n\n"
        f"---\n"
        f"*Retrospective educational analytics only — not financial, investment, or tax advice.*\n"
    )


def cmd_import(args):
    stmt_path = os.path.abspath(args.statement)
    if not os.path.exists(stmt_path):
        print(f"ERROR: statement file not found: {stmt_path}", file=sys.stderr)
        return 1

    if args.adapter == "auto":
        adapter = detect_adapter(stmt_path)
        if adapter is None:
            print(
                f"ERROR: could not auto-detect a built-in broker format for {stmt_path}.\n"
                "Supported built-in formats: IBKR Flex XML, IBKR Activity Statement CSV (EN/FR), Generic 10-column CSV.\n"
                "For other brokers, ask your AI agent to generate a local converter script outputting workspace/ledger.json.",
                file=sys.stderr,
            )
            return 1
    else:
        adapter = get_adapter(args.adapter)

    print(f"Importing {os.path.basename(stmt_path)} via '{adapter.name}' adapter...")
    ledger = adapter.parse(stmt_path, base_currency=args.base_currency)

    for ov_path in args.overlay or []:
        ov_events, ov_info = load_overlay_events(os.path.abspath(ov_path), base_currency=ledger["meta"]["base_currency"])
        ledger, added, ignored = merge_overlay_events(ledger, ov_events, overlay_info=ov_info)
        print(f"  Overlay {os.path.basename(ov_path)}: {added} post-statement event(s) added, {ignored} skipped (<= statement end)")

    out_path = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(ledger, f, indent=2)

    errs, warns, summ = validate_ledger(ledger)
    print(f"Wrote {out_path} ({summ.get('n_events', 0)} events, base={ledger['meta']['base_currency']}, mode={ledger['meta']['fidelity_mode']})")
    for w in warns:
        print(f"  WARN: {w}")
    if errs:
        for e in errs:
            print(f"  ERROR: {e}", file=sys.stderr)
        return 1
    print("Validation: PASS (0 errors)")
    return 0


def cmd_validate(args):
    ledger_path = os.path.abspath(args.ledger)
    if not os.path.exists(ledger_path):
        print(f"ERROR: ledger file not found: {ledger_path}", file=sys.stderr)
        return 1
    with open(ledger_path, "r", encoding="utf-8") as f:
        ledger = normalize_ledger(json.load(f))
    errs, warns, summ = validate_ledger(ledger)
    print(f"Validated {ledger_path}: {summ}")
    for w in warns:
        print(f"  WARN: {w}")
    if errs:
        for e in errs:
            print(f"  ERROR: {e}", file=sys.stderr)
        return 1
    print("Validation: PASS (0 errors)")
    return 0


def cmd_build(args):
    ledger_path = os.path.abspath(args.ledger)
    if not os.path.exists(ledger_path):
        print(f"ERROR: ledger file not found: {ledger_path}", file=sys.stderr)
        return 1
    with open(ledger_path, "r", encoding="utf-8") as f:
        ledger = normalize_ledger(json.load(f))

    errs, warns, _ = validate_ledger(ledger)
    for w in warns:
        print(f"  WARN: {w}")
    if errs:
        for e in errs:
            print(f"  ERROR: {e}", file=sys.stderr)
        return 1

    cfg = {}
    if args.config and os.path.exists(args.config):
        with open(args.config, "r", encoding="utf-8") as f:
            cfg = json.load(f)

    symbols_path = args.symbols if (args.symbols and os.path.exists(args.symbols)) else None
    registry = SymbolRegistry.from_file(
        symbols_path,
        descriptions=ledger.get("symbol_descriptions"),
        renames=ledger["meta"].get("renames"),
    )
    if cfg.get("symbols"):
        for sym, rec in cfg["symbols"].items():
            registry.entries.setdefault(sym, {}).update(rec)

    # Select swappable PriceProvider
    cache_path = os.path.abspath(args.cache) if args.cache else None
    extra_splits = cfg.get("splits_override")
    if args.prices:
        local_prov = LocalPriceProvider(os.path.abspath(args.prices), splits_override=extra_splits)
        if args.skip_fetch:
            provider = local_prov
        else:
            provider = CompositePriceProvider(local_prov, YahooProvider(cache_path=cache_path))
    elif args.skip_fetch and cache_path and os.path.exists(cache_path):
        provider = LocalPriceProvider(cache_path, splits_override=extra_splits)
    else:
        provider = YahooProvider(cache_path=cache_path)

    try:
        ctx = build_market_context(
            ledger=ledger,
            provider=provider,
            registry=registry,
            end_date=args.end or cfg.get("end_date"),
            benchmark_overrides=cfg.get("benchmarks"),
            use_adjclose=cfg.get("use_adjclose", True),
            extra_splits=extra_splits,
            active_day_thresh=cfg.get("active_day_thresh"),
        )

        state = run_replay(
            ctx,
            s0_override=args.start or cfg.get("s0"),
            rate_override=cfg.get("margin_rates"),
        )
    except KeyError as ex:
        msg = missing_market_data_message(ex, getattr(provider, "last_errors", None) or {})
        if msg is None:
            raise  # not a missing-data error: keep the full traceback
        print(msg, file=sys.stderr)
        return 1

    da_payload, internals = compute_decision_analysis(
        ctx, state, phases_override=cfg.get("phases")
    )
    cb_method = args.cost_basis or cfg.get("cost_basis_method") or ledger["meta"].get("cost_basis_method") or "WAC"
    dd_payload = compute_deep_dive(ctx, state, da_payload, cost_basis_method=cb_method)

    # Output folder
    end_iso = state["end_date"].isoformat()
    out_dir = os.path.abspath(args.out or os.path.join("workspace", "reports", f"analysis_{end_iso}"))
    os.makedirs(out_dir, exist_ok=True)

    # Render Pages 1 & 2 (omit internal sale_b1 / checks_meta from embedded HTML JSON)
    da_html_payload = {k: v for k, v in da_payload.items() if k != "sale_b1"}
    dd_html_payload = {k: v for k, v in dd_payload.items() if k != "checks_meta"}
    html_p1 = render_page(
        "decision.html",
        da_html_payload,
        ctx,
        state,
        extra_placeholders={"__MARGIN_INV_DATE__": da_payload["margin_invariant_label"]},
    )
    html_p2 = render_page("deep_dive.html", dd_html_payload, ctx, state)
    # One HTML file: a home page that opens Page 1 or Page 2, each with a Home button
    html_report = render_report(html_p1, html_p2, ctx, state)

    out_files = [
        "0_info.md",
        "portfolio_review.html",
        "decision_ledger.csv",
    ]
    info_md = _build_info_md(ctx, state, da_payload, dd_payload, out_files)

    # Run automated accounting & JS verification checks BEFORE reporting success
    ok, checks_rep, failures = run_guardrails(
        state=state,
        decision_payload=da_payload,
        deep_dive_payload=dd_payload,
        internals=internals,
        rendered_htmls={
            "Page 1 (decision analysis)": html_p1,
            "Page 2 (deep dive)": html_p2,
            "portfolio_review.html": html_report,
        },
        info_md=info_md,
    )

    with open(os.path.join(out_dir, "0_info.md"), "w", encoding="utf-8") as f:
        f.write(info_md)
    with open(os.path.join(out_dir, "portfolio_review.html"), "w", encoding="utf-8") as f:
        f.write(html_report)
    # Earlier versions wrote the two pages as separate files; remove them so one report remains
    for old_page in ("1_decision_analysis.html", "2_deep_dive.html"):
        old_path = os.path.join(out_dir, old_page)
        if os.path.isfile(old_path):
            os.remove(old_path)
    export_decision_csv(da_payload, os.path.join(out_dir, "decision_ledger.csv"))

    if args.save_json:
        with open(os.path.join(out_dir, "decision_analysis.json"), "w", encoding="utf-8") as f:
            json.dump(da_payload, f, default=str)
        with open(os.path.join(out_dir, "deep_dive.json"), "w", encoding="utf-8") as f:
            json.dump(dd_payload, f, default=str)

    uncl = registry.unclassified_symbols([s[0] for s in dd_payload["stocks"]], opt_specs=ctx["opt_specs"])
    if uncl:
        print(f"NOTE: {len(uncl)} unclassified symbol(s): {', '.join(uncl)}")

    if not ok:
        print("AUTOMATED ACCOUNTING CHECKS FAILED:", file=sys.stderr)
        for fl in failures:
            print(f"  FAIL: {fl}", file=sys.stderr)
        return 1

    print(f"ALL {len(checks_rep)} AUTOMATED ACCOUNTING CHECKS PASSED:")
    for line in checks_rep:
        print(f"  [PASS] {line}")
    print(f"Reports written to: {out_dir}")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(
        prog="portfolio-review",
        description="Local counterfactual portfolio decision analysis & return bridge.",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    p_imp = sub.add_parser("import", help="Import a broker export into canonical workspace/ledger.json")
    p_imp.add_argument("statement", help="Path to broker statement (IBKR Flex XML, IBKR CSV, or Generic CSV)")
    p_imp.add_argument("--adapter", default="auto", choices=["auto", "ibkr_flex", "ibkr_csv", "generic_csv"])
    p_imp.add_argument("--base-currency", help="Override ISO-4217 base currency (e.g. USD, EUR, GBP)")
    p_imp.add_argument("--overlay", action="append", help="Optional post-statement manual trades file (CSV or JSON)")
    p_imp.add_argument("--out", default="workspace/ledger.json", help="Output ledger JSON path")
    p_imp.set_defaults(func=cmd_import)

    p_val = sub.add_parser("validate", help="Validate a canonical ledger.json file")
    p_val.add_argument("ledger", nargs="?", default="workspace/ledger.json", help="Path to ledger.json")
    p_val.set_defaults(func=cmd_validate)

    p_bld = sub.add_parser("build", help="Build the interactive HTML report (Pages 1 & 2 behind a home page), CSV ledger, and 0_info.md")
    p_bld.add_argument("--ledger", default="workspace/ledger.json", help="Path to canonical ledger.json")
    p_bld.add_argument("--symbols", default="workspace/symbols.json", help="Path to optional symbols.json")
    p_bld.add_argument("--prices", help="Optional local CSV or JSON price file (swappable price fallback)")
    p_bld.add_argument("--cache", default="workspace/price_cache.json", help="Local market price cache path")
    p_bld.add_argument("--out", help="Output report directory (default: workspace/reports/analysis_<end>)")
    p_bld.add_argument("--start", help="Override analysis start date S0 (YYYY-MM-DD)")
    p_bld.add_argument("--end", help="Override analysis end date (YYYY-MM-DD)")
    p_bld.add_argument("--cost-basis", choices=["wac", "fifo", "WAC", "FIFO"], help="Closed-trade cost basis method")
    p_bld.add_argument("--config", help="Optional JSON configuration overrides (benchmarks, rates, phases)")
    p_bld.add_argument("--skip-fetch", action="store_true", help="Use cached/local prices without hitting Yahoo Finance")
    p_bld.add_argument("--save-json", action="store_true", help="Also write raw JSON outputs alongside HTML")
    p_bld.set_defaults(func=cmd_build)

    return ap


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
