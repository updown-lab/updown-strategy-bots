"""Local order book for one token, fed by the CLOB market channel, with staleness accounting.
REST polling can lag by seconds under load. Here every update carries the
server timestamp and the local receive time; a decision must check `age_s()` and refuse a stale book."""
import time
from typing import Dict, List, Tuple


class LocalBook:
    def __init__(self, asset_id: str):
        self.asset_id = asset_id
        self.bids: Dict[float, float] = {}
        self.asks: Dict[float, float] = {}
        self.server_ts: float = 0.0        # last server timestamp (s)
        self.recv_t: float = 0.0           # local time of the last message that touched this book
        self.n_updates = 0
        self.hash = None

    def apply_snapshot(self, msg: dict, recv_t: float = None):
        self.bids = {float(x['price']): float(x['size']) for x in msg.get('bids', []) if float(x['size']) > 0}
        self.asks = {float(x['price']): float(x['size']) for x in msg.get('asks', []) if float(x['size']) > 0}
        self._stamp(msg, recv_t)

    def apply_price_change(self, change: dict, msg_ts, recv_t: float = None):
        p = float(change['price']); s = float(change['size']); side = change.get('side', '').upper()
        side_book = self.bids if side == 'BUY' else self.asks
        if s <= 0:
            side_book.pop(p, None)
        else:
            side_book[p] = s
        self._stamp({'timestamp': msg_ts, 'hash': change.get('hash')}, recv_t)

    def _stamp(self, msg, recv_t):
        ts = msg.get('timestamp')
        if ts is not None:
            ts = float(ts); self.server_ts = ts / 1000.0 if ts > 1e11 else ts
        self.recv_t = recv_t if recv_t is not None else time.time()
        self.hash = msg.get('hash', self.hash); self.n_updates += 1

    def best_bid(self):
        return max(self.bids) if self.bids else None

    def best_ask(self):
        return min(self.asks) if self.asks else None

    def mid(self):
        b, a = self.best_bid(), self.best_ask()
        return (a + b) / 2 if a is not None and b is not None else None

    def spread(self):
        b, a = self.best_bid(), self.best_ask()
        return a - b if a is not None and b is not None else None

    def asks_sorted(self) -> List[Tuple[float, float]]:
        return sorted(self.asks.items())

    def bids_sorted(self) -> List[Tuple[float, float]]:
        return sorted(self.bids.items(), reverse=True)

    def age_s(self, now: float = None) -> float:
        """seconds since the last message touched this book (local clock)."""
        now = now if now is not None else time.time()
        return now - self.recv_t if self.recv_t else float('inf')

    def server_lag_s(self, now: float = None) -> float:
        """local receive time minus server stamp of the last message: transport + clock lag."""
        return (self.recv_t - self.server_ts) if self.server_ts and self.recv_t else float('nan')

    def is_stale(self, max_age_s: float, now: float = None) -> bool:
        return self.age_s(now) > max_age_s or not self.asks

    def snapshot(self, depth: int = 5) -> dict:
        return dict(bb=self.best_bid(), ba=self.best_ask(), mid=self.mid(), bids5=self.bids_sorted()[:depth], asks5=self.asks_sorted()[:depth],
                    server_ts=self.server_ts, recv_t=self.recv_t, age_s=self.age_s(), n_updates=self.n_updates, hash=self.hash)
