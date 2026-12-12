"""Comprehensive zero-dependency stdlib unittest suite for Portfolio Review v0.1.

Run with:
  PYTHONPATH=src python3 -m unittest discover -s tests -v
"""
import contextlib
import csv
import datetime as dt
import io
import json
import math
import os
import re
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

from portfolio_review import cli
from portfolio_review.market import fetch

from portfolio_review.adapters import detect_adapter
from portfolio_review.adapters.generic_csv import GenericCSVAdapter, load_overlay_events
from portfolio_review.adapters.ibkr_csv import IBKRCSVAdapter
from portfolio_review.adapters.ibkr_flex import IBKRFlexAdapter
from portfolio_review.engine.decision import compute_decision_analysis
from portfolio_review.engine.deep_dive import compute_deep_dive
from portfolio_review.engine.replay import build_market_context, run_replay
from portfolio_review.guardrails import run_guardrails
from portfolio_review.market.currency import fmt_money, normalize_minor_currency
from portfolio_review.market.fetch import LocalPriceProvider, PriceBundle, PriceProvider
from portfolio_review.market.resolver import SymbolRegistry
from portfolio_review.render.renderer import render_page, render_report
from portfolio_review.schema import merge_overlay_events, normalize_ledger, validate_ledger


class MemoryPriceProvider(PriceProvider):
    """In-memory deterministic PriceProvider for fast offline tests."""

    def __init__(self, bundle):
        self.bundle = bundle

    def fetch_many(self, tickers, start_date, end_date):
        return self.bundle


def _gen_weekdays(start_iso, end_iso):
    d = dt.date.fromisoformat(start_iso)
    e = dt.date.fromisoformat(end_iso)
    out = []
    while d <= e:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def _make_series(dates, start_px, drift=0.0005, amp=0.015, phase=0.0):
    out = {}
    p = float(start_px)
    for i, d in enumerate(dates):
        p = max(1.0, start_px * ((1.0 + drift) ** i) * (1.0 + amp * math.sin(i * 0.25 + phase)))
        out[d] = round(p, 4)
    return out


