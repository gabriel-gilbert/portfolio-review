"""Currency-agnostic HTML template renderer and placeholder injector."""
import datetime as dt
import json
import os
import re
from html import escape as html_escape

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


# Both pages share this exact header button; the Home button goes next to it.
_THEME_BTN = (
    '<button class="theme-btn" id="themeToggle" title="Toggle light / dark theme" '
    'aria-label="Toggle theme">☾</button>'
)
_HOME_BTN = (
    '<button class="theme-btn" type="button" title="Back to the report home page" '
    'onclick="parent.postMessage(\'portfolio-review:home\', \'*\')" '
    'style="width:auto;padding:0 12px;gap:6px;font-size:13px;font-weight:600">⌂ Home</button>'
)


def add_home_button(page_html):
    """Put a Home button beside the theme toggle in a rendered page's header."""
    assert page_html.count(_THEME_BTN) == 1, "Theme toggle button not found exactly once in page header"
    return page_html.replace(
        _THEME_BTN,
        f'<div style="display:flex;gap:8px;flex-shrink:0">{_HOME_BTN}{_THEME_BTN}</div>',
    )


def render_report(page1_html, page2_html, ctx, state):
    """Combine the two rendered pages into one self-contained HTML file behind a home page."""
    with open(os.path.join(TEMPLATES_DIR, "report.html"), "r", encoding="utf-8") as f:
        tpl_txt = f.read()
    shell = fill_placeholders(tpl_txt, ctx, state)
    leftover = [
        tok for tok in re.findall(r"__[A-Z][A-Z0-9_]*__", shell)
        if tok not in ("__PAGE1_DOC__", "__PAGE2_DOC__")
    ]
    assert not leftover, f"Leftover template placeholder(s) in report.html: {leftover}"
    assert shell.count("__PAGE1_DOC__") == 1 and shell.count("__PAGE2_DOC__") == 1
    # Each page is stored escaped in an attribute and loaded into its own frame on demand.
    before, rest = shell.split("__PAGE1_DOC__")
    middle, after = rest.split("__PAGE2_DOC__")
    return (
        before
        + html_escape(add_home_button(page1_html), quote=True)
        + middle
        + html_escape(add_home_button(page2_html), quote=True)
        + after
    )
