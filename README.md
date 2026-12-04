# carrybot: paper-trading delta-neutral BTC funding carry

**Simulation only.** carrybot never places an order and holds no API keys. It reads
**public** market data (Binance spot + USDⓈ-M perpetual order books, mark price,
settled funding rates, and AUD/USDT tickers from Australian venues), simulates every
fill against the live order book, and keeps a ledger as if the trades had happened.

The strategy is exactly one trade: **long spot BTC + short BTC perpetual of equal
size**, collecting the funding rate that perp shorts are paid when funding is
positive. There is no directional trading and no other strategy.

`carrybot study` adds **research-only backtests**: cheaper ways to run
the same carry (idea 2), the same carry on ETH and SOL, and a separate, equally
delta-neutral module that holds a quarterly future to delivery (idea 1). None of
them can run live: `carrybot run` refuses those settings. Results:
[Study](#study-ideas-1-and-2-on-btc-eth-and-sol).

The main output is not P&L. It is a measurement of **how reliable the bot's
predictions are**: predicted net carry next to realised net carry, hit rate, error
distribution, a calibration table, and predicted vs realised fees and slippage.

---

## Contents

1. [Quick start](#quick-start)
2. [Running live paper trading](#running-live-paper-trading)
3. [Running the backtest](#running-the-backtest)
4. [Backtest results (2020-01 to 2026-10)](#backtest-results-2020-01-to-2026-10)
5. [Study: ideas 1 and 2 on BTC, ETH and SOL](#study-ideas-1-and-2-on-btc-eth-and-sol)
6. [Funding monitor](#funding-monitor)
7. [ETF portfolio bot](#etf-portfolio-bot)
8. [How decisions are made](#how-decisions-are-made)
9. [Cost and risk model](#cost-and-risk-model)
10. [Prediction-reliability tracking](#prediction-reliability-tracking)
11. [Kill switches](#kill-switches)
12. [Data robustness](#data-robustness)
13. [The no-private-endpoints guarantee](#the-no-private-endpoints-guarantee)
14. [Architecture and module layout](#architecture-and-module-layout)
15. [Configuration reference (every parameter)](#configuration-reference-every-parameter)
16. [Tests](#tests)
17. [Known limitations of the simulation](#known-limitations-of-the-simulation)
18. [Risks the bot cannot simulate (read before going live)](#risks-the-bot-cannot-simulate-read-before-going-live)
19. [Adding an exchange adapter (Bybit, OKX)](#adding-an-exchange-adapter-bybit-okx)
20. [What was verified during development](#what-was-verified-during-development)

---

## Quick start

Requires Python 3.11 or newer.

```bash
python3 -m venv .venv
```

```bash
source .venv/bin/activate
```

```bash
pip install -e ".[dev]"
```

Check that every public endpoint and stream the bot needs is reachable from your
machine (REST and WebSockets, Binance and the three AUD/USDT tickers):

```bash
carrybot doctor
```

Run the test suite:

```bash
pytest
```

All commands read `./config.yaml` by default; pass `--config path/to/config.yaml`
before the subcommand to use another file.

---

## Running live paper trading

```bash
carrybot run
```

What happens:

1. On first start the programme "converts" `programme.starting_capital_aud` to
   USDT at the live AUD/USDT ask, paying the configured conversion fee and network
   transfer fee. The start rate is recorded so AUD results can separate strategy
   P&L from FX moves.
2. Three WebSocket feeds start (spot depth, perp depth, perp mark price), plus REST
   polling of the AUD/USDT tickers and the exchange server clock.
3. Once per funding interval (Binance BTCUSDT: 00:00, 08:00 and 16:00 UTC), 5
   minutes before the timestamp, the bot decides: enter, hold, exit or stay flat.
4. After each funding timestamp it fetches the **settled** rate and books funding
   on the position held at that timestamp.
5. Kill switches, margin and the hedge are checked every tick (500 ms).

Everything is persisted to SQLite (`programme.db_path`). Stop the bot with Ctrl-C
and start it again: it resumes the same simulated position. Funding timestamps
that passed while it was down are settled from the exchange's published rates.

Watch it from another terminal:

```bash
carrybot status
```

```bash
carrybot status --watch 5
```

The status view shows:
- position, both legs and net delta;
- margin ratio and liquidation price;
- next funding time, the predicted rate, the trailing average and the conservative expected rate;
- cumulative funding and costs (broken down);
- net P&L in AUD and USDT, with the AUD figure split into strategy P&L, FX translation and on-ramp cost;
- P&L if unwound now, and the excess return over cash.

The bot writes a daily HTML + markdown report at `reports.daily_report_hour`
(local time, `reports.timezone`). To write one immediately:

```bash
carrybot report
```

If a kill switch fires, the bot flattens and stays flat until you review it and run:

```bash
carrybot reset-kill --reason "describe why it is safe to resume"
```

Outputs:

| Where | What |
|---|---|
| `data/carrybot.sqlite` | all state: ledger, positions, fills, book snapshots, funding, decisions, predictions, equity, events |
| `logs/fills.jsonl` | one structured line per simulated fill: book snapshot reference, VWAP, fee, slippage split, latency, leg index |
| `logs/decisions.jsonl` | every decision with all inputs (rates, costs, thresholds) |
| `logs/events.jsonl` | reconnects, resyncs, stale data, kill switches, margin alerts, settlements |
| `reports/report-YYYY-MM-DD.html` / `.md` | daily report: equity curve, reliability metrics, costs, risk events |

**If WebSockets are blocked** where you run it, set `feeds.mode: rest_poll`. This
is a degraded mode that polls REST depth snapshots, with coarser timing and fewer
levels; prefer WebSockets.

**If Binance refuses your location** (HTTP 451), the bot cannot get perp data
there. `doctor` reports this explicitly. See
[Regulatory access](#risks-the-bot-cannot-simulate-read-before-going-live).

---

## Running the backtest

```bash
carrybot backtest
```

It downloads (once, then cached in `backtest.cache_dir`, about 160 MB) monthly
archives from Binance's public bulk-data site:
- 1-minute spot and perp klines;
- 1-minute mark-price and premium-index klines;
- settled funding rates.

Every archive is checked against its published SHA-256. It also fetches daily
USDT-AUD closes from BTC Markets.

**The split.** Funding intervals are split chronologically: the **first 60% is
in-sample** (the only period on which parameters may be chosen), and the **last
40% is out-of-sample**, which is reported and never tuned on. The split is printed
before any result. Each segment starts flat with fresh capital.

**The hold-out ledger.** Every out-of-sample run is appended to
`backtest.holdout_ledger_path` with a hash of every parameter that affects trading
or simulated costs. If the same hold-out is ever evaluated with a different
parameter set, every later run prints a warning that the hold-out is no longer
untouched. The ledger shipped here starts with two BTC carry evaluations with the same
parameter hash; the second only added the historical cash benchmark and the ex-FX
line to the report, and trading results were identical. It then has one entry per
symbol and module from `carrybot study` (see the Study section). The BTC carry entry
there carries the warning, because the original settings had been evaluated on that
window first.

**Choosing parameters (in-sample only):**

```bash
carrybot backtest --sweep
```

The sweep runs the grid in `backtest.sweep` on the in-sample period only and
prints a table; it never touches the hold-out. Pick parameters from that table,
put them in `config.yaml`, then run `carrybot backtest` once.

To debug without touching the hold-out:

```bash
carrybot backtest --in-sample-only
```

Same code as live. The backtest drives the identical modules:
- `decide()` and the conservative estimator;
- the cost model and `simulate_leg()`;
- the ledger, margin maths and liquidation price;
- `evaluate_risk()` (kill switches) and the reliability tracker.

Only the price source differs (see [Known limitations](#known-limitations-of-the-simulation)).

---

## Backtest results (2020-01 to 2026-10)

Run on 2026-11-27 with the configuration in this repository (parameter hash
`03e246423d59a20d`). Starting capital 20,000 AUD per segment, 1x leverage, Binance
VIP 0 taker fees. The full report is in `reports/backtest-*.html` (open it in a
browser: equity curves, calibration chart, error histograms, cost tables).

| | In-sample (parameter choice only) | **Out-of-sample (the evidence)** |
|---|---:|---:|
| Period | 2020-01-01 to 2024-02-06 | **2024-02-06 to 2026-10-31** |
| Funding intervals | 4,492 | **2,996** |
| Time in market | 28.9% | **11.4%** |
| Round trips | 13 | **2** |
| Funding received (USDT) | +3,639 | **+445** |
| Fees / slippage incl. latency (USDT) | -292 / -109 | **-37 / -15** |
| Basis P&L (USDT) | +55 | **+11** |
| Strategy P&L (USDT) | +3,294 | **+404** (on 12,930) |
| Net P&L if unwound (AUD) | +7,571 | **-1,141** |
| of which AUD/USDT translation (AUD) | +2,668 | **-1,594** |
| Excess vs cash at the RBA rate of the day (AUD) | +6,333 | **-3,531** |
| ...the same, excluding FX (AUD) | +3,665 | **-1,936** |
| Excess vs cash at a constant 4.85% (AUD) | +3,170 | **-3,979** |
| Max drawdown, strategy (AUD) | 621 | **124** |
| Kill switches | 11 | **0** |

Prediction reliability (realised minus predicted, bps of notional):

| | In-sample | **Out-of-sample** |
|---|---:|---:|
| 21-day net-carry predictions: n / hit rate | 4,404 / 77.2% | **2,934 / 85.4%** |
| 21-day: mean error / MAE (bps) | +49.2 / 64.0 | **+20.0 / 23.8** |
| Entry decisions: n / hit rate / mean error | 14 / 92.9% / +94.9 | **2 / 100% / +116.3** |
| Held intervals: n / hit rate / mean error | 1,294 / 100% / +1.65 | **342 / 100% / +0.83** |

The reconstructed "predicted" funding rate matches the rate Binance actually settled
to within 0.049 bps on average at decision time, with sign agreement 98.6% over
7,463 intervals.

**What this says, plainly:**

- **The predictions are reliable and deliberately conservative.**
  - Out-of-sample, the 21-day net-carry forecast had the right sign 85% of the time.
  - Realised beat predicted by 20 bps on average.
  - The calibration chart is monotone: higher predicted carry meant higher realised carry.
  - Both real trades made money.
- **The economics did not beat cash in the hold-out.** Funding in 2024 to 2026 was
  mostly too low to clear `round trip cost x 1.5`, so the bot sat flat 89% of the time.
  - Capital parked in USDT earns nothing in this model, while AUD cash earned roughly 4% to 4.85%.
  - The AUD also strengthened, which cost 1,594 AUD of translation on top.
- **Why the bar is high.** At 1x leverage the capital is about 2.2x the hedge notional
  (spot leg + futures collateral + 10% reserve).
  - Even the classic baseline funding of 0.01% per 8 h (about 11% a year on notional) is only about 5% a year on capital, before costs.
  - That is roughly the AUD cash rate.
  - The trade beats cash only when funding is clearly elevated, or with cheaper fees (maker / VIP tiers / BNB discount) or more leverage, which brings more risk.
- **Be careful reading the in-sample column.** It contains the 2020-21 bull market (funding about 30% a year), near-zero cash rates and a favourable FX move. It shows the regime dependence, not a forecast.
- **The out-of-sample sample is small.** 2.7 years and 2 trades. The 2,934 21-day predictions overlap heavily: about 47 independent windows.

**Before risking money**, run the live paper bot for months and compare its
measured slippage and leg risk with the backtest's assumptions. Then re-read the
risk section below, especially regulatory access.

**In-sample parameter choices made during development.** The protocol allows this,
and all of it was decided before the out-of-sample run. The strategy parameters you
specified (haircut 0.7, 21-day holding period, 1.5x safety margin, K = 3, 2%
rebalance band) were not changed.
- `kill_switch.max_stale_minutes` = 60, `funding_negative_sustain_s` = 1800 and
  `basis_sustain_s` = 300 were set from in-sample evidence (documented in the
  config comments).
- `margin.topup_target_liquidation_distance_pct` = 35 adds hysteresis to top-ups.
- Minute bars with zero trades are treated as missing data (a halted market). On
  2021-01-11 the spot market froze for 8 minutes while the perp moved 3%; treating
  those bars as live data had produced a false 2.4% "basis".

---

## Study: ideas 1 and 2 on BTC, ETH and SOL

```bash
carrybot study                      # everything in config.yaml `study`
carrybot study --in-sample-only     # sweep and select; never touches the hold-out
carrybot study --symbols ETH --modules basis
```

**What is tested.**
- **Idea 2, a cheaper funding carry (module `carry`).** The same strategy and rules as above, with three
  levers: fees paid in BNB, the futures leg resting as a maker order (spot hedged as
  taker the moment it fills), and 2x leverage. A fourth option keeps idle capital
  in AUD earning the RBA cash rate, converting only when a trade is on.
- **Idea 1, quarterly cash-and-carry (module `basis`).** Buy spot, short a USDⓈ-M
  quarterly future of the same size, and hold to delivery. The premium at entry is the
  return, locked in, with no funding involved.
  - Enter only if the locked-in yield on total capital, after every cost, beats the RBA cash rate of the day + 1%.
  - Roll into the next contract at delivery if it still clears that bar.
- **Symbols.** BTC, ETH and SOL, each with its own exchange rules and wider assumed spreads for ETH and SOL
  (`profiles` in `config.yaml`). Binance lists no quarterly futures for SOL, so idea 1
  covers BTC and ETH only.

**Protocol, fixed before any run.**
- For each symbol and module, all 12 variants (3 fee/execution scenarios x 1x/2x x idle USDT/AUD) run on the **in-sample 60%** only.
- **One** variant is selected by excess over cash at the RBA rate of the day, excluding the AUD/USDT move. Liquidated variants are excluded, and ties go to the lower drawdown.
- Only the selected variant runs **out-of-sample, once**. It is recorded in the hold-out ledger, keyed by symbol and module.

**Out-of-sample results** (run 2026-11-27; A$20,000 start; report in `reports/study-*.html`):

| Symbol / module | Selected in-sample | In market | Trades | Strategy (USDT) | Net if unwound (AUD) | Cash at RBA rate (AUD) | **Excess (AUD)** | Excess ex-FX (AUD, %/yr) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| BTC carry | BNB fees, maker perp, 2x, idle USDT | 29.5% | 6 | +873 | -477 | +2,390 | **-2,867** | -1,172 (-2.1%) |
| ETH carry | BNB fees, maker perp, 2x, idle USDT | 27.3% | 8 | +825 | -545 | +2,390 | **-2,935** | -1,245 (-2.3%) |
| SOL carry | BNB fees, maker perp, 1x, idle USDT | 7.2% | 2 | +157 | -1,105 | +2,126 | **-3,231** | -2,005 (-4.1%) |
| BTC basis | BNB fees, maker future, 1x, idle AUD | 11.7% | 1 | +309 | +1,993 | +2,390 | **-398** | +30 (+0.1%) |
| ETH basis | BNB fees, maker future, 1x, idle AUD | 22.9% | 2 | +602 | +2,559 | +2,390 | **+169** | +135 (+0.3%) |
| SOL basis | not testable (no quarterlies) | | | | | | | |

Out-of-sample periods: BTC and ETH 2024-02-06 to 2026-10-31; SOL 2024-05-15 to 2026-10-31.

**In-sample effect of each lever** (change in the selection metric when one lever is
switched and the others are held fixed; AUD over about 4 years):

| Lever | BTC carry | ETH carry | SOL carry | BTC basis | ETH basis |
|---|---:|---:|---:|---:|---:|
| VIP 0 fees -> BNB fees | +152 | +603 | +430 | +14 | +8 |
| taker -> maker futures leg | +395 | +576 | +606 | +124 | +115 |
| 1x -> 2x | +1,094 | +1,209 | +57 | +45 | +64 |
| idle USDT -> idle AUD | -3,205 | -3,882 | -2,633 | +1,195 | +1,407 |

**What this says, plainly:**
- **Idea 2 made the carry cheaper, but not good enough.** In-sample every cost lever helped. Out-of-sample, all three carry variants still lost
  to AUD cash, by A$2,900 to A$3,200 over about 2.6 years.
  - The trade itself made money in USDT. But funding in 2024-26 cleared the entry bar only 7-30% of the time, and capital waiting in USDT earned nothing while AUD cash paid about 4%.
  - The AUD also strengthened, costing about A$1,700 (BTC and ETH).
  - Against the original BTC settings, on the same hold-out and the same measure, the gap to cash narrowed from -3,531 to -2,867 AUD. The levers helped by about A$660 in 2.7 years.
- **ETH and SOL were not better than BTC.** ETH was about the same as BTC; SOL was worse (funding rarely cleared its wider costs).
- **Idle AUD lost in-sample for the carry**, because 2020-22 cash rates were near zero and every conversion costs about 0.3% each way. That is a regime effect. The selection rule could only see the in-sample years, and the hold-out was not used to second-guess it.
- **Idea 1 roughly matched cash and did not beat it.**
  - It sat in AUD cash most of the time: quarterly premiums rarely offered more than cash + 1% after costs.
  - When it traded, it earned what it locked in: on the three out-of-sample trades, realised P&L differed from the locked-in prediction by +2, about -5 and about +12 bps of notional (on predictions of about 550-570 bps).
  - ETH was A$169 ahead of cash and BTC A$398 behind (A$30 ahead ex-FX). That is noise around zero on 1-2 trades.
- **Nothing here clears AUD cash by enough to justify exchange risk.** On these tests, a term deposit is the better trade.
- **Prediction reliability held up.** Out-of-sample, the carry's 21-day forecasts were conservative (realised beat predicted by 20-24 bps on average; hit rate 64-81%).

**Caveats you need with these numbers:**
- **The BTC carry hold-out had already been seen.** It was evaluated with the original settings before idea 2 was proposed, so it is not a clean hold-out; the ledger warns about this. The ETH, SOL and basis cells were first evaluations.
- **Multiple testing.** 60 in-sample runs fed 5 selections. Each selected variant's in-sample result is a best-of-12 and flatters it.
- **Maker fills are an optimistic model.** A fill requires a 1-minute bar to trade 0.5 bps through the order within 4 minutes; otherwise the leg crosses as taker. Queue position and adverse selection inside the minute are invisible, so treat maker savings as an upper bound.
- **Quarterly-future assumptions.** The settlement price is proxied by Binance spot, and the book is assumed 1.5 bps half-spread for BTC and 2.0 for ETH, plus slippage. No historical quarterly order books exist.
- **The first in-sample pass found three defects**, fixed before any out-of-sample run:
  - the drawdown kill switch never re-armed after a reset, so the bot could not resume (this also affected the live `reset-kill`);
  - forced deleverages dripped in tiny orders below the exchange minimum;
  - the basis module had inherited the perpetual's kill rules, which forced hold-to-delivery trades out at a loss.

  The report lists each change. The BTC hold-out evaluations from before the study (0 kill switches, 1x) were not affected by the first two.

---

## Funding monitor

The study's verdict was: stay in cash unless funding is unusually high for a sustained
period. `carrybot monitor` watches for exactly that. It is **read-only**: public market data
only, and nothing is traded, not even on paper.

```bash
carrybot doctor            # first: check Binance and the AUD/USDT sources answer from your location
carrybot monitor           # poll every monitor.poll_interval_minutes (15) until Ctrl-C
carrybot monitor --once    # one poll, then exit (for cron or Task Scheduler)
carrybot monitor --summary # how often each market cleared the bar over the last monitor.summary_days
```

**Each poll, for BTC, ETH and SOL** (`monitor.symbols`):
- **Carry.**
  - Inputs: the predicted rate, the last settled rates and live order books for spot and the perpetual.
  - The strategy's own entry rule (`decide`) gives its verdict: `ENTER` or `wait`.
  - The conservative funding rate (min(predicted, trailing mean) x haircut) is turned into a **yield on your whole
    capital**, after the round trip's fees and order-book slippage.
  - Converting your AUD to USDT and back at the live quote is included (`monitor.include_aud_conversion`).
  - Costs are spread over `monitor.cost_amortisation_days` (default: the 21-day holding period).
- **Quarterly futures** (BTC and ETH): each listed contract is priced like idea 1, on live books. The figure is the
  locked-in yield on capital to delivery after entry, settlement fee, spot sale and AUD conversions.
- **The comparison:** both yields are compared with `benchmark.risk_free_rate_aud_pct`. **Keep that at today's RBA
  cash rate or your bank's rate.**

**Alerts.** A market alerts only when its yield beats cash by `alert_margin_over_cash_pct`
(3 points a year) **on every poll for `alert_sustain_hours` (24 h)**.
- It clears when the excess drops 1 point below the margin (`clear_hysteresis_pct`).
- An active alert repeats every `reminder_hours`.
- A poll with missing data, or a polling gap longer than two intervals, restarts the 24-hour clock.
- Alerts go to the console, `logs/monitor_alerts.log` and, optionally, a local command with the message as its last argument (no shell):
  - macOS: `alert_command: ["say"]`, or `["terminal-notifier", "-message"]` if installed;
  - Linux: `["notify-send", "carrybot"]`;
  - Windows: a small PowerShell script of your own, e.g. `["powershell", "-File", "C:/carrybot/toast.ps1"]`.

Every poll appends one row per market to `data/monitor_history.csv` (open it in a
spreadsheet), and alert state survives restarts (`data/monitor_state.json`).

**Running it unattended.**
- macOS/Linux cron, every 15 minutes:

  ```
  */15 * * * * cd /path/to/carrybot && .venv/bin/carrybot monitor --once >> logs/monitor.out 2>&1
  ```

- Windows: Task Scheduler running `carrybot monitor --once` every 15 minutes, starting in the project folder.
- Or just leave `carrybot monitor` running in a terminal.

**How to read it.**
- An alert means "go and look", not "trade".
- At today's costs, the carry clears the default bar only when conservative funding is roughly 45% a year or more on
  notional (a 21-day horizon at 1x, with AUD conversions).
- In the downloaded history that level was reached about 10% of the time in 2021 (BTC 9%, ETH 13%, SOL 10%), a few
  percent in 2020, and almost never from 2022 to 2026, when median conservative funding was 0-7% a year.
- **Expect alerts to be rare**; the 24-hour sustain rule makes them rarer still. A quiet monitor is the expected result,
  not a fault.
- Before acting on an alert, re-read [Risks the bot cannot simulate](#risks-the-bot-cannot-simulate-read-before-going-live), especially Australian access to perpetual futures.

**Troubleshooting: certificate errors.** If `carrybot doctor` shows
`CERTIFICATE_VERIFY_FAILED ... self-signed certificate in certificate chain`:
- Both the REST and the WebSocket clients verify certificates against the same bundle (`certifi`, or `SSL_CERT_FILE` when set).
- Both use a proxy only when `HTTPS_PROXY` is set, and verification is never switched off.
- So a self-signed root usually means something on your machine or network re-signs encrypted traffic: a VPN, a proxy, antivirus "web protection" or work device management.
- On macOS, check for a system proxy with `scutil --proxy`, and see who signed Binance's certificate with:

  ```
  openssl s_client -connect fstream.binance.com:443 -servername fstream.binance.com </dev/null 2>/dev/null | openssl x509 -noout -issuer
  ```

- A public CA (DigiCert, GeoTrust, Amazon and so on) is normal. Anything else is inspecting your traffic.
- If that is your own, deliberate tool, export its root certificate and point `SSL_CERT_FILE` at a bundle that includes it.
- If you don't recognise it, find out what it is before going further.
- Only `carrybot run` uses WebSockets (and `feeds.mode: rest_poll` avoids them). The monitor, backtest and study use REST only.

**It needs to run where Binance answers.** Binance refuses its API from some locations
(HTTP 451); the development sandbox was one of them. `carrybot doctor` shows whether
yours works.

---

## ETF portfolio bot

A separate bot for the goal "beat cash over 10 years, accepting falls of up to about 40%".
It manages a rules-based portfolio of four ASX ETFs and checks it once a month:
- VAS (Australian shares);
- VGS (global shares, unhedged);
- VAF (Australian bonds);
- AAA (cash).

It is **research and paper trading only**: it never places an order. It tells you what it
would trade, so you can copy the trades at your broker if you choose.

```bash
carrybot portfolio backtest --in-sample-only   # sweep and select; never touches the hold-out
carrybot portfolio backtest                    # the same, then ONE out-of-sample run and a report
carrybot portfolio paper                       # one paper-trading step on live prices (run daily)
carrybot portfolio paper --dry-run             # show what it would do, record nothing
carrybot portfolio status                      # holdings, value vs cash, worst fall, trend signals
```

**The rules (selected in-sample for a 40% tolerance):** 70% shares and 30% bonds.
- **Shares:** 28% VAS and 42% VGS.
- **Bonds:** 30% VAF.
- **Trend filter:** each share ETF is held only while its total-return value is at or above its average of the last 10 month-ends. Otherwise its share sits in AAA until it recovers.
- **Rebalancing:** when a trend signal changes, or when any holding drifts more than 5 points from its target. Trades under A$500 are skipped.

**How the rules were chosen.** The protocol was the same as the carry study, fixed in
`config.yaml` before each run:
- **Grid:** 27 variants, crossing nine share levels (20-100%) with three trend-filter settings (none, shares only, shares and bonds).
- **In-sample (1986-01 to 2010-06):** every variant ran. The rule picked the highest return among variants whose worst month-end fall stayed within 30%. That is the configured 40% tolerance less a quarter of headroom, for intra-month lows and a worse future.
- **Out-of-sample (2010-06 to 2026-10):** only the chosen one ran, recorded in the hold-out ledger.
- Only the unfiltered 90% and 100% shares variants missed the limit (34% and 40%).
- **The in-sample returns are nearly flat** across share levels (60-80% shares: 10.31-10.35% a year), because 1986-2010 bonds returned as much as shares. The choice between neighbours is close to a tie.

**The rules changed once, and the hold-out has been used twice.**
- **First:** for a 20% tolerance, the same protocol chose 30% shares (selection limit 15%; out-of-sample 4.99% a year, worst fall 12.5%; report `reports/portfolio-20261128-015836.html`).
- **Then:** the tolerance was raised to 40% after that result had been seen. The 90% and 100% share levels were added to the grid and the 30% limit fixed before any of their results were computed.
- **What that means:** the 2010-2026 years have now been looked at twice, the second time knowing the first answer. The ledger says so ("no longer untouched"). Read the out-of-sample column below as a second look that flatters the rules somewhat, not a clean test.
- **The clean test from here** is forward paper trading.

**Data.**
- **Real ETF prices** (with distributions) wherever the ETF exists. Before that, documented stand-ins in AUD:
  - **Australian shares:** All Ordinaries plus 4% dividends to 1996, then iShares MSCI Australia.
  - **Global shares:** Vanguard's US, Europe and Pacific index funds.
  - **Bonds:** rebuilt from RBA government bond yields.
  - **Cash:** RBA bank bills less AAA's fee.
- **Cash benchmark:** RBA 3-month bank bills.
- **Stand-in checks** against the real ETF where both exist:
  - global shares: correlation 0.94, within 0.05% a year;
  - bonds: correlation 0.97, about 0.75% a year low, which is conservative;
  - the report has the full table.

**Results** (A$20,000 per segment, after brokerage, spreads and ETF fees, before tax; report `reports/portfolio-20261128-021322.html`):

| | In-sample 1986-2010 | **Out-of-sample 2010-2026 (second look)** | Full history 1986-2026 (information only) |
|---|---:|---:|---:|
| Return per year | 10.35% | **6.96%** | 9.04% |
| Cash per year | 8.04% | **2.70%** | 5.87% |
| Excess over cash | +2.31 pts | **+4.27 pts** | +3.17 pts |
| A$20,000 became | A$221,517 (cash A$132,268) | **A$59,992** (cash A$30,880) | A$678,348 (cash A$204,223) |
| Worst month-end fall | 20.5% (Oct 1987) | **13.4%** (2022) | 20.5% (Oct 1987) |
| Worst 12 months | −11.4% | **−13.4%** | −13.3% |
| 10-year windows beating cash | 91% of 174 (worst −1.2 pts/yr) | **100% of 77** (worst +3.1 pts/yr) | 96% of 370 (worst −1.2 pts/yr) |
| Average share allocation | 49% | **56%** | 52% |
| Trades per year / costs | 8.2 / 0.18% a year | **8.1 / 0.27% a year** | 9.3 / 0.18% a year |

**What to expect from here.**
- **Today's yields:** bank bills pay 4.80%, and 5- and 10-year government bonds 4.50% and 4.82% (November 2026). The 30% in bonds should earn about cash.
- **The edge now comes mainly from shares.** If shares earn cash plus 3-4 points (an assumption, not a forecast), this mix earns roughly **2.0-2.7 points a year above bank bills** before tax. That is about 1-2 points above the best savings accounts.
- **It will not hold every 10 years.** In the long history, 15 of 370 ten-year windows lost to cash, all starting between March 1986 and August 1987, just before the crash (worst −1.2 points a year).
- **The monthly filter only helps in slow slides.** A 1987- or 2020-style fall inside a single month passes straight through it, and it then sits out part of the rebound (in 2020 it moved to cash after March's fall and stayed out until after June). It helps in slower slides: it held no shares from December 2007 to March 2009.
- **Expect falls of 20-30% at some point.** Month-end data understates intra-month lows, so the real worst point in a crash would be deeper than the table shows. A 40% tolerance leaves room, but an investor needs to be able to sit through it.

**Caveats.**
- **Tax is not modelled.**
  - Distributions are taxable every year.
  - Australian shares carry franking credits, which are not counted and would help most investors.
  - The trend filter sells about 8 times a year, which realises capital gains early, sometimes inside 12 months, forfeiting the 50% CGT discount.
  - Ask a tax adviser before using it in a taxable account.
- **The bond data was fixed before any out-of-sample run.** The first in-sample pass used the RBA's monthly-average bond yields; bond returns now use month-end yields from 1995.
- **An ASX date error was also fixed.** The first 20%-tolerance out-of-sample run read ASX dates in UTC, moving some month-ends by a day. After the fix it was repeated with identical rules: A$44,859 then A$44,225. Both are in the ledger.
- **Out-of-sample years are public history,** and past returns do not predict future ones. General information, not personal advice.

**Paper trading on your Mac or Raspberry Pi.** Run it once a day:

```
5 18 * * 1-5 cd /path/to/carrybot && .venv/bin/carrybot portfolio paper >> logs/portfolio.out 2>&1
```

- **First run:** it invests the paper A$20,000 at the latest closes.
- **Every day:** it values the portfolio and credits distributions.
- **After each month-end:** it applies the rules and sends any trades through the same notification settings as the monitor (`monitor.alert_command`, e.g. ntfy to your phone).
- **Records:** everything goes into `data/portfolio.sqlite`. `carrybot portfolio status` shows holdings, value against cash at `benchmark.risk_free_rate_aud_pct` and the worst fall so far.

---

## How decisions are made

Once per funding interval, at `strategy.decision_lead_s` before the funding timestamp:

```
m              = min(live predicted rate, mean of the last N settled rates)
expected_rate  = m x haircut   if m > 0    (haircut only shrinks positive rates;
               = m             otherwise    shrinking a negative rate would flatter it)

ENTER (flat)   if  expected_rate x n_hold x notional  >  round_trip_cost x safety_margin
EXIT (held)    if  predicted rate < 0 at K consecutive decisions          (immediate)
               or  forward_rate x n_exit x notional < exit_cost x (1 + buffer)
                   (only after min_hold_intervals; if the predicted rate is still
                    positive, the exit waits until just after the funding timestamp)
```

- `round_trip_cost` = entry + exit, both legs, fees + slippage, computed by walking
  the **live order book** at the actual order size, plus a leg-risk reserve.
- `forward_rate` defaults to the trailing average x haircut
  (`strategy.exit_rate_estimator: trailing`). With the conservative estimator, a
  single negative print would trigger an exit and make the K-consecutive rule
  meaningless.
- **Hysteresis.** With the defaults, the funding level that triggers an exit is
  half the level needed to enter (`config.py` warns at start-up if a configuration
  inverts this). On top of that come `min_hold_intervals` and
  `reentry_cooldown_intervals`. A test shows that oscillating funding causes one
  entry and no churn, and a control test shows the same oscillation does churn when
  the band is removed.
- **Sizing.** `cash_reserve_pct` stays in the spot wallet. The remainder funds the
  spot leg (grossed up so the BTC fee keeps the hedge matched) and `notional /
  leverage` of futures collateral, rounded to exchange steps.
- **Rebalance.** Only when |net delta| > `rebalance.threshold_pct` of notional,
  using `rebalance.leg`, with full costs charged. With a linear USDT-margined perp
  and matched quantities, drift comes only from lot rounding and fees, so this is
  rare by design.

---

## Cost and risk model

| Item from the brief | Implementation |
|---|---|
| **1. Fees** | Separate maker/taker for spot and perp (`fees.*`), taker by default. Spot BUY commission is taken in BTC, as Binance does, and buys are grossed up. **Verify fees against your exchange tier.** |
| **2. Slippage + latency** | Every simulated market order walks the L2 book **as it stands `execution.latency_ms` after the decision**, never at the decision instant. Each fill records: predicted VWAP (book at decision), realised VWAP (book after latency), spread/impact cost vs the fill-time mid, latency cost (mid move between decision and fill), and the book snapshot it used (stored in SQLite, referenced from the fill log). A thin book fills the remainder at the worst level plus `thin_book_penalty_bps` and is flagged. |
| **3. Leg risk** | The two legs fill at different times. In sequential mode the second leg fills `latency + leg_gap + latency` after the decision. Leg risk = the second leg's adverse mid move between the two fill times, recorded per trade. |
| **4. Funding** | Credited or debited only after settlement, using the **settled** rate fetched from the exchange, applied to the perp position held at the timestamp (rebuilt from the fill log) at the settlement mark price. Predicted funding is never booked: a test holds publication back for hours and asserts nothing is booked. |
| **5. Margin** | Perp leverage 1x (max 2x), tiered maintenance margin with derived maintenance amounts, Binance's liquidation-price formula (checked against Binance's own worked example), margin ratio, separate spot and futures wallets (spot BTC counts as collateral only if configured). Alert, then forced top-up from the spot reserve (restoring a buffer), then forced deleverage of both legs if the reserve is exhausted, then kill switch, then simulated liquidation with the clearance fee. |
| **6. Basis** | Both legs marked to market continuously: spot at mid, perp at the exchange mark price. P&L is decomposed as funding - costs + basis + delta, an identity that is tested. Basis P&L (perp-vs-spot spread moves) is tracked separately from funding. |
| **7. Opportunity cost** | Excess return over `benchmark.risk_free_rate_aud_pct` (daily compounding on the starting AUD). The backtest also compares against the RBA rate of each day. |
| **8. AUD** | Start capital in AUD, converted at the live ask with fee + spread + network fee. Exit conversion is estimated for "net P&L if unwound". AUD P&L is split into strategy P&L, FX translation and on/off-ramp costs. |
| **9. Unmodellable risks** | Documented in [the risk section](#risks-the-bot-cannot-simulate-read-before-going-live), not simulated. |

---

## Prediction-reliability tracking

Three levels, written to SQLite (`interval_predictions`, `horizon_predictions`,
`round_trips`) and reported daily. The same code runs in the backtest.

1. **Interval level**, one row per funding timestamp.
   - Predicted net carry = conservative forecast x notional - predicted cost of the
     trade decided at that moment.
   - Realised = funding actually booked at the timestamp - realised cost of every
     trade attributed to that interval. Unplanned rebalances and top-ups count
     against the prediction.
   - While flat, the row is **hypothetical** on a reference notional, so funding
     forecasts are scored even when the bot holds nothing.
   - The live "nowcast" rate and the next interval's settled rate are stored too, so
     nowcast accuracy and one-step-ahead forecast accuracy are reported separately.
2. **Holding-period level**, one row per decision.
   - Predicted = expected funding over the holding period - round-trip cost.
   - Realised = the funding actually paid over the next `n_hold` settlements - the
     same cost estimate. Cost accuracy is measured separately at fill level.
3. **Round-trip level**, one row per real entry-to-exit: predicted vs realised net
   carry with every cost and the basis P&L.

Metrics (in `reliability/metrics.py`, shown in every report):
- **hit rate**: the share where the realised sign equals the predicted sign;
- **error distribution**: mean, median, std, MAE, RMSE, percentiles, a histogram, and the share where realised >= predicted (a conservatism check);
- **calibration table**: predicted-carry buckets against the realised average per bucket, plus a dumbbell chart;
- **predicted vs realised costs**: fees and slippage separately, per leg, plus leg-risk statistics.

---

## Kill switches

Each one logs its reason, flattens (at the first fresh data), and halts the bot until
`carrybot reset-kill`. In the backtest, the bot stays flat for
`kill_cooldown_intervals` instead. After a reset the drawdown limit counts from the
equity at the reset (keeping the old peak would re-fire it at once, forever).

The research-only basis module (idea 1) uses its own rules:
- a premium-widening limit (`basis.max_basis_widening_pct`);
- drawdown measured on the value locked in at delivery;
- a pause, instead of a flatten, while data is stale (`basis.flatten_on_stale_data`).

A future held to delivery recovers a widened premium by expiry, so the perpetual's rules would force losing exits.

| Switch | Parameter(s) |
|---|---|
| AUD drawdown from peak | `kill_switch.max_drawdown_aud`, `drawdown_basis` (`strategy` excludes FX moves on idle capital, which exiting cannot fix) |
| Margin ratio | `kill_switch.max_margin_ratio_pct` (top-ups start earlier: `margin.*`) |
| Spot-perp basis | `max_abs_basis_pct` for `basis_sustain_s` |
| Stale data | `max_stale_minutes`. **Scheduled exchange maintenance will trip this** (it did 7 times in-sample, costing about one round trip each); raise it if you prefer to ride through maintenance with the hedge intact. |
| Funding strongly negative | `funding_strong_negative_pct` for `funding_negative_sustain_s` |

---

## Data robustness

- **WebSocket reconnect** with exponential backoff and jitter (`feeds.reconnect_*`),
  an idle timeout, and a proactive reconnect before Binance's 24-hour connection limit.
- **Order books** follow Binance's documented sync procedures:
  - spot chains events with U/u;
  - USDⓈ-M chains them with pu, the previous u.
  - Any gap or crossed book discards the book and resyncs it from a REST snapshot while
    the stream keeps buffering.
- **Stale-data guard.** If any market feed (spot book, perp book, mark price) is older
  than `feeds.max_staleness_s` or unsynced, the bot takes **no decisions** and logs why.
  The FX feed has its own looser limit; a stale FX feed blocks new entries only.
- **Exchange clock.** Funding-time logic uses the exchange server clock: the offset is
  measured from REST server time using the lowest-round-trip sample. Drift above
  `clock.max_clock_drift_warn_ms` logs a warning; above `max_clock_drift_block_ms`
  it blocks decisions.
- **Restart safety.** All state persists to SQLite in the same transaction as the event
  that changed it, so a restart resumes the same position.

---

## The no-private-endpoints guarantee

- `tests/test_no_private_endpoints.py` scans every file in `src/`, `tests/`, `tools/`,
  `config.yaml` and `pyproject.toml` for the following, and fails the build on any match:
  - private or trading endpoints for Binance spot, USDⓈ-M, COIN-M, portfolio margin, Bybit and OKX;
  - auth headers, signing, API keys, listen keys;
  - order-placement verbs;
  - non-GET HTTP calls;
  - trading SDKs.
- At runtime, every request passes a **positive allowlist** of public market-data paths
  with allowed query parameters (`carrybot endpoints` prints it). The HTTP client
  exposes GET only, cannot send headers or credentials, and refuses redirects.
  WebSockets may only open the `/public` and `/market` paths, and only public stream names.

---

## Architecture and module layout

```
src/carrybot/
  config.py            pydantic models for config.yaml (no defaults; unknown keys rejected)
  models.py            value types (book snapshot, fill, trade, funding record, FX quote)
  net/guard.py         public-endpoint allowlist (REST + WebSocket)
  net/http.py          GET-only client; net/ws.py: guarded connect, backoff
  adapters/base.py     pluggable ExchangeAdapter + BookSync interfaces
  adapters/binance.py  Binance spot + USDⓈ-M public data, both book-sync state machines
  market/              local order book, feed runners (WS, REST poll, FX, clock), stale guard
  fx/providers.py      BTC Markets, Independent Reserve, Kraken; median with outlier rejection
  costs/               fees, book walk / synthetic book, AUD conversions, cost model + sizing
  sim/                 execution simulator, ledger, funding, margin + liquidation, kill switches
  strategy/            the carry rules (pure functions), rebalance
  reliability/         prediction tracker + metrics
  storage/db.py        SQLite schema and persistence
  engine/live.py       the live orchestration loop; engine/factory.py wires real feeds
  reports/             CLI status view, daily HTML/markdown report, SVG charts
  backtest/            archive download, predicted-rate reconstruction, engine, split, report
  doctor.py, cli.py    `carrybot doctor` and every CLI command
tools/gen_config_docs.py   regenerates the configuration reference below from config.yaml
```

---

## Configuration reference (every parameter)

Every tunable lives in `config.yaml`, and each key carries its own comment there.
This table is generated from those comments (`python tools/gen_config_docs.py
--write`), and a test fails if any key is missing from it. Unit conventions:
- `*_pct` = percent;
- `*_bps` = basis points;
- funding rates are percent per interval, as the exchange shows them.

<!-- CONFIG-REFERENCE:START -->
| Parameter | Default | What it does |
|---|---|---|
| `programme.starting_capital_aud` | `20000` | AUD you would move onto the exchange. Converted to USDT once at programme start at the live AUD/USDT rate, paying the on-ramp costs in `fx`. |
| `programme.db_path` | `data/carrybot.sqlite` | SQLite file holding all state, fills, predictions and logs. A restart resumes the same simulated position from this file. |
| `programme.log_dir` | `logs` | Directory for structured JSON-lines logs (fills, events, decisions). |
| `programme.console_log_level` | `INFO` | Console log verbosity: DEBUG, INFO, WARNING or ERROR. |
| `programme.idle_capital` | `usdt` | Where idle capital sits while flat: "usdt" (converted once at programme start, as the live bot does) or "aud" (BACKTEST ONLY for now: stay in AUD earning the cash rate while flat, convert AUD->USDT per entry and back per exit, paying the `fx` conversion costs every time). |
| `programme.idle_aud_transfer_delay_minutes` | `60` | "aud" mode: minutes for converted USDT to reach the exchange before the entry can be placed (network confirmation + exchange crediting). |
| `exchange.adapter` | `binance` | Market-data adapter. Implemented: "binance". See README to add Bybit/OKX. |
| `exchange.binance.spot_symbol` | `BTCUSDT` | Spot pair for the long leg. |
| `exchange.binance.perp_symbol` | `BTCUSDT` | USDⓈ-M perpetual for the short leg. |
| `exchange.binance.spot_rest_base` | `https://api.binance.com` | Public spot REST base. Market-data-only mirror: https://data-api.binance.vision |
| `exchange.binance.perp_rest_base` | `https://fapi.binance.com` | Public USDⓈ-M futures REST base. |
| `exchange.binance.spot_ws_base` | `wss://stream.binance.com:9443` | Public spot WebSocket base. Market-data-only mirror: wss://data-stream.binance.vision |
| `exchange.binance.perp_depth_ws_base` | `wss://fstream.binance.com/public` | Futures WebSocket base for order-book depth. Since 2026-04 Binance routes USDⓈ-M streams by path: depth/bookTicker -> /public, markPrice -> /market. |
| `exchange.binance.perp_mark_ws_base` | `wss://fstream.binance.com/market` | Futures WebSocket base for the mark-price stream (carries the predicted funding rate and next funding time). |
| `exchange.binance.spot_depth_speed_ms` | `100` | Spot diff-depth stream speed in ms (Binance offers 100 or 1000). |
| `exchange.binance.perp_depth_speed_ms` | `100` | Futures diff-depth stream speed in ms (Binance offers 100, 250 or 500). |
| `exchange.binance.mark_price_speed_s` | `1` | Mark-price stream speed in seconds: 1 (@markPrice@1s) or 3 (@markPrice). |
| `exchange.binance.spot_snapshot_limit` | `1000` | Levels requested in the REST depth snapshot used to (re)sync the spot book. |
| `exchange.binance.perp_snapshot_limit` | `1000` | Levels requested in the REST depth snapshot used to (re)sync the perp book. |
| `exchange.binance.server_time_source` | `perp` | Which exchange clock drives funding-time logic: "perp" (recommended) or "spot". |
| `exchange.fallback_instrument` | `(block: see config.yaml)` | Instrument rules used ONLY if public exchangeInfo cannot be fetched at start-up. Live values are fetched, used and logged when available. |
| `exchange.fallback_instrument.spot_qty_step` | `0.00001` | Spot quantity step in base-asset units (LOT_SIZE stepSize). |
| `exchange.fallback_instrument.spot_min_notional_usdt` | `5` | Spot minimum order notional. |
| `exchange.fallback_instrument.perp_qty_step` | `0.001` | Perp quantity step in base-asset units (LOT_SIZE stepSize). |
| `exchange.fallback_instrument.perp_min_notional_usdt` | `100` | Perp minimum order notional. |
| `exchange.fallback_instrument.funding_interval_hours` | `8` | Funding interval if it cannot be inferred from the exchange (BTCUSDT: 8 h). |
| `feeds.mode` | `websocket` | "websocket" (normal) or "rest_poll" (degraded fallback that polls REST snapshots; coarser timing and fewer levels, use only if WebSockets fail). |
| `feeds.rest_poll_interval_ms` | `1000` | rest_poll mode only: polling period per feed. |
| `feeds.rest_poll_depth_limit` | `100` | rest_poll mode only: depth levels per polled snapshot. |
| `feeds.max_staleness_s` | `5` | STALE-DATA GUARD: if any market feed (spot book, perp book, mark price) is older than this, the bot makes no decisions at all and logs why. |
| `feeds.stale_log_every_s` | `30` | Minimum seconds between repeated "stale data" log lines. |
| `feeds.reconnect_initial_backoff_s` | `1` | First reconnect delay after a WebSocket/REST failure. |
| `feeds.reconnect_max_backoff_s` | `60` | Cap on the reconnect delay. |
| `feeds.reconnect_backoff_multiplier` | `2.0` | Each failed attempt multiplies the delay by this. |
| `feeds.reconnect_jitter_pct` | `20` | Random +/- jitter applied to each delay, in percent. |
| `feeds.ws_max_connection_age_hours` | `23` | Proactively reconnect before Binance's 24 h connection lifetime. |
| `feeds.ws_open_timeout_s` | `10` | Timeout for opening a WebSocket connection. |
| `feeds.ws_idle_timeout_s` | `15` | A socket silent for this long is treated as dead and reconnected. |
| `feeds.sync_buffer_max_events` | `5000` | Max diff events buffered while waiting for a REST snapshot during (re)sync. |
| `feeds.rest_timeout_s` | `10` | Timeout for each public REST request. |
| `feeds.resync_on_crossed_book` | `true` | Treat a crossed local book (best bid >= best ask) as corrupt and resync. |
| `clock.server_time_poll_interval_s` | `60` | Poll exchange server time this often to measure the local clock offset. |
| `clock.max_clock_drift_warn_ms` | `500` | Log a warning when /local clock - exchange clock/ exceeds this. |
| `clock.max_clock_drift_block_ms` | `3000` | Block decisions when the measured offset exceeds this (funding-time logic would be unreliable). |
| `clock.offset_samples_kept` | `10` | Recent server-time samples kept; the one with the lowest round-trip time sets the offset (least affected by asymmetric network delay). |
| `fx.providers` | `[btcmarkets, independentreserve, kraken]` | Live AUD-per-USDT sources (public tickers, no keys). The median mid of the providers that respond is used. Options: btcmarkets, independentreserve, kraken. |
| `fx.min_providers` | `1` | Minimum number of providers that must respond for a valid quote. |
| `fx.max_divergence_pct` | `1.0` | Discard a provider whose mid is further than this from the median. |
| `fx.poll_interval_s` | `15` | How often to poll the FX providers. |
| `fx.max_staleness_s` | `180` | FX feeds only AUD reporting and the AUD drawdown switch, so it has its own (looser) staleness limit. If exceeded, AUD figures are flagged stale and no new entries are made. |
| `fx.conversion_fee_pct` | `0.20` | Trading fee on your AU on/off-ramp for AUD<->USDT. VERIFY with your exchange. |
| `fx.extra_spread_pct` | `0.0` | Extra spread on top of the live quoted half-spread (worse venue, OTC desk). |
| `fx.onramp_transfer_fee_usdt` | `1.0` | Network/withdrawal fee to move USDT from the AU exchange to the trading exchange at programme start. VERIFY for the network you would use. |
| `fx.offramp_transfer_fee_usdt` | `1.0` | Same, to move USDT back at programme exit. |
| `fees.spot_maker_fee_pct` | `0.1000` | >>> VERIFY these against the exchange's CURRENT fee schedule for YOUR tier. Defaults are Binance VIP 0 without BNB discount (spot 0.1000 % maker / 0.1000 % taker, USDⓈ-M 0.0200 % maker / 0.0500 % taker). Spot maker fee. |
| `fees.spot_taker_fee_pct` | `0.1000` | Spot taker fee. |
| `fees.perp_maker_fee_pct` | `0.0200` | Perp maker fee. |
| `fees.perp_taker_fee_pct` | `0.0500` | Perp taker fee. |
| `fees.fill_liquidity` | `taker` | Fee tier applied to simulated market orders: "taker" (realistic) or "maker" (optimistic what-if: still assumes instant fills; use only for fee sensitivity). |
| `fees.spot_buy_fee_in_base_asset` | `true` | Binance deducts the spot BUY commission from the BTC received (unless you pay fees in BNB). The bot grosses up spot buys so the hedge stays matched. |
| `execution.latency_ms` | `250` | Each simulated market order fills against the book snapshot this long AFTER the decision (order round-trip latency), not at the decision instant. |
| `execution.leg_mode` | `sequential` | "sequential": the second leg is sent after the first leg's fill arrives. "concurrent": both are sent together but still match at slightly different times (see leg_gap_ms). |
| `execution.entry_first_leg` | `spot` | Which leg is executed first when opening ("spot" or "perp"). |
| `execution.exit_first_leg` | `perp` | Which leg is executed first when closing ("spot" or "perp"). |
| `execution.leg_gap_ms` | `50` | Gap between the two legs' fills. Sequential: processing time between the first fill arriving and the second order being sent (the second order then also pays latency_ms). Concurrent: skew between the venues' matching. |
| `execution.thin_book_penalty_bps` | `25` | If the visible book is too thin for the order, the remainder fills at the worst visible price plus this penalty (and the fill is flagged). |
| `execution.snapshot_levels_stored` | `50` | Book levels per side stored with every fill (audit trail of the snapshot). |
| `execution.perp_order_type` | `taker` | How the futures leg of entries/exits is executed: "taker" (market orders, as live) or "maker_hedge" (BACKTEST ONLY for now: post a limit order at the touch for the futures leg, fill it only when later 1m bars trade THROUGH the price, then hedge the spot leg immediately as taker; unfilled orders are cancelled and crossed as taker after the timeout). |
| `execution.maker_timeout_minutes` | `4` | maker_hedge: minutes a resting order may wait before crossing as taker. Must be below strategy.decision_lead_s so entries complete before funding. |
| `execution.maker_trade_through_bps` | `0.5` | maker_hedge: a bar must trade this far beyond the limit price to count as a fill (queue-position allowance; touching the price is not enough). |
| `position.leverage` | `1.0` | Perp leverage on the futures account. 1x: futures collateral equals the short's notional. |
| `position.max_leverage` | `2.0` | Upper bound accepted for `leverage` (the project brief caps it at 2x). |
| `position.cash_reserve_pct` | `10` | Percent of programme USDT kept back in the spot wallet for margin top-ups. |
| `position.max_notional_usdt` | `null` | Optional cap on position notional in USDT; null sizes from capital alone. |
| `margin.spot_as_collateral` | `false` | Can spot BTC count as perp collateral (Binance Multi-Assets / Portfolio Margin)? Default no: the futures account holds USDT only. |
| `margin.spot_collateral_value_pct` | `95` | Share of spot BTC value counted as collateral if spot_as_collateral. VERIFY. |
| `margin.maintenance_tiers` | `(block: see config.yaml)` | Maintenance-margin tiers for the perp: notional floor (USDT) and maintenance margin rate (%). Binance publishes these on its Leverage & Margin page (the API endpoint for them needs a key, so the bot never calls it). VERIFY. Maintenance amounts are derived from these tiers automatically. |
| `margin.alert_margin_ratio_pct` | `30` | Margin ratio = maintenance margin / margin balance (Binance definition; 100 % = liquidation). Log an alert at or above this. |
| `margin.topup_margin_ratio_pct` | `50` | At or above this, simulate a forced top-up from the spot reserve (or a forced deleverage of both legs if the reserve is empty). |
| `margin.topup_target_margin_ratio_pct` | `20` | A forced top-up/deleverage brings the margin ratio back down to this. |
| `margin.min_liquidation_distance_pct` | `20` | Also force a top-up if the mark price is within this percent of the liquidation price (a more intuitive early warning at 1x). |
| `margin.topup_target_liquidation_distance_pct` | `35` | A top-up restores at least this distance to liquidation (above the trigger, so a steady rally does not cause a drip-feed of tiny top-ups). |
| `margin.transfer_fee_usdt` | `0` | Fee for an internal spot->futures transfer (Binance internal: free). |
| `margin.liquidation_fee_pct` | `1.25` | Liquidation clearance fee charged if a liquidation is simulated. VERIFY. |
| `strategy.trailing_settled_n` | `21` | Number of most recent SETTLED funding rates in the trailing average (21 = 7 days of 8-hourly funding). |
| `strategy.haircut` | `0.7` | expected_rate = min(predicted, trailing average) x haircut. The haircut is applied only when that minimum is positive (shrinking a negative rate would flatter it). |
| `strategy.holding_period_days` | `21` | Expected holding period over which funding must repay round-trip costs. |
| `strategy.entry_safety_margin` | `1.5` | ENTER only if expected funding over the holding period exceeds full round-trip costs (entry + exit, both legs, fees + slippage) x this. |
| `strategy.decision_lead_s` | `300` | Decisions are taken this long before each funding timestamp, when the predicted rate for that interval is nearly final. |
| `strategy.exit_negative_predicted_k` | `3` | EXIT if the predicted funding rate is negative at this many consecutive decision points. |
| `strategy.exit_lookahead_days` | `21` | EXIT if expected forward carry over this window no longer covers exit costs x (1 + exit_buffer_pct/100). Keep it >= the holding period so the exit bar sits well below the entry bar (hysteresis, no churn). |
| `strategy.exit_buffer_pct` | `50` | Buffer on exit costs for the forward-carry exit test. |
| `strategy.exit_rate_estimator` | `trailing` | Rate used in the forward-carry exit test: "trailing" (trailing average x haircut: smooth, so the K-rule handles negative prints) or "conservative" (min(predicted, trailing) x haircut, the entry estimator; reacts faster, churns more). |
| `strategy.min_hold_intervals` | `3` | Hysteresis: minimum funding intervals held before a carry-based exit is allowed (kill switches and the negative-K rule still apply immediately). |
| `strategy.reentry_cooldown_intervals` | `3` | Hysteresis: funding intervals to wait after an exit before re-entering. |
| `strategy.defer_positive_funding_exits` | `true` | If a carry-based exit is decided while the predicted rate is positive, collect that funding first and exit just after the funding timestamp. |
| `strategy.post_funding_exit_delay_s` | `30` | Seconds after the funding timestamp at which a deferred exit executes. |
| `strategy.leg_risk_reserve_bps` | `1.0` | Extra reserve for leg risk added to round-trip cost estimates (bps of notional per two-leg trade). |
| `strategy.exit_cost_multiplier` | `1.0` | Multiplier on the current-book exit-cost estimate (exits may happen in worse liquidity than now). |
| `rebalance.threshold_pct` | `2.0` | Rebalance the hedge when /net delta/ exceeds this percent of notional. |
| `rebalance.target_pct` | `0.0` | Residual delta to rebalance back to, percent of notional (0 = flat). |
| `rebalance.check_interval_s` | `10` | How often to check net delta. |
| `rebalance.leg` | `perp` | Leg that absorbs rebalances: "perp" (cheaper fees) or "spot". |
| `funding.settlement_fetch_delay_s` | `30` | Wait this long after a funding timestamp before fetching the SETTLED rate. |
| `funding.settlement_retry_s` | `30` | Retry interval while the settled rate has not been published yet. |
| `funding.settlement_alert_after_minutes` | `120` | Alert if a settled rate is still missing after this long (it is retried later; predicted funding is never booked as realised). |
| `funding.history_load_n` | `200` | Settled rates loaded at start-up for trailing averages and reports. |
| `kill_switch.max_drawdown_aud` | `1000` | Halt and flatten if AUD drawdown from peak exceeds this. |
| `kill_switch.drawdown_basis` | `strategy` | Drawdown measure: "strategy" = strategy P&L converted to AUD at the live rate (excludes FX moves on the idle USDT capital, which exiting cannot fix); "total" = total AUD equity including FX translation. |
| `kill_switch.max_margin_ratio_pct` | `70` | Halt and flatten at or above this margin ratio. |
| `kill_switch.max_abs_basis_pct` | `1.5` | Halt and flatten if /perp mid - spot mid/ / spot mid exceeds this... |
| `kill_switch.basis_sustain_s` | `300` | ...continuously for this long. Chosen on IN-SAMPLE data (2020-01..2024-02): 57 one-minute excursions beyond 1.5% but only 12 lasting >= 5 minutes; short spikes during liquidation cascades revert. |
| `kill_switch.max_stale_minutes` | `60` | Halt and flatten if market data has been stale this long while in a position (the exit executes at the first fresh data). IN-SAMPLE: every data gap was >= 60 min (exchange maintenance), so 10-60 min catch the same events; 60 min ignores transient feed blips, and at <= 2x leverage the liquidation price is 49-98% away. Scheduled maintenance WILL trip it. |
| `kill_switch.funding_strong_negative_pct` | `-0.03` | Halt and flatten if the predicted funding rate (percent per interval) is at or below this... |
| `kill_switch.funding_negative_sustain_s` | `1800` | ...continuously for this long. IN-SAMPLE: a 1-minute dip below -0.03% settled <= -0.03% only 8.5% of the time (early-interval noise: the premium average has few samples); sustained 30 min: 33% (82% negative). |
| `benchmark.risk_free_rate_aud_pct` | `4.85` | Risk-free AUD rate (annual %) your capital could earn instead. The RBA cash rate was raised to 4.85 % on 3 Nov 2026. Set this to what you can actually get (at-call savings or term deposit). Excess return is reported over it. |
| `benchmark.backtest_cash_rate_history` | `(block: see config.yaml)` | Backtest only: historical RBA cash-rate target (date it took effect, annual %), so the past is compared with the cash rate of the day. Reported next to the constant rate above. VERIFY at rba.gov.au (2026 dates approximate). |
| `reliability.interval_bucket_edges_bps` | `[-5, -1, 0, 0.25, 0.5, 0.75, 1, 1.5, 2, 3, 5]` | Calibration buckets for interval-level predicted net carry, bps of notional. |
| `reliability.horizon_bucket_edges_bps` | `[-60, -30, -10, 0, 10, 20, 40, 80, 160]` | Calibration buckets for horizon-level predicted net carry, bps of notional over the holding period. |
| `reliability.error_histogram_bins` | `20` | Number of bins in prediction-error histograms. |
| `reliability.reference_notional_usdt` | `null` | Notional used for hypothetical predictions while flat; null = the target position notional the bot would trade. |
| `reports.dir` | `reports` | Output directory for daily HTML/markdown reports. |
| `reports.timezone` | `Australia/Sydney` | Timezone used for the daily report schedule and local timestamps. |
| `reports.daily_report_hour` | `8` | Local hour (0-23) at which the running bot writes the daily report. |
| `reports.equity_sample_interval_s` | `60` | Equity-curve sampling interval for the live bot. |
| `reports.status_write_interval_s` | `5` | How often the running bot writes the snapshot read by `carrybot status`. |
| `reports.console_status_interval_s` | `300` | Print the status view to the console this often while running (0 = never). |
| `engine.tick_interval_ms` | `500` | Main loop tick. |
| `engine.startup_wait_s` | `60` | Seconds to wait at start-up for every feed to become fresh before trading logic starts (the bot keeps waiting and logging after this). |
| `backtest.data_base_url` | `https://data.binance.vision` | Public bulk archive (no key): monthly zips of klines, mark-price and premium-index klines, and settled funding rates. |
| `backtest.cache_dir` | `data/history` | Where downloaded archives are cached (as compact .npz files). |
| `backtest.start_month` | `"2020-01"` | First month included ("YYYY-MM"). |
| `backtest.end_month` | `null` | Last month included ("YYYY-MM"), or null for the latest month whose funding file is published. |
| `backtest.in_sample_fraction` | `0.60` | Fraction of funding intervals used for choosing parameters (in-sample). Everything after it is held out and only reported. |
| `backtest.assumed_half_spread_bps_spot` | `0.5` | No historical order books exist, so fills use a conservative synthetic book: price = reference -/+ (assumed half-spread + extra slippage). Assumed spot half-spread. |
| `backtest.assumed_half_spread_bps_perp` | `0.5` | Assumed perp half-spread. |
| `backtest.extra_slippage_bps` | `2.0` | Extra slippage on every simulated fill, on top of the half-spread. |
| `backtest.leg_risk_bps` | `1.0` | Leg risk cannot be resolved on 1m bars: this adverse move is charged on the second leg of every two-leg trade. |
| `backtest.predicted_rate_source` | `premium_index` | How the predicted rate at decision time is reconstructed: "premium_index" (Binance funding formula on 1m premium-index klines) or "previous_settled" (last settled rate). |
| `backtest.interest_rate_per_8h_pct` | `0.01` | Binance funding-formula constants for the reconstruction. VERIFY on Binance's funding-rate rules page: interest rate per 8 h interval... |
| `backtest.premium_clamp_pct` | `0.05` | ...premium clamp in F = P + clamp(I - P, -c, +c)... |
| `backtest.funding_cap_pct` | `0.30` | ...and the funding cap/floor (+/-) for BTCUSDT. |
| `backtest.fx_history_source` | `btcmarkets` | Historical AUD/USDT: "btcmarkets" (daily closes; dates before its history use the earliest available close, flagged in the report) or "constant". |
| `backtest.fx_constant_aud_per_usdt` | `1.50` | Rate used when fx_history_source is "constant" (AUD per USDT). |
| `backtest.fx_assumed_half_spread_pct` | `0.10` | Historical FX has daily closes only (no bid/ask): assumed half-spread for the programme's AUD<->USDT conversions in the backtest. |
| `backtest.kill_cooldown_intervals` | `9` | After a kill switch in the backtest, stay flat this many funding intervals (stands in for the manual reset a human would do live). Missing minute bars count as stale data under kill_switch.max_stale_minutes, as live. |
| `backtest.equity_sample_minutes` | `60` | Equity-curve sampling interval in the backtest. |
| `backtest.holdout_ledger_path` | `data/holdout_ledger.json` | Every out-of-sample evaluation is appended here with the parameter hash, so repeated peeking at the hold-out is visible. |
| `backtest.sweep` | `(block: see config.yaml)` | Grid for `carrybot backtest --sweep`, evaluated IN-SAMPLE ONLY. |
| `backtest.sweep.haircut` | `[0.5, 0.7, 0.9]` | Candidate haircuts. |
| `backtest.sweep.entry_safety_margin` | `[1.0, 1.5, 2.0]` | Candidate entry safety margins. |
| `backtest.sweep.exit_negative_predicted_k` | `[2, 3, 5]` | Candidate K values for the negative-prediction exit rule. |
| `basis.decision_interval_hours` | `8` | IDEA 1 (separate module, `carrybot study --modules basis`): cash-and-carry on USDⓈ-M quarterly futures. Buy spot, short a dated future, hold to delivery: the basis (future - spot) is the return, known at entry. No funding involved. How often the module looks for an entry (hours; aligned to 00:00 UTC). |
| `basis.min_days_to_expiry` | `14` | Ignore contracts delivering sooner than this (too little carry for the costs). |
| `basis.entry_margin_over_cash_pct` | `1.0` | Enter only if the locked-in annual yield ON CAPITAL, after all costs, exceeds the AUD cash rate of the day plus this margin (percent per year). |
| `basis.delivery_price_window_minutes` | `30` | Delivery price = average of the index over this many minutes before delivery (Binance: the index sampled every second, 07:30-08:00 UTC). The backtest uses Binance spot 1-minute closes as the index proxy. The settlement fee is charged at the account's futures TAKER rate (fees.perp_taker_fee_pct), per Binance's contract rules. VERIFY both. |
| `basis.assumed_half_spread_bps_future` | `1.5` | Assumed half-spread of the quarterly contract's book in the backtest (bps). Quarterlies trade far less than the perpetual, so this is wider than backtest.assumed_half_spread_bps_perp; backtest.extra_slippage_bps still applies on top. No historical quarterly order books are available. |
| `basis.max_basis_widening_pct` | `25.0` | Kill switch on the premium WIDENING above its entry level (percentage points, sustained for kill_switch.basis_sustain_s). Set far above any real quarterly premium on purpose: widening is a mark-to-market loss that converges back by delivery, and the margin rules (top-up, deleverage, liquidation buffer) are what protect the position. This only stops trading on an absurd price (bad data or a broken market). The perp's 1.5 % limit (kill_switch.max_abs_basis_pct) stopped sound trades out at a loss in the first in-sample pass, which is why the module has its own limit. The drawdown kill switch likewise measures the value locked in at delivery. |
| `basis.flatten_on_stale_data` | `false` | Stale market data (e.g. exchange maintenance): true = flatten like the funding carry; false = pause (no entries while blind) and re-check margin as soon as data returns, keeping a position that only has to be held to delivery. Margin, widening and drawdown kills still flatten. |
| `basis.roll_at_delivery` | `true` | At delivery, roll straight into the best next contract (keeping the spot) if it clears the same hurdle, instead of selling spot and re-buying later. |
| `profiles.BTC` | `{backtest: {start_month: "2020-01"}}` | Per-symbol overrides applied with `--profile NAME` (CLI) or by `study`. Steps, minimums, maintenance tiers and funding caps are VERIFY items: the exchangeInfo/leverage endpoints for futures are geo-blocked or need keys. BTC: the base configuration above. First month of usable history. |
| `profiles.ETH` | `(block: see config.yaml)` | ETH: Binance ETHUSDT spot step 0.0001, USDⓈ-M step 0.001, perp min notional 20 USDT; first-tier maintenance 0.50 %; funding cap 0.375 %; quarterly-contract half-spread assumed wider than BTC's (2.0 bps). |
| `profiles.SOL` | `(block: see config.yaml)` | SOL: SOLUSDT spot step 0.001, USDⓈ-M step 1 SOL (whole coins), perp min notional 5 USDT; first-tier maintenance 1.00 %; funding cap 0.75 %; wider assumed spreads. History starts 2020-09; no USDⓈ-M quarterlies exist. |
| `study.symbols` | `[BTC, ETH, SOL]` | `carrybot study`: for each symbol and module, run every variant below on the IN-SAMPLE period, pick ONE by the pre-declared rule, then run that one variant out-of-sample once (recorded in the hold-out ledger). Symbols (profile names) to study. |
| `study.modules` | `[carry, basis]` | Modules: "carry" (perp funding carry, idea 2 levers) and "basis" (idea 1). |
| `study.basis_symbols` | `[BTC, ETH]` | Profiles with USDⓈ-M quarterly futures (the basis module skips the rest). |
| `study.selection_metric` | `excess_vs_hist_cash_ex_fx_aud` | Pre-declared selection metric (in-sample, higher is better): excess over cash at the RBA rate of the day, excluding the AUD/USDT move. |
| `study.disqualify_liquidations` | `true` | Variants with any simulated liquidation are never selected. |
| `study.fee_scenarios` | `(block: see config.yaml)` | Fee/execution scenarios (VERIFY against Binance's schedule: VIP 0 spot 0.10 %/0.10 %, USDⓈ-M 0.02 %/0.05 %; paying fees in BNB takes 25 % off spot and 10 % off USDⓈ-M, and needs a small BNB balance in each wallet). |
| `study.fee_scenarios.vip0_taker` | `{fees: {spot_taker_fee_pct: 0.1000, spot_maker_fee_pct: 0.1000, perp_taker_fee_pct: 0.0500, perp_maker_fee_pct: 0.0200, spot_buy_fee_in_base_asset: true}, execution: {perp_order_type: taker}}` | Today's default: VIP 0, every order crosses the spread. |
| `study.fee_scenarios.bnb_taker` | `{fees: {spot_taker_fee_pct: 0.0750, spot_maker_fee_pct: 0.0750, perp_taker_fee_pct: 0.0450, perp_maker_fee_pct: 0.0180, spot_buy_fee_in_base_asset: false}, execution: {perp_order_type: taker}}` | Fees paid in BNB (discounted), every order still crosses the spread. |
| `study.fee_scenarios.bnb_perp_maker` | `{fees: {spot_taker_fee_pct: 0.0750, spot_maker_fee_pct: 0.0750, perp_taker_fee_pct: 0.0450, perp_maker_fee_pct: 0.0180, spot_buy_fee_in_base_asset: false}, execution: {perp_order_type: maker_hedge}}` | BNB fees and the futures leg rests as a maker order (spot hedged as taker). |
| `study.leverage` | `[1.0, 2.0]` | Leverage levels to test (the brief caps leverage at 2x). |
| `study.idle_capital` | `[usdt, aud]` | Idle-capital modes to test. |
| `study.workers` | `4` | Parallel worker processes for the in-sample sweep. |
| `monitor.symbols` | `[BTC, ETH, SOL]` | `carrybot monitor`: watch public funding (and quarterly premiums) and alert when the carry would beat AUD cash by a clear margin, sustained. Read-only: it never trades, not even on paper. Run it on your own machine. Symbols to watch (profile names from `profiles`). |
| `monitor.include_quarterlies` | `true` | Also evaluate USDⓈ-M quarterly futures (idea 1) where Binance lists them. |
| `monitor.poll_interval_minutes` | `15` | Minutes between polls (`carrybot monitor`); `--once` polls a single time. |
| `monitor.fee_scenario` | `null` | Cost assumptions: a scenario name from study.fee_scenarios, or null for the fees/execution sections above (what `carrybot run` would pay). |
| `monitor.include_aud_conversion` | `true` | Price in converting your AUD into USDT and back (spread + fee + transfer fees at the live quote). true if your money sits in AUD cash today; false if it already sits as USDT on the exchange. |
| `monitor.cost_amortisation_days` | `null` | Spread the round trip's costs (and AUD conversions) over this many days when turning them into a yield. null = strategy.holding_period_days, the entry rule's own horizon (assumes you exit after one holding period). A longer value assumes elevated funding lasts that long: more alerts, more optimism. |
| `monitor.alert_margin_over_cash_pct` | `3.0` | Alert when the conservative yield ON CAPITAL, after amortised costs, beats the AUD cash rate (benchmark.risk_free_rate_aud_pct: keep it current) by at least this many percentage points a year. The premium you demand for holding money on an exchange: the study found no edge at all over cash in 2024-26, so anything smaller is not worth the exchange risk. |
| `monitor.alert_sustain_hours` | `24` | ...and has done so on every poll for at least this many hours (filters out one-interval spikes). A gap in polling longer than two poll intervals restarts the clock. |
| `monitor.clear_hysteresis_pct` | `1.0` | An active alert clears when the excess falls this many points below the alert margin (hysteresis: no flapping around the threshold). |
| `monitor.reminder_hours` | `24` | Repeat an active alert every this many hours (0 = alert once). |
| `monitor.depth_limit` | `100` | Order-book depth fetched per market for the cost estimate (Binance futures accepts 5, 10, 20, 50, 100, 500 or 1000). |
| `monitor.summary_days` | `30` | `carrybot monitor --summary` covers this many days of history. |
| `monitor.history_csv` | `data/monitor_history.csv` | One CSV row per symbol/module per poll (open it in a spreadsheet). |
| `monitor.state_path` | `data/monitor_state.json` | Alert state, so a restart neither repeats nor forgets an alert. |
| `monitor.alerts_log` | `logs/monitor_alerts.log` | Every alert, reminder and clear, one line each. |
| `monitor.alert_command` | `[]` | Optional local command run on each alert with the message as its last argument, e.g. ["notify-send", "carrybot"] (Linux) or ["say"] (macOS). Run directly, not through a shell. [] = none. |
| `portfolio.sleeves` | `(block: see config.yaml)` | A separate research + paper-trading bot: a rules-based ASX ETF portfolio (Australian shares, global shares, Australian bonds, cash), checked monthly. It never places orders: `carrybot portfolio paper` keeps a paper ledger on live public prices and tells you what it would trade. The four sleeves: Yahoo Finance ticker, display name, management fee (MER, % a year; VERIFY on the issuer's site) and assumed bid-ask half-spread (%). |
| `portfolio.sleeves.aus` | `{ticker: VAS.AX, name: "Australian shares (VAS)", mer_pct: 0.07, half_spread_pct: 0.03}` | Australian shares: Vanguard Australian Shares Index ETF (ASX 300). |
| `portfolio.sleeves.glob` | `{ticker: VGS.AX, name: "Global shares, unhedged (VGS)", mer_pct: 0.18, half_spread_pct: 0.05}` | Global shares ex-Australia, unhedged: Vanguard MSCI Index International Shares ETF. |
| `portfolio.sleeves.bond` | `{ticker: VAF.AX, name: "Australian bonds (VAF)", mer_pct: 0.20, half_spread_pct: 0.05}` | Australian bonds: Vanguard Australian Fixed Interest Index ETF. |
| `portfolio.sleeves.cash` | `{ticker: AAA.AX, name: "Cash (AAA)", mer_pct: 0.18, half_spread_pct: 0.01}` | Cash: BetaShares Australian High Interest Cash ETF. |
| `portfolio.aus_share_of_equity_pct` | `40` | Share of the equity allocation held in Australian shares (the rest global). |
| `portfolio.policy` | `{equity_pct: 70, trend_filter: equities}` | The policy the paper trader runs: equity share (%) and trend filter ("none", "equities" or "all"). Chosen IN-SAMPLE by `carrybot portfolio backtest` on 2026-11-28 for a 40 % drawdown tolerance (70 % shares, trend filter on the share sleeves; it replaced 30 % shares chosen for 20 %); see README. Never change it because of out-of-sample results. |
| `portfolio.trend_sma_months` | `10` | Trend filter: a filtered sleeve is held only while its total-return index ends the month at or above its average of this many month-ends; otherwise its weight sits in the cash sleeve until the next monthly check. |
| `portfolio.rebalance_band_pct` | `5` | Rebalance to target when any sleeve drifts more than this many percentage points from its target, or when a trend signal changes (checked monthly). |
| `portfolio.min_trade_aud` | `500` | Skip individual trades smaller than this (brokerage would dominate). |
| `portfolio.brokerage_aud` | `5.0` | Brokerage per trade in AUD (VERIFY with your broker). |
| `portfolio.execution_slippage_pct` | `0.05` | Extra adverse price move on every fill (%): the backtest trades at the month-end close it has just observed; a real order fills a little later. |
| `portfolio.proxies` | `{aus_index: "^AORD", aus_fund: EWA, us: VFINX, europe: VEURX, pacific: VPACX}` | Yahoo tickers used as stand-ins before each ETF existed: the All Ordinaries price index, iShares MSCI Australia (USD, from 1996) and three Vanguard index funds (USD): S&P 500, Europe, Pacific. |
| `portfolio.backtest.start_month` | `"1986-01"` | First month evaluated (month-end); earlier data warms up the moving average. |
| `portfolio.backtest.end_month` | `null` | Last month (null = the latest month complete in every source). |
| `portfolio.backtest.in_sample_fraction` | `0.60` | First fraction of months = in-sample (selection only); the rest is held out. |
| `portfolio.backtest.equity_pct` | `[20, 30, 40, 50, 60, 70, 80, 90, 100]` | Variants tested in-sample: equity share (%) ... (90 and 100 added on 2026-11-28 when the tolerance rose from 20 % to 40 %, before any of their results had been computed) |
| `portfolio.backtest.trend_filter` | `[none, equities, all]` | ... x trend filter: none, equities only, or equities and bonds. |
| `portfolio.backtest.max_drawdown_select_pct` | `30` | Selection rule: the highest in-sample annual return among variants whose in-sample month-end drawdown stayed at or below this. The tolerance is 40 %; the headroom (a quarter of it, as with the earlier 20 %/15 % rule) allows for intra-month lows that month-end data misses and for a future that can be worse than the past. If none qualifies, the variant with the smallest drawdown is chosen and flagged. |
| `portfolio.backtest.drawdown_tolerance_pct` | `40` | Drawdown tolerance (reported against; never used for selection). Raised from 20 to 40 on 2026-11-28, after the 20 % rules' out-of-sample run. |
| `portfolio.backtest.rolling_years` | `10` | Rolling-window length for "did it beat cash over N years" (the horizon). |
| `portfolio.backtest.aus_proxy_dividend_yield_pct` | `4.0` | Before EWA (1996): All Ordinaries price index plus this dividend yield (% a year) stands in for Australian shares. |
| `portfolio.backtest.global_proxy_weights` | `{us: 60, europe: 25, pacific: 15}` | Before VGS (2014): fixed blend of the US/Europe/Pacific funds (USD, converted to AUD); before the Europe/Pacific funds (1990), US only. |
| `portfolio.backtest.bond_proxy_maturities_years` | `[5, 10]` | Before VAF (2012): constant-maturity government bonds rebuilt from RBA yields at these maturities (years), equally weighted (duration ~6, like VAF). |
| `portfolio.backtest.cache_dir` | `data/portfolio` | Downloads are cached here ... |
| `portfolio.backtest.refresh_hours` | `12` | ... and fetched again when older than this many hours. |
| `portfolio.forward_equity_premium_pct` | `[3.0, 4.0]` | Illustration only, for the report's "starting point today" section: an assumed premium of shares over cash (% a year, low and high). Long-run history suggests roughly 3-4; it is an assumption, not a forecast. |
| `portfolio.paper.db_path` | `data/portfolio.sqlite` | Paper ledger (units held, trades, distributions, daily values). |
| `portfolio.paper.history_days` | `500` | Days of daily price history fetched per run (covers the moving average). |
<!-- CONFIG-REFERENCE:END -->

---

## Tests

```bash
pytest
```

The suite covers everything the brief asked for:
- **Order-book walking and slippage:** `test_slippage.py`.
- **Fee calculation:** `test_fees.py`.
- **Funding accrual:** `test_ledger_funding.py`, plus the engine test that publication-delayed funding is never booked.
- **Liquidation-price maths:** `test_margin.py`, including Binance's documented example.
- **Entry/exit rules with hysteresis:** `test_strategy.py`.
- **Stale-data guard:** `test_stale_guard.py`.
- **AUD conversion:** `test_fx_conversion.py`.
- **No private endpoints:** `test_no_private_endpoints.py`.

Beyond that:
- book sync and gap resync (`test_book_sync.py`, `test_feeds.py`);
- simulated execution, latency and leg risk (`test_execution.py`);
- kill switches (`test_risk.py`) and rebalancing (`test_rebalance.py`);
- persistence and restart (`test_persistence.py`);
- reliability metrics (`test_reliability.py`);
- reports (`test_reports.py`);
- the backtest (`test_backtest.py`) and config strictness (`test_config.py`);
- idea 2 levers (`test_idea2.py`), the quarterly basis module (`test_basis.py`) and the study protocol (`test_study.py`);
- the funding monitor (`test_monitor.py`): evaluation, alert hysteresis and an end-to-end poll on a fake exchange that enforces the same allowlist;
- the ETF portfolio bot (`test_portfolio.py`, `test_portfolio_paper.py`): rules, RBA/Yahoo parsing (including ASX dates in Sydney time), the bond rebuild, splicing, the backtest engine and selection rule, the report, and the paper trader (first investment, trend exits, distributions, dry run, status);
- end-to-end runs of the real engine on a scripted market (`test_engine_integration.py`): entry, settlement, exit, restart with missed funding, stale-data kill, basis kill, margin top-up.

---

## Known limitations of the simulation

- **Fills are taker market orders against the visible book.** Hidden liquidity,
  queue position, self-impact on the book after your fill and exchange throttling are
  not modelled. `fees.fill_liquidity: maker` only shows fee sensitivity; it assumes
  instant fills, which maker orders do not get. The backtest-only
  `execution.perp_order_type: maker_hedge` models resting orders on 1-minute bars (see the Study).
- **Latency is a constant.** Real latency varies and has fat tails.
- **Backtest fills cannot see the book.** No historical order books exist, so the backtest charges an assumed
  half-spread plus `extra_slippage_bps` around the 1-minute bar price, plus
  `leg_risk_bps` on every second leg. Compare with the live bot's measured
  slippage before trusting either.
- **Backtest timing is minute-level.** It cannot resolve sub-minute moves: decisions use
  the previous close and fills the next open.
- **Backtest margin is checked on bars.** Checks use each minute's highest mark (worst case), but intra-minute
  liquidation sequencing is approximate.
- **Fees are applied flat over history.** The backtest applies today's configured fees to all of history.
  Binance's perp taker fee was lower (0.04%) in parts of 2020-22.
- **Mark-price archive holes.** Binance's archive is missing several whole days of mark-price and
  premium-index data (for example 2021-07-24 to 27). The perp price stands in there
  (counted in the report).
- **FX before Dec 2020 is backfilled.** BTC Markets' USDT-AUD history starts in Dec 2020; earlier dates use the
  earliest close (flagged). This affects only in-sample AUD figures.
- **Idle USDT earns nothing.** A USDT yield product (more risk) is not modelled. Holding idle
  capital in AUD and converting per trade is modelled in backtests only (`programme.idle_capital: aud`, see the Study).
- **Maintenance-margin tiers, liquidation fee, funding cap and interest rate come from config.**
  They are not fetched from the exchange (the API for tiers needs a key). Verify them.

---

## Risks the bot cannot simulate (read before going live)

These are **documented, not simulated**. Any of them can dominate the result.

- **Regulatory access (Australia).** Binance withdrew perpetual futures from
  Australian **retail** clients in 2023 (Binance Australia Derivatives handed back its
  AFS licence). As at late 2026, sources indicate retail access has not been restored.
  Offshore venues may refuse or restrict Australian residents, and wholesale-investor
  classification has legal tests. Crypto derivatives offered to Australian retail clients are
  generally treated as CFDs, with ASIC product-intervention leverage limits.
  **Paper trading on public data is unaffected, but running this strategy for real
  needs a venue you are legally permitted to use.** Get advice.
- **Exchange insolvency, hack or fraud.** Both legs and the collateral sit on one
  exchange. A failure can lose everything, and the hedge does not help.
- **USDT depeg.** All P&L and collateral are in USDT. A depeg is a direct loss in AUD
  that the hedge does not cover.
- **Withdrawal freezes.** You may be unable to move funds or close the AUD round trip
  when you want to.
- **API and market-structure changes.**
  - Endpoints, stream URLs (Binance re-routed USDⓈ-M streams in 2026) and fee schedules all change.
  - Funding formulas, caps and intervals can change too.
  - `carrybot doctor` catches connectivity breakage, not semantic changes.
- **Auto-deleveraging (ADL)** of your profitable short by the exchange during extreme
  moves, and liquidation-engine behaviour, are not modelled.
- **Operational risk.** Bugs, your own outages, and keys if this were ever made live.
  It is deliberately not live.
- **Tax.** Australian tax treatment (CGT on spot BTC, character of funding receipts and
  perp gains, FX gains on USDT) is **out of scope**. Get advice from a registered tax
  agent.

---

## Adding an exchange adapter (Bybit, OKX)

Implement `carrybot.adapters.base.ExchangeAdapter` in `src/carrybot/adapters/<name>.py`:
- **URLs:** `depth_stream_url`, `mark_stream_url`.
- **Parsers:** `parse_depth_event`, `parse_mark_event`.
- **Book sync:** a `BookSync` subclass with the venue's sequencing rules. Bybit sends
  a snapshot followed by deltas keyed by `u`; OKX uses `seqId`/`prevSeqId` plus a
  CRC32 checksum.
- **REST fetchers:** depth snapshot, server time, mark/predicted funding, settled
  funding history, instrument rules, historical mark price.

Then:
1. Add the venue's public hosts, paths and query parameters to `net/guard.py`.
2. Register it in `adapters/registry.py`.
3. Add a config section.
4. Add sync-sequence tests like `tests/test_book_sync.py`.

The no-private-endpoints test already contains Bybit's and OKX's private path
patterns.

---

## What was verified during development

- The full test suite passes.
- The REST parsers were exercised against **live** Binance spot data (via the
  market-data mirror) and the **live** BTC Markets, Independent Reserve and Kraken
  AUD/USDT tickers.
- The backtest ran on the complete 2020-01 to 2026-10 public archive (checksums
  verified), and the study on the BTC, ETH and SOL archives plus 25 BTC and 25 ETH
  quarterly contracts.
- **Not verifiable from the development sandbox:**
  - the live Binance USDⓈ-M endpoints, which return HTTP 451 from that location;
  - every WebSocket stream, since the sandbox proxy does not pass WebSocket upgrades.
  - Their message formats are implemented from Binance's documentation, the
    2026 URL change is confirmed against an up-to-date client library, and both are
    tested with documented payloads.
- **Run `carrybot doctor` on your machine before the first live run.**

## Licence

[MIT](LICENSE)
