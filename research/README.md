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
| `delay_ladder_signals.csv` | `average_price_speed_test`: the same signals priced at seven delays, one row per signal and delay |
| `delay_replays.csv` | the two 8-day replays of the average price rules, one row per signal and delay |
| `FEE_UPDATE.md` | what the December 2026 fee cut changes, and a new test of the ETH rule on unseen days |
| `fee_recalculation.csv` | old paper trades at the old and the new fee, one row per bot, arm, coin and frame |
| `eth_unseen_test.csv` | the 914 signals of the ETH test |
| `EARLIER_STUDIES.md` | eleven older studies on Binance and Polymarket, summarised |
| `GUIDE.md` | basics, weaknesses, challenges and what a trader needs |
| `MISTAKES.md` | twelve mistakes that make a losing bot look profitable, with the numbers from this project |

Money figures are in USD. All of them are paper (simulated).

## How the tests were run

- **Rule first, data second.** The rule, the data window and the pass bar were
  written down before the results were read. An earlier time slice of the same data
  does not count as a holdout.
- **Fees are always charged.** These studies used the taker fee of that time, `0.07 * p * (1 - p)` per
  share at price `p`. That is about 1.75 cents a share at 0.50, so a 50/50 coin flip
  bought at 0.50 loses money. By December 2026 the rate had fallen to 0.05 for BTC 5m and 15m and 0.01 for other
  crypto markets. The other files keep the old fee; [`FEE_UPDATE.md`](FEE_UPDATE.md) shows the
  difference.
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

## Same signals at every delay

`delay_ladder_signals.csv` holds 782 signals from `average_price_speed_test` (1-2 November), each priced at
0 to 1,000 ms. "All fills" is what the bot reports. "Same signals" keeps only the signals that filled at every delay.

| delay | m10 all fills | m10 same 116 signals | m05 all fills | m05 same 174 signals |
|---:|---:|---:|---:|---:|
| 0 ms | 308, +9.8% | +2.6% | 352, +10.0% | +4.0% |
| 150 ms | 257, +5.8% | +1.7% | 310, +8.8% | +4.7% |
| 250 ms | 230, +9.8% | +2.3% | 278, +6.7% | +4.4% |
| 350 ms | 199, +10.0% | +2.5% | 259, +8.8% | +4.3% |
| 500 ms | 166, +7.4% | +2.7% | 222, +3.7% | +4.3% |
| 750 ms | 137, +5.5% | +3.0% | 195, +3.5% | +3.9% |
| 1,000 ms | 120, +0.8% | +1.1% | 181, +4.1% | +4.5% |

On the same signals the return hardly changes with delay, and the average fill price does not get worse. The drop in
"all fills" comes from the orders that stop filling. For m10, 189 of 308 signals were no longer fillable at 1,000 ms;
at 0 ms they made +15.2%, against +2.2% for those still fillable. The gap in win rate (64.0% against 59.7%) is within
noise, and so is every return here. The same-signals group is itself selected, because the price stayed inside the
limit, so this does not show that delay is harmless.

Notes: level D fills, less than two days. The last hours of 2 November are left out because the local order book
lagged, so counts differ slightly from `paper_bots.csv`. Signals are in random order, and market time and side are
left out on purpose. `m05last` is dominated by one 1-cent long shot (+989 USD), so its totals mean nothing.
Two signals have no recorded result.

## Two 8-day replays

`delay_replays.csv` holds the two longer replays, 3,012 signals in 13,260 rows. The recorded order book was read again at
each delay after the decision, and a 10 USD buy was walked up to the same limit: the decision price plus 3 cents. The decision price is the best ask for
spot, and the average paper fill price for futures.

- **spot:** all m10 decisions of `average_price_spot` over 8 days in late October (1,408 signals).
- **futures:** the m10 signals that `average_price_futures` filled on paper, 26 October to 2 November (1,604 signals).

"Same signals" keeps only the signals that filled at every delay. t is the day t-statistic over 8 days.

| replay | delay | all fills | t | same signals | t |
|---|---:|---:|---:|---:|---:|
| spot | 300 ms | 1,210, +13.4% | 2.42 | 855, -5.6% | -1.16 |
| spot | 500 ms | 1,138, +8.8% | 1.48 | 855, -6.5% | -1.36 |
| spot | 700 ms | 1,100, +5.8% | 0.95 | 855, -5.9% | -1.23 |
| spot | 1,000 ms | 1,033, +1.8% | 0.30 | 855, -5.4% | -1.14 |
| spot | 1,500 ms | 951, -3.1% | -0.60 | 855, -5.4% | -1.09 |
| spot | 2,000 ms | 928, -6.3% | -1.23 | 855, -5.4% | -1.10 |
| futures | 500 ms | 1,184, +9.1% | 2.10 | 986, +7.6% | 1.52 |
| futures | 700 ms | 1,088, +6.8% | 1.39 | 986, +7.4% | 1.46 |
| futures | 1,000 ms | 1,003, +5.6% | 1.16 | 986, +6.1% | 1.24 |

This agrees with the short test above. On the same signals the return changes little with delay, and most of the fall in
"all fills" comes from orders that stop filling. In the spot replay, the 332 signals that filled at 300 ms but not at
2,000 ms made +66.6% at 300 ms.

The sign of the "same signals" column depends on the cutoff, so do not read it as a result. If the spot replay is cut at
1,000 ms, 999 signals fill at all four delays and make +6.0%, +5.2%, +5.4% and +2.7%. Cut at 2,000 ms, the 855 that are left
make about -5.5%. Both are within noise.

What this does not show:
- **No profit.** The futures replay had a rule fixed in advance, with 5 shares and a different limit at each delay. It
  failed: +108 USD at 0.5 s with t 1.80, where 2.0 was needed. The table above uses one common limit and was computed
  later, so it is descriptive.
- **Real fills.** A replay assumes the size shown in the book could be taken. The signals that vanish first are the ones a
  real order is most likely to miss.
- **Independent evidence.** The two replays share six days and the same market moves.
- "Same signals" is a selected group, because the price had to stay inside the limit.

`day_code` groups the signals of one day; the codes are not in date order. Market time and side are left out on purpose.

## Honest limits

- About five months of data, mostly BTC and ETH. Markets change: the Polymarket
  settlement source and fee rules changed during this period.
- Many paper bots ran only a few days (see `days_traded`). "NOT SHOWN" means the data
  is too small to tell, not "proven useless".
- Untested here: non-crypto markets, market making with liquidity rewards, and
  co-located low-latency trading.

Nothing in this folder is financial advice.
