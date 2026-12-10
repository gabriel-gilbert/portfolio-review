"""Stock, ETF, proxy, mark-interpolated, and Black-Scholes IV-calibrated option pricer."""
import bisect
import datetime as dt
import math

from portfolio_review.market.fetch import Series


def _ncdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes(spot, strike, t_yrs, vol, right, r=0.04):
    """European Black-Scholes option price."""
    if t_yrs <= 0 or vol <= 0:
        return max(0.0, (spot - strike) if right == "C" else (strike - spot))
    sqt = math.sqrt(t_yrs)
    d1 = (math.log(spot / strike) + (r + 0.5 * vol * vol) * t_yrs) / (vol * sqt)
    d2 = d1 - vol * sqt
    if right == "C":
        return spot * _ncdf(d1) - strike * math.exp(-r * t_yrs) * _ncdf(d2)
    return strike * math.exp(-r * t_yrs) * _ncdf(-d2) - spot * _ncdf(-d1)


def implied_vol(price, spot, strike, t_yrs, right, r=0.04):
    """Bisection implied volatility solver calibrated to a broker option mark."""
    lo, hi = 0.01, 8.0
    if price <= black_scholes(spot, strike, t_yrs, lo, right, r=r):
        return lo
    if price >= black_scholes(spot, strike, t_yrs, hi, right, r=r):
        return hi
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if black_scholes(spot, strike, t_yrs, mid, right, r=r) < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _merge_splits(yahoo_splits, broker_splits):
    """Merge Yahoo `events=split` and broker `corp_actions` splits without double-counting ±3d offsets."""
    merged = []
    for sd, ratio in sorted(yahoo_splits or []):
        merged.append((sd, float(ratio)))
    for sd, ratio in sorted(broker_splits or []):
        d_b = dt.date.fromisoformat(sd)
        matched = False
        for y_sd, y_ratio in merged:
            d_y = dt.date.fromisoformat(y_sd)
            if abs((d_b - d_y).days) <= 4 and abs(math.log(float(ratio) / y_ratio)) < 0.05:
                matched = True
                break
        if not matched:
            merged.append((sd, float(ratio)))
    merged.sort(key=lambda x: x[0])
    return merged


