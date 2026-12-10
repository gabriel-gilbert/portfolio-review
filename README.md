# Portfolio Review

**Show any self-directed investor, day by day, whether their trades beat freezing their portfolio or simply holding the index — running locally on their own broker export.**

Works standalone as a zero-dependency Python CLI (`>= 3.10`, pure standard library) or as a **Universal AI Agent Skill** across **Claude Code, Codex CLI, Cursor, Gemini CLI / Antigravity, and OpenCode**.

---

## What It Generates (2 Interactive Local HTML Reports + CSV)

1. **Counterfactual Decision Analysis (`1_decision_analysis.html` + `decision_ledger.csv`)**
   - **Portfolio-Freeze Counterfactual:** Evaluates every active trading day against 4 live-switchable base-currency benchmarks (**Nasdaq-100**, **S&P 500**, **Risk-Free**, and **Cash 0%**).
   - **Exact 1× Equity vs. Margin Separation:** Positive free cash is benchmarked at 1× in your base currency (zero foreign-FX drift); debt-funded trades above 1× are evaluated against calibrated margin debit rates with short-sale proceeds locked as collateral.
   - **Order-Independent Shapley Carry & Zero-Drift Rounding:** Every hero tile, waterfall bar, monthly bar, phase card, per-symbol footer, and daily 7-bucket ledger row (`Buys + Sales + Shorts + Options + Intraday + FX + Fees`) sums with **exact 0-unit rounding drift**.
   - **Option Exit-Timing Audit:** Pro-rata Weighted Average Cost option matching with early-exit vs. hold-to-expiry comparison.
2. **Deep Dive & Return Bridge (`2_deep_dive.html`)**
   - **Milestone-Exact Carino Return Bridge:** Cleanly decomposes `Benchmark + 1× Stock Selection + Leverage + Financing = Actual Return`.
   - **Risk & Drawdown Profile:** Weekday-to-weekday compounded CAGR Sharpe, standard Sortino vs. your base-currency risk-free series, and max drawdown.
   - **Interactive Stock Correlation Heatmap:** Period (`Start` / `3M` / `6M` / `1Y`), Weekly/Daily, and `Base` / `Local` / `USD` toggles with Effective Independent Bets (`N_eff`).
   - **P&L & Closed-Trade Habits:** Period P&L by theme, location, and stock; gross/net/effective exposure over time; Weighted Average Cost (default) or `--cost-basis fifo` closed-trade holding-period breakdown and post-sale outcome audit.

---

## Live Demo (Fictional Account, Real 2025 Market Data)

