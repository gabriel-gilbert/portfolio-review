"""Language-independent Interactive Brokers Flex Query XML adapter (Primary Gold Standard)."""
from collections import defaultdict
import datetime as dt
import xml.etree.ElementTree as ET

from portfolio_review.adapters.base import BrokerAdapter, shift_trading_date
from portfolio_review.schema import normalize_ledger, parse_option_symbol


def _fnum(val, default=0.0):
    if val is None or str(val).strip() in ("", "--", "-"):
        return default
    return float(str(val).replace(",", "").strip())


def _iso_date(val):
    s = (val or "").strip()
    if not s:
        return None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    if len(s) >= 8 and s[:8].isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return None


def _flex_cashflow_category(cf_type, desc, amount):
    tl = (cf_type or "").strip().lower()
    dl = (desc or "").strip().lower()
    if "deposit" in tl or "withdrawal" in tl:
        return "deposit"
    if "dividend" in tl and "lieu" not in tl:
        return "dividend"
    if "payment in lieu" in tl or "payment in lieu" in dl:
        return "short_div" if amount < 0 else "dividend"
    if "withholding tax" in tl:
        if "interest" in dl:
            return "interest_wht"
        return "wht"
    if "broker interest paid" in tl or ("interest" in tl and amount < 0 and "borrow" not in dl):
        return "interest_debit"
    if "broker interest received" in tl or ("interest" in tl and amount > 0):
        return "interest_credit"
    if "borrow" in tl or "borrow" in dl or "syep" in dl:
        return "borrow_fee"
    if "transaction tax" in tl or "ftt" in dl or "stamp" in dl:
        return "tx_tax"
    return "other_fee"