class TestPortfolioReview(unittest.TestCase):
    def setUp(self):
        self.dates = _gen_weekdays("2025-01-02", "2025-06-30")

    def _run_full_pipeline(self, ledger, bundle, registry=None, cost_basis="WAC", s0_override=None):
        errs, warns, _ = validate_ledger(ledger)
        self.assertEqual(errs, [], f"Ledger validation errors: {errs}")
        ctx = build_market_context(
            ledger=ledger,
            provider=MemoryPriceProvider(bundle),
            registry=registry,
            use_adjclose=True,
        )
        state = run_replay(ctx, s0_override=s0_override)
        da, internals = compute_decision_analysis(ctx, state)
        dd = compute_deep_dive(ctx, state, da, cost_basis_method=cost_basis)
        html1 = render_page(
            "decision.html",
            {k: v for k, v in da.items() if k != "sale_b1"},
            ctx,
            state,
            extra_placeholders={"__MARGIN_INV_DATE__": da["margin_invariant_label"]},
        )
        html2 = render_page(
            "deep_dive.html",
            {k: v for k, v in dd.items() if k != "checks_meta"},
            ctx,
            state,
        )
        report = render_report(html1, html2, ctx, state)
        ok, rep, fails = run_guardrails(
            state, da, dd, internals,
            rendered_htmls={"Page 1": html1, "Page 2": html2, "portfolio_review.html": report},
        )
        self.assertTrue(ok, f"Guardrails failed: {fails}")
        return ctx, state, da, dd, html1, html2

    def test_01_usd_margin_options_shorts_ibkr_flex(self):
        """USD margin account with longs, shorts (collateral lockup), options (close + expire), dividends, margin interest."""
        xml_txt = """<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse queryName="Review" type="AF">
  <FlexStatements count="1">
    <FlexStatement accountId="U0000001" fromDate="20250102" toDate="20250630">
      <AccountInformation currency="USD" accountType="Margin" />
      <SecuritiesInfo>
        <SecurityInfo symbol="AAPL" description="Apple Inc" isin="US0378331005" listingExchange="NASDAQ" multiplier="1" />
        <SecurityInfo symbol="MSFT" description="Microsoft Corp" isin="US5949181045" listingExchange="NASDAQ" multiplier="1" />
        <SecurityInfo symbol="TSLA" description="Tesla Inc" isin="US88160R1014" listingExchange="NASDAQ" multiplier="1" />
      </SecuritiesInfo>
      <CashReport>
        <CashReportCurrency currency="USD" startingCash="0" endingCash="-10797.5" />
      </CashReport>
      <Trades>
        <Trade levelOfDetail="ORDER" assetCategory="STK" currency="USD" symbol="AAPL" dateTime="20250106;103000" quantity="100" tradePrice="200.0" closePrice="201.0" proceeds="-20000.0" ibCommission="-1.0" notes="O" />
        <Trade levelOfDetail="ORDER" assetCategory="STK" currency="USD" symbol="MSFT" dateTime="20250115;110000" quantity="50" tradePrice="400.0" closePrice="402.0" proceeds="-20000.0" ibCommission="-1.0" notes="O" />
        <Trade levelOfDetail="ORDER" assetCategory="STK" currency="USD" symbol="TSLA" dateTime="20250203;101500" quantity="-40" tradePrice="250.0" closePrice="248.0" proceeds="10000.0" ibCommission="-1.0" notes="O" />
        <Trade levelOfDetail="ORDER" assetCategory="OPT" currency="USD" symbol="AAPL 21MAR25 210 C" underlyingSymbol="AAPL" expiry="20250321" strike="210" putCall="C" multiplier="100" dateTime="20250210;100000" quantity="2" tradePrice="5.0" closePrice="5.2" proceeds="-1000.0" ibCommission="-1.5" notes="O" />
        <Trade levelOfDetail="ORDER" assetCategory="OPT" currency="USD" symbol="AAPL 21MAR25 210 C" underlyingSymbol="AAPL" expiry="20250321" strike="210" putCall="C" multiplier="100" dateTime="20250310;140000" quantity="-1" tradePrice="8.0" closePrice="8.1" proceeds="800.0" ibCommission="-1.0" notes="C" />
        <Trade levelOfDetail="ORDER" assetCategory="OPT" currency="USD" symbol="AAPL 21MAR25 210 C" underlyingSymbol="AAPL" expiry="20250321" strike="210" putCall="C" multiplier="100" dateTime="20250321;160000" quantity="-1" tradePrice="0.0" closePrice="0.0" proceeds="0.0" ibCommission="0.0" notes="C;Ep" />
        <Trade levelOfDetail="ORDER" assetCategory="STK" currency="USD" symbol="TSLA" dateTime="20250410;150000" quantity="40" tradePrice="230.0" closePrice="232.0" proceeds="-9200.0" ibCommission="-1.0" notes="C" />
        <Trade levelOfDetail="ORDER" assetCategory="STK" currency="USD" symbol="AAPL" dateTime="20250515;113000" quantity="-30" tradePrice="220.0" closePrice="219.0" proceeds="6600.0" ibCommission="-1.0" notes="C" />
      </Trades>
      <CashTransactions>
        <CashTransaction levelOfDetail="DETAIL" currency="USD" settleDate="20250103" type="Deposits/Withdrawals" amount="22000.0" description="Wire Deposit" />
        <CashTransaction levelOfDetail="DETAIL" currency="USD" settleDate="20250315" type="Dividends" symbol="AAPL" amount="25.0" description="AAPL Cash Dividend" />
        <CashTransaction levelOfDetail="DETAIL" currency="USD" settleDate="20250403" type="Broker Interest Paid" amount="-15.0" description="USD Debit Interest for Mar-2025" />
      </CashTransactions>
      <OpenPositions>
        <OpenPosition levelOfDetail="SUMMARY" assetCategory="STK" currency="USD" symbol="AAPL" reportDate="20250630" position="70" markPrice="225.0" />
        <OpenPosition levelOfDetail="SUMMARY" assetCategory="STK" currency="USD" symbol="MSFT" reportDate="20250630" position="50" markPrice="430.0" />
      </OpenPositions>
      <InterestAccruals>
        <InterestAccrualsCurrency currency="USD" endingAccrualBalance="-12.0" />
      </InterestAccruals>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
"""
        with tempfile.TemporaryDirectory() as tmp:
            xml_p = os.path.join(tmp, "sample_flex.xml")
            with open(xml_p, "w", encoding="utf-8") as f:
                f.write(xml_txt)
            self.assertEqual(detect_adapter(xml_p).name, "ibkr_flex")
            ledger = IBKRFlexAdapter().parse(xml_p)

        aapl = _make_series(self.dates, 198.0, drift=0.0010, phase=0.2)
        msft = _make_series(self.dates, 398.0, drift=0.0006, phase=1.0)
        tsla = _make_series(self.dates, 252.0, drift=-0.0005, phase=2.0)
        qqq = _make_series(self.dates, 500.0, drift=0.0007, phase=0.5)
        spy = _make_series(self.dates, 580.0, drift=0.0005, phase=0.4)
        sgov = _make_series(self.dates, 100.0, drift=0.00016, amp=0.0)
        bundle = PriceBundle(
            close={"AAPL": aapl, "MSFT": msft, "TSLA": tsla, "QQQ": qqq, "SPY": spy, "SGOV": sgov, "USDEUR=X": {d: 0.92 for d in self.dates}},
            adjclose={"AAPL": aapl, "MSFT": msft, "TSLA": tsla, "QQQ": qqq, "SPY": spy, "SGOV": sgov},
            currencies={"AAPL": "USD", "MSFT": "USD", "TSLA": "USD", "QQQ": "USD", "SPY": "USD", "SGOV": "USD"},
        )
        reg = SymbolRegistry(entries={
            "AAPL": {"name": "Apple", "themes": ["Tech"], "location": "USA"},
            "MSFT": {"name": "Microsoft", "themes": ["Cloud"], "location": "USA"},
            "TSLA": {"name": "Tesla", "themes": ["Auto"], "location": "USA"},
        })
        ctx, state, da, dd, html1, html2 = self._run_full_pipeline(ledger, bundle, registry=reg)
        self.assertEqual(ctx["base_cur"], "USD")
        self.assertTrue(da["has_options"])
        self.assertTrue(da["has_bs_option_marks"])
        self.assertEqual(len(da["opt_timing"]["rows"]), 2)
        self.assertIn('"code": "USD"', html1)
        self.assertIn('"symbol": "$"', html1)
        self.assertNotIn("€", html1)

    def test_02_flex_vs_ibkr_csv_replay_parity(self):
        """Stage C: Flex XML and English IBKR Activity CSV produce identical replayed daily positions, cash, and NAV."""
        xml_txt = """<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse queryName="Parity" type="AF">
  <FlexStatements count="1">
    <FlexStatement accountId="U0000002" fromDate="20250102" toDate="20250331">
      <AccountInformation currency="USD" accountType="Cash" />
      <CashReport><CashReportCurrency currency="USD" startingCash="10000" endingCash="4098" /></CashReport>
      <Trades>
        <Trade levelOfDetail="ORDER" assetCategory="STK" currency="USD" symbol="AAPL" dateTime="20250110;101522" quantity="30" tradePrice="200.0" closePrice="201.0" proceeds="-6000.0" ibCommission="-2.0" notes="O" />
      </Trades>
      <CashTransactions>
        <CashTransaction levelOfDetail="DETAIL" currency="USD" settleDate="20250214" type="Dividends" symbol="AAPL" amount="100.0" description="AAPL Dividend" />
      </CashTransactions>
      <OpenPositions><OpenPosition levelOfDetail="SUMMARY" assetCategory="STK" currency="USD" symbol="AAPL" reportDate="20250331" position="30" markPrice="210.0" /></OpenPositions>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
"""
        csv_txt = """Statement,Header,Field Name,Field Value
Statement,Data,Period,"January 2, 2025 - March 31, 2025"
Account Information,Header,Field Name,Field Value
Account Information,Data,Base Currency,USD
Account Information,Data,Account Type,Cash
Cash Report,Header,Currency Summary,Currency,Total
Cash Report,Data,Starting Cash,USD,10000
Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,C. Price,Proceeds,Comm/Fee,Basis,Realized P/L,MTM P/L,Code
Trades,Data,Order,Stocks,USD,AAPL,"2025-01-10, 10:15:00",30,200.0,201.0,-6000.0,-2.0,6002,0,30,O
Dividends,Header,Currency,Date,Description,Amount
Dividends,Data,USD,2025-02-14,AAPL(US0378331005) Cash Dividend,100.0
Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Mult,Cost Price,Cost Basis,Close Price,Value,Unrealized P/L,Code
Open Positions,Data,Summary,Stocks,USD,AAPL,30,1,200.06,6002,210.0,6300,298,
Forex Balances,Header,Asset Category,Currency,Description,Quantity,Cost Price,Cost Basis,Close Price,Value,Unrealized P/L,Code
Forex Balances,Data,Forex,USD,USD,4098,1,4098,1,4098,0,
"""
        with tempfile.TemporaryDirectory() as tmp:
            p_xml = os.path.join(tmp, "a.xml")
            p_csv = os.path.join(tmp, "a.csv")
            with open(p_xml, "w", encoding="utf-8") as f:
                f.write(xml_txt)
            with open(p_csv, "w", encoding="utf-8") as f:
                f.write(csv_txt)
            l_flex = IBKRFlexAdapter().parse(p_xml)
            l_csv = IBKRCSVAdapter().parse(p_csv)

        d_sub = _gen_weekdays("2025-01-02", "2025-03-31")
        bundle = PriceBundle(
            close={
                "AAPL": _make_series(d_sub, 200.0, drift=0.0008),
                "QQQ": _make_series(d_sub, 500.0, drift=0.0005),
                "SPY": _make_series(d_sub, 580.0, drift=0.0004),
                "SGOV": _make_series(d_sub, 100.0, drift=0.00015, amp=0.0),
                "USDEUR=X": {d: 0.92 for d in d_sub},
            },
            adjclose={
                "AAPL": _make_series(d_sub, 200.0, drift=0.0008),
                "QQQ": _make_series(d_sub, 500.0, drift=0.0005),
                "SPY": _make_series(d_sub, 580.0, drift=0.0004),
                "SGOV": _make_series(d_sub, 100.0, drift=0.00015, amp=0.0),
            },
        )
        ctx_f = build_market_context(l_flex, MemoryPriceProvider(bundle))
        ctx_c = build_market_context(l_csv, MemoryPriceProvider(bundle))
        st_f = run_replay(ctx_f)
        st_c = run_replay(ctx_c)
        self.assertEqual(st_f["days"], st_c["days"])
        for d in st_f["days"]:
            self.assertAlmostEqual(st_f["nav"][d], st_c["nav"][d], places=6)
        self.assertEqual(st_f["snaps"][-1]["pos"], st_c["snaps"][-1]["pos"])
        self.assertEqual(st_f["snaps"][-1]["cash"], st_c["snaps"][-1]["cash"])

    def test_03_gbp_london_pence_minor_currency_units(self):
        """GBP cash ISA with .L equities & GBP benchmarks quoted in GBp pence (must divide by 100!)."""
        iso, div = normalize_minor_currency("GBp")
        self.assertEqual((iso, div), ("GBP", 100.0))
        self.assertEqual(normalize_minor_currency("GBX"), ("GBP", 100.0))
        self.assertEqual(normalize_minor_currency("ZAc"), ("ZAR", 100.0))
        self.assertEqual(normalize_minor_currency("ILA"), ("ILS", 100.0))

        with tempfile.TemporaryDirectory() as tmp:
            # Generic CSV in GBP (trade prices in major GBP: £100/share)
            csv_p = os.path.join(tmp, "isa.csv")
            with open(csv_p, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["date", "kind", "symbol", "qty", "price", "proceeds", "fee", "currency", "fx_rate", "notes"])
                w.writerow(["2025-01-03", "deposit", "", "", "", "10000", "0", "GBP", "", "ISA deposit"])
                w.writerow(["2025-01-06", "buy", "AZN.L", "50", "100.0", "-5000", "-5", "GBP", "", ""])
                w.writerow(["2025-03-10", "buy", "SHEL.L", "100", "25.0", "-2500", "-5", "GBP", "", ""])
                w.writerow(["2025-05-12", "sell", "AZN.L", "-20", "112.0", "2240", "-5", "GBP", "", ""])
            ledger = GenericCSVAdapter().parse(csv_p, base_currency="GBP", account_type="cash")

            # Local CSV price file with ALL London tickers quoted in GBp pence (100x GBP!)
            px_p = os.path.join(tmp, "london_prices.csv")
            azn_gbp = _make_series(self.dates, 100.0, drift=0.001)
            shel_gbp = _make_series(self.dates, 25.0, drift=0.0006)
            cnx1_gbp = _make_series(self.dates, 900.0, drift=0.0005)
            csp1_gbp = _make_series(self.dates, 450.0, drift=0.0004)
            csh2_gbp = _make_series(self.dates, 1050.0, drift=0.00018, amp=0.0)
            with open(px_p, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["date", "ticker", "close", "adjclose", "currency"])
                for d in self.dates:
                    w.writerow([d, "AZN.L", azn_gbp[d] * 100.0, azn_gbp[d] * 100.0, "GBp"])
                    w.writerow([d, "SHEL.L", shel_gbp[d] * 100.0, shel_gbp[d] * 100.0, "GBp"])
                    w.writerow([d, "CNX1.L", cnx1_gbp[d] * 100.0, cnx1_gbp[d] * 100.0, "GBp"])
                    w.writerow([d, "CSP1.L", csp1_gbp[d] * 100.0, csp1_gbp[d] * 100.0, "GBp"])
                    w.writerow([d, "CSH2.L", csh2_gbp[d] * 100.0, csh2_gbp[d] * 100.0, "GBp"])
                    w.writerow([d, "GBPUSD=X", 1.27, 1.27, "USD"])

            prov = LocalPriceProvider(px_p)
            ctx = build_market_context(ledger, prov, end_date="2025-06-30")
            self.assertEqual(ctx["pricer"].currency_warnings, [])
            st = run_replay(ctx)
            # NAV should be ~£10,000-£12,000, NEVER £1,000,000 (which would happen without GBp÷100!)
            self.assertLess(st["recon"]["nav_end"], 15000.0)
            self.assertGreater(st["recon"]["nav_end"], 8000.0)
            da, internals = compute_decision_analysis(ctx, st)
            dd = compute_deep_dive(ctx, st, da)
            ok, _, fails = run_guardrails(st, da, dd, internals)
            self.assertTrue(ok, fails)
            self.assertEqual(fmt_money(-0.1, ctx["cur_spec"]), "£0")
            self.assertEqual(fmt_money(1234, ctx["cur_spec"]), "+£1,234")

    def test_04_chf_usd_triangulation_and_synthesized_benchmarks(self):
        """CHF base currency holding JPY + USD equities via USD FX triangulation and synthesized QQQ/SPY TR."""
        ledger = normalize_ledger({
            "meta": {"broker": "generic_csv", "base_currency": "CHF", "account_type": "cash", "fidelity_mode": "full_ledger", "start_date": "2025-01-02", "end_date": "2025-06-30"},
            "opening": {"positions": {}, "cash": {"CHF": 20000.0}},
            "events": [
                {"date": "2025-01-06", "kind": "fx", "base_cur": "CHF", "quote_cur": "USD", "base_qty": -9000.0, "quote_proceeds": 10000.0, "commission_base": -2.0},
                {"date": "2025-01-06", "kind": "trade", "asset_class": "STK", "symbol": "NVDA", "currency": "USD", "qty": 50, "price": 140.0, "proceeds": -7000.0, "commission": -1.0},
                {"date": "2025-01-10", "kind": "fx", "base_cur": "CHF", "quote_cur": "JPY", "base_qty": -5000.0, "quote_proceeds": 850000.0, "commission_base": -2.0},
                {"date": "2025-01-10", "kind": "trade", "asset_class": "STK", "symbol": "7203.T", "currency": "JPY", "qty": 200, "price": 3000.0, "proceeds": -600000.0, "commission": -500.0},
                {"date": "2025-04-15", "kind": "trade", "asset_class": "STK", "symbol": "NVDA", "currency": "USD", "qty": -20, "price": 155.0, "proceeds": 3100.0, "commission": -1.0},
            ],
        })
        # Deliberately omit direct CHFJPY=X / JPYCHF=X so FXEngine MUST triangulate JPY -> USD -> CHF!
        bundle = PriceBundle(
            close={
                "NVDA": _make_series(self.dates, 140.0, drift=0.0012),
                "7203.T": _make_series(self.dates, 3000.0, drift=0.0004),
                "QQQ": _make_series(self.dates, 500.0, drift=0.0006),
                "SPY": _make_series(self.dates, 580.0, drift=0.0005),
                "USDCHF=X": _make_series(self.dates, 0.90, drift=-0.0001, amp=0.005),
                "USDJPY=X": _make_series(self.dates, 155.0, drift=0.0001, amp=0.005),
            },
            adjclose={
                "NVDA": _make_series(self.dates, 140.0, drift=0.0012),
                "7203.T": _make_series(self.dates, 3000.0, drift=0.0004),
                "QQQ": _make_series(self.dates, 500.0, drift=0.0006),
                "SPY": _make_series(self.dates, 580.0, drift=0.0005),
            },
        )
        ctx, state, da, dd, html1, html2 = self._run_full_pipeline(ledger, bundle)
        self.assertEqual(da["benchmarks"]["ndx"]["mode"], "synth_usd")
        self.assertEqual(da["benchmarks"]["rf"]["mode"], "policy_rate")
        self.assertIn("CHF", html1)
        self.assertIn("In $ (USD)", html2)

    def test_05_stock_split_unadjustment_and_pre_split_option(self):
        """4:1 stock split: Yahoo closes already split-adjusted; engine restores pre-split closes & multiplies shares 4x."""
        split_d = "2025-04-01"
        # True unadjusted price path smoothly around $400 pre-split -> $100 post-split
        raw_unadj = _make_series(self.dates, 400.0, drift=0.0005, amp=0.005)
        # Yahoo returns ALREADY split-adjusted closes (pre-split divided by 4!)
        yahoo_close = {d: (v / 4.0) for d, v in raw_unadj.items()}
        ledger = normalize_ledger({
            "meta": {"broker": "generic_csv", "base_currency": "USD", "account_type": "cash", "fidelity_mode": "full_ledger", "start_date": "2025-01-02", "end_date": "2025-06-30"},
            "opening": {"positions": {}, "cash": {"USD": 20000.0}},
            "events": [
                {"date": "2025-01-10", "kind": "trade", "asset_class": "STK", "symbol": "SPLT", "currency": "USD", "qty": 25, "price": raw_unadj["2025-01-10"], "proceeds": -25 * raw_unadj["2025-01-10"], "commission": -1.0},
                # Pre-split option with strike $410 (only makes sense against un-adjusted ~$400 underlying!)
                {"date": "2025-02-03", "kind": "trade", "asset_class": "OPT", "symbol": "SPLT 21MAR25 410 C", "currency": "USD", "qty": 1, "price": 12.0, "proceeds": -1200.0, "commission": -1.0, "codes": ["O"]},
                {"date": "2025-03-10", "kind": "trade", "asset_class": "OPT", "symbol": "SPLT 21MAR25 410 C", "currency": "USD", "qty": -1, "price": 15.0, "proceeds": 1500.0, "commission": -1.0, "codes": ["C"]},
                # Post-split sale of 40 post-split shares (= 10 pre-split shares) at ~$105
                {"date": "2025-05-15", "kind": "trade", "asset_class": "STK", "symbol": "SPLT", "currency": "USD", "qty": -40, "price": yahoo_close["2025-05-15"], "proceeds": 40 * yahoo_close["2025-05-15"], "commission": -1.0},
            ],
            "corp_actions": [{"date": split_d, "kind": "split", "symbol": "SPLT", "ratio": 4.0}],
        })
        bundle = PriceBundle(
            close={
                "SPLT": yahoo_close,
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
                "USDEUR=X": {d: 0.92 for d in self.dates},
            },
            adjclose={
                "SPLT": yahoo_close,
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
            },
            splits={"SPLT": [(split_d, 4.0)]},
        )
        ctx, state, da, dd, _, _ = self._run_full_pipeline(ledger, bundle)
        # Pre-split price must be restored (~$400, NOT ~$100) and post-split qty must be 25*4 - 40 = 60
        self.assertAlmostEqual(ctx["pricer"].stock_px("SPLT", dt.date(2025, 3, 28)), raw_unadj["2025-03-28"], places=3)
        self.assertAlmostEqual(ctx["pricer"].stock_px("SPLT", dt.date(2025, 4, 1)), yahoo_close["2025-04-01"], places=3)
        self.assertEqual(state["snaps"][-1]["pos"]["SPLT"], 60.0)
        # Zero artificial NAV jump across the split date!
        nav_pre = state["nav"][dt.date(2025, 3, 31)]
        nav_post = state["nav"][dt.date(2025, 4, 1)]
        self.assertLess(abs(nav_post - nav_pre) / nav_pre, 0.03)
        # Correlation/volatility inputs stay on one share basis (no artificial -75% "return" on the split date)
        c_dates = dd["corr"]["dates"]
        c_px = dd["corr"]["px"]["SPLT"]
        i_split = c_dates.index(split_d)
        self.assertLess(abs(c_px[i_split] / c_px[i_split - 1] - 1.0), 0.03)

    def test_06_corp_actions_and_withdrawal(self):
        """Rename, spinoff, merger (stock+cash), delisting, and a large mid-year withdrawal."""
        ledger = normalize_ledger({
            "meta": {"broker": "generic_csv", "base_currency": "USD", "account_type": "cash", "fidelity_mode": "full_ledger", "start_date": "2025-01-02", "end_date": "2025-06-30"},
            "opening": {"positions": {}, "cash": {"USD": 30000.0}},
            "events": [
                {"date": "2025-01-06", "kind": "trade", "asset_class": "STK", "symbol": "OLDT", "currency": "USD", "qty": 50, "price": 100.0, "proceeds": -5000.0, "commission": -1.0},
                {"date": "2025-01-06", "kind": "trade", "asset_class": "STK", "symbol": "PAR", "currency": "USD", "qty": 40, "price": 100.0, "proceeds": -4000.0, "commission": -1.0},
                {"date": "2025-01-06", "kind": "trade", "asset_class": "STK", "symbol": "TARG", "currency": "USD", "qty": 20, "price": 50.0, "proceeds": -1000.0, "commission": -1.0},
                {"date": "2025-01-06", "kind": "trade", "asset_class": "STK", "symbol": "DEAD", "currency": "USD", "qty": 10, "price": 20.0, "proceeds": -200.0, "commission": -1.0},
                {"date": "2025-04-01", "kind": "deposit", "currency": "USD", "amount": -8000.0, "description": "Mid-year withdrawal"},
            ],
            "corp_actions": [
                {"date": "2025-02-10", "kind": "rename", "old_symbol": "OLDT", "new_symbol": "NEWT"},
                {"date": "2025-03-10", "kind": "spinoff", "parent_symbol": "PAR", "child_symbol": "CHD", "child_qty": 10.0, "cost_alloc_pct": 0.25},
                {"date": "2025-04-15", "kind": "merger", "old_symbol": "TARG", "new_symbol": "ACQ", "share_ratio": 0.5, "cash_per_share": 10.0, "currency": "USD"},
                {"date": "2025-05-01", "kind": "delisting", "symbol": "DEAD", "final_price": 5.0, "currency": "USD"},
            ],
        })
        bundle = PriceBundle(
            close={
                "OLDT": _make_series(self.dates, 100.0, drift=0.0005),
                "NEWT": _make_series(self.dates, 100.0, drift=0.0005),
                "PAR": _make_series(self.dates, 100.0, drift=0.0003),
                "CHD": _make_series(self.dates, 80.0, drift=0.0006),
                "TARG": _make_series(self.dates, 50.0, drift=0.0002),
                "ACQ": _make_series(self.dates, 85.0, drift=0.0004),
                "DEAD": _make_series(self.dates, 20.0, drift=-0.005),
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
                "USDEUR=X": {d: 0.92 for d in self.dates},
            },
            adjclose={
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
            },
        )
        _, state, _, dd, _, _ = self._run_full_pipeline(ledger, bundle)
        end_pos = state["snaps"][-1]["pos"]
        self.assertNotIn("OLDT", end_pos)
        self.assertEqual(end_pos["NEWT"], 50.0)
        self.assertEqual(end_pos["CHD"], 10.0)
        self.assertEqual(end_pos["ACQ"], 10.0)
        self.assertNotIn("DEAD", end_pos)
        self.assertLess(dd["meta"]["ext_dep"], 0.0)

    def test_07_opening_cost_basis_and_opening_options_non100_multiplier(self):
        """Opening positions with historical cost_basis/open_date + opening option with multiplier=50."""
        ledger = normalize_ledger({
            "meta": {"broker": "generic_csv", "base_currency": "USD", "account_type": "cash", "fidelity_mode": "full_ledger", "start_date": "2025-01-02", "end_date": "2025-06-30"},
            "opening": {
                "positions": {
                    "AAPL": {"qty": 100, "currency": "USD", "asset_class": "STK", "multiplier": 1, "mark_price": 240.0, "cost_basis": 12000.0, "open_date": "2022-05-10"},
                    "MINI 21FEB25 100 C": {
                        "qty": 2, "currency": "USD", "asset_class": "OPT", "multiplier": 50, "mark_price": 6.0,
                        "opt_spec": {"underlying": "MINI", "expiry": "2025-02-21", "strike": 100.0, "right": "C", "multiplier": 50},
                    },
                },
                "cash": {"USD": 5000.0},
            },
            "events": [
                {"date": "2025-02-14", "kind": "trade", "asset_class": "OPT", "symbol": "MINI 21FEB25 100 C", "currency": "USD", "multiplier": 50, "qty": -2, "price": 9.0, "proceeds": 900.0, "commission": -1.0, "codes": ["C"],
                 "opt_spec": {"underlying": "MINI", "expiry": "2025-02-21", "strike": 100.0, "right": "C", "multiplier": 50}},
                {"date": "2025-03-10", "kind": "trade", "asset_class": "STK", "symbol": "AAPL", "currency": "USD", "qty": -50, "price": 235.0, "proceeds": 11750.0, "commission": -1.0},
            ],
        })
        bundle = PriceBundle(
            close={
                "AAPL": _make_series(self.dates, 240.0, drift=-0.0002),
                "MINI": _make_series(self.dates, 102.0, drift=0.0008),
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
                "USDEUR=X": {d: 0.92 for d in self.dates},
            },
            adjclose={
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
            },
        )
        _, _, _, dd, _, _ = self._run_full_pipeline(ledger, bundle)
        aapl_trade = next(t for t in dd["trades"] if t["sym"] == "AAPL")
        # Period P&L on AAPL sale is negative (sold at 235 vs Jan 2 mark 240), while historical P&L is strongly positive (~+$5750 vs $120 cost)!
        self.assertLess(aapl_trade["pnl"], 0.0)
        self.assertGreater(aapl_trade["hist_pnl"], 5000.0)
        self.assertGreater(aapl_trade["hist_days"], 900.0)

    def test_08_trade_only_zero_options_fifo(self):
        """Trade-only Generic CSV (no deposits/cash), zero options, FIFO cost basis."""
        with tempfile.TemporaryDirectory() as tmp:
            csv_p = os.path.join(tmp, "trades_only.csv")
            with open(csv_p, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["date", "kind", "symbol", "qty", "price", "proceeds", "fee", "currency", "fx_rate", "notes"])
                w.writerow(["2025-01-06", "buy", "GOOGL", "20", "180.0", "-3600", "-1", "USD", "", ""])
                w.writerow(["2025-02-03", "buy", "GOOGL", "20", "200.0", "-4000", "-1", "USD", "", ""])
                w.writerow(["2025-04-14", "sell", "GOOGL", "-20", "210.0", "4200", "-1", "USD", "", ""])
            ledger = GenericCSVAdapter().parse(csv_p, base_currency="USD")
        self.assertEqual(ledger["meta"]["fidelity_mode"], "trade_only")
        bundle = PriceBundle(
            close={
                "GOOGL": _make_series(self.dates, 180.0, drift=0.0012),
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
                "USDEUR=X": {d: 0.92 for d in self.dates},
            },
            adjclose={
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
            },
        )
        _, state, da, dd, html1, html2 = self._run_full_pipeline(ledger, bundle, cost_basis="FIFO")
        self.assertTrue(state["trade_only"])
        self.assertFalse(da["has_options"])
        self.assertEqual(dd["meta"]["cost_basis_method"], "FIFO")
        # FIFO sells the first 20 shares bought at $180 -> ~$600 realized profit (vs WAC avg $190 -> ~$400)
        self.assertAlmostEqual(dd["trades"][0]["pnl"], 598.0, delta=5.0)
        self.assertIn("Trade-only mode:", html1)
        self.assertIn("Trade-only mode:", html2)

    def test_09_overlay_merge_skips_in_statement_rows(self):
        """Post-statement --overlay skips rows <= reconciliation.as_of and appends rows > as_of."""
        base_ledger = normalize_ledger({
            "meta": {"broker": "ibkr_csv", "base_currency": "USD", "start_date": "2025-01-02", "end_date": "2025-05-30"},
            "opening": {"positions": {}, "cash": {"USD": 10000.0}},
            "events": [
                {"date": "2025-05-15", "kind": "trade", "asset_class": "STK", "symbol": "AAPL", "currency": "USD", "qty": 10, "price": 200.0, "proceeds": -2000.0, "commission": -1.0},
            ],
            "reconciliation": {"as_of": "2025-05-30", "positions": {"AAPL": 10}, "cash": {"USD": 7999.0}},
        })
        with tempfile.TemporaryDirectory() as tmp:
            ov_p = os.path.join(tmp, "manual.json")
            with open(ov_p, "w", encoding="utf-8") as f:
                json.dump({
                    "source": "App fills",
                    "trades": [
                        {"date": "2025-05-20", "cat": "Stocks", "cur": "USD", "sym": "AAPL", "qty": 5, "price": 205.0, "proceeds": -1025.0, "comm": -1.0},
                        {"date": "2025-06-02", "cat": "Stocks", "cur": "USD", "sym": "AAPL", "qty": 5, "price": 210.0, "proceeds": -1050.0, "comm": -1.0},
                    ],
                }, f)
            ov_ev, ov_info = load_overlay_events(ov_p, base_currency="USD")
            merged, added, ignored = merge_overlay_events(base_ledger, ov_ev, overlay_info=ov_info)
        self.assertEqual(added, 1)
        self.assertEqual(ignored, 1)
        self.assertEqual(merged["meta"]["end_date"], "2025-06-02")

    def test_10_reject_crypto_unsupported_assets_and_weekend_trades(self):
        """Validator hard-errors on Spot Crypto, Futures/CFDs/Bonds, and weekend trades."""
        for bad_ev in [
            {"date": "2025-01-06", "kind": "trade", "asset_class": "CRYPTO", "symbol": "BTC-USD", "currency": "USD", "qty": 0.5, "price": 90000, "proceeds": -45000},
            {"date": "2025-01-06", "kind": "trade", "asset_class": "STK", "symbol": "ETH-USD", "currency": "USD", "qty": 1, "price": 3000, "proceeds": -3000},
            {"date": "2025-01-06", "kind": "trade", "asset_class": "FUT", "symbol": "ESH5", "currency": "USD", "qty": 1, "price": 6000, "proceeds": 0},
            {"date": "2025-01-11", "kind": "trade", "asset_class": "STK", "symbol": "AAPL", "currency": "USD", "qty": 10, "price": 200, "proceeds": -2000},  # Saturday!
        ]:
            led = normalize_ledger({
                "meta": {"broker": "generic_csv", "base_currency": "USD", "start_date": "2025-01-02", "end_date": "2025-01-20"},
                "opening": {"positions": {}, "cash": {"USD": 50000.0}},
                "events": [bad_ev],
            })
            errs, _, _ = validate_ledger(led)
            self.assertTrue(len(errs) > 0, f"Expected validation error for {bad_ev}")

    def test_11_currency_mismatch_guard(self):
        """MarketPricer flags Yahoo meta.currency != ledger trade currency."""
        ledger = normalize_ledger({
            "meta": {"broker": "generic_csv", "base_currency": "EUR", "account_type": "cash", "fidelity_mode": "full_ledger", "start_date": "2025-01-02", "end_date": "2025-03-31"},
            "opening": {"positions": {}, "cash": {"EUR": 10000.0}},
            "events": [
                {"date": "2025-01-06", "kind": "trade", "asset_class": "STK", "symbol": "CSPX", "currency": "EUR", "qty": 10, "price": 500.0, "proceeds": -5000.0, "commission": -1.0},
            ],
        })
        d_sub = _gen_weekdays("2025-01-02", "2025-03-31")
        bundle = PriceBundle(
            close={
                "CSPX": _make_series(d_sub, 540.0),
                "ANAV.DE": _make_series(d_sub, 200.0),
                "SXR8.DE": _make_series(d_sub, 550.0),
                "XEON.DE": _make_series(d_sub, 145.0, drift=0.0001, amp=0.0),
                "EURUSD=X": {d: 1.08 for d in d_sub},
            },
            currencies={"CSPX": "USD"},  # Mismatch vs EUR ledger!
        )
        ctx = build_market_context(ledger, MemoryPriceProvider(bundle))
        self.assertTrue(any("Currency mismatch" in w for w in ctx["pricer"].currency_warnings))

    def test_12_live_rf_etf_presets_and_policy_rate_disclosure(self):
        """CAD/AUD/HKD use live overnight ETF presets; CHF static policy-rate fallback is disclosed in 0_info.md."""
        from portfolio_review.cli import _build_info_md
        from portfolio_review.market.benchmarks import get_benchmark_specs

        self.assertEqual(get_benchmark_specs("CAD")["rf"]["ticker"], "CMR.TO")
        self.assertEqual(get_benchmark_specs("CAD")["rf"]["mode"], "direct")
        self.assertEqual(get_benchmark_specs("AUD")["rf"]["ticker"], "AAA.AX")
        self.assertEqual(get_benchmark_specs("HKD")["rf"]["ticker"], "3053.HK")
        self.assertEqual(get_benchmark_specs("CHF")["rf"]["mode"], "policy_rate")

        # Full CAD run using CMR.TO live-ETF preset + synthesized QQQ/SPY TR
        d_sub = _gen_weekdays("2025-01-02", "2025-03-31")
        ledger_cad = normalize_ledger({
            "meta": {"broker": "generic_csv", "base_currency": "CAD", "account_type": "cash", "fidelity_mode": "full_ledger", "start_date": "2025-01-02", "end_date": "2025-03-31"},
            "opening": {"positions": {}, "cash": {"CAD": 20000.0}},
            "events": [
                {"date": "2025-01-06", "kind": "trade", "asset_class": "STK", "symbol": "RY.TO", "currency": "CAD", "qty": 50, "price": 170.0, "proceeds": -8500.0, "commission": -5.0},
            ],
        })
        bundle_cad = PriceBundle(
            close={
                "RY.TO": _make_series(d_sub, 170.0, drift=0.0005),
                "QQQ": _make_series(d_sub, 500.0, drift=0.0004),
                "SPY": _make_series(d_sub, 580.0, drift=0.0003),
                "CMR.TO": _make_series(d_sub, 50.0, drift=0.0, amp=0.0),
                "USDCAD=X": {d: 1.40 for d in d_sub},
            },
            adjclose={
                "RY.TO": _make_series(d_sub, 170.0, drift=0.0005),
                "QQQ": _make_series(d_sub, 500.0, drift=0.0004),
                "SPY": _make_series(d_sub, 580.0, drift=0.0003),
                "CMR.TO": _make_series(d_sub, 50.0, drift=0.00012, amp=0.0),
                "USDCAD=X": {d: 1.40 for d in d_sub},
            },
            currencies={"RY.TO": "CAD", "QQQ": "USD", "SPY": "USD", "CMR.TO": "CAD"},
        )
        ctx_cad, st_cad, da_cad, dd_cad, _, _ = self._run_full_pipeline(ledger_cad, bundle_cad)
        info_cad = _build_info_md(ctx_cad, st_cad, da_cad, dd_cad, ["0_info.md", "1_decision_analysis.html", "2_deep_dive.html"])
        self.assertIn("CMR.TO TR", info_cad)
        self.assertNotIn("static policy-rate fallback", info_cad)

        # CHF run should clearly disclose the static policy-rate fallback in 0_info.md
        ledger_chf = normalize_ledger({
            "meta": {"broker": "generic_csv", "base_currency": "CHF", "account_type": "cash", "fidelity_mode": "full_ledger", "start_date": "2025-01-02", "end_date": "2025-03-31"},
            "opening": {"positions": {}, "cash": {"CHF": 20000.0}},
            "events": [
                {"date": "2025-01-06", "kind": "trade", "asset_class": "STK", "symbol": "NESN.SW", "currency": "CHF", "qty": 50, "price": 80.0, "proceeds": -4000.0, "commission": -5.0},
            ],
        })
        bundle_chf = PriceBundle(
            close={
                "NESN.SW": _make_series(d_sub, 80.0, drift=0.0004),
                "QQQ": _make_series(d_sub, 500.0, drift=0.0004),
                "SPY": _make_series(d_sub, 580.0, drift=0.0003),
                "USDCHF=X": {d: 0.90 for d in d_sub},
            },
            currencies={"NESN.SW": "CHF", "QQQ": "USD", "SPY": "USD"},
        )
        ctx_chf, st_chf, da_chf, dd_chf, _, _ = self._run_full_pipeline(ledger_chf, bundle_chf)
        info_chf = _build_info_md(ctx_chf, st_chf, da_chf, dd_chf, ["0_info.md", "1_decision_analysis.html", "2_deep_dive.html"])
        self.assertIn("static policy-rate fallback", info_chf)
        self.assertIn("workspace/config.json", info_chf)

    def test_13_itm_call_exercised_into_stock(self):
        """Long call auto-exercised at expiry (IBKR 'Ex'): option leg at 0 + stock bought at strike, legs conserve."""
        stk = _make_series(self.dates, 100.0, drift=0.0012, amp=0.01)
        exp_d = "2025-04-18"
        strike = 100.0
        self.assertGreater(stk[exp_d], strike + 1.0)  # finishes in the money
        intrinsic = round(stk[exp_d] - strike, 2)
        ledger = normalize_ledger({
            "meta": {"broker": "generic_csv", "base_currency": "USD", "account_type": "margin", "fidelity_mode": "full_ledger", "start_date": "2025-01-02", "end_date": "2025-06-30"},
            "opening": {"positions": {}, "cash": {"USD": 20000.0}},
            "events": [
                {"date": "2025-01-10", "kind": "trade", "asset_class": "STK", "symbol": "EXRC", "currency": "USD", "qty": 50, "price": stk["2025-01-10"], "proceeds": -50 * stk["2025-01-10"], "commission": -1.0},
                {"date": "2025-02-03", "kind": "trade", "asset_class": "OPT", "symbol": "EXRC 18APR25 100 C", "currency": "USD", "qty": 2, "price": 6.0, "proceeds": -1200.0, "commission": -2.0, "codes": ["O"]},
                {"date": "2025-03-10", "kind": "trade", "asset_class": "OPT", "symbol": "EXRC 18APR25 100 C", "currency": "USD", "qty": -1, "price": 9.0, "proceeds": 900.0, "commission": -1.0, "codes": ["C"]},
                {"date": exp_d, "kind": "trade", "asset_class": "OPT", "symbol": "EXRC 18APR25 100 C", "currency": "USD", "qty": -1, "price": 0.0, "proceeds": 0.0, "commission": 0.0, "codes": ["C", "Ex"]},
                {"date": exp_d, "kind": "trade", "asset_class": "STK", "symbol": "EXRC", "currency": "USD", "qty": 100, "price": strike, "proceeds": -100 * strike, "commission": 0.0, "codes": ["O", "Ex"]},
            ],
        })
        bundle = PriceBundle(
            close={
                "EXRC": stk,
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
                "USDEUR=X": {d: 0.92 for d in self.dates},
            },
            adjclose={
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
            },
        )
        _, state, da, _, _, _ = self._run_full_pipeline(ledger, bundle)
        self.assertEqual(state["snaps"][-1]["pos"]["EXRC"], 150.0)
        self.assertNotIn("EXRC 18APR25 100 C", state["snaps"][-1]["pos"])
        rows = {r["d"]: r for r in da["opt_timing"]["rows"]}
        # Exercising at expiry == holding to expiry; realized = half the premium paid (+ fees) + intrinsic handed to stock
        self.assertEqual(rows[exp_d]["vs_expiry_base"], 0)
        self.assertEqual(rows[exp_d]["realized_base"], round(-600.0 - 1.0 + intrinsic * 100.0))

    def test_14_pre_split_buy_scored_on_post_split_shares(self):
        """A buy made before a 10:1 split must be frozen as 10x the shares at the post-split end price."""
        split_d = "2025-04-01"
        raw_unadj = _make_series(self.dates, 900.0, drift=0.0004, amp=0.01)
        yahoo_close = {d: v / 10.0 for d, v in raw_unadj.items()}
        buy_d = "2025-01-10"
        ledger = normalize_ledger({
            "meta": {"broker": "generic_csv", "base_currency": "USD", "account_type": "cash", "fidelity_mode": "full_ledger", "start_date": "2025-01-02", "end_date": "2025-06-30"},
            "opening": {"positions": {}, "cash": {"USD": 30000.0}},
            "events": [
                {"date": buy_d, "kind": "trade", "asset_class": "STK", "symbol": "SPLX", "currency": "USD", "qty": 20, "price": raw_unadj[buy_d], "proceeds": -20 * raw_unadj[buy_d], "commission": 0.0},
            ],
            "corp_actions": [{"date": split_d, "kind": "split", "symbol": "SPLX", "ratio": 10.0}],
        })
        bundle = PriceBundle(
            close={
                "SPLX": yahoo_close,
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
                "USDEUR=X": {d: 0.92 for d in self.dates},
            },
            adjclose={
                "QQQ": _make_series(self.dates, 500.0, drift=0.0005),
                "SPY": _make_series(self.dates, 580.0, drift=0.0004),
                "SGOV": _make_series(self.dates, 100.0, drift=0.00015, amp=0.0),
            },
            splits={"SPLX": [(split_d, 10.0)]},
        )
        _, state, da, _, _, _ = self._run_full_pipeline(ledger, bundle)
        self.assertEqual(state["snaps"][-1]["pos"]["SPLX"], 200.0)
        # vs. Cash (0%): the buy's value = 200 post-split shares at the end close - cost (no pre-split 20-share undercount)
        expected = 200 * yahoo_close[self.dates[-1]] - 20 * raw_unadj[buy_d]
        by_sym = {r["sym"]: r for r in da["cf"]["cash"]["by_symbol"]}
        self.assertLess(abs(by_sym["SPLX"]["buy"] - expected), 2.0)