**[Open the live demo →](https://gabriel-gilbert.github.io/portfolio-review/)** Both interactive reports, built from `examples/demo_ibkr_flex.xml`. Nothing to install. (Offline copy: `examples/docs/index.html`.)

- **Period:** Jan 3 – Dec 31, 2025, a completed past year (reports generated in Dec 2026).
- **Account:** fictional USD margin account (made-up trades and deposits).
- **Market data:** real. 10:30 a.m. ET fill prices and daily closes, dividends, Netflix's 10-for-1 split (Nov 17, 2025) and Fed Funds-based margin interest. `examples/demo_prices.csv` uses split-adjusted closes (Yahoo Finance convention).
- **Estimated:** only the NVDA option premiums (Black-Scholes), because historical option quotes aren't publicly available.

Try rebuilding the demo locally in 5 seconds (completely offline, no network required):

```bash
# macOS / Linux (on Windows use `py -3` or `python` and set PYTHONPATH=src)
PYTHONPATH=src python3 -m portfolio_review import examples/demo_ibkr_flex.xml --out workspace/demo_ledger.json
PYTHONPATH=src python3 -m portfolio_review build \
  --ledger workspace/demo_ledger.json \
  --symbols examples/demo_symbols.json \
  --prices examples/demo_prices.csv \
  --skip-fetch \
  --out workspace/reports/demo
```

---

## Quickstart (On Your Own Broker Export)

### Option A — Standalone Python CLI (No AI Agent Needed for Built-In Formats)

```bash
# 1. Place your IBKR Flex XML, IBKR Activity CSV (EN/FR), or Generic CSV in workspace/statements/
PYTHONPATH=src python3 -m portfolio_review import workspace/statements/my_statement.xml --out workspace/ledger.json

# 2. Validate cash, positions, corporate actions, and reconciliation
PYTHONPATH=src python3 -m portfolio_review validate workspace/ledger.json

# 3. Build Pages 1 & 2 (fetches daily market closes locally & caches them in workspace/price_cache.json)
PYTHONPATH=src python3 -m portfolio_review build --ledger workspace/ledger.json
```

*(Optional: install once with `pip install -e .` to run `portfolio-review import|validate|build` without setting `PYTHONPATH`.)*

### Option B — Universal AI Agent Skill (Any Broker CSV/TSV/XLSX)

#### Claude Code (Plugin)
Add the marketplace, then install the plugin:
```text
/plugin marketplace add gabriel-gilbert/portfolio-review
/plugin install portfolio-review@portfolio-review-marketplace
```
Or test a local clone directly without installing:
```bash
claude --plugin-dir /path/to/portfolio-review
```
Drop your statement into `./workspace/statements/` in your working folder and invoke **`/portfolio-review:portfolio-review`**.

#### Codex CLI & Antigravity (`agy`) (Global Skill)
Install the zero-dependency Python package once so `python3 -m portfolio_review` works from any folder:
```bash
pip install -e /path/to/portfolio-review
# Or directly from GitHub:
# pip install git+https://github.com/gabriel-gilbert/portfolio-review.git
```
Then symlink the skill directory:
```bash
# Codex CLI (verify with `/skills`, invoke with `$portfolio-review`)
mkdir -p ~/.agents/skills
ln -sfn /path/to/portfolio-review/skills/portfolio-review ~/.agents/skills/portfolio-review

# Antigravity (agy)
mkdir -p ~/.gemini/config/skills
ln -sfn /path/to/portfolio-review/skills/portfolio-review ~/.gemini/config/skills/portfolio-review
```
*(Per-project shortcut: symlinking into `<project>/.agents/skills/portfolio-review` is auto-discovered by both Codex CLI and `agy`, or simply open this repo directly — `AGENTS.md` loads automatically across Codex, Cursor, Gemini CLI / Antigravity, and OpenCode.)*

For any unsupported broker CSV/TSV/XLSX (Schwab, Fidelity, DEGIRO, Trading 212, Robinhood, Saxo, etc.), the agent writes a small local converter (`workspace/convert_<broker>.py`) and verifies it deterministically with `validate`.

---

## Supported Scope (v0.1)

| Category | Supported in v0.1 | Deferred / Out of Scope |
|---|---|---|
| **Built-in Adapters** | IBKR Flex XML (any UI language), IBKR Activity CSV (EN/FR), Generic 10-column CSV (+ `--overlay` post-statement fills) | Named Schwab / Fidelity / DEGIRO / Trading 212 / Robinhood adapters — PRs with **redacted real exports** welcome! |
| **Other Brokers** | Any CSV/TSV/XLSX via AI-agent converter checked by `validate` (supports `full_ledger` and honest `trade_only` modes) | PDF statements |
| **Asset Classes** | Stocks, ETFs, ADRs/GDRs, Leveraged ETPs, Equity/Index Options | Spot Crypto (24/7 weekend trading), Futures, CFDs, Bonds |
| **Currencies & RF Benchmarks** | Any ISO-4217 base currency (`USD`, `EUR`, `GBP`, `CAD`, `AUD`, `HKD`, `CHF`, `JPY`, etc.), minor-unit normalization (`GBp`/`GBX`, `ZAc`, `ILA`), automatic USD FX triangulation; live daily TR overnight/T-Bill ETFs for `USD` (`SGOV`), `EUR` (`XEON.DE`), `GBP` (`CSH2.L`), `CAD` (`CMR.TO`), `AUD` (`AAA.AX`), `HKD` (`3053.HK`), and overridable policy-rate RF fallback for other currencies | — |
| **Market Data** | Yahoo Finance public chart endpoint (cached locally) OR user-supplied offline CSV/JSON via `--prices` | Paid market-data APIs |

---

## Privacy & Methodology Disclosures

- **Local execution:** Your brokerage statements, quantities, cash balances, trade prices, and P&L never leave your machine.
- **Market price lookups:** By default, historical closes are fetched directly from Yahoo Finance's public chart endpoint using only **ticker symbols and date ranges** — meaning Yahoo can see which tickers you held or traded (never your quantities, cash, or returns). For 100% air-gapped operation, supply your own prices CSV/JSON via `--prices <file> --skip-fetch`.
- **Option marks between trades:** Because Yahoo Finance does not serve historical option chains, daily option valuations between broker trade dates are Black-Scholes estimates calibrated to the nearest trade mark's implied volatility (disclosed plainly in `0_info.md`).
- **Risk-free benchmark rates:** For `USD`, `EUR`, `GBP`, `CAD`, `AUD`, and `HKD`, the risk-free curve uses live daily Total-Return (`adjclose`) overnight/T-Bill ETFs from Yahoo Finance. For other base currencies, a constant policy-rate fallback is used and disclosed in `0_info.md` — override `benchmarks.rf` via `--config workspace/config.json` for historical multi-year precision.
- **Maintenance note:** Because Yahoo Finance's undocumented chart endpoint and broker export headers occasionally change, this tool is designed to be low-maintenance and zero-server-cost with a swappable price provider (`--prices` CSV/JSON fallback).

---

## Running Tests

Zero third-party packages required (uses Python's built-in `unittest`):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## Disclaimer

*Retrospective educational analytics only — not financial, investment, or tax advice.*
