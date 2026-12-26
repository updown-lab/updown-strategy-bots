"""Event-driven feeds: Polymarket CLOB market channel (book snapshots + price changes) and Binance trade streams.
No polling. Every message stamps the local receive time; health is 'seconds since last message'."""
import asyncio, json, time, logging, collections
from typing import Dict, Iterable
import websockets
from .book import LocalBook

log = logging.getLogger('feeds')


class PolymarketMarketFeed:
    """Subscribes to asset ids on the public market channel and maintains one LocalBook per asset id.
    Public, read-only, no authentication, no orders."""

    def __init__(self, url: str):
        self.url = url
        self.books: Dict[str, LocalBook] = {}
        self.wanted = set()
        self.last_msg_t = 0.0
        self.n_msgs = 0
        self.connected = False
        self._resub = asyncio.Event()

    def subscribe(self, asset_ids: Iterable[str]):
        new = set(asset_ids) - self.wanted
        if new:
            self.wanted |= new
            for a in new:
                self.books.setdefault(a, LocalBook(a))
            self._resub.set()

    def unsubscribe(self, asset_ids: Iterable[str]):
        """forget ended markets; the shorter list is used at the next reconnect"""
        for a in asset_ids:
            self.wanted.discard(a); self.books.pop(a, None)

    def age_s(self) -> float:
        return time.time() - self.last_msg_t if self.last_msg_t else float('inf')

    async def run(self):
        while True:
            try:
                async with websockets.connect(self.url, open_timeout=15, ping_interval=10, ping_timeout=10, max_size=2 ** 24) as ws:
                    self.connected = True
                    if self.wanted:
                        await ws.send(json.dumps({'assets_ids': sorted(self.wanted), 'type': 'market'}))
                    self._resub.clear()
                    while True:
                        recv = asyncio.create_task(ws.recv()); sub = asyncio.create_task(self._resub.wait())
                        done, pending = await asyncio.wait({recv, sub}, return_when=asyncio.FIRST_COMPLETED)
                        for p in pending:
                            p.cancel()
                        if sub in done:
                            # the channel has no incremental subscribe: reconnect with the full list
                            self._resub.clear(); recv.cancel(); break
                        msg = recv.result(); now = time.time(); self.last_msg_t = now; self.n_msgs += 1
                        self._handle(msg, now)
            except Exception as e:
                self.connected = False
                log.warning('PM feed reconnect after %r', e); await asyncio.sleep(1.0)

    def _handle(self, raw, now):
        try:
            data = json.loads(raw)
        except Exception:
            return
        items = data if isinstance(data, list) else [data]
        for m in items:
            if not isinstance(m, dict):
                continue
            et = m.get('event_type') or ('book' if 'bids' in m else None)
            if et == 'book' or ('bids' in m and 'asks' in m):
                b = self.books.get(m.get('asset_id'))
                if b is not None:
                    b.apply_snapshot(m, now)
            elif et == 'price_change' or 'price_changes' in m:
                for ch in m.get('price_changes', []):
                    b = self.books.get(ch.get('asset_id'))
                    if b is not None:
                        b.apply_price_change(ch, m.get('timestamp'), now)
            # tick_size_change / last_trade_price are ignored


class BinanceTradeFeed:
    """Spot trade stream per symbol; keeps the last price and its exchange time. Optional perp aggTrade stream."""

    def __init__(self, url: str, symbols: Iterable[str], perp_url: str = None):
        self.url = url; self.symbols = [s.lower() for s in symbols]; self.perp_url = perp_url
        self.last: Dict[str, tuple] = {}          # symbol -> (price, exchange_ms, recv_t)
        self.perp_last: Dict[str, tuple] = {}
        self.last_msg_t = 0.0; self.n_msgs = 0
        self.hist = {}   # symbol -> deque of (recv_t, price, quote_qty, taker_is_buyer) for the last 120 s (reversal watcher)

    def age_s(self) -> float:
        return time.time() - self.last_msg_t if self.last_msg_t else float('inf')

    def price(self, symbol: str):
        return self.last.get(symbol.lower())

    async def run(self):
        base = self.url.replace('/ws', '/stream?streams=')   # combined stream URL (the /ws/a/b form went stale on btc)
        tasks = [self._run_one(base + '/'.join(s + '@trade' for s in self.symbols), self.last)]
        if self.perp_url:
            tasks.append(self._run_one(self.perp_url.replace('/ws', '/stream?streams=') + '/'.join(s + '@aggTrade' for s in self.symbols), self.perp_last))
        await asyncio.gather(*tasks)

    async def _run_one(self, url, store):
        while True:
            try:
                async with websockets.connect(url, open_timeout=15, ping_interval=20, ping_timeout=20) as ws:
                    while True:
                        raw = await ws.recv(); now = time.time(); self.last_msg_t = now; self.n_msgs += 1
                        m = json.loads(raw)
                        if 'data' in m:
                            m = m['data']
                        if 'p' in m and 's' in m:
                            store[m['s'].lower()] = (float(m['p']), int(m.get('T') or m.get('E')), now)
                            if store is self.last:
                                h = self.hist.setdefault(m['s'].lower(), collections.deque())
                                h.append((now, float(m['p']), float(m['p']) * float(m.get('q') or 0), not m.get('m')))
                                while h and h[0][0] < now - 120:
                                    h.popleft()
            except Exception as e:
                log.warning('Binance feed %s reconnect after %r', url[-40:], e); await asyncio.sleep(2.0)


    def window(self, symbol: str, secs: float, now: float = None):
        """(price secs ago, taker-buy quote share over the last secs) from the trade history; None if not enough history."""
        h = self.hist.get(symbol.lower())
        if not h:
            return None, None
        now = now or time.time(); old = None; q = b = 0.0
        for t, p, qq, buy in h:
            if t <= now - secs:
                old = p
            else:
                q += qq; b += qq if buy else 0.0
        return old, (b / q if q > 0 else None)