class TestYahooDownloadErrors(unittest.TestCase):
    """Price downloads when Python cannot verify Yahoo's TLS certificate (no network used)."""

    CERT_ERR = "certificate verify failed: unable to get local issuer certificate"

    def _cert_error(self):
        return urllib.error.URLError(ssl.SSLCertVerificationError(1, self.CERT_ERR))

    def test_15_cert_error_falls_back_to_system_ca_once(self):
        """A certificate failure switches once to the system CA bundle; later tickers reuse it."""
        payload = {"chart": {"result": [{
            "meta": {"gmtoffset": 0, "currency": "USD"},
            "timestamp": [1736121600, 1736208000],  # 2025-01-06, 2025-01-07 (UTC)
            "indicators": {"quote": [{"close": [500.0, 505.0]}], "adjclose": [{"adjclose": [500.0, 505.0]}]},
        }]}}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return json.dumps(payload).encode("utf-8")

        system_ctx = object()
        contexts = []

        def fake_urlopen(req, timeout=None, context=None):
            contexts.append(context)
            if context is not system_ctx:
                raise self._cert_error()
            return _Resp()

        prov = fetch.YahooProvider(retries=1, sleep_sec=0)
        with mock.patch.object(fetch, "_system_ca_context", return_value=system_ctx), \
                mock.patch.object(fetch.urllib.request, "urlopen", side_effect=fake_urlopen):
            res1, err1 = prov._fetch_one("QQQ", 1736000000, 1736300000)
            res2, err2 = prov._fetch_one("SPY", 1736000000, 1736300000)

        self.assertIsNone(err1)
        self.assertIsNone(err2)
        self.assertEqual(res1[0], {"2025-01-06": 500.0, "2025-01-07": 505.0})
        self.assertTrue(prov._ssl_fallback_used)
        # QQQ: default store fails, system store succeeds. SPY: system store straight away.
        self.assertEqual(len(contexts), 3)
        self.assertIs(contexts[1], system_ctx)
        self.assertIs(contexts[2], system_ctx)

    def test_16_non_cert_error_keeps_default_store(self):
        """Network errors other than certificates do not switch the certificate store."""
        prov = fetch.YahooProvider(retries=2, sleep_sec=0)
        with mock.patch.object(fetch, "_system_ca_context") as system_ca, \
                mock.patch.object(fetch.urllib.request, "urlopen", side_effect=urllib.error.URLError("timed out")), \
                mock.patch.object(fetch.time, "sleep"):
            res, err = prov._fetch_one("QQQ", 1, 2)
        self.assertIsNone(res)
        self.assertIn("timed out", err)
        self.assertFalse(prov._ssl_fallback_used)
        system_ca.assert_not_called()

    def test_17_cert_error_on_both_stores_stops_after_retries(self):
        """If the system store fails too, the download gives up after the normal retries (no loop)."""
        calls = []

        def always_cert_error(req, timeout=None, context=None):
            calls.append(context)
            raise self._cert_error()

        prov = fetch.YahooProvider(retries=2, sleep_sec=0)
        with mock.patch.object(fetch, "_system_ca_context", return_value=object()), \
                mock.patch.object(fetch.urllib.request, "urlopen", side_effect=always_cert_error), \
                mock.patch.object(fetch.time, "sleep"):
            res, err = prov._fetch_one("QQQ", 1, 2)
        self.assertIsNone(res)
        self.assertIn("certificate verify failed", err)
        self.assertEqual(len(calls), 3)  # attempt 1: default + system store; attempt 2: system store

    def test_18_build_reports_missing_prices_without_traceback(self):
        """`build` stops with the cause and the fixes when every download fails, instead of a KeyError."""
        cert_err = f"<urlopen error [SSL: CERTIFICATE_VERIFY_FAILED] {self.CERT_ERR}>"

        class _FailingYahoo(PriceProvider):
            def __init__(self, *args, **kwargs):
                self.last_errors = {}

            def fetch_many(self, tickers, start_date, end_date):
                bundle = PriceBundle()
                for t in tickers:
                    bundle.errors[t] = cert_err
                self.last_errors = dict(bundle.errors)
                return bundle

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        demo_xml = os.path.join(repo_root, "examples", "demo_ibkr_flex.xml")
        with tempfile.TemporaryDirectory() as td:
            ledger_path = os.path.join(td, "ledger.json")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["import", demo_xml, "--out", ledger_path]), 0)
            err = io.StringIO()
            with mock.patch.object(cli, "YahooProvider", _FailingYahoo), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = cli.main([
                    "build", "--ledger", ledger_path,
                    "--cache", os.path.join(td, "price_cache.json"), "--out", os.path.join(td, "out"),
                ])
        msg = err.getvalue()
        self.assertEqual(rc, 1)
        self.assertIn("market data is missing", msg)
        self.assertIn("QQQ", msg)
        self.assertIn("SSL_CERT_FILE=/etc/ssl/cert.pem", msg)
        self.assertNotIn("Traceback", msg)
        # Unrelated KeyErrors are not disguised as missing data
        self.assertIsNone(cli.missing_market_data_message(KeyError("unrelated"), {}))

    def test_19_build_writes_one_html_with_home_page(self):
        """build writes a single HTML file: a home page opening each page, each with a Home button."""
        import html as html_lib

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        ex = os.path.join(repo_root, "examples")
        with tempfile.TemporaryDirectory() as td:
            ledger_path = os.path.join(td, "ledger.json")
            out_dir = os.path.join(td, "out")
            os.makedirs(out_dir)
            # Separate page files left by an earlier version are removed
            for old in ("1_decision_analysis.html", "2_deep_dive.html"):
                with open(os.path.join(out_dir, old), "w", encoding="utf-8") as f:
                    f.write("old")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["import", os.path.join(ex, "demo_ibkr_flex.xml"), "--out", ledger_path]), 0)
                rc = cli.main([
                    "build", "--ledger", ledger_path, "--symbols", os.path.join(ex, "demo_symbols.json"),
                    "--prices", os.path.join(ex, "demo_prices.csv"), "--skip-fetch",
                    "--cache", os.path.join(td, "price_cache.json"), "--out", out_dir,
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(sorted(os.listdir(out_dir)), ["0_info.md", "decision_ledger.csv", "portfolio_review.html"])
            with open(os.path.join(out_dir, "portfolio_review.html"), encoding="utf-8") as f:
                report = f.read()
            with open(os.path.join(out_dir, "0_info.md"), encoding="utf-8") as f:
                self.assertIn("`portfolio_review.html`", f.read())

        self.assertIn('href="#decision"', report)
        self.assertIn('href="#deep-dive"', report)
        # Only the home page script runs at top level; each page sits escaped in its own frame
        self.assertEqual(report.count("<script"), 1)
        docs = re.findall(r'<iframe class="pr-frame" id="frame-([a-z-]+)"[^>]* data-doc="([^"]*)"', report)
        self.assertEqual([d[0] for d in docs], ["decision", "deep-dive"])
        titles = ["Portfolio Decision &amp; Counterfactual Analysis", "Portfolio Deep Dive &amp; Risk Analysis"]
        for (_, doc), title in zip(docs, titles):
            page = html_lib.unescape(doc)
            self.assertTrue(page.startswith("<!doctype html>"))
            self.assertIn(f"<h1>{title}</h1>", page)
            self.assertEqual(page.count("portfolio-review:home"), 1)
            self.assertEqual(page.count('id="themeToggle"'), 1)
            self.assertIn("</html>", page)


if __name__ == "__main__":
    unittest.main()
