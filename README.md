# BTC Astro

Our own BTC long/short phone alerts (ntfy), built on the concepts [Astronomer](https://x.com/astronomer_zero) teaches in public. The goal is to catch the setup as it forms, not to copy his calls. It runs free on GitHub Actions, the same way CrptRadar does.

## App

`https://maxsidepj.github.io/BtcAstro/`: add it to your iPhone home screen (Safari → Share → Add to Home Screen). Tapping a push opens it.

- **Now**: live price, bot status, the open trade (live R, stop, TPs hit, progress bar), what the long and short setups look like right now (score, fib zone, reasons), key levels, flow (funding, Coinbase premium, Fear & Greed), the next CPI/FOMC.
- **Alerts**: every push the bot sent.
- **Trades**: closed trades, win rate, total R and % at your risk.
- **Size**: position size and leverage for a chosen risk %, filled in from the open trade.

It reads `state/btc_state.json` from this repo, which the bot updates every scan.

## What's in it

**Entry triggers** (`kinds`). Each one needs a confirmation candle: "no blind shorts".

| Trigger | What it looks for |
|---|---|
| `range` | Range + deviation: a sideways range on 1h or 4h, a fakeout through one edge, then a close back inside. The trade goes back through the range. |
| `sweep` | A wick through a resting high or low (previous day/week, 4h swing), then a close back on the other side. |
| `fib` | Swing low, then a bounce of at least 7.12%, then a deep retrace into 0.618 to 0.886 with a 1h rejection. Mirrored for shorts. |
| `silver` | Shallow retrace into the "silver pocket" (zone in config, default 0.382 to 0.5). **Off**: it lost money in testing. |
| `retest` | A broken level gets retested and holds. **Off**: it lost money in testing. |

**His concepts as confluence or filters:**

| Concept | Implementation | Backtest result (2y / 1y vs baseline) | Default |
|---|---|---|---|
| **OHLC** | Score +1 when the trade is taken from the discount side of the weekly open: longs below it, shorts above it. A week forms open, high, low, close (bearish) or open, low, high, close (bullish). | **+17.5R / +2.6R** | ✅ on |
| **FOMC reversals** | In the 72h after FOMC, score +2 for trades against the move into FOMC (>1% in the 5 days before). | **+8.4R** (2y; no trades affected in the last year) | ✅ on |
| **CPI sensitivity** | No new entries from 2h before to 1h after CPI, or 6h before to 1h after FOMC. You get a push the day before each event. | ±0 (safety) | ✅ on |
| Magnets | Weekly or monthly open, previous day or week levels, equal lows or highs, 5k round numbers. | part of baseline | ✅ on |
| Minimal-stress execution | 30% off at TP1 (nearest liquidity) and stop to break-even (risk-free), 40% at TP2, runner to TP3. | part of baseline | ✅ on |
| Hash ribbons | Long +1 for 45 days after a hash ribbon buy signal (blockchain.info hashrate, 30d vs 60d SMA). | +8.9R / −5.5R (inconsistent) | off |
| Weekend highs/lows | Weekend high or low as a sweep level and magnet. | −1.1R / −5.0R | off |
| Range/trend separation | Range trades only when chopping, trend trades only when trending (efficiency ratio on 4h). | −14R / −16.6R | off |

Not built: **mmd** (I don't know what he means by it). **Production cost** needs an energy-cost model that isn't available for free.

## Backtest (1h candles, fees not included)
`python btc_astro.py --backtest 730`

| | Trades | Win rate | Total | Per trade |
|---|---|---|---|---|
| Baseline (range + sweep + fib) | 141 | 34% | +11.7R | +0.08R |
| **Current default (+ OHLC + FOMC reversal + event window)** | **176** | **34%** | **+37.7R** | **+0.21R** |
| Current default, last 365 days | 80 | 34% | +9.1R | +0.11R |

Only about 1 in 3 trades wins, and the winners pay for the losers, so expect losing streaks. A backtest isn't a promise. Treat every alert as "open the chart now".

Each concept is a switch in `config.json`, so you can test your own mix:

`python btc_astro.py --backtest 730 --set hash_ribbons=true --set min_score=7`

**Keep the event dates current.** `events.fomc` and `events.cpi` in `config.json` are UTC times. Add the 2027 dates from [federalreserve.gov](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm) and [bls.gov](https://www.bls.gov/schedule/news_release/cpi.htm) before the end of December 2026.

## Win rate and leverage
Each alert has a size line: the leverage at which hitting the stop costs `account_risk_pct` (default 1%) of your balance. With 1% risk, the worst losing streak in the backtest (12 in a row) costs about 11%. At 5% risk the same streak costs about 46%.

**Why the win rate isn't 80%.** We tested it with `tools/winrate.py` and `tools/features.py`:
- A higher score doesn't raise the win rate. It stays at 32–36% from score 6 up to score 10.
- No single condition reaches +1R much more often than 50%, in either year.
- An 80% win rate only shows up with a very close first target (0.5R) and score ≥10, about 2 trades a month. That version made roughly +0.07R per trade before fees, which is break-even after fees.
- Every smaller subset that looked great in one year lost money in the other.

The money comes from the 30/40/30 plan: TP1 makes the rest of the trade risk-free, and the runner pays for the losers. Expect about 1 win in 3 and about 7 alerts a month. That isn't every day.

## Setup (5 min)
1. Create a new **public** repo under MaxSidePj (for example `BtcAstro`) and upload all of these files, including the `.github` folder.
2. **Settings → Secrets and variables → Actions → New repository secret**:
   - Name `NTFY_TOPIC`, value: your ntfy topic.
3. **Actions** tab → enable workflows → **BTC Astro alerts** → **Run workflow**.
4. You should get "BTC Astro alerts connected". It keeps running on its own after that.
5. App: **Settings → Pages → Build and deployment → Source: Deploy from a branch → `main` / `(root)` → Save**. After a minute it's live at `https://maxsidepj.github.io/BtcAstro/` (use your repo name if different). Open it in Safari → Share → **Add to Home Screen**.

To stop it, set the repo variable `CONTINUOUS_SCAN=false` or disable the workflow.

Not financial advice.
