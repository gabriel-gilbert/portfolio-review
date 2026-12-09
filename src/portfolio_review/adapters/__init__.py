"""Built-in Tier-1 broker adapters and auto-detection."""
from portfolio_review.adapters.base import BrokerAdapter
from portfolio_review.adapters.generic_csv import GenericCSVAdapter, load_overlay_events
from portfolio_review.adapters.ibkr_csv import IBKRCSVAdapter
from portfolio_review.adapters.ibkr_flex import IBKRFlexAdapter

ALL_ADAPTERS = [
    IBKRFlexAdapter(),
    IBKRCSVAdapter(),
    GenericCSVAdapter(),
]


def detect_adapter(path):
    """Return the first built-in Tier-1 adapter that recognizes `path`, or None."""
    for adapter in ALL_ADAPTERS:
        if adapter.can_parse(path):
            return adapter
    return None


def get_adapter(name):
    """Look up a built-in adapter by canonical name ('ibkr_flex', 'ibkr_csv', 'generic_csv')."""
    for adapter in ALL_ADAPTERS:
        if adapter.name == name:
            return adapter
    raise ValueError(f"Unknown built-in adapter '{name}'. Available: {[a.name for a in ALL_ADAPTERS]}")
