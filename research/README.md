# Research notes: short crypto Up/Down markets on Polymarket

About 100 tests with a recorded verdict, 162 paper bots and a small real-money trial, run between mid-2026 and November 2026, on
Polymarket's 5-minute, 15-minute, 1-hour and 4-hour "Up or Down" crypto markets
(BTC, ETH, SOL, XRP and others), with Binance as the price reference.

**The short answer: nothing tested here produced a reliable profit after fees and
realistic fills.** That is the main result, and the reason this is published:
it may save you some time.

## Files

| file | what it holds |
|---|---|
| `trials.csv` | one row per test: date, idea family, idea, number of variants, whether the rule was fixed before the data was read ("sealed"), verdict |
| `paper_bots.csv` | the paper bots and their arms (arm `ALL` is the bot total): days, trades, stake, net, % per USD, day t-statistic, days up/down, net without the best day, fill grade, verdict |
| `paper_bots_by_day.csv` | the same bots, one row per bot and UTC day |
| `GUIDE.md` | basics, weaknesses, challenges and what a trader needs |

Money figures are in USD. All of them are paper (simulated).

## How the tests were run

- **Rule first, data second.** The rule, the data window and the pass bar were
  written down before the results were read. An earlier time slice of the same data
  does not count as a holdout.
- **Fees are always charged.** Polymarket's taker fee is about `0.07 * p * (1 - p)` per
  share at price `p`. That is about 1.75 cents a share at 0.50, so a 50/50 coin flip
  bought at 0.50 loses money.
- **Days are the sample, not trades.** Trades on the same day move together, so the
  statistics are grouped by day. A day t-statistic below 2 means "not shown".
- **Fill grades.** Paper results depend on how a fill is assumed:
  - **A:** a real exchange fill (not used in these files).
  - **B:** the book walked after a realistic order delay.
  - **C:** a public trade print at least 3 s after the decision, plus 1 cent.
  - **D:** the book as the bot saw it at the decision.
  - **E:** a resting order "filled" whenever a trade printed at its price.

  - **F:** a Binance paper trade at an assumed price.

  A mixed grade such as `D/E` means the arms used different grades. D, E and F grades are optimistic, often by a lot. In `paper_bots*.csv`, `section` O
  marks the older bots (up to September) and P the newer ones (October and November).
  In the by-day file, `ledger_net_usd` is the bot's own result, and `net_usd` is the result after
  re-settling on official outcomes.
- **Verdicts.**
  - **PASS:** a sealed rule held on unseen days.
  - **FAIL:** enough data and the upper confidence bound below +2% per USD.
  - **LEAD:** positive but not sealed.
  - **NOT SHOWN:** everything else.

## What was learned

1. **The price already knows.** At every second of a 5-minute market, the share price
   is a good estimate of the chance of winning. Candle patterns, streaks, the time of
   day, wick shapes, buy/sell share, order-book imbalance, the 1-hour trend, BTC
   dominance, stablecoin flows, whale and wallet activity and funding all carry a
   little information. In every test that information was already in the price
   before a normal trader could act.
2. **Pattern tables do not survive.** Cells with 100% or 70% win rates in one month
   fall back to about their price in the next. With hundreds of cells, some always
   look perfect by chance. Across 240, 1,665 and 7,000+ cell tables, none stayed
   positive after fees.
3. **Resting limit orders are picked off.** Bids that fill tend to be on the side that
   is losing; bids that do not fill are the winners. This held at every price tested
   (0.50 down to 0.01) and every timing.
4. **Cheap sides are not underpriced.** Long shots bought at 0.40 down to 0.01 win
   about as often as their price, or slightly less. The apparent bias sits inside the
   bid-ask spread.
5. **Exiting early does not help.** Seventeen stop, take-profit and lock rules all did
   worse than holding to the end.
6. **Copying is too slow.** Wallets that made money in one month kept making money at
   their own prices in the next. Copying the same trades 2 to 15 seconds later lost.
7. **Speed is the only edge seen, and it is not reachable from a normal retail connection.** Rules that react
   to Binance moves earn on paper when the fill is within about 0.5 s. At 1 s the
   edge mostly disappears, and at 1.5 s and later it loses. Binance moves first and
   Polymarket follows about 300 ms later.
8. **Adapting does not help.** Switching rules by recent results, pausing after losses,
   sizing up on good days and choosing rules by the hour all failed once only
   information known at the time was used.
9. **Paper flatters.** The top of `paper_bots.csv` is almost all grade D/E. The 19
   bots at grade B lost about 2,900 USD together, and 12 of them lost. The positive ones are
   small or ran only days. Read the grade column before reading the net.
10. **One positive forecast.** The implied volatility from Polymarket's BTC price
    ladder forecast the realised Binance volatility over the next 4 hours better than
    a standard model, with about 15% lower error on the test window. A later forward
    check was smaller and not significant. It did not work over 24 hours. It
    forecasts volatility, not direction, and is not a trading rule.

## Honest limits

- About five months of data, mostly BTC and ETH. Markets change: the Polymarket
  settlement source and fee rules changed during this period.
- Many paper bots ran only a few days (see `days_traded`). "NOT SHOWN" means the data
  is too small to tell, not "proven useless".
- Untested here: non-crypto markets, market making with liquidity rewards, and
  co-located low-latency trading.

Nothing in this folder is financial advice.