class MarketPricer:
    """Unified instrument pricer with split un-adjustment, mark interpolation, proxy & BS options."""

    def __init__(
        self,
        ledger,
        bundle,
        registry,
        fx_engine,
        symbol_to_ticker,
        opt_specs,
        sym_currency,
        extra_splits=None,
    ):
        self.ledger = ledger
        self.bundle = bundle
        self.registry = registry
        self.fx = fx_engine
        self.symbol_to_ticker = dict(symbol_to_ticker)
        self.opt_specs = dict(opt_specs)
        self.sym_currency = dict(sym_currency)

        marks_obj = ledger.get("marks") or {}
        self.stk_marks = dict(marks_obj.get("stk") or {})
        self.opt_marks = {
            s: {dt.date.fromisoformat(d): float(v) for d, v in m.items() if float(v) > 0}
            for s, m in (marks_obj.get("opt") or {}).items()
        }
        # Seed opening mark prices into marks if present
        start_iso = ledger["meta"].get("start_date")
        for sym, rec in (ledger.get("opening") or {}).get("positions", {}).items():
            mp = rec.get("mark_price")
            if mp is not None and float(mp) > 0 and start_iso:
                if rec.get("asset_class") == "OPT":
                    self.opt_marks.setdefault(sym, {}).setdefault(dt.date.fromisoformat(start_iso), float(mp))
                else:
                    self.stk_marks.setdefault(sym, {}).setdefault(start_iso, float(mp))

        # Build un-split-adjusted stock series: undo Yahoo's split adjustment on pre-split bars
        broker_splits = {}
        for ca in ledger.get("corp_actions") or []:
            if ca.get("kind") == "split":
                broker_splits.setdefault(ca["symbol"], []).append((ca["date"], float(ca["ratio"])))
        for sym_k, sps in (extra_splits or {}).items():
            for sd, ratio in sps:
                broker_splits.setdefault(sym_k, []).append((sd, float(ratio)))

        self.series = {}
        self.split_events = {}  # ledger symbol -> [(iso_date, ratio)] un-adjusted in self.series
        # Load all fetched tickers keyed both by ticker and by ledger symbol
        for t, close_map in bundle.close.items():
            if close_map:
                self.series[t] = Series(close_map)
        for sym, t in self.symbol_to_ticker.items():
            if t in bundle.close and bundle.close[t]:
                ser = Series(bundle.close[t])
                y_sps = bundle.splits.get(t, [])
                b_sps = broker_splits.get(sym, []) + broker_splits.get(t, [])
                all_sps = _merge_splits(y_sps, b_sps)
                for sd, ratio in all_sps:
                    ser.v = [v * ratio if k < sd else v for k, v in zip(ser.k, ser.v)]
                self.series[sym] = ser
                if all_sps:
                    self.split_events[sym] = list(all_sps)

        # Diagnostics for 0_info.md transparency disclosures
        self.interpolated_symbols = set()
        self.proxy_symbols = {}
        self.bs_estimated_options = set()
        self.currency_warnings = []

        # Validate Yahoo meta.currency vs ledger currency for all priced holdings
        for sym, t in self.symbol_to_ticker.items():
            if sym in self.opt_specs:
                continue
            y_cur = bundle.currencies.get(t)
            l_cur = self.sym_currency.get(sym)
            if y_cur and l_cur and y_cur != l_cur:
                self.currency_warnings.append(
                    f"Currency mismatch for {sym} ({t}): ledger={l_cur}, Yahoo={y_cur}"
                )

    def _interp_marks(self, sym, date):
        m_dict = self.stk_marks.get(sym) or {}
        if not m_dict:
            raise KeyError(f"No Yahoo prices and no broker marks available for symbol '{sym}'")
        m = sorted((dt.date.fromisoformat(d), float(v)) for d, v in m_dict.items() if float(v) > 0)
        if not m:
            raise KeyError(f"No positive broker marks available for symbol '{sym}'")
        self.interpolated_symbols.add(sym)
        if date <= m[0][0]:
            return m[0][1]
        if date >= m[-1][0]:
            return m[-1][1]
        for (d0, v0), (d1, v1) in zip(m, m[1:]):
            if d0 <= date <= d1:
                w = (date - d0).days / max(1, (d1 - d0).days)
                return math.exp(math.log(v0) * (1.0 - w) + math.log(v1) * w)
        return m[-1][1]

    def _anchored_proxy_px(self, sym, proxy_ticker, date):
        """Anchor a liquid proxy ticker's return curve to broker statement marks (generic)."""
        self.proxy_symbols[sym] = proxy_ticker
        proxy_ser = self.series[proxy_ticker]
        m_dict = self.stk_marks.get(sym) or {}
        m = sorted((dt.date.fromisoformat(d), float(v)) for d, v in m_dict.items() if float(v) > 0)
        if not m:
            return proxy_ser.at(date)
        (d0, v0), (d1, v1) = m[0], m[-1]
        t = self.symbol_to_ticker.get(sym, sym)
        raw_map = self.bundle.close.get(t)
        if raw_map:
            last_k = max(raw_map.keys())
            d_last = dt.date.fromisoformat(last_k)
            if date >= d_last:
                return float(raw_map[last_k])
            if date > d1:
                return float(raw_map[last_k]) * proxy_ser.at(date) / proxy_ser.at(d_last)
        elif date > d1:
            return v1 * proxy_ser.at(date) / proxy_ser.at(d1)
        base = v0 * proxy_ser.at(date) / proxy_ser.at(d0)
        endb = v0 * proxy_ser.at(d1) / proxy_ser.at(d0)
        w = max(0.0, min(1.0, (date - d0).days / max(1, (d1 - d0).days)))
        return base * (v1 / endb) ** w

    def stock_px(self, sym, date):
        proxy_t, proxy_mode, interp_before = self.registry.proxy_config(sym)
        if proxy_t and proxy_t in self.series:
            if proxy_mode == "anchored_marks":
                return self._anchored_proxy_px(sym, proxy_t, date)
            self.proxy_symbols[sym] = proxy_t
            return self.series[proxy_t].at(date)
        if interp_before and date < dt.date.fromisoformat(interp_before) and sym in self.stk_marks:
            return self._interp_marks(sym, date)
        if sym in self.series and self.series[sym].has():
            # If date precedes the first Yahoo bar and we have earlier broker marks, log-interpolate
            first_d = dt.date.fromisoformat(self.series[sym].first_date())
            if date < first_d and sym in self.stk_marks:
                return self._interp_marks(sym, date)
            return self.series[sym].at(date)
        return self._interp_marks(sym, date)

    def split_adjusted_stock_px(self, sym, date):
        """Stock price on the latest share basis (for return-based statistics across split dates)."""
        px = self.stock_px(sym, date)
        d_s = date.isoformat() if isinstance(date, dt.date) else str(date)
        for sd, ratio in self.split_events.get(sym, []):
            if d_s < sd:
                px /= ratio
        return px

    def opt_px(self, sym, date):
        """Per-share option value (multiply by multiplier for contract value)."""
        o = self.opt_specs[sym]
        u = o["underlying"]
        exp = dt.date.fromisoformat(o["expiry"]) if isinstance(o["expiry"], str) else o["expiry"]
        strike = float(o["strike"])
        right = o["right"]

        if u in self.series and self.series[u].has():
            ser = self.series[u]
            i = bisect.bisect_right(ser.k, date.isoformat()) - 1
            eff_date = dt.date.fromisoformat(ser.k[max(0, i)])
        else:
            eff_date = date

        spot = self.stock_px(u, min(eff_date, exp))
        if eff_date >= exp:
            return max(0.0, (spot - strike) if right == "C" else (strike - spot))

        m = self.opt_marks.get(sym, {})
        if eff_date in m:
            return m[eff_date]

        self.bs_estimated_options.add(sym)
        t_fn = lambda d_: ((exp - d_).days + 0.7) / 365.0
        if not m:
            vol = 0.6
        else:
            prior = [d_ for d_ in m if d_ <= eff_date]
            d0 = max(prior) if prior else min(m)
            vol = implied_vol(m[d0], self.stock_px(u, d0), strike, t_fn(d0), right)
        return black_scholes(spot, strike, t_fn(eff_date), vol, right)

    def px(self, sym, date):
        """Contract/share price in instrument's local currency."""
        if sym in self.opt_specs:
            mult = float(self.opt_specs[sym].get("multiplier", 100.0))
            return self.opt_px(sym, date) * mult
        return self.stock_px(sym, date)

    def value(self, pos, cash, date, accr_div=None, accr_int=None):
        """Base-currency value of holdings, cash, and accruals on `date`."""
        tot = 0.0
        parts = {}
        for s, q in pos.items():
            if abs(q) < 1e-9:
                continue
            v = q * self.px(s, date) * self.fx.rate(self.sym_currency[s], date)
            parts[s] = v
            tot += v
        for c, a in cash.items():
            tot += a * self.fx.rate(c, date)
        if accr_div:
            for c, a in accr_div.items():
                tot += a * self.fx.rate(c, date)
        if accr_int:
            for c, a in accr_int.items():
                tot -= a * self.fx.rate(c, date)
        return tot, parts
