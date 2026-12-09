"""Currency-aware Total-Return benchmark presets and cross-currency TR synthesis."""
import datetime as dt
import math

from portfolio_review.market.currency import DEFAULT_RF_RATES
from portfolio_review.market.fetch import Series

# Built-in base-currency benchmark presets.
# mode='direct': native ETF priced directly in base_currency (already minor-unit normalized).
# mode='synth_usd': USD TR ETF multiplied by fx('USD', d) into base_currency.
# mode='policy_rate': compounded risk-free curve (1 + r_f)^(days/365).
BENCHMARK_PRESETS = {
    "USD": {
        "ndx": {"ticker": "QQQ", "name": "Nasdaq-100", "short": "NDX", "mode": "direct", "ticker_label": "QQQ TR"},
        "spx": {"ticker": "SPY", "name": "S&P 500", "short": "SPX", "mode": "direct", "ticker_label": "SPY TR"},
        "rf": {"ticker": "SGOV", "name": "Risk-Free (T-Bills)", "short": "RF", "mode": "direct", "ticker_label": "SGOV TR"},
    },
    "EUR": {
        "ndx": {"ticker": "ANAV.DE", "name": "Nasdaq-100", "short": "NDX", "mode": "direct", "ticker_label": "ANAV.DE"},
        "spx": {"ticker": "SXR8.DE", "name": "S&P 500", "short": "SPX", "mode": "direct", "ticker_label": "SXR8.DE"},
        "rf": {"ticker": "XEON.DE", "name": "Risk-Free (€STR)", "short": "RF", "mode": "direct", "ticker_label": "XEON.DE"},
    },
    "GBP": {
        "ndx": {"ticker": "CNX1.L", "name": "Nasdaq-100", "short": "NDX", "mode": "direct", "ticker_label": "CNX1.L"},
        "spx": {"ticker": "CSP1.L", "name": "S&P 500", "short": "SPX", "mode": "direct", "ticker_label": "CSP1.L"},
        "rf": {"ticker": "CSH2.L", "name": "Risk-Free (SONIA)", "short": "RF", "mode": "direct", "ticker_label": "CSH2.L"},
    },
    "CAD": {
        "ndx": {"ticker": "QQQ", "name": "Nasdaq-100", "short": "NDX", "mode": "synth_usd", "ticker_label": "QQQ TR (CAD)"},
        "spx": {"ticker": "SPY", "name": "S&P 500", "short": "SPX", "mode": "synth_usd", "ticker_label": "SPY TR (CAD)"},
        "rf": {"ticker": "CMR.TO", "name": "Risk-Free (CAD Money Market)", "short": "RF", "mode": "direct", "ticker_label": "CMR.TO TR"},
    },
    "AUD": {
        "ndx": {"ticker": "QQQ", "name": "Nasdaq-100", "short": "NDX", "mode": "synth_usd", "ticker_label": "QQQ TR (AUD)"},
        "spx": {"ticker": "SPY", "name": "S&P 500", "short": "SPX", "mode": "synth_usd", "ticker_label": "SPY TR (AUD)"},
        "rf": {"ticker": "AAA.AX", "name": "Risk-Free (AUD Cash)", "short": "RF", "mode": "direct", "ticker_label": "AAA.AX TR"},
    },
    "HKD": {
        "ndx": {"ticker": "QQQ", "name": "Nasdaq-100", "short": "NDX", "mode": "synth_usd", "ticker_label": "QQQ TR (HKD)"},
        "spx": {"ticker": "SPY", "name": "S&P 500", "short": "SPX", "mode": "synth_usd", "ticker_label": "SPY TR (HKD)"},
        "rf": {"ticker": "3053.HK", "name": "Risk-Free (HKD Money Market)", "short": "RF", "mode": "direct", "ticker_label": "3053.HK"},
    },
}


