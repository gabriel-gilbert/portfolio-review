"""Generic 10-column CSV adapter and post-statement overlay loader (CSV or JSON)."""
import csv
import datetime as dt
import json

from portfolio_review.adapters.base import BrokerAdapter, shift_trading_date
from portfolio_review.schema import CASHFLOW_CATEGORIES, normalize_ledger, parse_option_symbol

REQUIRED_COLS = {"date", "kind", "symbol", "qty", "price", "proceeds", "fee", "currency"}


def _fnum(s, default=0.0):
    s = (s or "").replace(",", "").strip()
    return float(s) if s not in ("", "--", "-") else default


def _parse_generic_rows(rows, base_currency="USD"):
    events = []
    corp_actions = []
    opening_positions = {}
    opening_cash = {}
    marks_stk = {}
    marks_opt = {}

    for row in rows:
        d_s = (row.get("date") or "").strip()
        kind = (row.get("kind") or "").strip().lower()
        sym = (row.get("symbol") or "").strip()
        qty = _fnum(row.get("qty"))
        price = _fnum(row.get("price"))
        proceeds = _fnum(row.get("proceeds"))
        fee = _fnum(row.get("fee"))
        cur = (row.get("currency") or base_currency).strip().upper()
        fx_rate = _fnum(row.get("fx_rate"), 0.0)
        notes = (row.get("notes") or "").strip()
        ac = (row.get("asset_class") or "").strip().upper()

        if not d_s or not kind:
            continue

        if kind in ("open_pos", "opening_position"):
            opt_spec = parse_option_symbol(sym) if ac == "OPT" or parse_option_symbol(sym) else None
            ac_eff = "OPT" if opt_spec else (ac or "STK")
            mult = opt_spec["multiplier"] if opt_spec else 1.0
            cb_raw = row.get("cost_basis")
            opening_positions[sym] = {
                "qty": qty,
                "currency": cur,
                "asset_class": ac_eff,
                "multiplier": mult,
                "mark_price": price,
                "cost_basis": _fnum(cb_raw) if cb_raw not in (None, "") else None,
                "open_date": (row.get("open_date") or "").strip() or None,
                "opt_spec": opt_spec,
            }
        elif kind in ("open_cash", "opening_cash"):
            opening_cash[cur] = opening_cash.get(cur, 0.0) + (proceeds or qty)
        elif kind in ("buy", "sell", "trade"):
            if kind == "buy" and qty < 0:
                qty = abs(qty)
            elif kind == "sell" and qty > 0:
                qty = -abs(qty)
            opt_spec = parse_option_symbol(sym) if (ac == "OPT" or parse_option_symbol(sym)) else None
            ac_eff = "OPT" if opt_spec else (ac or "STK")
            mult = opt_spec["multiplier"] if opt_spec else 1.0
            if proceeds == 0.0 and qty != 0.0 and price != 0.0:
                proceeds = -qty * price * mult
            comm = -abs(fee) if fee > 0 else fee
            d_obj = shift_trading_date(d_s, asset_class=ac_eff, currency=cur, symbol=sym)
            events.append({
                "date": d_obj.isoformat(),
                "kind": "trade",
                "asset_class": ac_eff,
                "symbol": sym,
                "currency": cur,
                "multiplier": mult,
                "qty": qty,
                "price": price,
                "proceeds": proceeds,
                "commission": comm,
                "tax": 0.0,
                "codes": [c.strip() for c in notes.split(";") if c.strip() in ("O", "C", "Ep", "Ex", "A")],
                "opt_spec": opt_spec,
            })
            if price > 0:
                (marks_opt if ac_eff == "OPT" else marks_stk).setdefault(sym, {})[d_obj.isoformat()] = price
        elif kind == "fx":
            # symbol format 'EUR.USD' or 'EUR/USD'; qty = base_qty, proceeds = quote_proceeds
            sep = "." if "." in sym else "/"
            base_c, quote_c = [p.strip().upper() for p in sym.split(sep, 1)]
            if proceeds == 0.0 and fx_rate > 0 and qty != 0:
                proceeds = -qty * fx_rate
            d_obj = shift_trading_date(d_s, asset_class="FX", currency=base_c, symbol=sym, is_fx=True)
            events.append({
                "date": d_obj.isoformat(),
                "kind": "fx",
                "base_cur": base_c,
                "quote_cur": quote_c,
                "base_qty": qty,
                "quote_proceeds": proceeds,
                "commission_base": -abs(fee) if fee > 0 else fee,
                "commission_cur": base_currency.upper(),
            })
        elif kind in ("deposit", "withdrawal"):
            amt = proceeds if proceeds != 0.0 else qty
            if kind == "withdrawal" and amt > 0:
                amt = -amt
            events.append({
                "date": dt.date.fromisoformat(d_s[:10]).isoformat(),
                "kind": "deposit",
                "currency": cur,
                "amount": amt,
                "description": notes,
            })
        elif kind in CASHFLOW_CATEGORIES:
            amt = proceeds if proceeds != 0.0 else qty
            events.append({
                "date": dt.date.fromisoformat(d_s[:10]).isoformat(),
                "kind": "cashflow",
                "currency": cur,
                "category": kind,
                "symbol": sym or None,
                "amount": amt,
                "description": notes or kind,
            })
        elif kind == "split":
            corp_actions.append({
                "date": dt.date.fromisoformat(d_s[:10]).isoformat(),
                "kind": "split",
                "symbol": sym,
                "ratio": qty if qty > 0 else price,
            })
        elif kind == "rename":
            corp_actions.append({
                "date": dt.date.fromisoformat(d_s[:10]).isoformat(),
                "kind": "rename",
                "old_symbol": sym,
                "new_symbol": notes,
            })

    return events, corp_actions, opening_positions, opening_cash, {"stk": marks_stk, "opt": marks_opt}


