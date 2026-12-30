# Blazing Trades

A collection of tools for downloading IBKR market data, inspecting option positions, researching short strangles, cash-secured puts, and monthly expirations, and reporting realized P&L.

---

## Project structure

```text
├── csp_wheel_backtest.py                  # Model cash-secured puts and assignments from daily bars
├── csp_wheel_monte_carlo.py               # Fit a CSP ruleset to historical data
├── csp_wheel_spot_check.py                # Review current CSP positions through IBKR
├── data/
│   ├── csp_wheel_rules.json               # Default CSP rules
│   └── short_strangle_rules.json          # Default short-strangle rules
├── DeGiro-Greeks-Overlay-1.0.user.js      # Show Greeks on the DeGiro portfolio page
├── DeGiro-Options-Month-Buttons.user.js   # Filter DeGiro options by expiration month
├── greeks_service.py                      # Serve option Greeks for the DeGiro overlay
├── ibkr_historical.py                     # Download IBKR historical stock candles
├── ibkr_option_greeks.py                  # Summarize IBKR option positions and Greeks
├── max_pain_ibkr.py                       # Calculate monthly option max pain
├── opex_spot.html                         # Explore expiration ranges and implied moves
├── opex_spot.py                           # Build the monthly expiration study CSV
├── opex_study_results.csv                 # Example input for the OPEX dashboard
├── pine/
│   └── agq_csp_simulator.pine             # TradingView source for the CSP strategy rules
├── pl_report.py                           # Report realized P&L from broker CSV exports
├── README.md
├── requirements.txt                       # Shared Python dependencies
├── short_strangle_backtest.py             # Run the daily OHLC backtest in the terminal
├── short_strangle_monte_carlo.py          # Search for cost-aware backtest rulesets
├── short_strangle_rules.py                # Load shared rules and classify positions
├── short_strangle_service.py              # Run Panopticon for IBKR positions and ruleset backtests
├── short_strangle_spot_check.py           # Review current short strangles through IBKR
├── templates/                             # Panopticon HTML templates and static assets
└── tests/
    ├── test_premium_calculation.py        # Premium signs, intrinsic value, and scaling
    ├── test_short_strangle_backtest.py    # Pricing, strike selection, and reporting
    └── test_short_strangle_spot_check.py  # Decisions, estimates, and position grouping
```

## IBKR workflow

