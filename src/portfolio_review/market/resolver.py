"""3-layer symbol metadata & Yahoo ticker resolver (local config -> exchange rules -> Yahoo ISIN search)."""
import json
import os
import re
import urllib.parse
import urllib.request

# Exchange code -> Yahoo Finance suffix
EXCHANGE_SUFFIX_MAP = {
    "NASDAQ": "",
    "NYSE": "",
    "ARCA": "",
    "AMEX": "",
    "BATS": "",
    "IEX": "",
    "ISLAND": "",
    "IBIS": ".DE",
    "IBIS2": ".DE",
    "XETRA": ".DE",
    "FWB": ".F",
    "FWB2": ".F",
    "GETTEX2": ".DE",
    "SBF": ".PA",
    "AEB": ".AS",
    "BVME": ".MI",
    "BM": ".MC",
    "EBS": ".SW",
    "SWX": ".SW",
    "LSE": ".L",
    "LSEETF": ".L",
    "LSEIOB1": ".L",
    "SEHK": ".HK",
    "HKEX": ".HK",
    "KSE": ".KS",
    "KRX": ".KS",
    "KOSDAQ": ".KQ",
    "TSEJ": ".T",
    "TSE": ".TO",
    "TSX": ".TO",
    "ASX": ".AX",
    "SGX": ".SI",
    "SFB": ".ST",
    "OSE": ".OL",
    "CPH": ".CO",
    "HEX": ".HE",
    "TASE": ".TA",
    "JSE": ".JO",
}

# Currency fallback suffix when exchange is absent
CURRENCY_HINT_SUFFIX = {
    "HKD": ".HK",
    "KRW": ".KS",
    "JPY": ".T",
    "GBP": ".L",
    "CHF": ".SW",
    "CAD": ".TO",
    "AUD": ".AX",
    "SGD": ".SI",
    "SEK": ".ST",
    "NOK": ".OL",
}

# Known leveraged ETP leverage factors (overridable per symbol in symbols.json)
KNOWN_LEVERAGED_ETPS = {
    "TQQQ": 3.0,
    "SQQQ": 3.0,
    "UPRO": 3.0,
    "SPXL": 3.0,
    "SOXL": 3.0,
    "SOXS": 3.0,
    "QLD": 2.0,
    "SSO": 2.0,
    "NVDL": 2.0,
    "NVDX": 2.0,
    "TSLL": 2.0,
    "CONL": 2.0,
    "3QQQ": 3.0,
    "QQQ3": 3.0,
    "3SEM": 3.0,
    "3NVDA": 3.0,
}


def yahoo_search(query, timeout=10):
    """Query Yahoo Finance public search endpoint by ISIN or symbol; returns list of quote dicts."""
    if not query:
        return []
    q = urllib.parse.quote(str(query))
    url = f"https://query1.finance.yahoo.com/v1/finance/search?q={q}&quotesCount=6&newsCount=0"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload.get("quotes") or []
    except Exception:
        return []


def guess_yahoo_ticker(symbol, exchange="", currency="", isin="", allow_online=False):
    """Best-effort Yahoo Finance ticker resolution for a broker symbol."""
    s = str(symbol).strip()
    if "." in s and not s.endswith("."):
        return s

    ex_up = str(exchange or "").strip().upper()
    cur_up = str(currency or "").strip().upper()

    # Numeric Hong Kong codes (e.g. '9988' or '501' -> '0501.HK')
    if s.isdigit() and (cur_up == "HKD" or ex_up in ("SEHK", "HKEX")):
        return f"{s.zfill(4)}.HK"
    # Numeric Korean 6-digit codes
    if s.isdigit() and len(s) == 6 and (cur_up == "KRW" or ex_up in ("KSE", "KRX")):
        return f"{s}.KS"
    # Numeric Tokyo 4-digit codes
    if s.isdigit() and len(s) == 4 and (cur_up == "JPY" or ex_up == "TSEJ"):
        return f"{s}.T"

    if ex_up in EXCHANGE_SUFFIX_MAP:
        return f"{s}{EXCHANGE_SUFFIX_MAP[ex_up]}"

    if allow_online and isin:
        quotes = yahoo_search(isin)
        for q in quotes:
            q_sym = q.get("symbol")
            if q_sym:
                return q_sym

    if cur_up in CURRENCY_HINT_SUFFIX and cur_up != "USD":
        return f"{s}{CURRENCY_HINT_SUFFIX[cur_up]}"
    return s


