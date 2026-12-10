"""Swappable market data providers (Yahoo Finance urllib default + local CSV/JSON fallback)."""
import bisect
import csv
import datetime as dt
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from portfolio_review.market.currency import normalize_minor_currency


class Series:
    """Sorted daily price series with bisect carry-forward lookup."""

    def __init__(self, date_to_val):
        if isinstance(date_to_val, Series):
            self.k = list(date_to_val.k)
            self.v = list(date_to_val.v)
        else:
            self.k = sorted(date_to_val.keys())
            self.v = [float(date_to_val[x]) for x in self.k]

    def at(self, date):
        d_s = date.isoformat() if isinstance(date, dt.date) else str(date)
        i = bisect.bisect_right(self.k, d_s) - 1
        return self.v[i] if i >= 0 else self.v[0]

    def has(self):
        return len(self.k) > 0

    def first_date(self):
        return self.k[0] if self.k else None

    def last_date(self):
        return self.k[-1] if self.k else None

    def to_dict(self):
        return dict(zip(self.k, self.v))


class PriceBundle:
    """Container returned by PriceProvider.fetch_many()."""

    def __init__(self, close=None, adjclose=None, splits=None, divs=None, currencies=None, errors=None):
        self.close = close or {}          # dict[ticker -> dict[iso_date -> float]] (minor-unit normalized)
        self.adjclose = adjclose or {}    # dict[ticker -> dict[iso_date -> float]] (minor-unit normalized)
        self.splits = splits or {}        # dict[ticker -> list[(iso_date, ratio)]]
        self.divs = divs or {}            # dict[ticker -> dict[iso_date -> float]]
        self.currencies = currencies or {}  # dict[ticker -> normalized ISO currency]
        self.errors = errors or {}        # dict[ticker -> str]

    def to_cache_dict(self):
        return {
            "version": 1,
            "close": self.close,
            "adjclose": self.adjclose,
            "splits": self.splits,
            "divs": self.divs,
            "currencies": self.currencies,
        }

    @classmethod
    def from_cache_dict(cls, data):
        # Supports both new structured cache and legacy flat `{ticker: {date: close}}` prices.json
        if isinstance(data, dict) and "close" in data and isinstance(data["close"], dict) and "version" in data:
            return cls(
                close=data.get("close", {}),
                adjclose=data.get("adjclose", {}),
                splits=data.get("splits", {}),
                divs=data.get("divs", {}),
                currencies=data.get("currencies", {}),
            )
        # Legacy flat dict: {ticker: {iso_date: float}}
        return cls(close=dict(data), adjclose=dict(data))


class PriceProvider:
    """Abstract swappable market-data provider interface."""

    def fetch_many(self, tickers, start_date, end_date):
        raise NotImplementedError


