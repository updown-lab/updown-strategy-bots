# Earlier studies (September 2026)

Eleven studies done before most of the paper bots. Each one asked where a small trader could earn after costs. In
short: no simple rule paid on Binance, and on Polymarket the few exceptions were small, uncertain, or depended on size
and speed.

These are short summaries of older reports. The numbers come from those reports and were not computed again for this
page. The raw data is not included.

**Words used.** 1 bp is 0.01%. "Passed" means still significant after correcting for the number of tests. Ranges in
square brackets are 95% confidence intervals. "New data" is a later period kept aside until the end.

**Costs.** Unless noted, the Binance studies assume 10 bp for buying and selling again. The coin ranking study uses
14 bp. The funding study uses 30 bp, because it trades spot and futures together. The quoting study uses maker fees.

## Binance

| Question | Data | Result |
|---|---|---|
| Does ranking coins against each other pay (momentum, reversal, low sensitivity to BTC and others)? | 12 months to August 2026, 18 signals, 72 tests, the 100 most traded of the coins downloaded | None passed. The best one, coins with low sensitivity to BTC against coins with high, was positive in both periods but not significant. It lost 24% on its worst day, and on the more liquid coins alone it lost in the second period |
| Can positioning data show who is about to lose (long/short ratio, open positions, funding)? | 15 coins, March 2025 to August 2026, 36 tests | None passed. After one hour of extreme one-sided buying or selling, price came back by 1.8 bp, or about 4 bp in volatile hours. The cost is 10 bp |
| Does price come back after a burst of buying or selling? | 10 coins, 45 days, 34,260 bursts | No. One hour later 99% of the move was still there [89%, 109%] |
| Is direction different from a coin flip at 5 min, 15 min, 1 h and 4 h? | 15 coins, 549 days | Volatility is predictable. No direction rule paid the Binance cost: at 5 min to 1 h an edge that large would have been seen, at 4 h the data was too small to say. One small effect did repeat, see below |
| Does knowing the market state help (calm, trending, volatile and others)? | 9 kinds of state, 130 combinations | No reliable profit after costs: 5 of 130 were positive, none significant. By the time the quickest detector noticed a change, price had moved 18 bp (median). None of 10 rules that traded after the signal made money |
| Can a small trader earn by quoting both sides? | 46 hours, spot and futures | Almost never. Even at the front of the queue, BTC and ETH fills lost before fees, and only two coins with a large price step were not negative after the fee. From the back of the queue, BTC, ETH and SOL fills lost about 1.0 to 1.8 bp before fees |
| Does collecting funding pay? | 15 of the 20 most traded coins, 90 days to mid-September 2026 | About 4.4% a year before costs, 2.8% after trading costs and 1.8% on the capital used, no better than a risk-free rate. Five coins in a price squeeze were left out of that average. Four of them had negative funding, one at a rate of about -170% a year |

**The effect that repeated.** After a large move (the top fifth), BTC and ETH reversed in about 53 to 55% of the next
5 or 15 minute windows, also in the new data. On Binance the size of that reversal is far below the cost. On an Up/Down
market it would beat the fee only if the price were still 0.50, which needs 51.75%. This study did not check the price.
The `big_move_reversal` bots try a rule of this kind, and `paper_bots.csv` does not show a proven profit for them.

## Polymarket crypto markets

| Question | Data | Result |
|---|---|---|
| Do resting orders earn on average? | 606,827 trades, 32 hours spread over 16 days | About zero after the maker rebate: +0.47 cents a share [-0.20, +1.13]. Traders who take the offered price lose about the fee. At the front of the queue the estimate is +1.0 cent, with 100 shares ahead about +0.1, and further back it is too uncertain to tell from zero |
| Is there an exception? | Same data, 5 and 15 minute markets | Resting orders that buy at 0.99 or sell at 0.01 earned about 0.6 to 0.7 cents a share. One reversal costs 99 cents, and 32 hours is too short to measure that risk |
| Who wins? | 533 wallets from the public leaderboards, 30 days | Together they gained about 2.0 million USD from trading and paid about 5.0 million in fees. Rebates and rewards brought them back to roughly zero. That is a total: 300 of the 533 were still positive, and 123 were positive in almost every week. Much of the income came from rebates that grow with volume, which a small account does not get |
| Are the "above", "range" and "hit" markets consistent with each other? | One snapshot, about 1,400 comparisons | Two tiny gaps were left after fees, worth about 2 USD in total. The volatility implied by prices was mostly within 2 to 10% of the options market for BTC and ETH. Longer "dip to" contracts looked a few cents cheap against an options model, which may be the model's error |
| Can a volatility forecast make money there? | 43 days between April and September, 533 contracts | No. The net result was zero, and clearly negative once a few of the best days are taken out. The forecast added a little information, but it disappeared once its slow average bias was removed |

## What is worth remembering

1. **The cost decides.** On Binance, the short-term effects that repeated in new data were at least 2.5 times smaller
   than the cost.
2. **Queue position matters for resting orders.** A test that assumes you are first in the queue shows a result that a
   normal account does not get.
3. **Check a leaderboard after fees.** It shows profit before fees, and 24 of the wallets with a trading gain had a net
   loss.
4. **Compare with random labels.** Give the same rule randomly shifted market states. If the real states do not produce
   more winners than the random ones, they add nothing. Here they did not.
5. **Direction and volatility are different questions.** Volatility can be forecast to a degree. An Up/Down market that
   starts at 50/50 pays for direction only.

## Limits

- The coin ranking study covers coins whose names start with a digit or with A to K, plus BTC, ETH and BNB, because the
  download was stopped early.
- The order book studies cover hours or days, not months.
- The leaderboard study looks at wallets that were already listed, so it says nothing about the average trader.
- The market consistency check is one moment in time. `tools/price_ladder_collector.py` repeats a simpler version every hour.

Data: public Binance archive, public Polymarket data, and the Polymarket Orderbook Archive by pendulumflow
(archive.pendulumflow.com, CC BY 4.0), including its mirror of PMXT data (archive.pmxt.dev). The archive's data is not
redistributed here.
