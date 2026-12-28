# Mistakes that make a losing bot look profitable

Every mistake here happened in this project. Most numbers come from the files in this folder; those of point 3 come
from `tools/eth_reversal_test.py`.

1. **Buying a price that is already gone.** From 24 October to 2 November `average_price_futures` made +5,699 USD by filling each order at the
   price it had just seen. On the same ten days the same rule with a realistic delay and fill (`average_price_futures_realistic`) lost 545 USD.
   Read the book again after your real delay.

2. **Filling a resting order as soon as somebody trades at its price.** Others were in the queue before you. Worse, bids fill mostly when the market
   is moving against them, and the ones that never fill are often the winners. The `limit_bid_40` bots lost even with this generous assumption.

3. **Leaving out signals that have no price.** On ETH, the `big_move_reversal` rule won 56.8% of the 709 signals with a public trade right after the
   decision. Over all 976 signals it won 54.7%, and a gain of 300 USD shrank to 54. Whether somebody trades next is not known when you decide.
   Keep every signal and give it a careful price. (14 August to 3 October, 10 USD a trade, old fee: the second command in
   [`FEE_UPDATE.md`](FEE_UPDATE.md).)

4. **Using a trade at its own timestamp.** Public trades are stamped about 2 seconds late. A test that decides and buys in the same second is
   looking into the future. Use trades at least 3 seconds after the decision.

5. **Choosing the best cell of a large table.** With hundreds of cells, some win 70% by luck. Tables of 240, 1,665 and more than 7,000 cells
   were tried here, and no cell stayed positive on later days.

6. **Counting trades instead of days.** Trades on the same day move together, so 500 trades on 5 days are closer to 5 results than to 500.
   Compute the statistics from daily totals.

7. **One lucky long shot.** `average_price_speed_test` made +7,198 USD in two days. One purchase at 1 cent a share won about 985 USD, and the bot
   counted it in five of its delay versions: about 4,935 USD of the total comes from a single trade.
   Always look at the result without the best trades and without the best day.

8. **Trusting a perfect winning streak.** `daily_hit_98` won 158 of 158 trades and made 5 USD. It buys at about 0.99, so one loss costs about 10 USD.
   A long streak is normal at that price and proves nothing.

9. **Forgetting that the fee changes.** A test at yesterday's fee can be wrong in both directions. See [`FEE_UPDATE.md`](FEE_UPDATE.md).

10. **Testing again on days you have already seen.** A rule chosen because it did well in October will do well in October. Write the rule down
    first, then test it once on new days.

11. **Stopping early.** Seven of the ten best results in `paper_bots.csv` ran for ten days or less.

12. **Trusting the bot's own bookkeeping.** Restarts can lose or repeat a trade. `tools/check_trades.py` recomputes a ledger from public results.