class GenericCSVAdapter(BrokerAdapter):
    """10-column generic CSV adapter: date,kind,symbol,qty,price,proceeds,fee,currency,fx_rate,notes."""

    name = "generic_csv"

    def can_parse(self, path):
        if not str(path).lower().endswith(".csv"):
            return False
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as f:
                reader = csv.reader(f)
                hdr = {c.strip().lower() for c in next(reader, [])}
            return REQUIRED_COLS.issubset(hdr)
        except Exception:
            return False

    def parse(self, path, base_currency=None, account_type="cash", fidelity_mode=None):
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            rows = [{(k or "").strip().lower(): v for k, v in r.items()} for r in reader]

        # Infer base_currency from first deposit/cash/trade row if not specified
        inferred_base = base_currency
        if not inferred_base:
            for r in rows:
                if (r.get("kind") or "").strip().lower() in ("deposit", "open_cash", "opening_cash") and r.get("currency"):
                    inferred_base = r["currency"].strip().upper()
                    break
        if not inferred_base:
            for r in rows:
                if r.get("currency"):
                    inferred_base = r["currency"].strip().upper()
                    break
        base_cur = (inferred_base or "USD").upper()

        events, corp_actions, opening_positions, opening_cash, marks = _parse_generic_rows(rows, base_currency=base_cur)
        has_cash_info = bool(opening_cash) or any(e["kind"] == "deposit" for e in events)
        fid = fidelity_mode or ("full_ledger" if has_cash_info else "trade_only")

        dates = [e["date"] for e in events if e.get("date")]
        start_d = min(dates) if dates else dt.date.today().isoformat()
        end_d = max(dates) if dates else start_d

        ledger = {
            "schema_version": "1.0",
            "meta": {
                "broker": "generic_csv",
                "base_currency": base_cur,
                "account_type": account_type,
                "fidelity_mode": fid,
                "start_date": start_d,
                "end_date": end_d,
                "cost_basis_method": "WAC",
            },
            "opening": {
                "positions": opening_positions,
                "cash": opening_cash,
            },
            "events": events,
            "corp_actions": corp_actions,
            "marks": marks,
            "reconciliation": None,
        }
        return normalize_ledger(ledger)


def load_overlay_events(path, base_currency="USD"):
    """Load post-statement overlay trades/FX from either Generic CSV or manual JSON format.

    Returns (events: list[dict], info: dict).
    """
    if str(path).lower().endswith(".json"):
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        events = []
        for t in raw.get("trades") or []:
            sym = t.get("symbol") or t.get("sym")
            cat = str(t.get("asset_class") or t.get("cat") or "STK")
            is_opt = cat.upper() == "OPT" or cat.lower().startswith("options")
            ac = "OPT" if is_opt else "STK"
            mult = float(t.get("multiplier", 100.0 if is_opt else 1.0))
            opt_spec = t.get("opt_spec") or (parse_option_symbol(sym, multiplier=mult) if is_opt else None)
            qty = float(t["qty"])
            events.append({
                "date": dt.date.fromisoformat(t["date"]).isoformat(),
                "kind": "trade",
                "asset_class": ac,
                "symbol": sym,
                "currency": (t.get("currency") or t.get("cur") or base_currency).upper(),
                "multiplier": mult,
                "qty": qty,
                "price": float(t["price"]),
                "proceeds": float(t["proceeds"]),
                "commission": float(t.get("commission", t.get("comm", 0.0))),
                "tax": float(t.get("tax", 0.0)),
                "codes": t.get("codes") or (["C"] if qty < 0 else ["O"]),
                "opt_spec": opt_spec,
            })
        for fx in raw.get("fx") or []:
            events.append({
                "date": dt.date.fromisoformat(fx["date"]).isoformat(),
                "kind": "fx",
                "base_cur": (fx.get("base_cur") or fx["base"]).upper(),
                "quote_cur": (fx.get("quote_cur") or fx["quote"]).upper(),
                "base_qty": float(fx.get("base_qty", fx["qty"])),
                "quote_proceeds": float(fx.get("quote_proceeds", fx["proceeds"])),
                "commission_base": float(fx.get("commission_base", fx.get("comm_eur", 0.0))),
                "commission_cur": (fx.get("commission_cur") or base_currency).upper(),
            })
        info = {
            "file": path,
            "source": raw.get("source", ""),
            "summary": raw.get("summary", ""),
        }
        return events, info

    # Generic CSV overlay
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows = [{(k or "").strip().lower(): v for k, v in r.items()} for r in reader]
    events, _, _, _, _ = _parse_generic_rows(rows, base_currency=base_currency)
    return events, {"file": path, "source": "generic_csv overlay", "summary": ""}
