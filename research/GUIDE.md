# Notes for traders on Polymarket crypto Up/Down markets

What I learned from about 100 tests, 162 paper bots and a small real-money trial.

## 1. Real money results

A small real-money trial ran for part of this work. It lost a few percent of the money staked. Details are left out on
purpose: trades on Polymarket are public, so exact numbers could point to a wallet.

Lesson: **paper results were usually better than real ones.** Expect your real result
to be worse than your backtest, not equal to it.

## 2. The basics

- **What you buy.** Each market asks "will the price be higher at the end of this 5,
  15, 60 or 240 minutes than at the start?" You buy an Up or Down share between 0.01
  and 0.99 USD. It pays 1 USD if right and 0 if wrong.
- **The price is a probability.** Paying 0.60 means the market gives your side a 60%
  chance. You only profit if you are right more often than the price says, by more
  than the fee.
- **Fees.** The taker fee is `rate * p * (1 - p)` per share. On 28 December 2026 the rate was 0.05
  for BTC 5m and 15m (1.25 cents at 0.50) and 0.01 for other crypto markets (0.25 cents).
  The results here used the earlier rate, 0.07. Fees change, so
  [check the current ones](https://docs.polymarket.com/trading/fees).
- **Settlement.** In this period the 5-minute markets settled on a Chainlink 60-second
  average, not on the Binance price you see. Other frames can use other sources. The rule has changed more than once, so read each
  market's description.
- **Order types.** A taker buys now at the ask and pays the fee. A maker (resting
  limit order) waits for someone to sell to it.
- **Data.** Gamma lists the markets, the CLOB gives order books, and the data-api
  gives trades. Binance gives the underlying price. All of it is public and free.

## 3. Weaknesses of this work

- **Short history:** about five months, mostly BTC and ETH, and a period with two
  settlement-rule changes.
- **Small real sample:** far too few real trades to prove or disprove a small edge.
- **Paper fill models.** Many paper bots assumed fills that would not happen in reality
  (grades D and E). The grade column shows which.
- **Early reads.** Some sealed tests were read before their planned date. Those reads
  are marked "early".
- **Short runs.** Many paper bots ran only days. "NOT SHOWN" means "too little data",
  not "proven useless".
- **Lost data.** Trade-print timestamps arrive about 2 s late, and some data was
  recorded only for part of the period.
- **Single researcher.** No outside replication yet.

## 4. Challenges

1. **Efficient prices.** In every test, the price already held the information from
   candles, order books, flows and wallets.
2. **Speed.** Binance moves first. Polymarket's book follows about 300 ms later, and
   fast traders take stale prices within that time. From a home or ordinary server
   connection (about 0.2 to 1 s), you arrive after them.
3. **Adverse selection.** Resting orders fill mostly when they are about to lose.
4. **Fees and spread.** About 2 to 3 cents a share for a taker. Most small edges are
   smaller than this.
5. **Overfitting.** With hundreds of rules and cells, some always look perfect on past
   data. Only a rule fixed in advance and tested on unseen days counts.
6. **Changing rules.** Fees, settlement sources and APIs changed during the study. One
   API version was retired without notice, and one public price stream was closed.
7. **Psychology.** Short winning streaks are normal for losing rules. Stopping or
   scaling up on a streak does not help.

## 5. What a trader needs

**Knowledge**
- Probability and expected value. You need to know the break-even win rate at each
  price after fees.
- Basic statistics: holdout testing, confidence intervals grouped by day, and a
  correction for trying many rules.
- How the order book works: taker versus maker, queue position, adverse selection.

**Tools**
- Python, and a recorder for the order book and trades, so you test on what you could
  actually have bought.
- A paper bot that fills like reality: walk the book after your real order delay,
  never fill at a price that was gone.
- A ledger checked against official settlement, with fees included.

**Discipline**
- Write the rule, the data window and the pass bar before looking at results.
- Keep a registry of every test you run, including the failures (`trials.csv`).
- Paper-trade first, then trade real money in very small sizes, and compare the two
  trade by trade.
- Set a loss limit for the whole account and keep to it.

**Capital and expectations**
- Only use money you can lose. There is no proven edge here, so the expected result is
  a small loss from fees.
- Any edge is likely to be small and may not last.

## 6. Where an edge could still be

These were not tested, or only partly:

- Market making with Polymarket liquidity rewards on non-crypto markets.
- Low-latency trading from a server close to both exchanges.
- Volatility rather than direction: the 4-hour forecast from the price ladder was the
  one positive result.

Nothing here is financial advice. Check that using Polymarket is legal where you live.
