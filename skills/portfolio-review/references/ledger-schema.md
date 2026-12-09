# Canonical `ledger.json` Schema (v1.0)

Every downstream analytical engine consumes only `ledger.json`. When writing a Tier-2 converter (`workspace/convert_<broker>.py`), output a JSON object conforming strictly to this spec and verify it with `python -m portfolio_review validate workspace/ledger.json`.

## Top-Level Structure

```json
{
  "schema_version": "1.0",
  "meta": {
    "broker": "custom_broker",
    "base_currency": "USD",
    "account_type": "margin",
    "fidelity_mode": "full_ledger",
    "start_date": "2025-01-01",
    "end_date": "2025-12-31",
    "cost_basis_method": "WAC"
  },
  "opening": {
    "positions": {
      "AAPL": {
        "qty": 50,
        "currency": "USD",
        "asset_class": "STK",
        "multiplier": 1,
        "mark_price": 245.10,
        "cost_basis": 9100.00,
        "open_date": "2023-04-12",
        "opt_spec": null
      }
    },
    "cash": {"USD": 12400.50}
  },
  "events": [],
  "corp_actions": [],
  "accrued_div_events": [],
  "marks": {"stk": {}, "opt": {}},
  "symbol_descriptions": {},
  "reconciliation": null
}
```

## Field Rules

### `meta`
- `base_currency`: 3-letter ISO-4217 code (`USD`, `EUR`, `GBP`, `CHF`, `CAD`, `JPY`, etc.).
- `account_type`: `"margin"` or `"cash"`.
- `fidelity_mode`: `"full_ledger"` (deposits, cash, dividends, reconciliation available) or `"trade_only"` (buy/sell trades only — implies external funding from outflows and disables margin interest).
- `cost_basis_method`: `"WAC"` (Weighted Average Cost) or `"FIFO"`.

### `opening.positions[symbol]`
- `qty`: Signed share/contract count (negative for shorts).
- `currency`: 3-letter ISO-4217 instrument currency (major units — e.g. `"GBP"`, NOT `"GBp"`).
- `asset_class`: `"STK"` (stocks, ETFs, ADRs/GDRs, ETPs) or `"OPT"` (equity/index options).
- `multiplier`: `1` for stocks/ETFs; `100` (or contract-specific) for options.
- `mark_price`: **Required** opening mark price per share/option-unit on `start_date` (anchors opening NAV and period P&L conservation).
- `cost_basis` *(optional)*: Historical total cost basis in local `currency` (positive cost for longs) when exported by the broker.
- `open_date` *(optional)*: ISO `YYYY-MM-DD` acquisition date.
- `opt_spec`: `null` for `"STK"`; **required object** for `"OPT"`:
  ```json
  {
    "underlying": "AAPL",
    "expiry": "2025-11-21",
    "strike": 250.0,
    "right": "C",
    "multiplier": 100
  }
  ```

### `events[]`
Every event has `"date": "YYYY-MM-DD"` (must be a weekday `Mon–Fri` for trades and FX — shift overnight/Sunday sessions to Monday) and `"kind"`:
1. **`"trade"`**:
   - Required: `asset_class` (`"STK"`|`"OPT"`), `symbol`, `currency`, `qty` (`>0` buy, `<0` sell), `price`, `proceeds` (`<0` cash outflow for buy, `>0` inflow for sell).
   - Optional: `timestamp`, `isin`, `exchange`, `multiplier`, `commission` (`<= 0`), `tax` (`<= 0`), `codes` (e.g. `["O"]`, `["C"]`, `["C","Ep"]`, `["Ex"]`, `["A"]`), `opt_spec` (required when `asset_class == "OPT"`).
2. **`"fx"`**:
   - Required: `base_cur`, `quote_cur`, `base_qty`, `quote_proceeds`.
   - Optional: `commission_base` (`<= 0`), `commission_cur` (defaults to `meta.base_currency`).
3. **`"deposit"`**:
   - Required: `currency`, `amount` (`>0` deposit, `<0` withdrawal).
4. **`"cashflow"`**:
   - Required: `currency`, `amount`, `category` — strictly one of:
     `dividend`, `wht`, `interest_debit`, `interest_credit`, `interest_wht`, `borrow_fee`, `short_div`, `other_fee`, `tx_tax`.
   - Optional: `symbol`, `description`.

### `corp_actions[]`
Supported `kind` values:
- `{"date": "YYYY-MM-DD", "kind": "split", "symbol": "NVDA", "ratio": 10.0}` (forward `>1` or reverse `<1`)
- `{"date": "YYYY-MM-DD", "kind": "rename", "old_symbol": "OLD", "new_symbol": "NEW"}`
- `{"date": "YYYY-MM-DD", "kind": "spinoff", "parent_symbol": "GE", "child_symbol": "GEV", "child_qty": 25.0, "cost_alloc_pct": 0.22}`
- `{"date": "YYYY-MM-DD", "kind": "merger", "old_symbol": "ACME", "new_symbol": "BIGCO", "share_ratio": 0.5, "cash_per_share": 12.50, "currency": "USD"}`
- `{"date": "YYYY-MM-DD", "kind": "delisting", "symbol": "OLDX", "final_price": 0.0, "currency": "USD"}`

### `reconciliation` *(optional, strongly recommended for `full_ledger`)*
```json
{
  "as_of": "2025-12-31",
  "nav_total": 148250.00,
  "positions": {"AAPL": 50, "NVDA": 100},
  "cash": {"USD": 3892.00},
  "accrued_interest_by_cur": {"USD": -42.10},
  "accrued_div_total": 85.00,
  "fx_close": {"EUR": 1.085},
  "broker_twr": 0.241
}
```

## Unsupported in v0.1 (Refused by `validate`)
Spot crypto (`CRYPTO` or pairs like `BTC-USD`), Futures (`FUT`/`FOP`), Leveraged FX CFDs (`CFD`), Bonds (`BOND`), and weekend trade dates.