class IBKRFlexAdapter(BrokerAdapter):
    """Language-independent IBKR Flex Query XML parser."""

    name = "ibkr_flex"

    def can_parse(self, path):
        if not str(path).lower().endswith(".xml"):
            return False
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                head = f.read(1024)
            return "<FlexQueryResponse" in head or "<FlexStatement" in head
        except Exception:
            return False

    def parse(self, path, base_currency=None):
        tree = ET.parse(path)
        root = tree.getroot()

        stmt = root.find(".//FlexStatement")
        if stmt is None:
            raise ValueError("Invalid IBKR Flex XML: missing <FlexStatement> element")

        start_date = _iso_date(stmt.attrib.get("fromDate"))
        end_date = _iso_date(stmt.attrib.get("toDate"))

        # Account metadata
        acct_info = stmt.find(".//AccountInformation")
        detected_base = None
        acct_type = "margin"
        if acct_info is not None:
            detected_base = (acct_info.attrib.get("currency") or "").strip().upper() or None
            at = (acct_info.attrib.get("accountType") or acct_info.attrib.get("marginType") or "").lower()
            if "cash" in at:
                acct_type = "cash"
        base_cur = (base_currency or detected_base or "USD").upper()

        # Securities info (descriptions, ISIN, listingExchange, multiplier)
        descriptions = {}
        symbol_meta = {}
        for sec in stmt.findall(".//SecurityInfo"):
            sym = (sec.attrib.get("symbol") or "").strip()
            if not sym:
                continue
            descriptions[sym] = (sec.attrib.get("description") or "").strip()
            symbol_meta[sym] = {
                "isin": (sec.attrib.get("isin") or "").strip(),
                "exchange": (sec.attrib.get("listingExchange") or "").strip(),
                "multiplier": _fnum(sec.attrib.get("multiplier"), 1.0) or 1.0,
            }

        # Opening & closing cash from CashReport / CashReportCurrency
        opening_cash = {}
        rec_cash = {}
        for cr in stmt.findall(".//CashReportCurrency"):
            cur = (cr.attrib.get("currency") or "").strip().upper()
            if not cur or cur == "BASE_SUMMARY" or len(cur) != 3:
                continue
            sc = _fnum(cr.attrib.get("startingCash"))
            ec = _fnum(cr.attrib.get("endingCash"))
            if abs(sc) > 1e-12:
                opening_cash[cur] = sc
            rec_cash[cur] = ec

        # Conversion rates (as of end_date)
        rec_fx_close = {}
        for cv in stmt.findall(".//ConversionRate"):
            rd = _iso_date(cv.attrib.get("reportDate"))
            fc = (cv.attrib.get("fromCurrency") or "").strip().upper()
            tc = (cv.attrib.get("toCurrency") or "").strip().upper()
            rate = _fnum(cv.attrib.get("rate"))
            if rate > 0 and fc and tc == base_cur and (not end_date or rd == end_date):
                rec_fx_close[fc] = rate

        # Opening positions (either PriorPeriodPositions or OpenPositions dated == start_date or OpeningPosition)
        opening_positions = {}
        rec_positions = {}
        stk_marks = defaultdict(dict)
        opt_marks = defaultdict(dict)

        for op_tag in ("PriorPosition", "OpeningPosition"):
            for op in stmt.findall(f".//{op_tag}"):
                sym = (op.attrib.get("symbol") or "").strip()
                qty = _fnum(op.attrib.get("position") or op.attrib.get("quantity"))
                if not sym or abs(qty) < 1e-9:
                    continue
                ac = (op.attrib.get("assetCategory") or "STK").strip().upper()
                cur = (op.attrib.get("currency") or base_cur).strip().upper()
                mult = _fnum(op.attrib.get("multiplier"), 100.0 if ac == "OPT" else 1.0)
                mp = _fnum(op.attrib.get("markPrice") or op.attrib.get("closePrice"))
                cb = op.attrib.get("costBasisMoney")
                od = _iso_date(op.attrib.get("openDateTime") or op.attrib.get("openDate"))
                opt_spec = None
                if ac == "OPT":
                    u = (op.attrib.get("underlyingSymbol") or "").strip()
                    exp = _iso_date(op.attrib.get("expiry"))
                    strike = _fnum(op.attrib.get("strike"))
                    right = (op.attrib.get("putCall") or "").strip().upper()[:1]
                    if u and exp and strike > 0 and right in ("C", "P"):
                        opt_spec = {"underlying": u, "expiry": exp, "strike": strike, "right": right, "multiplier": mult}
                    else:
                        opt_spec = parse_option_symbol(sym, multiplier=mult)
                opening_positions[sym] = {
                    "qty": qty,
                    "currency": cur,
                    "asset_class": ac,
                    "multiplier": mult,
                    "mark_price": mp,
                    "cost_basis": _fnum(cb) if cb not in (None, "") else None,
                    "open_date": od,
                    "opt_spec": opt_spec,
                }

        for op in stmt.findall(".//OpenPosition"):
            lvl = (op.attrib.get("levelOfDetail") or "SUMMARY").upper()
            if lvl not in ("SUMMARY", ""):
                continue
            sym = (op.attrib.get("symbol") or "").strip()
            qty = _fnum(op.attrib.get("position"))
            if not sym:
                continue
            rd = _iso_date(op.attrib.get("reportDate"))
            if start_date and rd == start_date and sym not in opening_positions and rd != end_date:
                ac = (op.attrib.get("assetCategory") or "STK").strip().upper()
                cur = (op.attrib.get("currency") or base_cur).strip().upper()
                mult = _fnum(op.attrib.get("multiplier"), 100.0 if ac == "OPT" else 1.0)
                mp = _fnum(op.attrib.get("markPrice"))
                cb = op.attrib.get("costBasisMoney")
                opt_spec = parse_option_symbol(sym, multiplier=mult) if ac == "OPT" else None
                opening_positions[sym] = {
                    "qty": qty,
                    "currency": cur,
                    "asset_class": ac,
                    "multiplier": mult,
                    "mark_price": mp,
                    "cost_basis": _fnum(cb) if cb not in (None, "") else None,
                    "open_date": _iso_date(op.attrib.get("openDateTime")),
                    "opt_spec": opt_spec,
                }
            elif not end_date or rd == end_date or rd is None:
                if abs(qty) > 1e-9:
                    rec_positions[sym] = qty
                mp = _fnum(op.attrib.get("markPrice"))
                if mp > 0 and (rd or end_date):
                    ac = (op.attrib.get("assetCategory") or "STK").strip().upper()
                    (opt_marks if ac == "OPT" else stk_marks)[sym][rd or end_date] = mp

        # Trades (prefer levelOfDetail == 'ORDER' when present to avoid double-counting ORDER + EXECUTION!)
        all_trade_nodes = stmt.findall(".//Trade")
        has_orders = any((n.attrib.get("levelOfDetail") or "").upper() == "ORDER" for n in all_trade_nodes)
        events = []
        for tr in all_trade_nodes:
            lvl = (tr.attrib.get("levelOfDetail") or "").upper()
            if has_orders and lvl == "EXECUTION":
                continue
            ac = (tr.attrib.get("assetCategory") or "STK").strip().upper()
            cur = (tr.attrib.get("currency") or base_cur).strip().upper()
            sym = (tr.attrib.get("symbol") or "").strip()
            ts = (tr.attrib.get("dateTime") or tr.attrib.get("tradeDate") or "").strip()
            if not sym or not ts:
                continue

            if ac == "CASH":
                # FX conversion
                d_obj = shift_trading_date(ts, asset_class="FX", currency=cur, symbol=sym, is_fx=True)
                if "." in sym:
                    base_c, quote_c = sym.split(".", 1)
                else:
                    base_c, quote_c = sym[:3], sym[3:6]
                comm = _fnum(tr.attrib.get("ibCommission"))
                comm_cur = (tr.attrib.get("ibCommissionCurrency") or base_cur).strip().upper()
                events.append({
                    "date": d_obj.isoformat(),
                    "timestamp": ts,
                    "kind": "fx",
                    "base_cur": base_c.upper(),
                    "quote_cur": quote_c.upper(),
                    "base_qty": _fnum(tr.attrib.get("quantity")),
                    "quote_proceeds": _fnum(tr.attrib.get("proceeds")),
                    "commission_base": comm,
                    "commission_cur": comm_cur,
                })
                continue

            d_obj = shift_trading_date(ts, asset_class=ac, currency=cur, symbol=sym, is_fx=False)
            qty = _fnum(tr.attrib.get("quantity"))
            price = _fnum(tr.attrib.get("tradePrice"))
            close_px = _fnum(tr.attrib.get("closePrice"))
            proceeds = _fnum(tr.attrib.get("proceeds"))
            comm = _fnum(tr.attrib.get("ibCommission"))
            tax = _fnum(tr.attrib.get("taxes"))
            mult = _fnum(tr.attrib.get("multiplier"), 100.0 if ac == "OPT" else 1.0)
            codes_raw = tr.attrib.get("notes") or tr.attrib.get("openCloseIndicator") or ""
            codes = [c.strip() for c in codes_raw.replace(",", ";").split(";") if c.strip()]
            isin = (tr.attrib.get("isin") or "").strip()
            exch = (tr.attrib.get("listingExchange") or tr.attrib.get("exchange") or "").strip()
            desc_t = (tr.attrib.get("description") or "").strip()
            if desc_t and sym not in descriptions:
                descriptions[sym] = desc_t
            if isin or exch:
                symbol_meta.setdefault(sym, {})
                if isin:
                    symbol_meta[sym]["isin"] = isin
                if exch:
                    symbol_meta[sym]["exchange"] = exch
                symbol_meta[sym]["multiplier"] = mult

            opt_spec = None
            if ac == "OPT":
                u = (tr.attrib.get("underlyingSymbol") or "").strip()
                exp = _iso_date(tr.attrib.get("expiry"))
                strike = _fnum(tr.attrib.get("strike"))
                right = (tr.attrib.get("putCall") or "").strip().upper()[:1]
                if u and exp and strike > 0 and right in ("C", "P"):
                    opt_spec = {"underlying": u, "expiry": exp, "strike": strike, "right": right, "multiplier": mult}
                else:
                    opt_spec = parse_option_symbol(sym, multiplier=mult)

            events.append({
                "date": d_obj.isoformat(),
                "timestamp": ts,
                "kind": "trade",
                "asset_class": ac,
                "symbol": sym,
                "isin": isin,
                "exchange": exch,
                "currency": cur,
                "multiplier": mult,
                "qty": qty,
                "price": price,
                "proceeds": proceeds,
                "commission": comm,
                "tax": tax,
                "codes": codes,
                "opt_spec": opt_spec,
            })
            if abs(qty) > 1e-9 and (close_px > 0 or "Ep" in codes):
                (opt_marks if ac == "OPT" else stk_marks)[sym][d_obj.isoformat()] = close_px

        # CashTransactions (deposits, withdrawals, dividends, WHT, interest, fees, tx taxes)
        for ct in stmt.findall(".//CashTransaction"):
            lvl = (ct.attrib.get("levelOfDetail") or "DETAIL").upper()
            if lvl == "SUMMARY":
                continue
            cur = (ct.attrib.get("currency") or base_cur).strip().upper()
            d_s = _iso_date(ct.attrib.get("settleDate") or ct.attrib.get("dateTime") or ct.attrib.get("reportDate"))
            if not d_s:
                continue
            amt = _fnum(ct.attrib.get("amount"))
            cf_type = ct.attrib.get("type") or ""
            desc = (ct.attrib.get("description") or "").strip()
            sym = (ct.attrib.get("symbol") or "").strip() or None
            cat = _flex_cashflow_category(cf_type, desc, amt)
            if cat == "deposit":
                events.append({
                    "date": d_s,
                    "kind": "deposit",
                    "currency": cur,
                    "amount": amt,
                    "description": desc,
                })
            else:
                events.append({
                    "date": d_s,
                    "kind": "cashflow",
                    "currency": cur,
                    "category": cat,
                    "symbol": sym,
                    "amount": amt,
                    "description": desc,
                })

        # Corporate Actions
        corp_actions = []
        for ca in stmt.findall(".//CorporateAction"):
            d_s = _iso_date(ca.attrib.get("reportDate") or ca.attrib.get("dateTime"))
            ca_type = (ca.attrib.get("type") or "").strip().upper()
            sym = (ca.attrib.get("symbol") or "").strip()
            if not d_s or not sym:
                continue
            if ca_type in ("FS", "RS", "SPLIT"):
                ratio = _fnum(ca.attrib.get("ratio"), 0.0)
                if ratio <= 0:
                    # Fallback: infer from quantity vs prior position if present
                    qty_c = _fnum(ca.attrib.get("quantity"))
                    if qty_c != 0:
                        ratio = abs(qty_c)
                if ratio > 0:
                    corp_actions.append({"date": d_s, "kind": "split", "symbol": sym, "ratio": ratio})
            elif ca_type in ("SO", "SPINOFF"):
                child = (ca.attrib.get("childSymbol") or sym).strip()
                parent = (ca.attrib.get("parentSymbol") or ca.attrib.get("underlyingSymbol") or "").strip()
                if parent and child:
                    corp_actions.append({
                        "date": d_s,
                        "kind": "spinoff",
                        "parent_symbol": parent,
                        "child_symbol": child,
                        "child_qty": _fnum(ca.attrib.get("quantity")),
                        "cost_alloc_pct": _fnum(ca.attrib.get("costAllocation"), 0.0),
                    })
            elif ca_type in ("TC", "RENAME"):
                new_s = (ca.attrib.get("newSymbol") or "").strip()
                if new_s:
                    corp_actions.append({"date": d_s, "kind": "rename", "old_symbol": sym, "new_symbol": new_s})
            elif ca_type in ("TM", "MERGER"):
                corp_actions.append({
                    "date": d_s,
                    "kind": "merger",
                    "old_symbol": sym,
                    "new_symbol": (ca.attrib.get("newSymbol") or "").strip() or None,
                    "share_ratio": _fnum(ca.attrib.get("shareRatio"), 0.0),
                    "cash_per_share": _fnum(ca.attrib.get("cashPerShare"), 0.0),
                    "currency": (ca.attrib.get("currency") or base_cur).strip().upper(),
                })
            elif ca_type in ("DW", "DELISTING"):
                corp_actions.append({
                    "date": d_s,
                    "kind": "delisting",
                    "symbol": sym,
                    "final_price": _fnum(ca.attrib.get("finalPrice"), 0.0),
                    "currency": (ca.attrib.get("currency") or base_cur).strip().upper(),
                })

        # Change in Dividend Accruals
        accr_div_events = []
        for da in stmt.findall(".//ChangeInDividendAccrual"):
            code = (da.attrib.get("code") or "").strip()
            if code not in ("Po", "Re"):
                continue
            d_post = _iso_date(da.attrib.get("reportDate") or da.attrib.get("date"))
            d_ex = _iso_date(da.attrib.get("exDate")) or d_post
            d_pay = _iso_date(da.attrib.get("payDate")) or "-"
            d_eff = d_ex if (code == "Po" or d_pay == "-" or (d_post and d_ex and d_post < d_ex)) else d_post
            if d_eff:
                accr_div_events.append({
                    "date": d_eff,
                    "currency": (da.attrib.get("currency") or base_cur).strip().upper(),
                    "symbol": (da.attrib.get("symbol") or "").strip(),
                    "amount": _fnum(da.attrib.get("netAmount")),
                    "code": code,
                    "d_post": d_post or d_eff,
                    "d_ex": d_ex or d_eff,
                    "d_pay": d_pay,
                })
        accr_div_events.sort(key=lambda x: x["date"])

        # Interest Accruals
        rec_accr_int_by_cur = {}
        for ia in stmt.findall(".//InterestAccrualsCurrency"):
            cur = (ia.attrib.get("currency") or "").strip().upper()
            if cur and cur != "BASE_SUMMARY" and len(cur) == 3:
                rec_accr_int_by_cur[cur] = _fnum(ia.attrib.get("endingAccrualBalance"))

        # NAV & TWR from ChangeInNAV or EquitySummaryByReportDateInBase
        rec_nav_total = None
        rec_accr_int = 0.0
        rec_accr_div = 0.0
        rec_twr = None
        cin = stmt.find(".//ChangeInNAV")
        if cin is not None:
            rec_nav_total = _fnum(cin.attrib.get("endingValue"), None)
            if cin.attrib.get("twr") not in (None, ""):
                rec_twr = _fnum(cin.attrib.get("twr")) / 100.0
        eqs = stmt.findall(".//EquitySummaryByReportDateInBase")
        if eqs:
            last_eq = sorted(eqs, key=lambda n: _iso_date(n.attrib.get("reportDate")) or "")[-1]
            if rec_nav_total is None and last_eq.attrib.get("total") not in (None, ""):
                rec_nav_total = _fnum(last_eq.attrib.get("total"))
            if last_eq.attrib.get("interestAccruals") not in (None, ""):
                rec_accr_int = _fnum(last_eq.attrib.get("interestAccruals"))
            if last_eq.attrib.get("dividendAccruals") not in (None, ""):
                rec_accr_div = _fnum(last_eq.attrib.get("dividendAccruals"))

        ledger = {
            "schema_version": "1.0",
            "meta": {
                "broker": "ibkr_flex",
                "base_currency": base_cur,
                "account_type": acct_type,
                "fidelity_mode": "full_ledger",
                "start_date": start_date,
                "end_date": end_date,
                "cost_basis_method": "WAC",
                "symbol_meta": symbol_meta,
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
            },
        }
        return normalize_ledger(ledger)
