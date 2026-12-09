"""Generalized Interactive Brokers Activity Statement CSV adapter (English & French i18n)."""
from collections import defaultdict
import csv
import datetime as dt
import re

from portfolio_review.adapters.base import BrokerAdapter, shift_trading_date
from portfolio_review.schema import normalize_ledger, parse_option_symbol

_MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "janvier": 1, "février": 2, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
    "juillet": 7, "août": 8, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11, "décembre": 12, "decembre": 12,
}

# Section name aliases (English + French) -> canonical key
_SECTION_ALIASES = {
    "statement": "statement",
    "account information": "account_info",
    "informations du compte": "account_info",
    "informations sur le compte": "account_info",
    "net asset value": "nav",
    "actif net": "nav",
    "change in nav": "change_in_nav",
    "changements de l'actif net": "change_in_nav",
    "mark-to-market performance summary": "mtm",
    "synthèse de la performance évaluée au prix du marché": "mtm",
    "cash report": "cash_report",
    "rapport de trésorerie": "cash_report",
    "open positions": "open_positions",
    "positions ouvertes": "open_positions",
    "forex balances": "forex_balances",
    "soldes forex": "forex_balances",
    "trades": "trades",
    "transactions": "trades",
    "transaction fees": "tx_fees",
    "frais de transaction": "tx_fees",
    "deposits & withdrawals": "deposits",
    "dépôts et retraits": "deposits",
    "fees": "fees",
    "frais": "fees",
    "dividends": "dividends",
    "dividendes": "dividends",
    "withholding tax": "wht",
    "retenues d'impôts": "wht",
    "interest": "interest",
    "intérêt": "interest",
    "interest accruals": "interest_accruals",
    "intérêts cumulés": "interest_accruals",
    "change in dividend accruals": "div_accruals",
    "variation des dividendes accumulés": "div_accruals",
    "financial instrument information": "fii",
    "informations instrument financier": "fii",
    "corporate actions": "corp_actions",
    "opérations sur titres": "corp_actions",
}


def _num(s):
    s = (s or "").replace(",", "").strip()
    return float(s) if s not in ("", "--", "-") else 0.0


def _parse_period_date(s):
    s = s.strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return dt.date.fromisoformat(s)
    mo, rest = s.split(" ", 1)
    day, yr = [x.strip() for x in rest.split(",")]
    return dt.date(int(yr), _MONTH_MAP[mo.lower()], int(day))


def _is_stock_cat(cat):
    cl = (cat or "").strip().lower()
    return cl in ("stocks", "actions", "equity and index stocks")


def _is_option_cat(cat):
    cl = (cat or "").strip().lower()
    return cl.startswith("options") or cl.startswith("equity and index options")


def _is_forex_cat(cat):
    return (cat or "").strip().lower() == "forex"


def _extract_symbol_from_desc(desc):
    m = re.search(r"([A-Za-z0-9._-]+)\([A-Z0-9]{12}\)", desc or "")
    if m:
        return m.group(1)
    m = re.search(r"^([A-Za-z0-9._-]+)\s*\(", (desc or "").strip())
    return m.group(1) if m else None


def _classify_ibkr_cashflow(section_key, desc, amount):
    """Map IBKR EN/FR cashflow section + description into strict language-independent category."""
    dl = (desc or "").lower()
    if section_key == "fees":
        return "other_fee"
    if "borrow" in dl or "emprunt" in dl or "stock yield" in dl and amount < 0:
        return "borrow_fee"
    if ("payment in lieu" in dl or "compensation tenant lieu" in dl) and amount < 0:
        return "short_div"
    if section_key == "interest":
        if "debit" in dl or "débiteur" in dl or "debiteur" in dl:
            return "interest_debit"
        if "credit" in dl or "créditeur" in dl or "crediteur" in dl:
            return "interest_credit"
        return "interest_debit" if amount < 0 else "interest_credit"
    if section_key == "wht":
        if "interest" in dl or "intérêt" in dl or "interet" in dl:
            return "interest_wht"
        return "wht"
    if section_key == "dividends":
        return "dividend"
    return "other_fee"