1. **Manage risk.** Open [Panopticon](#panopticon-dashboard) to review current IBKR positions and proposed adjustments in a browser, or run **`short_strangle_spot_check.py`** with a ruleset for a terminal report. Run **`ibkr_option_greeks.py`** for a portfolio-wide view of your option positions and Greeks.
2. **Build a strategy.** Use **`ibkr_historical.py`** to download the ticker and history you want to study. Choose daily candles (`1d`) for the short-strangle tools. Run **`short_strangle_monte_carlo.py`** with that CSV, an evaluation count, and a starting ruleset such as **`data/short_strangle_rules.json`**. The optimizer saves a fitted ruleset JSON beside the CSV.
3. **Visualize the strategy.** Use Panopticon’s **Backtest** tab to compare rulesets, view charts, and explore the trades table. Pass the CSV and ruleset to **`short_strangle_backtest.py`** for a terminal report.
4. **Plan for expiration.** Run **`opex_spot.py`** to download its own Yahoo Finance data, then open the generated **`opex_study_results.csv`** in **`opex_spot.html`** to see the next monthly implied move. Use **`max_pain_ibkr.py`** with a ticker, a monthly expiry, and `--payout-report top10` or `within-1sd` to review max pain and the payout by strike from IBKR.

## DeGiro workflow

1. **Filter positions by expiration.** Install **`DeGiro-Options-Month-Buttons.user.js`** in Tampermonkey and open the DeGiro portfolio page. Choose an expiry month to focus on those option positions, or select **ALL** to restore the full view.
2. **Review portfolio exposure.** Start TWS or IB Gateway with API access enabled, then run **`greeks_service.py`**. Install **`DeGiro-Greeks-Overlay-1.0.user.js`** in Tampermonkey and open the portfolio page to see IBKR delta and theta on your DeGiro option rows. The overlay also shows extrinsic premium by ticker, total theta, and share-equivalent delta exposure.
3. **Report realized P&L.** Export your DeGiro transaction history as a CSV and pass it to **`pl_report.py`** for a monthly realized P&L report. Use `--details` for the per-product breakdown or `--write` to export the report to Excel.

## Getting started

Install the shared dependencies with `python -m pip install -r requirements.txt`.
Install `openpyxl` separately if you want Excel output from `pl_report.py`.
IBKR tools need TWS or IB Gateway with API access enabled. The OPEX pipeline
uses Yahoo Finance, and the backtest and optimizer work from local files.

When TWS or Gateway reports an occupied client ID, the IBKR scripts try the
next ID automatically. The configured ID is the starting point.
`IB_CLIENT_ID_ATTEMPTS` sets the maximum number of attempts (default `10`).

| Script | Starting client ID | Environment override |
|---|---:|---|
| `greeks_service.py` | 777 | `IB_CLIENT_ID` |
| `ibkr_option_greeks.py` | 778 | `IB_OPTION_GREEKS_CLIENT_ID` |
| `max_pain_ibkr.py` | 779 | `IB_MAX_PAIN_CLIENT_ID` |
| `short_strangle_spot_check.py` | 780 | `IB_STRANGLE_CLIENT_ID` |
| `short_strangle_watchlist.py` | 781 | `IB_WATCHLIST_CLIENT_ID` |
| `ibkr_historical.py` | 782 | `IB_HISTORICAL_CLIENT_ID` |
| `short_strangle_service.py` | 783 | `IB_STRANGLE_SERVICE_CLIENT_ID` |
| `csp_wheel_spot_check.py` | 784 | `IB_CSP_WHEEL_CLIENT_ID` |

The browser charts use Plotly from a CDN. Panopticon’s Backtest tab loads files
from `data/` or through its file pickers. Download ticker history with `ibkr_historical.py` and keep
strategy rulesets under `data/`. Git tracks the two default rulesets and ignores
locally generated ruleset JSON files saved there.

---

## Section 1 — DeGiro Options Tools

Two Tampermonkey userscripts that enhance the DeGiro portfolio page with options-specific features.

![DeGiro options dashboard](img/degiro_ss_dashboard.png)

### Requirements

- [Tampermonkey](https://www.tampermonkey.net/) browser extension
- Both scripts are scoped to `https://trader.degiro.nl/trader/#/portfolio/assets`

### Installation

1. Open the raw userscript URL in your browser:
   - [DeGiro Options Month Buttons](https://raw.githubusercontent.com/eguilder/blazing-trades/main/DeGiro-Options-Month-Buttons.user.js)
   - [DeGiro Greeks Overlay](https://raw.githubusercontent.com/eguilder/blazing-trades/main/DeGiro-Greeks-Overlay-1.0.user.js)
2. Tampermonkey should open its install screen automatically.
3. Install or update the script from that screen.

If an existing manually pasted script does not detect updates, remove that Tampermonkey copy and reinstall it from the raw URL above. Future updates use the script's `@updateURL` and `@downloadURL` metadata.

---

### Script 1 — DeGiro Options Month Buttons

**File:** `DeGiro-Options-Month-Buttons.user.js`

Adds a row of filter buttons above the portfolio table, one per expiry month present in the portfolio. Clicking a month hides all option rows for other expiries, making it easy to focus on a single expiration.

**Buttons:**
- `ALL` — show all rows
- `JAN`, `FEB`, ... — show only that expiry month

The active filter is highlighted in green. The button bar updates automatically when positions change.

---

### Script 2 — DeGiro Greeks Overlay

**File:** `DeGiro-Greeks-Overlay-1.0.user.js`

Fetches live option Greeks from a local IBKR-connected API server (`greeks_service.py`) and overlays them directly onto the DeGiro portfolio table.

#### What It Adds

**Table columns** (inserted after Total P/L):

| Column | Description |
|---|---|
| `Δ` | Per-share delta from IBKR model Greeks |
| `Θ` | Per-share theta from IBKR model Greeks |

**Summary panel** (fixed top-right overlay):

| Field | Description |
|---|---|
| Premium by Ticker | Current extrinsic/time premium value per ticker, excluding intrinsic ITM value |
| Portfolio Θ | Total theta across all positions (`theta × qty × multiplier`) |
| Synthetic Shares | Per-ticker delta exposure (`delta × qty × multiplier`), showing the equivalent share position each underlying's options represent |

Options that IBKR identifies as in the money are outlined with a red border in the portfolio table. The service derives this from the underlying price in IBKR model Greeks: calls are in the money when spot is above the strike, and puts when spot is below the strike.

The backend batches contract qualification and market-data requests for all uncached positions, then waits once for the shared Greeks response. This avoids the previous per-position three-second delay.

The strike/spot bar uses a separate IBKR stock quote request in live mode
(`reqMarketDataType(1)`) rather than the option model's `undPrice`. A live
IBKR market-data subscription for the underlying is required; without one,
the service falls back to delayed data and marks the quote as delayed.

### Greeks API service (`greeks_service.py`)

The overlay sends its DeGiro option rows to this Flask service. The service maps
underlying identifiers to IBKR contracts, batches requests, and caches recent
quote results. Start it before opening the overlay.

```bash
pip install -r requirements.txt
python greeks_service.py
```

The service connects to IBKR at `127.0.0.1:7496` with client ID `777` by default.
Set `IB_HOST`, `IB_PORT`, or `IB_CLIENT_ID` to change the connection. Flask
listens on all interfaces on port `5000`.

| Endpoint | Behavior |
|---|---|
| `GET /health` | Returns the current IBKR connection status. |
| `POST /greeks` | Accepts an array of positions with `underlying`, `expiry`, `strike`, and `right`. Optional `qty` defaults to one, and `rowId` associates a response with its source row. Returns Greeks, spot, premium, and portfolio theta data when available. |

On Windows, Python 3.14+ also works when the dependencies are installed into
that interpreter:

```powershell
py -3.14 -m pip install -r requirements.txt
py -3.14 .\greeks_service.py
```

To choose a different starting client ID, set `IB_CLIENT_ID`:

```powershell
$env:IB_CLIENT_ID = "784"
py -3.14 .\greeks_service.py
```

Configure the API host in the script:

```js
const API_URL = 'http://127.0.0.1:5000/greeks';
```

#### Supported Underlyings

Configured in `greeks_service.py`:

| Key | Symbol | Exchange | Multiplier |
|---|---|---|---|
| `ADY` | ADYEN | FTA | 10 |
| `ASL` | ASML | FTA | 100 |
| `BES` | BESI | FTA | 100 |
| `ING` | ING | FTA | 100 |

Add further underlyings by extending the `UNDERLYINGS` dict in `greeks_service.py`.

---

## Section 2 — IBKR Tools

### IBKR Historical OHLCV

**File:** `ibkr_historical.py`

Downloads historical stock or index candles from IBKR and writes them to CSV. Supply the
ticker, a bar size, and at least one of `lookback` or `--start-date`.
The default CSV path uses the lowercase ticker and requested bar size.
For example, `WING 1y 1d` writes `data/wing_1d.csv`. Use `--output` to choose a different path.

| Argument | What it controls |
|---|---|
| `lookback` | A positive number of years of data, such as `1y` or `1.5y`. Each year is 365 days and the duration rounds up to whole days. Place it between the ticker and bar size. By itself, it counts backward from today. With `--start-date`, it sets the duration starting on that date, up to today. |
| `bar_size` | The interval per candle. Supported sizes are `1m`, `2m`, `3m`, `5m`, `10m`, `15m`, `20m`, `30m`, `1h`, `2h`, `3h`, `4h`, `6h`, `8h`, and `1d`. |
| `--start-date YYYY-MM-DD` | The first UTC calendar date to include. Without a lookback, downloads through today. |
| `--average-close` | Prints the mean daily close, P&L at the final close, and the annualized money-weighted return for buying one unit at every close with zero transaction costs. Requires `1d` bars and skips CSV export. |
| `--security-type stock` or `--security-type index` | Selects the IBKR contract type. SPX defaults to an index on `CBOE`. For another index, specify `--security-type index`, its `--exchange`, and its `--currency` if it differs from USD. |

TWS or IB Gateway must be running with API access enabled. Delayed data is the
default, and regular trading hours are used unless `--include-extended-hours`
is supplied. The historical downloader starts at client ID `782` by default.
Use `--client-id` or `IB_HISTORICAL_CLIENT_ID` to choose another starting ID.

```powershell
py -3 .\ibkr_historical.py AGQ 1y 1d
py -3 .\ibkr_historical.py AGQ 1y 1d --average-close
py -3 .\ibkr_historical.py SPX 3y 1d --average-close
py -3 .\ibkr_historical.py AGQ 1y 1d --start-date 2023-01-01 --output .\data\agq_2023_1d.csv
py -3 .\ibkr_historical.py AGQ 1.5y 1d --start-date 2022-07-01 --output .\data\agq_2023_with_warmup_1d.csv
py -3 .\ibkr_historical.py AGQ 1d --start-date 2024-01-01 --output .\data\agq_since_2024.csv
py -3 .\ibkr_historical.py AAPL 2y 5m --output .\data\aapl_5m.csv
py -3 .\ibkr_historical.py MSFT 1y 1h --market-data-type 1 --include-extended-hours
```

The script chunks requests to fit IBKR historical-data limits and deduplicates
overlapping boundary candles. The CSV contains `timestamp`, `open`, `high`, `low`,
`close`, `volume`, `average`, and `bar_count`. Use `1d` for either short-strangle
backtester or the optimizer. Large multi-year minute-bar downloads can take a
long time because IBKR applies historical-request pacing limits.

---

### IBKR Option Greeks Summary

**File:** `ibkr_option_greeks.py`

Connects directly to IBKR, reads current option positions, requests IBKR model
Greeks for each option contract, and prints the current underlying price, total
delta/theta by underlying, total extrinsic premium for all option positions,
and a delta dollar exposure column plus a detailed per-contract breakdown.
`Delta $` is calculated as total delta exposure multiplied by the underlying
share price. Premium is shown from the cash-flow perspective: short positions
are positive (premium received) and long positions are negative (premium paid).
`OTM Premium` includes the full premium for OTM options and, for ITM options,
subtracts intrinsic value first; it is scaled by the option multiplier and
broken down by expiration month.

#### Usage

```powershell
pip install -r requirements.txt
py -3 .\ibkr_option_greeks.py
```

IBKR TWS or Gateway must be running with API access enabled. By default the
script connects to `127.0.0.1:7496`, uses delayed market data, and starts with
client id `778` so it does not collide with `greeks_service.py`, which defaults
to `777`.

#### Options

| Flag | Default | Description |
|---|---:|---|
| `--host` | `127.0.0.1` | IBKR TWS/Gateway host |
| `--port` | `7496` | IBKR TWS/Gateway API port |
| `--client-id` | `778` | First IBKR API client id to try |
| `--client-id-attempts` | `10` | Number of sequential client ids to try |
| `--connect-timeout` | `4.0` | Seconds to wait for each connection attempt |
| `--option-exchange` | `SMART` | Exchange used when a position contract has no exchange |
| `--stock-exchange` | `SMART` | Exchange used when requesting underlying stock prices |
| `--wait` | `6.0` | Seconds to wait for model Greeks per contract |

Environment variables are also supported:

```powershell
$env:IB_HOST = "127.0.0.1"
$env:IB_PORT = "7496"
$env:IB_OPTION_GREEKS_CLIENT_ID = "778"
$env:IB_CLIENT_ID_ATTEMPTS = "10"
$env:IB_CONNECT_TIMEOUT = "4"
$env:IB_OPTION_EXCHANGE = "SMART"
$env:IB_STOCK_EXCHANGE = "SMART"
```

If IBKR reports `client id is already in use`, the script automatically tries
the next id. If IBKR reports `Please enter exchange` for an option market-data
request, the script fills blank option exchanges with `SMART`; override this
with `--option-exchange` if a specific venue is required.

---

### IBKR Option Max Pain

**File:** `max_pain_ibkr.py`

Fetches one standard monthly expiration from IBKR, calculates open-interest max pain, and prints either the ten strikes with the lowest aggregate expiration payout or every strike within one standard deviation of the mean strike. Weekly and daily expiration dates are rejected. Select the report with the required `--payout-report` option: `top10` or `within-1sd`.

Also prints the underlying price and the total expiration payout at each of the closest available strikes strictly below and above that price. If spot equals a strike, it uses the neighboring strikes on either side. Each total uses intrinsic value times open interest and the contract multiplier across the fetched chain. The underlying price follows the selected market-data type, so it may be delayed or frozen. If neither a stock quote nor an option model's underlying price is available, the script reports the nearest-strike totals as unavailable. If there is no fetched strike on one side of spot, that side is reported as unavailable.

The script requests actual contracts for the selected expiration with `reqContractDetails`, which avoids invalid strike/expiration combinations returned by a Cartesian option-chain definition. It uses streaming market-data requests so delayed open-interest ticks have time to arrive, and reports progress while connecting, loading contracts, waiting for ticks, and calculating payouts. This has been verified with MPWR.

```powershell
py -3 .\max_pain_ibkr.py AAPL 2026-09-18 --market-data-type 3 --payout-report top10 --output aapl_max_pain.csv --chain-output aapl_chain.csv
```

For example:

```powershell
py -3 .\max_pain_ibkr.py MPWR 2026-09-18 --market-data-type 3 --payout-report top10
```

European-listed options use their IBKR exchange and currency. For ASML and ADYEN on FTA, use:

```powershell
py -3 .\max_pain_ibkr.py ASML 2026-09-18 --exchange FTA --currency EUR --market-data-type 3 --payout-report top10
py -3 .\max_pain_ibkr.py ADYEN 2026-09-18 --exchange FTA --currency EUR --market-data-type 3 --payout-report within-1sd
```

The script automatically uses IBKR trading classes `ASL` for ASML and `ADY` for ADYEN. You can override this with `--trading-class` when needed. The contract multiplier is read from IBKR, so instruments such as ADYEN (typically multiplier 10) and ASML (typically multiplier 100) are handled without hard-coded values. The max-pain calculation uses expiration intrinsic value and open interest; European exercise style does not change that expiration calculation.

TWS or IB Gateway must be running with API access enabled. Use `--market-data-type 1` for live data when the account has the required subscriptions. The default connection is `127.0.0.1:7496` with client id `779`; override with `--host`, `--port`, and `--client-id`.

### Short-Strangle Spot Check

**File:** `short_strangle_spot_check.py`

Strategy rulesets live in `data/`. The text-mode backtester defaults to
`data/short_strangle_rules.json`, and the live spot checker requires a path
through `--ruleset`. Both use `short_strangle_rules.py` to apply the same decision
rules. In Panopticon’s **Backtest** tab, select a ruleset using **Ruleset JSON**.

Reads short call/put pairs from the current IBKR portfolio and prints a
read-only indication for each underlying and expiration: `HOLD`,
`REPOSITION`, `ROLL`, `HEDGE`, or `TEMPORARY_CLOSE_REVIEW`. It requests IBKR model
Greeks and scans all listed strikes for the selected expiry and option side
in batches. Replacement strikes must be at or below the applicable absolute
delta target, normally 0.20 with the default ruleset. If no strike qualifies,
the report distinguishes missing contracts, unavailable deltas, and deltas
above the target.
Matching same-ticker stock positions are included in the current delta total.
Both the spot check and Panopticon include long options in current and
proposed delta and daily theta. Each option Greek is multiplied by its
signed quantity. Totals are per share, and the dashboard also shows net
delta in shares. The spot check and dashboard treat a short call and its
higher-strike long calls at the same expiry as one call leg. **Net call**
shows their signed, quantity-weighted delta, theta, gamma and vega. The
call needle, alerts, tightening and replacement selection use the net
delta and the regular strangle ruleset. A short call at −0.418 and a
long call at +0.305 move the needle to −0.113. When the short call rolls
to another expiry, the retained long still counts toward combo totals.
Long legs stay in place when the short strikes or expiries change.

Within each account, ticker, currency, trading class and multiplier, the
tools match same-expiry outer longs to the nearest short first. Remaining
long contracts go to the closest expiry and then strike on the same side.
Each contract counts once. Check the listed legs if you also hold a
separate long option on that ticker.

If stock shares are present, the recommendation includes closing that position
and any applicable option adjustment.
Suggested roll expirations are monthly only. If an existing strangle contains
a weekly or daily leg, the spot check recommends moving both legs to the next
monthly expiration unless temporary-close review has priority.

The default market-data type is delayed-frozen (`4`), which is intended for
use outside regular market hours. Use `--market-data-type 1` when live market
data is available, or `3` for delayed data. Contract definitions and
model Greeks must still be available through TWS/Gateway.

When IBKR supplies an underlying price and historical volatility but no
usable option Greeks, the script can estimate delta and theta with
Black–Scholes. The report labels estimated deltas.

For `ROLL` and `REPOSITION` decisions, it also estimates cash flow from valid
bid/ask mids: buying back the current short leg is a debit and selling the
replacement is a credit, scaled by quantity and multiplier. If IBKR does not
provide bid and ask values for every leg, the report marks the estimate
unavailable rather than substituting a stale close.

The action report also shows implied-move price limits for the current
strangle and, when applicable, the proposed strangle. These are calculated as
spot plus or minus the combined put and call premium; outside hours the report
labels whether it used bid/ask mids or a last/close fallback.

```powershell
py -3 .\short_strangle_spot_check.py --ruleset .\data\short_strangle_rules.json
py -3 .\short_strangle_spot_check.py --ruleset .\data\short_strangle_rules.json --ticker AAPL --market-data-type 3
```

The spot-check requires an explicit `--ruleset PATH` on every invocation.
Use `--ticker` or `--symbol` to limit it to one underlying. The
text-mode backtester also accepts `--ruleset PATH`; if omitted, it uses the
repository ruleset or the file selected by `SHORT_STRANGLE_RULESET`.

Default decision thresholds:

- More than 28 DTE with a threatened short leg: `REPOSITION` at or above
  0.35 delta; there is no upper-DTE limit.
- 21–24 DTE: early `REPOSITION` qualifies when a leg reaches 0.25 absolute
  delta. The rule uses the per-leg alert threshold without an upper delta cap.
- 20 DTE or less with a threatened short leg: `ROLL` into the next available
  expiration, replacing both legs into the same new expiration.
- For `REPOSITION`, keep the untested leg unchanged when its absolute delta is
  at least 0.15. If it is below 0.15, reposition it too toward 0.25 delta.
- If both short-leg deltas are below 0.25 and one is below 0.10, recommend
  `REPOSITION` for legs below 0.20. The replacement target depends on the leg's
  current delta and the configured single-leg keep threshold.
- A stock `HEDGE` can replace a proposed roll or reposition only when an
  opening leg's full bid/ask spread is at least 25% of its midpoint and the
  current combo's buyback value at mids exceeds 10% of account excess
  liquidity in the same currency. Spot must also exceed `hedge_min_spot`
  (500 by default), net combo delta must be below -0.10 per combo, and the
  existing leg-delta and volatility filters apply.
  The hedge buys whole shares toward zero net combo delta and stops short
  of turning the combo net long.
- Absolute short-leg delta at least 0.45 and either a volatility spike or
  strike breach: `TEMPORARY_CLOSE_REVIEW`.
- Otherwise: `HOLD`.

The script is stateless and does not write files, send notifications, schedule
jobs, or submit orders.

### IBKR Watchlist Short-Strangle Screener

The screener uses the same TWS or IB Gateway socket as Panopticon. It uses
`IB_HOST` and `IB_PORT` when set, and otherwise connects to `127.0.0.1:7496`.
Its default client ID is 781, so it can run alongside Panopticon. Set
`--host`, `--port`, or `--client-id` to override these defaults.

In TWS, open the desired watchlist and select **Import/Export** and then
**Export Financial Instruments**. Save the `.csv` or `.txt` file under
`data/watchlists/` to select it by name, or pass its full path.
[IBKR watchlist export instructions](https://www.interactivebrokers.com/support/faq/content/34485530)

The screener accepts comma- or semicolon-delimited TWS exports and ticker-only
files with one symbol per row. It screens USD stocks across exchanges and looks
up the option chain using each resolved contract ID.

```powershell
python short_strangle_watchlist.py --list-watchlists
python short_strangle_watchlist.py --watchlist "My Watchlist"
python short_strangle_watchlist.py --watchlist "C:\path\to\My Watchlist.csv"
python short_strangle_watchlist.py --watchlist volscan --ruleset data/short_strangle_rules.json
```

Run without a watchlist argument to choose from the exported lists. IBKR needs
market-data access for the underlying. When delayed-frozen mode returns an
empty option book for either leg, the screener tries frozen quotes for that leg
and labels them in the table. The strikes are shown even when quotes are unavailable.

Progress and skip reasons appear immediately on stderr. The screener moves
to the next ticker after a request timeout or when a ticker reaches its
60-second limit. Use `--ticker-timeout` to adjust that limit and `--quote-wait`
to adjust the wait for each batch of quotes.

The screener looks for one out-of-the-money put and one out-of-the-money call
in the same expiry and trading class. It loads the entry DTE and model delta
from `data/short_strangle_rules.json` by default (45 DTE and 0.25 delta).
Use `--ruleset` to select another JSON or a `parameter,value` CSV ruleset.
The screener defaults to an 18-day window on either side of the DTE target
(27–63 DTE at the default target). Adjust it with `--dte-window`. It estimates
strikes from the underlying's 30-day IV, falling back to the latest daily IV close.
It starts at the expiry closest to the DTE target and qualifies the closest
strike on each side. If a strike is unlisted for that expiry, it tries nearby
alternatives up to four candidates per side by default. It requests quotes only
for the selected pair. Quoted delta is informational. Explicit `--dte` and
`--delta` values override the ruleset. The ruleset and effective settings
apply to every ticker and appear in the `RULES` block before connecting to IBKR.

The table shows the underlying spot, each leg's IV and `IV Rank 30d`. The rank
compares current underlying IV with the low and high of its daily IV closes
over the past 30 calendar days. The screener uses the latest daily IV when
current IV is unavailable and shows `-` when it cannot calculate a rank.
[IBKR IV history](https://www.interactivebrokers.com/support/faq/content/obtain-historical-option-implied-volatility-69655008)

Premium is the sum of the option midpoints multiplied by the contract
multiplier. Estimated margin uses the published standalone U.S. stock-option
Reg T formula for USD candidates. Broker house requirements, ETF-specific
rules, and portfolio offsets can change the actual margin. Max return
divides midpoint premium by that estimate before fees and slippage, assuming
both legs expire worthless. [IBKR options margin formulas](https://www.interactivebrokers.com/en/trading/margin-options.php?ex=us&hm=us&pm=1&rgt=1&rsk=0&rst=101004100808)

### IBKR Single-Stock Short-Strangle Screener

Pass one ticker to `short_strangle_stock.py` to get the same table for any
USD stock that TWS or IB Gateway can resolve. The command uses the watchlist
screener's connection, market-data, and scan options.

```powershell
python short_strangle_stock.py QLYS
python short_strangle_stock.py QLYS --ruleset data/qlys_entry.csv
python short_strangle_stock.py QLYS --ruleset data/short_strangle_rules.json
```

Save the CSV ruleset with this header and the two entry parameters.

```csv
parameter,value
entry_dte,37
entry_delta,0.18
```

Without a ruleset, the command targets 45 DTE and a model delta of 0.20.
Explicit `--dte` and `--delta` values override the corresponding ruleset values.
The command prints the effective entry rules before connecting to IBKR.

### Panopticon Dashboard

[`short_strangle_service.py`](short_strangle_service.py) serves Panopticon, a
local, read-only dashboard with **Positions** and **Backtest** tabs. Start TWS or IB
Gateway with API access enabled for the Positions tab. Demo mode uses sample
positions. The Backtest tab works from CSV files independently of TWS or Gateway.

```powershell
py -3 .\short_strangle_service.py
py -3 .\short_strangle_service.py --demo
py -3 .\short_strangle_service.py --debug
```

Open [Positions](http://127.0.0.1:8088/) or go directly to
[Backtest](http://127.0.0.1:8088/#backtest). The web server binds to
`127.0.0.1` and runs until you stop it with Ctrl+C.

For cosmetic changes, start the service with `--demo`, edit the files below,
and refresh the browser with Ctrl+R. HTML, CSS and JavaScript changes take
effect without restarting Python. The panel’s **Reload** button refreshes
position data only.

| View | HTML in `templates/` | Styles and scripts in `templates/static/` |
|---|---|---|
| Positions and dials | `panopticon.html` | `panopticon.css`, `panopticon.js` |
| Backtest | `panopticon_backtest.html` | `backtest.css`, `backtest.js`, `backtest-charts.js`, `backtest-dashboard.js` |
| Shared theme and maximize dialog | `_panel_overlay.html` | `shared.css`, `panel-overlay.js` |

| Option | Default | Purpose |
|---|---|---|
| `--web-port` | `8088` | HTTP port for the dashboard |
| `--host`, `--port`, `--client-id` | `127.0.0.1`, `7496`, `783` | TWS or Gateway API connection and preferred client ID. |
| `--market-data-type` | `4` (delayed-frozen) | Use `1` for live, `2` for frozen, or `3` for delayed quotes. |
| `--ruleset` | `data/short_strangle_rules.json` | Positions fallback when a combo has no ticker match |
| `--account`, `--symbol` | All accounts and symbols | Limit the Positions view |
| `--debug` | Off | Log connection, position retrieval, option quote batches, decisions, and total refresh time |

Use `IB_STRANGLE_SERVICE_CLIENT_ID` to set the dashboard's starting client ID.
`IB_STRANGLE_CLIENT_ID` applies to the standalone spot check.

#### Positions

- Opening or reloading **Positions** in a new page requests current positions
  and quotes from IBKR using the startup ruleset.
  **Refresh positions** updates the rulesets in use. On the first refresh,
  **IBKR positions** appears as soon as the open positions arrive. Once the
  reviews load, each short strangle gets a tab with current and proposed
  cards, a ruleset selector, and the snapshot time. The last tab, **IBKR
  positions**, groups all instruments by ticker in alphabetical order.
- The service opens an IBKR session for account data and what-if previews on
  the first Positions refresh and reuses it for later refreshes and ruleset
  changes. It reconnects on refresh if TWS or Gateway has dropped the session.
  The client ID stays reserved while the session is open.
- Each **Ruleset** selector lists valid strategy JSON files under `data/`,
  including subfolders. Each combo starts with the first ruleset in the list
  matching its ticker, or uses the configured default if none matches. Manual
  choices carry through **Refresh positions**. The selector changes the proposed trade for that block using
  the same decision and strike-selection logic as `short_strangle_spot_check.py`.
  Ruleset snapshots are cached for 15 minutes per combo and ruleset.
  **Reload** requests current IBKR positions and prices, then refreshes the
  spot price, current position and proposed trade together using the selected
  ruleset. If the contracts changed, the panel follows a unique replacement
  pair for the same account, symbol and currency, excluding pairs already
  shown in other panels. If the match is unclear, a warning appears above
  the previous snapshot. Use **Refresh positions** to rebuild the list.
- When both sides are below their respective alerts and the decision is
  **HOLD**, the panel recommends keeping the position and gives the reason.
  It skips the checklist and hedge search.
- When either side reaches its alert threshold and the decision is still
  **HOLD**, the Proposed trade panel compares the current
  DTE and absolute leg deltas with the active ruleset. Each action lists its
  met and unmet conditions, including any optional risk rules.
- Only a standalone **HOLD** at or above the alert threshold offers optional hedges, regardless of the spot
  price. Each alternative independently reduces the absolute net delta of
  the short pair and its long options. Shares are rounded to the nearest
  whole share. The option search considers buying a call above the short
  call or a put below the short put, with the same expiry and a valid
  two-sided quote. It chooses the closest result to zero delta, up to one
  contract per short on that side. The bid is an illustrative limit price.
  The actual fill may differ or the order may never fill. These alternatives
  leave the primary decision and existing stock hedge rules unchanged.
- Panopticon limits rolls to **60 calendar days from the review date**.
  Both legs must move to the same monthly expiry after the later of their
  current expiries. If no eligible expiry fits, the dashboard shows **NO TRADE**
  and the cutoff date. Same-expiry repositioning is unchanged.
- For a roll or reposition, Panopticon requires a positive bid and an ask at
  or above the bid on every option it would close or open. It chooses the
  closest quoted strike within the delta limit regardless of spread width.
  If a required leg lacks a valid quote, the dashboard shows **NO TRADE**
  and explains why. Unchanged legs are exempt.
- When `(ask - bid) / midpoint` exceeds 50% on a changed leg, an amber
  warning below the estimate identifies the leg and its spread. The actual
  credit may be lower or the debit higher. The separate stock-only hedge
  remains available under its existing rules for wide opening spreads.
- **Combo Premium** shows net extrinsic premium in the contract currency.
  It uses the same per-leg calculation as `ibkr_option_greeks.py` and subtracts
  the extrinsic premium of included long options from the short pair’s total.
  The heading identifies jade lizards and iron condors. The leg tables show
  each long option and its Greeks. The total requires quotes for every
  included leg and the underlying.
  Proposed trades and dials continue to follow the short-strangle rules.
- The current and proposed cards show strikes, expiries, quantities, premiums,
  available Greeks, share-equivalent net delta, and implied-move limits.
  Each dial shows combo theta per day as the sum of each option’s per-share
  theta times its signed quantity, including matched long wings.
  The proposed card includes the decision, reasons, legs to keep or replace, stock
  hedge changes, and an estimated option credit or debit when bid/ask mids are
  available for every changed leg.
- The Positions header shows IBKR excess liquidity in each account’s base
  currency. The proposed card shows IBKR’s estimated initial margin change
  from a market what-if preview when supported. A positive value means the
  initial margin requirement increases. TWS can reject previews with its
  **Read-Only API** setting enabled. Mixed stock and option combos require
  SMART routing, which the TWS API excludes from margin previews.
- Use the controls in either card’s top-right corner to collapse it to a
  summary or open it in a large overlay. **Restore** or Esc closes the overlay.
- Select a ticker tab to see its current position and proposed trade. Each tab
  shows the combo premium, delta and action. When a ticker has multiple positions,
  the tabs also show expiry, strikes and account. Use the left and right arrow
  keys to switch tabs, or Home and End to jump to the first tab and **IBKR positions**.
- The IV column shows each contract’s IBKR implied volatility, with its source
  in the tooltip. The service uses IBKR option-chain ticks for delta, theta,
  gamma, and vega, and can ask IBKR to fill missing fields from a valid
  bid/ask midpoint. Asterisks identify locally estimated delta or theta.
  Historical volatility is shown separately as **HV**.
- Missing option premiums appear as orange warnings in the status panel. The
  service retries those quotes in the background and updates the premiums,
  implied moves, and trade cash-flow estimates when quotes arrive.
- The white needle shows signed combo delta. The longer orange needle shows
  the short put delta, and the shorter one shows the short call delta. Both
  dials share an inner signed delta scale with major ticks every `0.10` and
  minor ticks every `0.05`. Narrow dials may show fewer numeric labels.
  The shaded blue needle behind the delta dial points to spot on the outer arc.
  The red wings extend beyond the strikes, and the range between the strikes
  shades from orange at the edges to green in the center. Teal **IV** markers
  show the approximate one-standard-deviation move for each leg using
  `spot × IV × √(DTE / 365)`. The put defines the lower bound and the call
  defines the upper bound. Exact prices are listed under **IV move (1σ)**.
  The proposed price arc uses the two-standard-deviation bounds when both
  legs have IV. An arrow indicates a strike beyond the displayed range.
  The **Estimated spot by
  |Δ|** table shows the modeled spot levels for absolute deltas of
  `0.05`, `0.10`, `0.20`, `0.25`, and `0.40`, using each leg’s volatility and
  time to expiry.

#### Backtest

1. Use **Ticker data CSV** to select a daily OHLC file from `data/` or choose
   a local CSV. For example, export daily history
   with `py -3 .\ibkr_historical.py MPWR 1y 1d --output .\data\mpwr_1d.csv`.
2. Use **Ruleset JSON** to select a saved ruleset from `data/` or choose a local
   JSON file. Set the strike increment, risk-free rate, and cost per fill. Use
   **Edit strategy rules** to adjust parameters and download a customized JSON.
3. Choose **Run backtest** for the selected ruleset’s rating, P&L and underlying
   price charts, trade ledger, and most active days. Choose **Rate all data
   rulesets** to rank the saved rulesets on the same ticker history with the
   same settings. You can inspect a single backtest while the comparison stays
   visible.

The rating uses the optimizer’s formula of gross P&L minus fill costs and
maximum daily-close drawdown. Every trade ledger row
counts as one fill, with a default cost of 100 currency units per fill. The
comparison shows gross and net P&L, estimated fill costs, drawdown, and fill
count alongside the score. The interactive charts load Plotly from a CDN.
Each chart has a **Maximize** control and can be restored with
**Restore** or Esc.

- The **PnL chart** shows daily realized plus estimated unrealized P&L, with
  separate markers for opens and closes. Hover over a day or fill for details.
- The **OHLC chart** shares the selected date window and shows open strikes
  and trade markers. Hover over a price bar for the prior-close change, open
  contract value, position delta and theta, and running total P&L. The range
  slider keeps the full dataset visible.
- The **Trades table** lists each fill, cash flow, realized P&L for closed
  positions, total end-of-day P&L, and the most active dates.

### Short-Strangle Daily-Bar Backtest

**File:** `short_strangle_backtest.py`

Runs an approximate one-year backtest from a daily OHLC CSV produced by
`ibkr_historical.py`. It estimates option prices, deltas, and theta with
Black-Scholes and rolling realized volatility because historical option-chain
quotes are not included in the ticker CSV.

```powershell
py -3 .\short_strangle_backtest.py .\data\mpwr_1d.csv
py -3 .\short_strangle_backtest.py .\data\mpwr_1d.csv --start 2025-11-04 --end 2026-11-04
py -3 .\short_strangle_backtest.py .\data\mpwr_1d.csv --ruleset .\data\short_strangle_rules.json
```

The output lists estimated option fills, total
estimated P&L, maximum daily-close drawdown, and the busiest dates by ledger row
count. The `Qty` column uses positive quantities for buys and negative quantities
for sells, in contracts. A full roll has four
option rows for the two buybacks and their two replacements. The terminal report's
running P&L column reflects cumulative cash flows on closing rows. Daily bars mean fills are
estimated at the daily close; the result is directional and comparative, not
execution-accurate. The default ruleset targets a 45-DTE entry on the first
monthly expiration on or after that target, near 0.25 delta; it targets at
most 0.20 delta for replacement legs and repositions threatened legs at 0.35
delta above 28 DTE with no upper limit, and rolls at 20 DTE or less when
a leg reaches the 0.25 alert delta. It also includes early-reposition,
low-delta, and temporary-close-review conditions shared with the live spot
check. The text-mode backtester loads the default ruleset automatically; command-line
options can override supported defaults for individual runs. Use `--start`
and `--end` to test a shorter period. If the selected period is shorter than the
configured volatility warm-up, the backtester uses earlier closes from the same
CSV and places trades only within the selected dates. The report identifies the
input CSV, the optimizer's fitted CSV and dates, and any cross-dataset run.
With the fitted CSV and no date flags, the backtest replays the saved dates.
Older fitted rulesets that recorded only the dataset replay the full CSV.
The report uses the fitted cost per trade row for net P&L and the selection
score. Use `--cost-per-trade` to override it. Rulesets without a recorded cost
default to zero. The final daily
bar is reserved for closing positions. The Python and Panopticon OHLC backtests
do not open stock hedges because the CSVs lack option bid/ask quotes and
historical excess liquidity. Monte Carlo uses the same Python backtest and
preserves the live hedge settings in its output.

### Shared rules module (`short_strangle_rules.py`)

This module validates ruleset JSON, classifies option positions, and provides
the U.S. monthly expiration calendar. It has no standalone command. Python
tools use it directly, and Panopticon’s Backtest tab reads the same JSON schema.

Rulesets contain `schema_version`, `name`, and `parameters`. The early
reposition window includes both DTE boundaries, while the long reposition rule
starts strictly above its boundary. Older upper delta cap settings are
ignored. Optional `risk_reposition_delta` and `risk_roll_delta` add decisions
based on either leg's absolute delta. The risk roll replaces both legs in a
later monthly expiration. Saved optimizer results can also include metrics in
`optimization_result`.

The optional `parameters.hedge_min_spot` defaults to `500` for older rulesets.
A new stock hedge requires a known spot strictly above that value in the
underlying's quote currency. Set it to `0` to allow any positive spot to pass
the price check.
Panopticon exposes the setting under **Edit strategy rules → Hedge rules**.

### Monte Carlo optimizer (`short_strangle_monte_carlo.py`)

Run the optimizer with a daily OHLC CSV and an evaluation count. It starts
from `data/short_strangle_rules.json` by default. Use `--ruleset PATH` to
select a different starting ruleset. It evaluates the starting parameters as written.
The search alternates between local adjustments, changes to related settings,
mixed mutations across entry, timing, volatility, and management rules, and
broad restarts. Candidates can try entry targets from 21 to 120 DTE, roll
thresholds from 3 to 60 DTE, and realized-volatility windows from 7 to 100 bars
when the CSV has enough data. A longer realized-volatility window can delay the
first trade while the model warms up. Timing changes also try different spacing
between DTE windows. Use `--align-dte` to require
contiguous windows in generated candidates, or `--seed` to try a different
reproducible search. Explicit risk-roll and risk-reposition thresholds stay
fixed at the supplied values.

```powershell
py -3 .\short_strangle_monte_carlo.py .\data\mpwr_1d.csv 500 --ruleset .\data\short_strangle_rules.json --cost-per-trade 175
```

The selection score is gross P&L minus estimated fill costs and gross maximum
daily drawdown. Gross P&L is comparable to the HTML result for that ruleset.
Net P&L subtracts estimated costs. Each ledger row counts as one fill. `--cost-per-trade` defaults
to 100 in P&L currency units. The script prints the winning P&L, drawdown,
and fill count. Progress also shows how many distinct trade ledgers the search
has produced, which can increase when the best score stays flat. The script
saves a loadable `<csv_stem>_best_rules.json` beside the CSV.
If that would overwrite the input ruleset, it saves
`<csv_stem>_refined_rules.json` instead. Results measure fit on the supplied
sample and use estimated fills.

### Cash-secured put wheel

The CSP scripts follow the put and assignment rules in
[`pine/agq_csp_simulator.pine`](pine/agq_csp_simulator.pine). They open tranches
when realized volatility reaches its entry threshold and apply trading-bar
spacing, a combined contract cap, and an optional cash cap. A short put can roll
above the configured delta threshold if its replacement meets the price, delta,
and collateral checks. Assigned shares stay in inventory and count toward the
cap for future put entries. The strategy covers the short-put and share-holding
stages of the wheel.

All three scripts load [`data/csp_wheel_rules.json`](data/csp_wheel_rules.json)
by default. Use `--ruleset PATH` to load a customized or fitted ruleset.

#### Daily-bar backtest (`csp_wheel_backtest.py`)

The backtest reads a daily OHLC CSV. With the default ruleset it uses the full
CSV date range, subject to volatility warmup. Use `--start-date` (also `--start`)
and `--end` to set inclusive trade dates. Earlier bars warm up the volatility
model, and the portfolio starts empty for the selected trading window. The
default model needs 83 earlier daily closes to evaluate the first selected bar.
Set `lookback_days` to `183` in a ruleset to use the Pine simulator's trailing
window when you omit `--start-date`.

Download daily AGQ bars starting in July 2022 to backtest calendar year 2023
with enough earlier bars for warmup.

```powershell
py -3 .\ibkr_historical.py AGQ 1.5y 1d --start-date 2022-07-01 --output .\data\agq_2023_with_warmup_1d.csv
py -3 .\csp_wheel_backtest.py .\data\agq_2023_with_warmup_1d.csv --start-date 2023-01-01 --end 2023-12-31 --trades
```

The **RULES** block shows the input CSV, date range, and active settings. A fitted
ruleset also shows the CSV and dates used by the optimizer. Run it on that CSV
without date flags to replay the saved window. With `--trades`,
the ledger shows open short puts and assigned shares, the underlying close,
option and replacement terms, net cash, and running marked P&L after each event.
Commission is $0.50 per sell or roll,
regardless of contract quantity. Expirations and assignments are fee-free. The
**RESULTS** block shows the actual modeled dates, marked P&L, drawdown, cash
flows, and ending inventory.

#### Monte Carlo optimizer (`csp_wheel_monte_carlo.py`)

The optimizer uses the same CSV, date flags, and starting ruleset as the backtest.
It reports gross P&L, modeled costs, net P&L, net drawdown, and distinct trade
ledgers. It ranks candidates by net marked P&L minus net maximum drawdown.
It mixes local searches around several distinct trade ledgers with
broader mutations and randomized restarts. It searches entry spacing up to 60
trading bars and replacement DTE up to 240 days, as well as volatility windows,
entry timing, and delta thresholds. The volatility windows are limited by the
available warmup so every candidate is scored over the same trading dates.
Use the dates recorded in the output ruleset to replay that exact window.

The optimizer writes `<csv_stem>_csp_best_rules.json` beside the CSV by default.
Use `--ticker` to set the ruleset title when the CSV filename includes extra
labels, `--seed` to reproduce a search, or `--output` to choose the save path.

```powershell
py -3 .\csp_wheel_monte_carlo.py .\data\agq_2023_with_warmup_1d.csv 100 --ticker AGQ --start-date 2023-01-01 --end 2023-12-31
```

#### IBKR spot check (`csp_wheel_spot_check.py`)

The spot check uses the latest completed US daily close from IBKR and currently
held short puts and shares for the selected ticker. It treats 100-share lots as
assigned inventory and uses the broker average share cost. Supply `--last-entry`
with the date of your latest new put sale to check entry spacing for an existing
portfolio. Use `--account` when multiple IBKR accounts are connected. The spot
check runs read-only. It uses the Pine strike grid and calendar Fridays, which
can differ from listed strikes and exchange holiday expiries. Premiums and deltas
come from the model.

```powershell
py -3 .\csp_wheel_spot_check.py AGQ --ruleset .\data\agq_2023_with_warmup_1d_csp_best_rules.json
```

## Section 3 — Realized P&L Report

**File:** `pl_report.py`

Generates a realized P&L report from a broker CSV export (e.g. DeGiro transaction history). Produces a per-product, per-month breakdown using FIFO lot matching.

### Usage

```bash
pip install pandas openpyxl
python pl_report.py trades.csv [--details] [--write] [--output report.xlsx]
```

| Flag | Description |
|---|---|
| `--details` | Print per-product breakdown in console output |
| `--write` | Save Excel report to `<input_stem>_PL_Report.xlsx` |
| `--output PATH` | Save Excel report to a custom path (implies `--write`) |

### How It Works

**Input:** Auto-detects CSV encoding (`utf-8`, `latin1`, `cp1252`) and delimiter (`,`, `;`, `tab`, `|`), so broker exports work without manual cleanup.

**FIFO matching:** Opens and closes are matched chronologically per product. Realized P&L is assigned to the month the position was **closed**, not opened. Partial closes, position flips, and leftover open lots are all handled. Falls back to naive monthly cash summation if no quantity column is present.

**Output:**

| View | Description |
|---|---|
| Summary | Total realized P&L, number of product/month groups, open/unmatched trade count |
| Monthly P&L | Total realized P&L per calendar month |
| Product + Month P&L | Per-product breakdown — closed qty, first open, last close, realized P&L |

Always printed to the console. Use `--write` or `--output` to also export an Excel file with all three views as separate sheets.

## Section 4 — OPEX Range Dashboard

### Data pipeline (`opex_spot.py`)

Downloads stock candles and listed option chains from Yahoo Finance. It samples
standard monthly expiration weeks over a configurable 12-month lookback and
calculates the next monthly expiration's implied move using the near-the-money
call and put premiums. Edit `TICKERS`, `NUM_MONTHS`, or `OUTPUT_CSV` in the
script to change the defaults.

### Usage

**Step 1** — Run the pipeline:

```bash
pip install pandas yfinance
python opex_spot.py
```

This generates `opex_study_results.csv`.

### Browser dashboard (`opex_spot.html`)

Open the page in your browser, select the generated CSV, and choose a ticker
to view its historical ranges and implied move. You can use the repository's
`opex_study_results.csv` to open the dashboard without regenerating the data.

### What It Shows

| Column | Description |
|---|---|
| `week_high` / `week_low` | Realized weekly spot range |
| `range_percent` | Weekly range normalized |
| `expiration_close` | Close on the monthly expiration date |
| `close_position_in_range` | Where price closed within the range |
| `expected_move` | ATM call + put premium |
| `implied_upper` / `implied_lower` | Implied move bounds |
| `high_oi_put_strike` | Highest near-the-money put OI (support) |
| `high_oi_call_strike` | Highest near-the-money call OI (resistance) |

OI strikes are filtered to `spot ± (2 × expected move)` to keep analysis near-the-money.

### Supported Underlyings

MSTR, NVDA, MPWR, MU, INTC, AAPL, META, AMZN, MSFT, AMD, RKLB, SOXX, QQQ, and SPY by default.

---

## Test scripts

The tests use local fixtures and do not require a running broker connection.
Run them from the repository root with `python -m unittest discover -s tests`.

| Script | Coverage |
|---|---|
| `tests/test_premium_calculation.py` | Signed premium for long and short options, intrinsic value, and multiplier handling. |
| `tests/test_short_strangle_backtest.py` | Modeled Greeks, strike selection, signed combo delta, and the active-day summary. |
| `tests/test_short_strangle_spot_check.py` | Position decisions and grouping, volatility and breach helpers, and replacement strike and implied-move calculations. |

---

## Disclaimer

For research and analytical purposes only. Not financial advice. Options trading involves significant risk.
