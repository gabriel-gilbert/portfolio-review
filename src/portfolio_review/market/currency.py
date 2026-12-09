"""ISO-4217 currency metadata, minor-unit normalization, FX triangulation, and zero-safe formatters."""
import datetime as dt

# Yahoo Finance minor currency unit -> (ISO major currency, divisor)
MINOR_CURRENCY_UNITS = {
    "GBp": ("GBP", 100.0),
    "GBX": ("GBP", 100.0),
    "ZAc": ("ZAR", 100.0),
    "ZAC": ("ZAR", 100.0),
    "ILA": ("ILS", 100.0),
    "ILa": ("ILS", 100.0),
    "KWd": ("KWD", 1000.0),
}

CURRENCY_META = {
    "USD": {"code": "USD", "symbol": "$", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 100.0},
    "EUR": {"code": "EUR", "symbol": "€", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 100.0},
    "GBP": {"code": "GBP", "symbol": "£", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 80.0},
    "CHF": {"code": "CHF", "symbol": "CHF", "position": "prefix", "space": True, "decimals": 0, "active_day_thresh": 90.0},
    "CAD": {"code": "CAD", "symbol": "CA$", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 135.0},
    "AUD": {"code": "AUD", "symbol": "A$", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 150.0},
    "JPY": {"code": "JPY", "symbol": "¥", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 15000.0},
    "KRW": {"code": "KRW", "symbol": "₩", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 140000.0},
    "HKD": {"code": "HKD", "symbol": "HK$", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 780.0},
    "SGD": {"code": "SGD", "symbol": "S$", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 135.0},
    "SEK": {"code": "SEK", "symbol": "kr", "position": "suffix", "space": True, "decimals": 0, "active_day_thresh": 1050.0},
    "NOK": {"code": "NOK", "symbol": "kr", "position": "suffix", "space": True, "decimals": 0, "active_day_thresh": 1080.0},
    "DKK": {"code": "DKK", "symbol": "kr", "position": "suffix", "space": True, "decimals": 0, "active_day_thresh": 700.0},
    "PLN": {"code": "PLN", "symbol": "zł", "position": "suffix", "space": True, "decimals": 0, "active_day_thresh": 400.0},
    "CNY": {"code": "CNY", "symbol": "¥", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 720.0},
    "NZD": {"code": "NZD", "symbol": "NZ$", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 165.0},
    "ZAR": {"code": "ZAR", "symbol": "R", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 1800.0},
    "ILS": {"code": "ILS", "symbol": "₪", "position": "prefix", "space": False, "decimals": 0, "active_day_thresh": 370.0},
}

# Fallback policy-rate + retail margin spread defaults when no debit interest is posted yet
DEFAULT_MARGIN_RATES = {
    "USD": 0.058,
    "EUR": 0.040,
    "GBP": 0.058,
    "CHF": 0.020,
    "CAD": 0.048,
    "AUD": 0.058,
    "JPY": 0.018,
    "KRW": 0.068,
    "HKD": 0.052,
    "SGD": 0.045,
    "SEK": 0.042,
    "NOK": 0.055,
}

# Default risk-free annual rates (used for synthesized RF series when no local overnight ETF is configured)
DEFAULT_RF_RATES = {
    "USD": 0.043,
    "EUR": 0.025,
    "GBP": 0.045,
    "CHF": 0.005,
    "CAD": 0.030,
    "AUD": 0.041,
    "JPY": 0.005,
    "KRW": 0.028,
    "HKD": 0.038,
    "SGD": 0.028,
    "SEK": 0.023,
    "NOK": 0.043,
}

ACTIVE_DAY_PTS = 0.2


def normalize_minor_currency(yahoo_cur):
    """Map Yahoo's meta.currency (e.g. 'GBp', 'GBX', 'ZAc', 'ILA') to (ISO_code, divisor)."""
    if not yahoo_cur:
        return None, 1.0
    if yahoo_cur in MINOR_CURRENCY_UNITS:
        return MINOR_CURRENCY_UNITS[yahoo_cur]
    up = yahoo_cur.upper()
    if up in MINOR_CURRENCY_UNITS:
        return MINOR_CURRENCY_UNITS[up]
    return up, 1.0


def get_currency_spec(code, active_day_thresh=None):
    """Return frontend + backend currency formatting metadata for any ISO-4217 currency."""
    c = str(code or "USD").upper()
    base = dict(
        CURRENCY_META.get(
            c,
            {
                "code": c,
                "symbol": c,
                "position": "prefix",
                "space": True,
                "decimals": 0,
                "active_day_thresh": 100.0,
            },
        )
    )
    if active_day_thresh is not None:
        base["active_day_thresh"] = float(active_day_thresh)
    return base