class LocalPriceProvider(PriceProvider):
    """Offline price provider reading a local JSON cache (including legacy prices.json) or CSV.

    CSV schema: date,ticker,close[,adjclose,currency]
    """

    def __init__(self, path, splits_override=None, currencies_override=None):
        self.path = path
        self.splits_override = splits_override or {}
        self.currencies_override = currencies_override or {}

    def fetch_many(self, tickers, start_date, end_date):
        ext = os.path.splitext(self.path)[1].lower()
        if ext == ".csv":
            bundle = self._load_csv()
        else:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            bundle = PriceBundle.from_cache_dict(raw)

        for t, sps in self.splits_override.items():
            bundle.splits[t] = [(sd, float(r)) for sd, r in sps]
        for t, cur in self.currencies_override.items():
            iso, _ = normalize_minor_currency(cur)
            bundle.currencies[t] = iso

        for t in tickers:
            if t not in bundle.close or not bundle.close[t]:
                bundle.errors[t] = f"missing in local price source {self.path}"
        return bundle

    def _load_csv(self):
        close = {}
        adjclose = {}
        currencies = {}
        with open(self.path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                d_s = (row.get("date") or "").strip()
                t = (row.get("ticker") or row.get("symbol") or "").strip()
                if not d_s or not t:
                    continue
                raw_cur = (row.get("currency") or "").strip()
                iso_cur, div = normalize_minor_currency(raw_cur) if raw_cur else (None, 1.0)
                if iso_cur:
                    currencies[t] = iso_cur
                c_val = float(row["close"]) / div
                close.setdefault(t, {})[d_s] = c_val
                adj_raw = (row.get("adjclose") or "").strip()
                adj_val = (float(adj_raw) / div) if adj_raw else c_val
                adjclose.setdefault(t, {})[d_s] = adj_val
        return PriceBundle(close=close, adjclose=adjclose, currencies=currencies)


def _build_ssl_context():
    """Return a strict TLS context, falling back to system /etc/ssl/cert.pem on macOS python.org builds."""
    paths = ssl.get_default_verify_paths()
    has_default_ca = bool(
        (paths.cafile and os.path.exists(paths.cafile))
        or (paths.capath and os.path.isdir(paths.capath))
    )
    if not has_default_ca and os.path.exists("/etc/ssl/cert.pem"):
        return ssl.create_default_context(cafile="/etc/ssl/cert.pem")
    return ssl.create_default_context()


# System CA bundles, tried when Python's own certificate store exists but cannot verify
# (e.g. Homebrew Python whose OpenSSL certs/ directory is empty).
_SYSTEM_CA_BUNDLES = (
    "/etc/ssl/cert.pem",  # macOS, Alpine, BSD
    "/etc/ssl/certs/ca-certificates.crt",  # Debian / Ubuntu
    "/etc/pki/tls/certs/ca-bundle.crt",  # RHEL / Fedora
)


def _system_ca_context():
    """Strict TLS context on the first system CA bundle found, or None."""
    for path in _SYSTEM_CA_BUNDLES:
        if os.path.exists(path):
            return ssl.create_default_context(cafile=path)
    return None


def is_cert_error(ex):
    """True when `ex` is, or wraps (urllib URLError.reason), a TLS certificate verification failure."""
    return isinstance(ex, ssl.SSLCertVerificationError) or isinstance(
        getattr(ex, "reason", None), ssl.SSLCertVerificationError
    )


class YahooProvider(PriceProvider):
    """Pure Python stdlib Yahoo Finance chart fetcher with minor-unit normalization & disk cache."""

    BASE_URL = "https://query1.finance.yahoo.com/v8/finance/chart/"

    def __init__(self, cache_path=None, timeout=25, retries=3, sleep_sec=0.25, force_refresh=False):
        self.cache_path = cache_path
        self.timeout = timeout
        self.retries = retries
        self.sleep_sec = sleep_sec
        self.force_refresh = force_refresh
        self._ssl_ctx = _build_ssl_context()
        self._ssl_fallback_used = False
        self.last_errors = {}

    def _get_json(self, req):
        """GET and decode JSON. On a certificate error, switch once to the system CA bundle and retry.

        Verification stays on: only the list of trusted certificates changes.
        """
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ssl_ctx) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as ex:
            if self._ssl_fallback_used or not is_cert_error(ex):
                raise
            self._ssl_fallback_used = True
            alt = _system_ca_context()
            if alt is None:
                raise
            self._ssl_ctx = alt  # kept for every following ticker
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ssl_ctx) as resp:
                return json.loads(resp.read().decode("utf-8"))

    def _fetch_one(self, ticker, p1, p2):
        enc = urllib.parse.quote(ticker, safe="=^.-")
        url = f"{self.BASE_URL}{enc}?period1={p1}&period2={p2}&interval=1d&events=div,split"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                "Accept": "application/json",
            },
        )
        last_err = None
        data = None
        for attempt in range(self.retries):
            try:
                payload = self._get_json(req)
                results = (payload.get("chart") or {}).get("result")
                if not results:
                    err_obj = (payload.get("chart") or {}).get("error")
                    raise ValueError(str(err_obj or "empty Yahoo chart result"))
                data = results[0]
                break
            except Exception as ex:
                last_err = str(ex)[:120]
                if attempt + 1 < self.retries:
                    time.sleep(1.5 * (attempt + 1))
        if data is None:
            return None, last_err

        meta = data.get("meta") or {}
        tz = int(meta.get("gmtoffset") or 0)
        raw_cur = meta.get("currency")
        iso_cur, divisor = normalize_minor_currency(raw_cur)

        ts_list = data.get("timestamp") or []
        quote = ((data.get("indicators") or {}).get("quote") or [{}])[0]
        closes_raw = quote.get("close") or []
        adj_list = ((data.get("indicators") or {}).get("adjclose") or [{}])
        adj_raw = adj_list[0].get("adjclose") if adj_list and isinstance(adj_list[0], dict) else None

        close_map = {}
        adj_map = {}
        for idx, ts in enumerate(ts_list):
            c = closes_raw[idx] if idx < len(closes_raw) else None
            if c is None:
                continue
            d_s = dt.datetime.fromtimestamp(ts + tz, dt.timezone.utc).date().isoformat()
            c_norm = float(c) / divisor
            close_map[d_s] = c_norm
            a = adj_raw[idx] if (adj_raw is not None and idx < len(adj_raw)) else None
            adj_map[d_s] = (float(a) / divisor) if a is not None else c_norm

        # European listings: Yahoo sometimes omits the latest bar while setting regularMarketPrice
        if meta.get("regularMarketPrice") and meta.get("regularMarketTime"):
            rd = dt.datetime.fromtimestamp(
                int(meta["regularMarketTime"]) + tz, dt.timezone.utc
            ).date().isoformat()
            if rd not in close_map:
                rmp = float(meta["regularMarketPrice"]) / divisor
                close_map[rd] = rmp
                adj_map[rd] = rmp

        divs = {}
        events = data.get("events") or {}
        for ev in (events.get("dividends") or {}).values():
            if ev.get("date") and ev.get("amount") is not None:
                dd = dt.datetime.fromtimestamp(int(ev["date"]) + tz, dt.timezone.utc).date().isoformat()
                divs[dd] = divs.get(dd, 0.0) + float(ev["amount"]) / divisor

        splits = []
        for ev in (events.get("splits") or {}).values():
            if ev.get("date") and ev.get("numerator") and ev.get("denominator"):
                sd = dt.datetime.fromtimestamp(int(ev["date"]) + tz, dt.timezone.utc).date().isoformat()
                ratio = float(ev["numerator"]) / float(ev["denominator"])
                if ratio > 0 and abs(ratio - 1.0) > 1e-9:
                    splits.append((sd, ratio))
        splits.sort(key=lambda x: x[0])

        return (close_map, adj_map, splits, divs, iso_cur), None

    def fetch_many(self, tickers, start_date, end_date):
        # Load existing cache if present
        bundle = PriceBundle()
        if self.cache_path and os.path.exists(self.cache_path) and not self.force_refresh:
            try:
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    bundle = PriceBundle.from_cache_dict(json.load(f))
            except Exception:
                bundle = PriceBundle()

        s_dt = dt.date.fromisoformat(start_date) if isinstance(start_date, str) else start_date
        e_dt = dt.date.fromisoformat(end_date) if isinstance(end_date, str) else end_date
        # Ensure >= 13.5-month lookback before end_date for Page 2's 1Y correlation window
        lookback_s = min(s_dt - dt.timedelta(days=14), e_dt - dt.timedelta(days=410))
        p1 = int(dt.datetime(lookback_s.year, lookback_s.month, lookback_s.day, tzinfo=dt.timezone.utc).timestamp())
        p2 = int(
            (dt.datetime(e_dt.year, e_dt.month, e_dt.day, tzinfo=dt.timezone.utc) + dt.timedelta(days=3)).timestamp()
        )
        end_iso = e_dt.isoformat()
        start_iso = lookback_s.isoformat()

        dirty = False
        for t in sorted(set(tickers)):
            cached = bundle.close.get(t)
            if (
                cached
                and not self.force_refresh
                and max(cached.keys()) >= end_iso
                and min(cached.keys()) <= (dt.date.fromisoformat(start_iso) + dt.timedelta(days=20)).isoformat()
            ):
                continue
            res, err = self._fetch_one(t, p1, p2)
            if res is not None:
                c_map, a_map, sps, dvs, iso_cur = res
                if c_map:
                    bundle.close[t] = c_map
                    bundle.adjclose[t] = a_map
                    if sps:
                        bundle.splits[t] = sps
                    if dvs:
                        bundle.divs[t] = dvs
                    if iso_cur:
                        bundle.currencies[t] = iso_cur
                    dirty = True
                else:
                    bundle.errors[t] = "empty close series"
            else:
                bundle.errors[t] = err or "fetch failed"
            if self.sleep_sec > 0:
                time.sleep(self.sleep_sec)

        if dirty and self.cache_path:
            os.makedirs(os.path.dirname(os.path.abspath(self.cache_path)), exist_ok=True)
            with open(self.cache_path, "w", encoding="utf-8") as f:
                json.dump(bundle.to_cache_dict(), f)

        self.last_errors = dict(bundle.errors)
        return bundle


class CompositePriceProvider(PriceProvider):
    """Overlay a local CSV/JSON price file on top of YahooProvider (local takes priority)."""

    def __init__(self, primary, fallback):
        self.primary = primary
        self.fallback = fallback
        self.last_errors = {}

    def fetch_many(self, tickers, start_date, end_date):
        b1 = self.primary.fetch_many(tickers, start_date, end_date)
        missing = [t for t in tickers if t not in b1.close or not b1.close[t]]
        if not missing:
            self.last_errors = dict(b1.errors)
            return b1
        b2 = self.fallback.fetch_many(missing, start_date, end_date)
        for t in missing:
            if t in b2.close and b2.close[t]:
                b1.close[t] = b2.close[t]
                b1.adjclose[t] = b2.adjclose.get(t, b2.close[t])
                if t in b2.splits:
                    b1.splits[t] = b2.splits[t]
                if t in b2.divs:
                    b1.divs[t] = b2.divs[t]
                if t in b2.currencies:
                    b1.currencies[t] = b2.currencies[t]
                b1.errors.pop(t, None)
            elif t in b2.errors:
                b1.errors[t] = b2.errors[t]
        self.last_errors = dict(b1.errors)
        return b1
