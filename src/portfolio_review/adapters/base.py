"""Base class and shared trading-date normalization helpers for broker adapters."""
import datetime as dt


def shift_trading_date(ts_str, asset_class="STK", currency="", symbol="", is_fx=False):
    """Map an exchange/broker execution timestamp onto its effective weekday trading session.

    Rules (matching institutional overnight session attribution):
      - Friday evening auto-FX / post-close sweeps stay on Friday (never shift to Saturday).
      - Sunday evening (>= 18:00) belongs to Monday's trading session.
      - Asian/KRW overnight sessions (>= 19:00 ET) shift to next day.
      - Late US overnight / HKD / paired overnight FX (>= 20:00 ET) shift to next day.
      - Any remaining Saturday/Sunday date shifts forward to Monday (never leaves a weekend move).
    """
    s = (ts_str or "").strip()
    if not s:
        raise ValueError("Empty trade timestamp")
    # Support 'YYYY-MM-DD, HH:MM:SS', 'YYYY-MM-DD HH:MM:SS', 'YYYYMMDD;HHMMSS', 'YYYY-MM-DDTHH:MM:SSZ', or 'YYYY-MM-DD'
    if "," in s:
        d_part, t_part = [x.strip() for x in s.split(",", 1)]
    elif ";" in s:
        d_part, t_part = [x.strip() for x in s.split(";", 1)]
    elif "T" in s:
        d_part, t_part = s.split("T", 1)
    elif " " in s:
        d_part, t_part = s.split(" ", 1)
    else:
        d_part, t_part = s, ""

    if len(d_part) == 8 and d_part.isdigit():
        d_obj = dt.date(int(d_part[:4]), int(d_part[4:6]), int(d_part[6:8]))
    else:
        d_obj = dt.date.fromisoformat(d_part[:10])

    hour = None
    if t_part:
        t_clean = t_part.strip().replace(":", "")
        if len(t_clean) >= 2 and t_clean[:2].isdigit():
            hour = int(t_clean[:2])

    if hour is not None:
        if d_obj.weekday() == 4:
            return d_obj
        if d_obj.weekday() == 6 and hour >= 18:
            return d_obj + dt.timedelta(days=1)
        if (currency == "KRW" or (is_fx and "KRW" in symbol)) and hour >= 19:
            d_obj = d_obj + dt.timedelta(days=1)
        elif hour >= 20:
            d_obj = d_obj + dt.timedelta(days=1)

    # Guard against Saturday/Sunday dates on equities/FX
    if d_obj.weekday() == 5:
        d_obj += dt.timedelta(days=2)
    elif d_obj.weekday() == 6:
        d_obj += dt.timedelta(days=1)
    return d_obj


class BrokerAdapter:
    """Abstract base class for deterministic Tier-1 broker statement importers."""

    name = "base"

    def can_parse(self, path):
        raise NotImplementedError

    def parse(self, path, base_currency=None):
        raise NotImplementedError