def fmt_money(x, cur_spec, signed=True, decimals=None):
    """Format monetary value with sign before symbol and typographic minus (−); never prints −$0 or −€0."""
    if isinstance(cur_spec, str):
        cur_spec = get_currency_spec(cur_spec)
    dec = cur_spec.get("decimals", 0) if decimals is None else decimals
    sym = cur_spec["symbol"]
    pos = cur_spec.get("position", "prefix")
    sp = " " if cur_spec.get("space") else ""

    if dec == 0:
        n = int(round(x))
        if n == 0:
            body = f"{sym}{sp}0" if pos == "prefix" else f"0{sp}{sym}"
            return body
        num_s = f"{abs(n):,}"
        val_s = f"{sym}{sp}{num_s}" if pos == "prefix" else f"{num_s}{sp}{sym}"
        if n < 0:
            return f"−{val_s}"
        return f"+{val_s}" if signed else val_s

    thresh = 0.5 * (10.0 ** (-dec))
    if abs(x) < thresh:
        z_s = f"{0.0:,.{dec}f}"
        return f"{sym}{sp}{z_s}" if pos == "prefix" else f"{z_s}{sp}{sym}"
    num_s = f"{abs(x):,.{dec}f}"
    val_s = f"{sym}{sp}{num_s}" if pos == "prefix" else f"{num_s}{sp}{sym}"
    if x < 0:
        return f"−{val_s}"
    return f"+{val_s}" if signed else val_s


def fmt_pts(x, dec=1, signed=True):
    """Format percentage-point score with zero guard matching JS fmtPts (never prints −0.0)."""
    thresh = 0.5 * (10.0 ** (-dec))
    if abs(x) < thresh:
        return f"{0.0:.{dec}f}"
    sgn = "+" if (x > 0 and signed) else ("−" if x < 0 else "")
    return f"{sgn}{abs(x):.{dec}f}"


def fmt_pct(x, dec=1, signed=True):
    """Format fraction x as percentage with typographic minus and zero guard."""
    v = x * 100.0
    thresh = 0.5 * (10.0 ** (-dec))
    if abs(v) < thresh:
        return f"{0.0:.{dec}f}%"
    sgn = "+" if (v > 0 and signed) else ("−" if v < 0 else "")
    return f"{sgn}{abs(v):.{dec}f}%"


def required_fx_tickers(base_cur, currencies):
    """Return Yahoo FX ticker symbols needed to price every currency in `currencies` into `base_cur`.

    Always includes USD triangulation legs when direct pairs may be sparse.
    """
    base = base_cur.upper()
    need = set()
    for c in currencies:
        cu = str(c).upper()
        if cu == base:
            continue
        # Direct pairs (both directions; Yahoo prefers EURUSD=X, USDKRW=X, etc.)
        need.add(f"{base}{cu}=X")
        need.add(f"{cu}{base}=X")
        # USD triangulation legs
        if base != "USD":
            need.add(f"USD{base}=X")
            need.add(f"{base}USD=X")
        if cu != "USD":
            need.add(f"USD{cu}=X")
            need.add(f"{cu}USD=X")
    return sorted(need)


class FXEngine:
    """Base-currency FX converter supporting broker close anchors + direct pairs + USD triangulation.

    `fx(cur, date)` ALWAYS returns: units of `base_cur` per 1 unit of `cur`.
    """

    def __init__(self, base_cur, series_map, broker_fx_close=None, broker_as_of=None):
        self.base_cur = str(base_cur).upper()
        self.series = series_map  # dict[ticker -> Series]
        self.broker_fx_close = {k.upper(): float(v) for k, v in (broker_fx_close or {}).items()}
        self.broker_as_of = (
            dt.date.fromisoformat(broker_as_of)
            if isinstance(broker_as_of, str) and broker_as_of
            else broker_as_of
        )

    def _pair(self, src, dst, date):
        """Return units of `dst` per 1 unit of `src` using direct Yahoo pair, or None."""
        if src == dst:
            return 1.0
        # Prefer `dst+src=X` (matches legacy `1.0 / S[f'EUR{cur}=X']` exact float path for EUR parity!)
        inv_t = f"{dst}{src}=X"
        if inv_t in self.series and self.series[inv_t].has():
            val = self.series[inv_t].at(date)
            if val and val > 0:
                return 1.0 / val
        dir_t = f"{src}{dst}=X"
        if dir_t in self.series and self.series[dir_t].has():
            val = self.series[dir_t].at(date)
            if val and val > 0:
                return val
        return None

    def rate(self, cur, date):
        """Return units of `self.base_cur` per 1 unit of `cur` on `date`."""
        c = str(cur).upper()
        if c == self.base_cur:
            return 1.0
        if self.broker_as_of is not None and date == self.broker_as_of and c in self.broker_fx_close:
            return self.broker_fx_close[c]
        direct = self._pair(c, self.base_cur, date)
        if direct is not None:
            return direct
        # Automatic USD triangulation: fx(c -> USD) * fx(USD -> BASE)
        if c != "USD" and self.base_cur != "USD":
            leg1 = self._pair(c, "USD", date)
            leg2 = self._pair("USD", self.base_cur, date)
            if leg1 is not None and leg2 is not None:
                return leg1 * leg2
        raise KeyError(
            f"Missing FX rate for {c} -> {self.base_cur} on {date}. "
            f"Checked {self.base_cur}{c}=X, {c}{self.base_cur}=X, and USD triangulation."
        )

    def __call__(self, cur, date):
        return self.rate(cur, date)