def _read_normalized_rows(path):
    """Read IBKR CSV and strip optional consolidated 'Account'/'Compte' column so layout is uniform."""
    out = []
    drop = {}
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        for r in csv.reader(f):
            if not r:
                continue
            if len(r) > 1 and r[1] == "Header":
                idx = None
                for col_name in ("Compte", "Account"):
                    if col_name in r[2:]:
                        idx = r.index(col_name, 2)
                        break
                drop[r[0]] = idx
            j = drop.get(r[0]) if len(r) > 1 else None
            if j is not None and j < len(r):
                r = r[:j] + r[j + 1:]
            out.append(r)
    return out


class IBKRCSVAdapter(BrokerAdapter):
    """Interactive Brokers Activity Statement CSV parser supporting English & French exports."""

    name = "ibkr_csv"

    def can_parse(self, path):
        if not str(path).lower().endswith(".csv"):
            return False
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as f:
                head = [next(f, "") for _ in range(15)]
            joined = "\n".join(head)
            return "Statement,Header" in joined or "Interactive Brokers" in joined
        except Exception:
            return False

    def parse(self, path, base_currency=None):
        rows = _read_normalized_rows(path)

        # Pass 1: Financial Instrument Information (aliases/renames, ISIN, exchange, multiplier, descriptions)
        renames = {}
        fii_meta = {}
        descriptions = {}
        detected_base = None
        detected_acct_type = "margin"
        fii_cols = {}

        for r in rows:
            if len(r) < 3:
                continue
            sec = _SECTION_ALIASES.get(r[0].strip().lower())
            if sec == "account_info" and r[1] == "Data" and len(r) >= 4:
                fld = r[2].strip().lower()
                val = r[3].strip()
                if fld in ("base currency", "devise de base") and len(val) == 3:
                    detected_base = val.upper()
                elif fld in ("account type", "type de compte"):
                    if "cash" in val.lower() or "comptant" in val.lower():
                        detected_acct_type = "cash"
                    elif "margin" in val.lower() or "marge" in val.lower():
                        detected_acct_type = "margin"
            elif sec == "fii" and r[1] == "Header":
                fii_cols = {c.strip().lower(): i for i, c in enumerate(r)}
            elif sec == "fii" and r[1] == "Data" and len(r) >= 5:
                cat = r[2]
                sym_i = fii_cols.get("symbole", fii_cols.get("symbol", 3))
                desc_i = fii_cols.get("description", 4)
                isin_i = fii_cols.get("id titre", fii_cols.get("security id"))
                exch_i = fii_cols.get("liste des bourses", fii_cols.get("listing exch"))
                mult_i = fii_cols.get("multiplicateur", fii_cols.get("multiplier"))
                sym_field = r[sym_i].strip() if sym_i < len(r) else r[3].strip()
                desc_val = r[desc_i].strip() if desc_i < len(r) else ""
                isin = r[isin_i].strip() if (isin_i is not None and isin_i < len(r)) else ""
                exch = r[exch_i].strip() if (exch_i is not None and exch_i < len(r)) else ""
                mult_raw = r[mult_i].strip() if (mult_i is not None and mult_i < len(r)) else ""
                try:
                    mult = _num(mult_raw) if mult_raw else (100.0 if _is_option_cat(cat) else 1.0)
                except ValueError:
                    mult = 100.0 if _is_option_cat(cat) else 1.0
                if mult <= 0:
                    mult = 100.0 if _is_option_cat(cat) else 1.0
                parts = [p.strip() for p in sym_field.split(",") if p.strip()]
                canonical = parts[-1] if parts else sym_field
                for p in parts:
                    if p != canonical:
                        renames[p] = canonical
                    descriptions[p] = desc_val
                    fii_meta[p] = {"isin": isin, "exchange": exch, "multiplier": mult, "desc": desc_val}
                descriptions[canonical] = desc_val
                fii_meta[canonical] = {"isin": isin, "exchange": exch, "multiplier": mult, "desc": desc_val}

        def norm_sym(s):
            s = (s or "").strip()
            return renames.get(s, s)

        # Pass 2: Extract period, base currency fallback from Forex Balances, cash report, open positions, NAV
        start_date = None
        end_date = None
        opening_pos_raw = {}
        opening_cash = {}
        pos_cur = {}
        open_pos_meta = {}
        rt_comm = {}
        rt_ft = {}
        tx_comm = defaultdict(float)
        accr_div_events = []

        rec_positions = {}
        rec_cash = {}
        rec_fx_close = {}
        rec_accr_int_by_cur = {}
        rec_nav_total = None
        rec_accr_int = 0.0
        rec_accr_div = 0.0
        rec_twr = None
        stmt_totals = {}
        ibkr_mtm_rows = []
        twr_next = False

        events = []
        stk_marks = defaultdict(dict)
        opt_marks = defaultdict(dict)
        corp_actions = []

        for r in rows:
            if len(r) < 3:
                continue
            sec = _SECTION_ALIASES.get(r[0].strip().lower())
            if sec == "forex_balances" and r[1] == "Data" and len(r) > 8 and len(r[3].strip()) == 3:
                if not detected_base:
                    detected_base = r[3].strip().upper()
                break

        base_cur = (base_currency or detected_base or "USD").upper()

        for r in rows:
            if len(r) < 3:
                continue
            sec = _SECTION_ALIASES.get(r[0].strip().lower())

            if sec == "statement" and r[1] == "Data" and r[2].strip().lower() in ("period", "période"):
                p_parts = r[3].split(" - ")
                if len(p_parts) == 2:
                    start_date = _parse_period_date(p_parts[0]).isoformat()
                    end_date = _parse_period_date(p_parts[1]).isoformat()

            elif sec == "trades" and r[1] == "Data" and r[2] == "Order":
                cat, cur, sym_raw, ts = r[3], r[4].strip().upper(), r[5].strip(), r[6].strip()
                if _is_forex_cat(cat):
                    d_obj = shift_trading_date(ts, asset_class="FX", currency=cur, symbol=sym_raw, is_fx=True)
                    base_c, quote_c = sym_raw.split(".")
                    comm_b = _num(r[11]) if len(r) > 11 else 0.0
                    tx_comm[base_cur] += comm_b
                    events.append({
                        "date": d_obj.isoformat(),
                        "timestamp": ts,
                        "kind": "fx",
                        "base_cur": base_c.upper(),
                        "quote_cur": quote_c.upper(),
                        "base_qty": _num(r[7]),
                        "quote_proceeds": _num(r[10]),
                        "commission_base": comm_b,
                        "commission_cur": base_cur,
                    })
                else:
                    is_opt = _is_option_cat(cat)
                    ac = "OPT" if is_opt else ("STK" if _is_stock_cat(cat) else cat.upper())
                    sym = norm_sym(sym_raw)
                    d_obj = shift_trading_date(ts, asset_class=ac, currency=cur, symbol=sym, is_fx=False)
                    qty = _num(r[7])
                    price = _num(r[8])
                    close_px = _num(r[9])
                    proceeds = _num(r[10])
                    comm = _num(r[11]) if len(r) > 11 else 0.0
                    code_str = r[15] if len(r) > 15 else ""
                    codes = [c.strip() for c in code_str.split(";") if c.strip()]
                    tx_comm[cur] += comm
                    meta_f = fii_meta.get(sym) or fii_meta.get(sym_raw) or {}
                    mult = meta_f.get("multiplier", 100.0 if is_opt else 1.0)
                    opt_spec = parse_option_symbol(sym, multiplier=mult) if is_opt else None
                    if opt_spec and opt_spec["underlying"] in renames:
                        opt_spec["underlying"] = renames[opt_spec["underlying"]]
                    events.append({
                        "date": d_obj.isoformat(),
                        "timestamp": ts,
                        "kind": "trade",
                        "asset_class": ac,
                        "symbol": sym,
                        "isin": meta_f.get("isin", ""),
                        "exchange": meta_f.get("exchange", ""),
                        "currency": cur,
                        "multiplier": mult,
                        "qty": qty,
                        "price": price,
                        "proceeds": proceeds,
                        "commission": comm,
                        "tax": 0.0,
                        "codes": codes,
                        "opt_spec": opt_spec,
                    })
                    if abs(qty) > 1e-9 and (close_px > 0 or "Ep" in codes):
                        (opt_marks if is_opt else stk_marks)[sym][d_obj.isoformat()] = close_px
                    pos_cur.setdefault(sym, cur)

            elif sec in ("dividends", "wht", "interest", "fees") and r[1] == "Data":
                if sec == "fees":
                    cur, d_s, desc, amt_s = r[3].strip().upper(), r[4].strip(), r[5].strip(), r[6]
                else:
                    cur, d_s, desc, amt_s = r[2].strip().upper(), r[3].strip(), r[4].strip(), r[5]
                if cur.startswith("TOTAL") or not d_s or len(cur) != 3:
                    continue
                amt = _num(amt_s)
                cat_cf = _classify_ibkr_cashflow(sec, desc, amt)
                sym_c = _extract_symbol_from_desc(desc)
                if sym_c:
                    sym_c = norm_sym(sym_c)
                events.append({
                    "date": dt.date.fromisoformat(d_s).isoformat(),
                    "kind": "cashflow",
                    "currency": cur,
                    "category": cat_cf,
                    "symbol": sym_c,
                    "amount": amt,
                    "description": f"{r[0]}: {desc}",
                })

            elif sec == "deposits" and r[1] == "Data":
                cur = r[2].strip().upper()
                if cur.startswith("TOTAL") or len(cur) != 3 or not r[3].strip():
                    continue
                events.append({
                    "date": dt.date.fromisoformat(r[3].strip()).isoformat(),
                    "kind": "deposit",
                    "currency": cur,
                    "amount": _num(r[5]),
                    "description": r[4].strip() if len(r) > 4 else "",
                })

            elif sec == "mtm" and r[1] == "Data" and len(r) >= 13:
                cat = r[2]
                if _is_stock_cat(cat) or _is_option_cat(cat):
                    sym = norm_sym(r[3])
                    prior_q = _num(r[4])
                    prior_px = _num(r[6])
                    if abs(prior_q) > 1e-9:
                        is_opt = _is_option_cat(cat)
                        opening_pos_raw[sym] = {
                            "qty": prior_q,
                            "mark_price": prior_px,
                            "asset_class": "OPT" if is_opt else "STK",
                        }
                    ibkr_mtm_rows.append({
                        "symbol": sym,
                        "asset_class": "OPT" if _is_option_cat(cat) else "STK",
                        "pl_ex_div": _num(r[12]) - _num(r[11]),
                        "name": descriptions.get(sym, descriptions.get(r[3].strip(), "")),
                    })
                elif _is_forex_cat(cat):
                    ibkr_mtm_rows.append({
                        "symbol": r[3].strip(),
                        "asset_class": "FX",
                        "pl_ex_div": _num(r[12]),
                    })

            elif sec == "cash_report" and r[1] == "Data" and len(r) >= 5 and len(r[3].strip()) == 3:
                lbl = r[2].strip().lower()
                cur = r[3].strip().upper()
                val = _num(r[4])
                if lbl in ("starting cash", "trésorerie de départ") and abs(val) > 1e-12:
                    opening_cash[cur] = val
                elif lbl == "commissions":
                    rt_comm[cur] = val
                elif lbl in ("transaction fees", "frais de transaction"):
                    rt_ft[cur] = val

            elif sec == "open_positions" and r[1] == "Data" and r[2] == "Summary" and len(r) >= 12:
                cat = r[3]
                cur = r[4].strip().upper()
                sym = norm_sym(r[5])
                qty = _num(r[6])
                mult = _num(r[7]) or (100.0 if _is_option_cat(cat) else 1.0)
                pos_cur[sym] = cur
                rec_positions[sym] = qty
                open_pos_meta[sym] = {
                    "currency": cur,
                    "multiplier": mult,
                    "cost_basis": _num(r[9]),
                    "close_price": _num(r[10]),
                }

            elif sec == "div_accruals" and r[1] == "Data" and _is_stock_cat(r[2]) and len(r) > 14:
                code = r[14].strip()
                if code in ("Po", "Re"):
                    d_post, d_ex, d_pay = r[5].strip(), r[6].strip(), r[7].strip()
                    d_eff = d_ex if (code == "Po" or d_pay == "-" or d_post < d_ex) else d_post
                    accr_div_events.append({
                        "date": d_eff,
                        "currency": r[3].strip().upper(),
                        "symbol": norm_sym(r[4]),
                        "amount": _num(r[13]),
                        "code": code,
                        "d_post": d_post,
                        "d_ex": d_ex,
                        "d_pay": d_pay,
                    })

            elif sec == "change_in_nav" and r[1] == "Data" and len(r) >= 4:
                stmt_totals[r[2].strip()] = _num(r[3])

            elif sec == "nav" and r[1] == "Header" and len(r) == 3:
                twr_next = True
            elif sec == "nav" and r[1] == "Data" and twr_next:
                rec_twr = float(r[2].strip().rstrip("%")) / 100.0
                twr_next = False
            elif sec == "nav" and r[1] == "Data" and len(r) > 6:
                lbl = r[2].strip().lower()
                if lbl == "total":
                    rec_nav_total = _num(r[6])
                elif lbl in ("interest accruals", "intérêts cumulés"):
                    rec_accr_int = _num(r[6])
                elif lbl in ("dividend accruals", "dividendes cumulés"):
                    rec_accr_div = _num(r[6])

            elif sec == "forex_balances" and r[1] == "Data" and len(r) > 8 and r[3].strip().upper() == base_cur and r[4].strip():
                cur_c = r[4].strip().upper()
                rec_cash[cur_c] = _num(r[5])
                if cur_c != base_cur and r[8].strip():
                    rec_fx_close[cur_c] = _num(r[8])

            elif sec == "interest_accruals" and r[1] == "Data" and len(r) >= 5 and len(r[2].strip()) == 3:
                fld = r[3].strip().lower()
                if fld in ("ending accrual balance", "solde cumulé de fin de période"):
                    rec_accr_int_by_cur[r[2].strip().upper()] = _num(r[4])

            elif sec == "corp_actions" and r[1] == "Data" and len(r) >= 6:
                desc_ca = r[5] if len(r) > 5 else ""
                m_sp = re.search(r"([A-Za-z0-9._-]+).*?Split\s+(\d+(?:\.\d+)?)\s+for\s+(\d+(?:\.\d+)?)", desc_ca, re.I)
                if m_sp:
                    sym_ca = norm_sym(m_sp.group(1))
                    ratio = float(m_sp.group(2)) / float(m_sp.group(3))
                    d_ca = r[4].strip()[:10]
                    if re.match(r"^\d{4}-\d{2}-\d{2}$", d_ca):
                        corp_actions.append({"date": d_ca, "kind": "split", "symbol": sym_ca, "ratio": ratio})

        # Auto-ingest unembedded Transaction Fees (e.g. French FTT billed separately from Transactions.Comm/Tarif)
        unembedded_ft = {
            c
            for c, ft in rt_ft.items()
            if abs(ft) > 1e-6
            and abs(tx_comm[c] - (rt_comm.get(c, 0.0) + ft)) > 0.01
            and abs(tx_comm[c] - rt_comm.get(c, 0.0)) < 0.01
        }
        for r in rows:
            if len(r) < 10:
                continue
            sec = _SECTION_ALIASES.get(r[0].strip().lower())
            if sec == "tx_fees" and r[1] == "Data" and _is_stock_cat(r[2]) and r[3].strip().upper() in unembedded_ft:
                cur = r[3].strip().upper()
                sym = norm_sym(r[5])
                d_obj = shift_trading_date(r[4], asset_class="STK", currency=cur, symbol=sym, is_fx=False)
                events.append({
                    "date": d_obj.isoformat(),
                    "kind": "cashflow",
                    "currency": cur,
                    "category": "tx_tax",
                    "symbol": sym,
                    "amount": _num(r[9]),
                    "description": f"Transaction Tax: {r[6].strip()}",
                })

        # Build canonical opening positions
        opening_positions = {}
        for sym, info in opening_pos_raw.items():
            ac = info["asset_class"]
            cur = pos_cur.get(sym, base_cur)
            meta_f = fii_meta.get(sym) or {}
            mult = meta_f.get("multiplier", 100.0 if ac == "OPT" else 1.0)
            opt_spec = parse_option_symbol(sym, multiplier=mult) if ac == "OPT" else None
            opening_positions[sym] = {
                "qty": info["qty"],
                "currency": cur,
                "asset_class": ac,
                "multiplier": mult,
                "mark_price": info["mark_price"],
                "cost_basis": None,
                "open_date": None,
                "opt_spec": opt_spec,
            }

        # Normalize statement totals to canonical language-independent keys
        canon_totals = {}
        total_key_map = {
            "starting value": "starting_value", "valeur de départ": "starting_value",
            "mark-to-market": "mtm", "évalué au prix du marché (mtm)": "mtm",
            "deposits & withdrawals": "deposits_withdrawals", "dépôts et retraits": "deposits_withdrawals",
            "dividends": "dividends", "dividendes": "dividends",
            "withholding tax": "wht", "retenue fiscale": "wht",
            "change in dividend accruals": "change_accr_div", "variation des dividendes cumulés": "change_accr_div",
            "interest": "interest", "intérêt": "interest",
            "change in interest accruals": "change_accr_int", "variation dans l'accumulation des intérêts": "change_accr_int",
            "other fees": "other_fees", "autres frais": "other_fees",
            "commissions": "commissions",
            "transaction fees": "tx_fees", "frais de transaction": "tx_fees",
            "other fx translations": "other_fx", "autre changement de valeur des devises": "other_fx",
            "ending value": "ending_value", "valeur en fin de période": "ending_value",
        }
        for k, v in stmt_totals.items():
            ck = total_key_map.get(k.lower())
            if ck:
                canon_totals[ck] = v

        accr_div_events.sort(key=lambda x: x["date"])

        ledger = {
            "schema_version": "1.0",
            "meta": {
                "broker": "ibkr_csv",
                "base_currency": base_cur,
                "account_type": detected_acct_type,
                "fidelity_mode": "full_ledger",
                "start_date": start_date,
                "end_date": end_date,
                "cost_basis_method": "WAC",
                "renames": renames,
                "symbol_meta": {
                    s: {"isin": m.get("isin", ""), "exchange": m.get("exchange", ""), "multiplier": m.get("multiplier", 1.0)}
                    for s, m in fii_meta.items()
                },
            },
            "opening": {
                "positions": opening_positions,
                "cash": opening_cash,
            },
            "events": events,
            "corp_actions": corp_actions,
            "accrued_div_events": accr_div_events,
            "marks": {
                "stk": {s: dict(m) for s, m in stk_marks.items()},
                "opt": {s: dict(m) for s, m in opt_marks.items()},
            },
            "symbol_descriptions": descriptions,
            "reconciliation": {
                "as_of": end_date,
                "nav_total": rec_nav_total,
                "positions": rec_positions,
                "cash": rec_cash,
                "accrued_interest_by_cur": rec_accr_int_by_cur,
                "accrued_int_total": rec_accr_int,
                "accrued_div_total": rec_accr_div,
                "fx_close": rec_fx_close,
                "broker_twr": rec_twr,
                "statement_totals": canon_totals,
                "broker_mtm_rows": ibkr_mtm_rows,
            },
        }
        return normalize_ledger(ledger)
