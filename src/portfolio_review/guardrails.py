"""Universal Automated Accounting & Quality Guardrails (Pages 1 & 2)."""
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import tempfile

from portfolio_review.engine.decision import BKTS_5, BKTS_7


def check_js_syntax(html_txt, label):
    """Verify every embedded <script> block parses cleanly with `node --check` if node is installed."""
    node_bin = shutil.which("node")
    if not node_bin:
        return True, "node not found on PATH (skipped JS syntax check)"
    scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html_txt)
    if not scripts:
        return False, f"No <script> block found in {label}"
    for idx, sc in enumerate(scripts):
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(sc)
            tpath = tf.name
        try:
            r = subprocess.run([node_bin, "--check", tpath], capture_output=True, text=True)
            if r.returncode != 0:
                return False, f"JS syntax error in {label} script #{idx}: {r.stderr.strip()}"
        finally:
            try:
                os.unlink(tpath)
            except OSError:
                pass
    return True, "JS syntax valid"


def _scan_bad_formatting(obj, cur_symbol, src_name, failures):
    sym_esc = re.escape(cur_symbol)
    # Catch −€0, -$0, €+10, −0.0 (allowing −0.02 etc.)
    bad_re = re.compile(rf"[−-]{sym_esc}\s*0(?!\d|\.\d*[1-9])|[−-]0\.0(?!\d)")

    def walk(x):
        if isinstance(x, str):
            m = bad_re.search(x)
            if m:
                failures.append(f"Formatting lint failed in {src_name}: '{m.group(0)}' in {x!r}")
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)

    walk(obj)