def get_benchmark_specs(base_cur, overrides=None):
    """Return benchmark configuration dict for `ndx`, `spx`, `rf`, and `cash` in `base_cur`."""
    c = str(base_cur or "USD").upper()
    if c in BENCHMARK_PRESETS:
        specs = {k: dict(v) for k, v in BENCHMARK_PRESETS[c].items()}
    else:
        rf_rate = DEFAULT_RF_RATES.get(c, 0.03)
        specs = {
            "ndx": {
                "ticker": "QQQ",
                "name": "Nasdaq-100",
                "short": "NDX",
                "mode": "synth_usd",
                "ticker_label": f"QQQ TR ({c})",
            },
            "spx": {
                "ticker": "SPY",
                "name": "S&P 500",
                "short": "SPX",
                "mode": "synth_usd",
                "ticker_label": f"SPY TR ({c})",
            },
            "rf": {
                "ticker": None,
                "name": f"Risk-Free ({c})",
                "short": "RF",
                "mode": "policy_rate",
                "rate": rf_rate,
                "ticker_label": f"{rf_rate * 100:.1f}% {c} RF",
            },
        }
    specs["cash"] = {
        "ticker": None,
        "name": "Cash (0%)",
        "short": "Cash",
        "mode": "cash",
        "ticker_label": f"0% {c} Cash",
    }

    if overrides:
        for k, ov in overrides.items():
            if k in specs and isinstance(ov, dict):
                specs[k].update(ov)
            elif k in specs and isinstance(ov, str):
                specs[k]["ticker"] = ov
                specs[k]["ticker_label"] = ov
                specs[k]["mode"] = "direct"
    return specs


def required_benchmark_tickers(specs):
    """Return list of Yahoo tickers required to construct all configured benchmarks."""
    out = []
    for k in ("ndx", "spx", "rf"):
        t = specs[k].get("ticker")
        if t:
            out.append(t)
    return sorted(set(out))


class BenchmarkSet:
    """Base-currency Total-Return series for `ndx`, `spx`, `rf`, and `cash`."""

    def __init__(self, base_cur, specs, series_by_key):
        self.base_cur = base_cur.upper()
        self.specs = specs
        self.series = series_by_key  # dict['ndx'|'spx'|'rf'|'cash' -> Series]

    def at(self, key, date):
        if key == "cash":
            return 1.0
        return self.series[key].at(date)

    def metadata(self):
        out = {}
        for k, v in self.specs.items():
            rec = {
                "name": v["name"],
                "short": v["short"],
                "ticker": v.get("ticker") or "",
                "ticker_label": v.get("ticker_label") or v["name"],
                "mode": v.get("mode", "direct"),
            }
            if v.get("rate") is not None:
                rec["rate"] = float(v["rate"])
            out[k] = rec
        return out


def build_benchmarks(base_cur, bundle, fx_engine, start_date, end_date, overrides=None, use_adjclose=True):
    """Build base-currency Total-Return Series for ndx, spx, rf, cash.

    Uses `adjclose` by default (so distributing ETFs like QQQ/SPY/SGOV are Total Return).
    Setting `use_adjclose=False` pins raw `close` (useful for Stage A legacy parity configs).
    """
    specs = get_benchmark_specs(base_cur, overrides=overrides)
    s_dt = dt.date.fromisoformat(start_date) if isinstance(start_date, str) else start_date
    e_dt = dt.date.fromisoformat(end_date) if isinstance(end_date, str) else end_date
    # Lookback for Page 2 correlation window
    cal_start = min(s_dt, e_dt - dt.timedelta(days=400))
    all_days = [cal_start + dt.timedelta(i) for i in range((e_dt - cal_start).days + 1)]

    series_by_key = {}
    for key in ("ndx", "spx", "rf"):
        sp = specs[key]
        mode = sp.get("mode", "direct")
        t = sp.get("ticker")
        if mode == "direct" and t:
            src = (bundle.adjclose.get(t) if use_adjclose else None) or bundle.close.get(t)
            if not src:
                raise KeyError(f"Missing price data for benchmark '{key}' ({t})")
            series_by_key[key] = Series(src)
        elif mode == "synth_usd" and t:
            src = (bundle.adjclose.get(t) if use_adjclose else None) or bundle.close.get(t)
            if not src:
                raise KeyError(f"Missing USD price data for synthesized benchmark '{key}' ({t})")
            usd_ser = Series(src)
            synth = {}
            for d in all_days:
                if d.isoformat() >= usd_ser.first_date():
                    synth[d.isoformat()] = usd_ser.at(d) * fx_engine.rate("USD", d)
            series_by_key[key] = Series(synth)
        elif mode == "policy_rate":
            r = float(sp.get("rate", DEFAULT_RF_RATES.get(base_cur.upper(), 0.03)))
            curve = {}
            for d in all_days:
                yrs = (d - cal_start).days / 365.0
                curve[d.isoformat()] = (1.0 + r) ** yrs
            series_by_key[key] = Series(curve)
        else:
            # Fallback flat series
            series_by_key[key] = Series({cal_start.isoformat(): 1.0, e_dt.isoformat(): 1.0})

    series_by_key["cash"] = Series({cal_start.isoformat(): 1.0, e_dt.isoformat(): 1.0})
    return BenchmarkSet(base_cur, specs, series_by_key)
