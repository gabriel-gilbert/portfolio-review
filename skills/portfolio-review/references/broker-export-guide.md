# Broker Export Guide

## Interactive Brokers — Flex Query XML (Recommended, Any Language)

IBKR Flex Query XML is language-independent and includes ISINs, listing exchanges, option contract fields, dividends, accruals, and cash balances.

1. Log in to **IBKR Client Portal** → **Performance & Reports** → **Flex Queries**.
2. Click **`+`** next to **Activity Flex Query**.
3. Name it `PortfolioReview` and set Format = **`XML`**.
4. Enable these sections (select **All Fields** in each):
   - **Account Information**
   - **Cash Report**
   - **Change in NAV** (and/or **Equity Summary by Report Date in Base**)
   - **Open Positions** (Summary)
   - **Prior Period Positions** (if carrying positions from before the start date)
   - **Trades** (Orders)
   - **Cash Transactions** (Detail)
   - **Corporate Actions**
   - **Change in Dividend Accruals**
   - **Interest Accruals**
   - **Conversion Rates**
   - **Financial Instrument Information** (`SecurityInfo`)
5. Run the query for your chosen period (e.g. YTD or Custom Date Range), save the `.xml` file into `workspace/statements/`, and run:
   ```bash
   python -m portfolio_review import workspace/statements/<file>.xml --out workspace/ledger.json
   ```

---

## Interactive Brokers — Activity Statement CSV (English or French)

1. Log in to **IBKR Client Portal** → **Performance & Reports** → **Statements**.
2. Run an **Activity Statement** for your desired period and download as **CSV**.
3. Save the `.csv` file into `workspace/statements/` and run:
   ```bash
   python -m portfolio_review import workspace/statements/<file>.csv --out workspace/ledger.json
   ```

---

## Generic 10-Column CSV (Excel, Google Sheets, Portfolio Performance, or Manual)

Create a UTF-8 CSV with the following header row:

```csv
date,kind,symbol,qty,price,proceeds,fee,currency,fx_rate,notes
2025-01-03,deposit,,,0,25000,0,USD,,Initial deposit
2025-01-06,buy,AAPL,50,220.00,-11000,-1.00,USD,,
2025-03-14,dividend,AAPL,0,0,12.50,0,USD,,Cash dividend
2025-05-12,sell,AAPL,-20,235.00,4700,-1.00,USD,,
```

Supported `kind` values:
- Positions/cash opening: `open_pos`, `open_cash`
- Trades & FX: `buy`, `sell`, `trade`, `fx` (symbol formatted as `EUR.USD` or `EUR/USD`)
- External cashflows: `deposit`, `withdrawal`
- Income/fees: `dividend`, `wht`, `interest_debit`, `interest_credit`, `interest_wht`, `borrow_fee`, `short_div`, `other_fee`, `tx_tax`
- Corporate actions: `split` (`qty` = split ratio), `rename` (`notes` = new symbol)

If you omit `deposit` and `open_cash` rows, the importer automatically sets `fidelity_mode = "trade_only"` and displays a transparent banner in the reports.

---

## Other Brokers (Schwab, Fidelity, DEGIRO, Trading 212, Robinhood, Saxo, etc.)

Export your transaction history (and cash/position summary if available) as **CSV, TSV, or XLSX** — avoid PDF exports. Place the file in `workspace/statements/` and ask your AI coding agent to run the `portfolio-review` skill: it will generate a local Python converter (`workspace/convert_<broker>.py`) and verify it deterministically with `python -m portfolio_review validate workspace/ledger.json`.

Want built-in Tier-1 support for your broker? Open a PR with a **redacted** real export fixture!
