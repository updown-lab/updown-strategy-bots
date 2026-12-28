"""Execution. Only a PaperExecutor exists. No order code exists.
The paper fill uses exactly fees.walk_asks on the local book at the decision, and records the book age so that every
paper fill carries its own staleness (a fill on a book older than cfg.book_max_age_s is never taken)."""
import time
from .fees import walk_asks


class PaperExecutor:
    name = 'paper'

    def __init__(self, cfg):
        self.cfg = cfg

    def buy(self, book, usd: float, min_size: float, now: float = None, coin: str = 'btc'):
        now = now or time.time()
        age = book.age_s(now)
        if book.is_stale(self.cfg.book_max_age_s, now):
            return None, dict(reason='stale_book', book_age_s=age)
        fill = walk_asks(book.asks_sorted(), usd, self.cfg.fee_rate(coin), self.cfg.max_px, min_size)
        if fill is None:
            return None, dict(reason='no_fill', book_age_s=age)
        return fill, dict(book_age_s=age, server_lag_s=book.server_lag_s(now), fill_t=time.time())
