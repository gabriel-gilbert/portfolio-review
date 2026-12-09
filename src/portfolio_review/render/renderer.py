"""Currency-agnostic HTML template renderer and placeholder injector."""
import datetime as dt
import json
import os
import re

from portfolio_review.market.currency import fmt_money, fmt_pct

TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")


def _lab(d):
    if isinstance(d, str):
        d = dt.date.fromisoformat(d)
    return f"{d.strftime('%b')} {d.day}"


def rnd(x):
    """Compact float rounding before embedding JSON in HTML."""
    if isinstance(x, float):
        if x == 0.0:
            return 0.0
        return float(f"{x:.7g}") if abs(x) < 1.0 else round(x, 5)
    if isinstance(x, list):
        return [rnd(v) for v in x]
    if isinstance(x, dict):
        return {k: rnd(v) for k, v in x.items()}
    return x


def fill_placeholders(html, ctx, state, extra=None):
    """Fill shared date, reconciliation, and currency-agnostic report placeholders."""
    cur_spec = ctx["cur_spec"]
    rc = state["recon"]
    s0 = state["s0"]
    end_d = state["end_date"]
    send_d = state["stmt_end"]

    asof = f"<b>{end_d.strftime('%a')} {_lab(end_d)}, {end_d.year}</b>"
    if state["trade_only"]:
        recon_txt = (
            f"Trade-only mode: reconstructed NAV on {_lab(end_d)} is "
            f"{fmt_money(rc['nav_end'], cur_spec, signed=False)} "
            f"(implied external funding {fmt_money(rc['implied_deposits_total'], cur_spec, signed=False)}; "
            f"cash balances &amp; margin interest not exported)."
        )
    elif rc.get("nav_stmt") is not None:
        recon_txt = (
            f"Reconstructed net assets on {_lab(send_d)}: "
            f"{fmt_money(rc['nav_model'], cur_spec, signed=False)} vs. "
            f"{fmt_money(rc['nav_stmt'], cur_spec, signed=False)} in statement"
        )
        if end_d > send_d:
            recon_txt += f"; on {_lab(end_d)}: {fmt_money(rc['nav_end'], cur_spec, signed=False)} at close"
        recon_txt += "."
    else:
        recon_txt = (
            f"Reconstructed net assets on {_lab(end_d)}: "
            f"{fmt_money(rc['nav_end'], cur_spec, signed=False)} "
            f"({rc['n_pos']} open position{'s' if rc['n_pos'] != 1 else ''})."
        )

    replacements = {
        "__ASOF__": asof,
        "__RECON__": recon_txt,
        "__START__": _lab(s0),
        "__START_FULL__": f"{_lab(s0)}, {s0.year}",
        "__END__": _lab(end_d),
        "__END_LONG__": f"{end_d.strftime('%a')} {_lab(end_d)}, {end_d.year}",
        "__STMT_END__": _lab(send_d),
        "__TWRM__": fmt_pct(rc["twr_model"]),
        "__TWRI__": fmt_pct(rc["twr_stmt"]) if rc.get("twr_stmt") is not None else "–",
    }
    if extra:
        replacements.update(extra)

    out = html
    for k, v in replacements.items():
        out = out.replace(k, str(v))
    return out


def render_page(template_name, payload, ctx, state, extra_placeholders=None):
    """Render an HTML template with validated compact JSON payload and placeholders."""
    tpl_path = os.path.join(TEMPLATES_DIR, template_name)
    with open(tpl_path, "r", encoding="utf-8") as f:
        tpl_txt = f.read()

    clean_payload = rnd(payload)
    raw_json = json.dumps(clean_payload, default=str)
    json.loads(raw_json)  # Assert valid JSON

    html = tpl_txt.replace("__DATA__", raw_json)
    html = fill_placeholders(html, ctx, state, extra=extra_placeholders)
    leftover = [
        tok for tok in re.findall(r"__[A-Z][A-Z0-9_]*__", html)
        if not tok.startswith("__BENCH_")
    ]
    assert not leftover, f"Leftover template placeholder(s) in {template_name}: {leftover}"
    return html