def run_guardrails(state, decision_payload, deep_dive_payload, internals, rendered_htmls=None, info_md=None):
    """Run all universal mathematical, cross-page, and formatting checks.

    Returns (passed: bool, report_lines: list[str], failures: list[str]).
    """
    failures = []
    report = []
    rc = state["recon"]
    cur_sym = decision_payload["currency"]["symbol"]

    # Check 1: Broker & Cross-Page NAV Parity
    nav_i = round(rc["nav_end"])
    p2_nav = round(deep_dive_payload["series"][-1]["nav"])
    p1_nav = decision_payload["picks_vs_lev"]["nav"]
    if not (p2_nav == nav_i == p1_nav):
        failures.append(f"NAV mismatch across pages: replay={nav_i}, Page1={p1_nav}, Page2={p2_nav}")
    if not state["trade_only"] and rc.get("pos_mismatch"):
        failures.append(f"Ending position mismatch vs broker snapshot: {rc['pos_mismatch']}")
    if not state["trade_only"] and rc.get("cash_mismatch"):
        failures.append(f"Ending cash mismatch vs broker snapshot: {rc['cash_mismatch']}")
    if not state["trade_only"] and rc.get("nav_stmt") is not None and state["end_date"] == state["stmt_end"]:
        nav_diff = abs(rc["nav_model"] - rc["nav_stmt"])
        if nav_diff > 10.0:
            failures.append(f"Statement-end NAV diff {nav_diff:.2f} exceeds tolerance (model={rc['nav_model']:.2f} vs broker={rc['nav_stmt']:.2f})")
    report.append("NAV & broker snapshot reconciliation")

    # Check 2: Exact 0-unit integer conservation across all 4 counterfactuals
    for k in ("ndx", "spx", "rf", "cash"):
        cfk = decision_payload["cf"][k]
        sm = cfk["summary"]
        mv_b = sm["sum_moves_base"]
        if sm["open_eval_base"] + mv_b + sm["sum_ext_base"] != sm["final_eval_base"]:
            failures.append(f"Page 1 [{k}] hero conservation drift")
        wf_b = cfk["waterfall_base"]
        if sum(x["val"] for x in wf_b[:-1]) != wf_b[-1]["val"]:
            failures.append(f"Page 1 [{k}] waterfall sum drift")
        if cfk["by_symbol"]:
            if sum(r["tot_base"] for r in cfk["by_symbol"]) != sum(x["val"] for x in wf_b[1:6]):
                failures.append(f"Page 1 [{k}] per-symbol total != waterfall active stock/opt sum")
            for r in cfk["by_symbol"]:
                if sum(r[bk] for bk in BKTS_5) != r["tot_base"]:
                    failures.append(f"Page 1 [{k}] per-symbol row drift on {r['sym']}")
        if cfk["by_leverage"] and sum(lv["score_base"] for lv in cfk["by_leverage"]) != mv_b:
            failures.append(f"Page 1 [{k}] leverage-regime sum drift")
        if sm["phases"] and sum(p["score_base"] for p in sm["phases"]) != mv_b:
            failures.append(f"Page 1 [{k}] phase sum drift")
        if cfk["monthly"] and sum(m["score_base"] for m in cfk["monthly"]) != mv_b:
            failures.append(f"Page 1 [{k}] monthly sum drift")
        moves = [t for t in cfk["timeline"] if t["kind"] == "move"]
        if sum(t["score_base"] for t in moves) != mv_b:
            failures.append(f"Page 1 [{k}] daily ledger sum drift")
        for t in moves:
            if sum(t["split_base"][bk] for bk in BKTS_7) != t["score_base"]:
                failures.append(f"Page 1 [{k}] row split drift on {t['d']}")
            fx_chip_sum = sum(x["impact_base"] for x in t["trades"] if x["kind"] == "fx")
            if fx_chip_sum != t["split_base"]["fx"]:
                failures.append(f"Page 1 [{k}] FX chip sum {fx_chip_sum} != {t['split_base']['fx']} on {t['d']}")
    report.append("Zero-drift integer conservation (4 counterfactuals, waterfall, 2D ledger, FX chips)")

    # Check 3: Strict 0-unit counterfactual invariance for external buckets & margin-invariant days
    for fld in ("div_base", "borrow_base", "short_div_base", "int_trueup_base", "borrow_int_base"):
        vals = [decision_payload["cf"][k]["ext_breakdown"][fld] for k in ("ndx", "spx", "rf", "cash")]
        if max(vals) - min(vals) != 0:
            failures.append(f"Counterfactual invariance failed for {fld}: {vals}")
    inv_d = decision_payload.get("margin_invariant_from")
    if inv_d:
        for i, sd in enumerate(decision_payload["shared_days"]):
            if sd["kind"] == "move" and sd["d"] >= inv_d:
                sc_vals = {decision_payload["cf"][k]["timeline"][i]["score_base"] for k in ("ndx", "spx", "rf", "cash")}
                if len(sc_vals) != 1:
                    failures.append(f"Margin-invariant day {sd['d']} varied across counterfactuals: {sc_vals}")
    report.append("Counterfactual invariance (dividends, borrow, interest true-up, margin-only days)")

    # Check 4: Zero foreign-FX drift on parked positive cash
    if not internals.get("rf_zero_fx_drift_ok", True):
        failures.append("Zero foreign-FX drift check on parked positive cash failed")
    report.append("Zero foreign-FX drift on parked positive cash")

    # Check 5: Cross-page parity (Page 1 <-> Page 2) & Period P&L Conservation
    a3_div = round(deep_dive_payload["other"]["div"])
    for k in ("ndx", "spx", "rf", "cash"):
        p1_div = decision_payload["cf"][k]["ext_breakdown"]["div_base"]
        if abs(p1_div - a3_div) > 1:
            failures.append(f"Dividends mismatch P1[{k}]={p1_div} vs P2={a3_div}")
    p1_bor = abs(decision_payload["cf"]["ndx"]["ext_breakdown"]["borrow_base"])
    p2_bor = deep_dive_payload["costs"]["interest_detail"]["borrow"]
    if abs(p1_bor - p2_bor) > 1:
        failures.append(f"Borrow fee mismatch P1={p1_bor} vs P2={p2_bor}")
    if abs(abs(round(deep_dive_payload["other"]["interest"])) - round(deep_dive_payload["costs"]["interest"])) > 1:
        failures.append("Page 2 Sec 4 vs Sec 6 interest total mismatch")
    if sum(deep_dive_payload["costs"]["interest_detail"].values()) != round(deep_dive_payload["costs"]["interest"]):
        failures.append("Page 2 interest detail sub-line sum mismatch")

    p1_fees = abs(decision_payload["cf"]["ndx"]["ext_breakdown"]["fees_paid_base"])
    p2_fees = round(deep_dive_payload["costs"]["commissions"] + deep_dive_payload["costs"]["txfees"])
    if abs(p1_fees - p2_fees) > 2:
        failures.append(f"Paid fees mismatch P1={p1_fees} vs P2={p2_fees}")

    net_sales = [t for t in deep_dive_payload["trades"] if t["is_net_sale"]]
    for cf_k, kd_key in (("ndx", "kept_diff"), ("spx", "kept_diff_spx")):
        wf_sale = next(x["val"] for x in decision_payload["cf"][cf_k]["waterfall_base"] if x["label"] == "Stock sales")
        p2_tot = -sum(t[kd_key] for t in net_sales)
        if abs(p2_tot - wf_sale) > 1.5:
            failures.append(f"Post-sale counterfactual parity [{cf_k}]: P2={p2_tot:.2f} vs P1={wf_sale}")

    cm = deep_dive_payload["checks_meta"]
    if abs(cm["sec4_sum"] - cm["mod_ytd"]) > 0.25:
        failures.append(f"Page 2 Period P&L conservation drift: Sec4={cm['sec4_sum']:.2f} vs Model={cm['mod_ytd']:.2f}")
    if abs((cm["realized_period"] + cm["unrealized_period"]) - cm["sec4_stk_tot"]) > 0.25:
        failures.append(
            f"Page 2 Cost-Basis conservation drift: real+unr={cm['realized_period']+cm['unrealized_period']:.2f} vs Sec4={cm['sec4_stk_tot']:.2f}"
        )
    if cm["matched_p1_sale_keys"] != cm["expected_p1_sale_keys"]:
        failures.append(f"Sale key parity mismatch: matched {cm['matched_p1_sale_keys']} vs expected {cm['expected_p1_sale_keys']}")
    if cm["orphan_tx_tax"]:
        failures.append(f"Orphaned transaction tax rows: {cm['orphan_tx_tax']}")
    if cm["open_period_pos"] != cm["end_pos"]:
        failures.append(f"Cost-basis ending positions differ from replay: {cm['open_period_pos']} vs {cm['end_pos']}")
    report.append("Cross-page parity (Page 1 <-> Page 2) & cost-basis conservation")

    # Check 6: Carino Return Bridge exact additivity & weekday MDD
    br_n = deep_dive_payload["bridge"]
    br_s = deep_dive_payload["bridge_spx"]
    last_s = deep_dive_payload["series"][-1]
    if abs(br_n["nq"] + br_n["selection"] - last_s["pick"]) > 1e-3:
        failures.append("Carino Bridge (primary): bench + selection != 1x picks")
    if abs(last_s["pick"] + br_n["leverage"] + br_n["financing"] - last_s["act"]) > 1e-3:
        failures.append("Carino Bridge (primary): 1x picks + leverage + financing != actual")
    if abs(br_s["spx"] + br_s["selection"] - last_s["pick"]) > 1e-3:
        failures.append("Carino Bridge (broad): bench + selection != 1x picks")
    if abs(last_s["pick"] + br_s["leverage"] + br_s["financing"] - last_s["act"]) > 1e-3:
        failures.append("Carino Bridge (broad): 1x picks + leverage + financing != actual")
    for rk_name in ("actual", "pick", "nq", "spx"):
        rk = deep_dive_payload["risk"][rk_name]
        if dt.date.fromisoformat(rk["mdd_d"]).weekday() >= 5:
            failures.append(f"Weekend MDD date on {rk_name}: {rk['mdd_d']}")
    report.append("Carino Return Bridge additivity & weekday risk invariants")

    # Check 6b: Rolling volatility (Section 05) ties out to the Risk table
    vr = deep_dive_payload.get("vol_roll")
    if vr:
        ser_all = deep_dive_payload["series"]
        ser_wk = [p for p in ser_all if dt.date.fromisoformat(p["d"]).weekday() < 5]
        if len(ser_wk) < 2:
            ser_wk = ser_all
        if vr["d"] != [p["d"] for p in ser_wk]:
            failures.append("Rolling volatility dates are not aligned with the weekday return series")
        for k, rk_name in (("act", "actual"), ("pick", "pick"), ("nq", "nq"), ("spx", "spx")):
            if vr["full"][k] != deep_dive_payload["risk"][rk_name]["vol"]:
                failures.append(
                    f"Rolling volatility full-period [{k}]={vr['full'][k]} != Risk table Ann. Vol {deep_dive_payload['risk'][rk_name]['vol']}"
                )
            for w in vr["windows"]:
                col = vr[f"w{w}"][k]
                if len(col) != len(vr["d"]):
                    failures.append(f"Rolling volatility [{k}, {w}d] length {len(col)} != {len(vr['d'])} dates")
                if any(v is not None for v in col[:w]):
                    failures.append(f"Rolling volatility [{k}, {w}d] has values inside the warm-up window")
                if any(v is not None and v < 0 for v in col):
                    failures.append(f"Rolling volatility [{k}, {w}d] has a negative value")
        report.append("Rolling volatility: full period = Risk table Ann. Vol, aligned dates & warm-up")

    # Check 7: Option audit uniqueness & formatting/placeholder lint
    opt_rows = decision_payload["opt_timing"]["rows"]
    opt_keys = [(r["d"], r["label"], r["kind"]) for r in opt_rows]
    if len(opt_keys) != len(set(opt_keys)):
        failures.append("Duplicate rows in option exit-timing audit")
    if any(r["vs_expiry_base"] != 0 for r in opt_rows if r["kind"] == "opt_expire"):
        failures.append("Nonzero vs-expiry delta on an expired option")

    _scan_bad_formatting(decision_payload, cur_sym, "Page 1 JSON", failures)
    _scan_bad_formatting(deep_dive_payload, cur_sym, "Page 2 JSON", failures)
    if info_md:
        _scan_bad_formatting(info_md, cur_sym, "0_info.md", failures)
    for s_row in deep_dive_payload["stocks"]:
        if not str(s_row[4]).strip():
            failures.append(f"Blank display name for symbol {s_row[0]} on Page 2")
    report.append("Option audit uniqueness & zero-sign formatting lint")

    # Check 8: HTML placeholder lint, JSON validity & JS syntax
    if rendered_htmls:
        for fname, h_txt in rendered_htmls.items():
            leftover = re.findall(r"__[A-Z][A-Z0-9_]*__", h_txt)
            # Ignore internal sentinel keys inside embedded JSON like __BENCH_NDX__
            real_leftover = [tok for tok in leftover if not tok.startswith("__BENCH_")]
            if real_leftover:
                failures.append(f"Leftover template placeholder(s) in {fname}: {real_leftover}")
            ok_js, js_msg = check_js_syntax(h_txt, fname)
            if not ok_js:
                failures.append(js_msg)
        report.append("Rendered HTML placeholders & embedded JavaScript syntax")

    return len(failures) == 0, report, failures