class SymbolRegistry:
    """User-configurable symbol metadata: Yahoo ticker, display name, themes, location, leverage, proxy."""

    def __init__(self, entries=None, descriptions=None, renames=None):
        self.entries = {}
        for sym, rec in (entries or {}).items():
            self.entries[sym] = dict(rec)
        self.descriptions = dict(descriptions or {})
        self.renames = dict(renames or {})

    @classmethod
    def from_file(cls, path, descriptions=None, renames=None):
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return cls(entries=data, descriptions=descriptions, renames=renames)
        return cls(entries={}, descriptions=descriptions, renames=renames)

    def save(self, path):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.entries, f, indent=2, sort_keys=True)

    def base_sym(self, sym, opt_specs=None):
        if opt_specs and sym in opt_specs:
            b = opt_specs[sym]["underlying"]
        else:
            b = str(sym).split()[0]
        return self.renames.get(b, b)

    def yahoo_ticker(self, sym, exchange="", currency="", isin="", allow_online=False):
        b = self.base_sym(sym)
        rec = self.entries.get(b) or {}
        if rec.get("yahoo"):
            return rec["yahoo"]
        return guess_yahoo_ticker(b, exchange=exchange, currency=currency, isin=isin, allow_online=allow_online)

    def display_name(self, sym, opt_specs=None, fallback=""):
        b = self.base_sym(sym, opt_specs=opt_specs)
        rec = self.entries.get(b) or {}
        if rec.get("name"):
            return rec["name"]
        if b in self.descriptions and self.descriptions[b]:
            return self.descriptions[b]
        return fallback or b

    def themes_of(self, sym, opt_specs=None):
        b = self.base_sym(sym, opt_specs=opt_specs)
        rec = self.entries.get(b) or {}
        th = rec.get("themes")
        if th:
            return tuple(th) if isinstance(th, (list, tuple)) else (str(th),)
        return ("Unclassified",)

    def theme_of(self, sym, opt_specs=None):
        return " · ".join(self.themes_of(sym, opt_specs=opt_specs))

    def type_of(self, sym, opt_specs=None):
        b = self.base_sym(sym, opt_specs=opt_specs)
        rec = self.entries.get(b) or {}
        return rec.get("detail", "")

    def location_of(self, sym, opt_specs=None):
        b = self.base_sym(sym, opt_specs=opt_specs)
        rec = self.entries.get(b) or {}
        return rec.get("location") or "Unclassified"

    def leverage_factor(self, sym, opt_specs=None):
        b = self.base_sym(sym, opt_specs=opt_specs)
        rec = self.entries.get(b) or {}
        if "leverage_factor" in rec and rec["leverage_factor"] is not None:
            return float(rec["leverage_factor"])
        return KNOWN_LEVERAGED_ETPS.get(b, 1.0)

    def proxy_config(self, sym):
        b = self.base_sym(sym)
        rec = self.entries.get(b) or {}
        return rec.get("proxy"), rec.get("proxy_mode", "ratio"), rec.get("interp_before")

    def short_code(self, sym, opt_specs=None):
        if opt_specs and sym in opt_specs:
            o = opt_specs[sym]
            k_s = f"{o['strike']:g}"
            return f"{o['underlying']} {k_s}{o['right']}"
        b = self.base_sym(sym, opt_specs=opt_specs)
        rec = self.entries.get(b) or {}
        if rec.get("short_code"):
            return rec["short_code"]
        return re.sub(r"\.[A-Z]+$", "", b)[:6]

    def unclassified_symbols(self, symbols, opt_specs=None):
        out = set()
        for s in symbols:
            b = self.base_sym(s, opt_specs=opt_specs)
            rec = self.entries.get(b) or {}
            if not rec.get("themes"):
                out.add(b)
        return sorted(out)
