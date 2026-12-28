"""market_book.py - shared by cross_frame_pair.py and big_move_reversal_eth_bid.py (paper only, no orders).
Local Polymarket book (bids and asks) built from Polymarket's market channel for a set of tokens, and a strict fill model for
virtual post-only bids:
  REJECTED at posting if the bid price >= best ask (post-only would cross);
  FILLED (all shares) when, between posting and cancel, (i) the best ask of the token comes down to <= the bid price
  (in the real book an ask can rest at our price only after every real bid there is gone, so it would meet us), or
  (ii) a print on the token is below our price, or (iii) prints at our price add up to >= the size resting ahead of us
  at posting + our shares. Cancels ahead of us are ignored (conservative)."""
import json, time, threading
import websocket
PM_WS = 'wss://ws-subscriptions-clob.polymarket.com/ws/market'
LOCK = threading.Lock()


class Order:
    def __init__(self, tag, token, px, n, t_cancel):
        self.tag = tag; self.token = token; self.px = px; self.n = n; self.t_cancel = t_cancel
        self.t_post = time.time(); self.queue = 0.0; self.vol = 0.0; self.state = 'LIVE'; self.how = None; self.t_fill = None

    def fill(self, how, now):
        if self.state == 'LIVE' and now <= self.t_cancel:
            self.state = 'FILLED'; self.how = how; self.t_fill = now


class Books:
    """one websocket for a set of tokens; book[token] = {'b': {px: sz}, 'a': {px: sz}} once snapshotted"""
    def __init__(self, tokens):
        self.tokens = list(tokens); self.book = {t: None for t in self.tokens}; self.orders = []
        self.connected = False; self.stop = False; self.ws = None; self.n = 0; self.drops = 0; self.last = 0.0

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
        return self

    def ready(self, toks=None):
        return self.connected and all(self.book.get(t) is not None for t in (toks or self.tokens))

    def best(self, t):
        with LOCK:
            b = self.book.get(t)
            if not b:
                return None, None, None, None
            bids = [(p, s) for p, s in b['b'].items() if s > 0]; asks = [(p, s) for p, s in b['a'].items() if s > 0]
            bb = max(bids) if bids else (None, None); ba = min(asks) if asks else (None, None)
            return bb[0], bb[1], ba[0], ba[1]

    def asks(self, t):
        with LOCK:
            b = self.book.get(t)
            return sorted((p, s) for p, s in b['a'].items() if s > 0) if b else []

    def bid_size(self, t, px):
        with LOCK:
            b = self.book.get(t)
            return sum(s for p, s in b['b'].items() if abs(p - px) < 1e-9) if b else 0.0

    def post(self, tag, token, px, n, t_cancel):
        """virtual post-only bid; returns the Order (state REJECTED or LIVE)"""
        o = Order(tag, token, px, n, t_cancel)
        bb, _, ba, _ = self.best(token)
        if px is None or (ba is not None and px >= ba - 1e-9):
            o.state = 'REJECTED'
        else:
            o.queue = self.bid_size(token, px)
            with LOCK:
                self.orders.append(o)
        return o

    def _check_cross(self, t, now):
        b = self.book.get(t)
        if not b:
            return
        asks = [p for p, s in b['a'].items() if s > 0]
        if not asks:
            return
        ba = min(asks)
        bids = [p for p, s in b['b'].items() if s > 0]
        if bids and max(bids) >= ba - 1e-9:
            return                      # crossed/locked local book = a feed state between two messages: wait for the next one
        for o in self.orders:
            if o.token == t and o.state == 'LIVE' and ba <= o.px + 1e-9:
                o.fill('cross@%.3f' % ba, now)

    def _print(self, t, px, sz, now):
        for o in self.orders:
            if o.token != t or o.state != 'LIVE':
                continue
            if px < o.px - 1e-9:
                o.fill('through@%.3f' % px, now)
            elif abs(px - o.px) < 1e-9:
                o.vol += sz
                if o.vol >= o.queue + o.n - 1e-9:
                    o.fill('queue', now)

    def run(self):
        def on_open(ws):
            ws.send(json.dumps({'assets_ids': self.tokens, 'type': 'market'}))
            self.connected = True

        def on_down(ws, *a):
            if self.connected and not self.stop:
                self.drops += 1
            self.connected = False
            with LOCK:
                self.book = {t: None for t in self.tokens}

        def on_message(ws, msg):
            now = time.time()
            try:
                m = json.loads(msg)
            except Exception:
                return
            for it in (m if isinstance(m, list) else [m]):
                if not isinstance(it, dict):
                    continue
                et = it.get('event_type')
                with LOCK:
                    if et == 'book':
                        t = it.get('asset_id')
                        if t not in self.book:
                            continue
                        self.book[t] = {'b': {float(x['price']): float(x['size']) for x in (it.get('bids') or it.get('buys') or [])},
                                        'a': {float(x['price']): float(x['size']) for x in (it.get('asks') or it.get('sells') or [])}}
                        self._check_cross(t, now)
                    elif et == 'price_change':
                        chs = it.get('price_changes')
                        if chs is None:
                            chs = [dict(x, asset_id=it.get('asset_id')) for x in (it.get('changes') or [])]
                        touched = set()
                        for x in chs:
                            t = x.get('asset_id'); b = self.book.get(t)
                            if b is None:
                                continue
                            try:
                                p = float(x['price']); s = float(x['size'])
                            except Exception:
                                continue
                            side = 'a' if (x.get('side') or '').upper() == 'SELL' else 'b'
                            if s > 0:
                                b[side][p] = s
                            else:
                                b[side].pop(p, None)
                            touched.add(t)
                        for t in touched:
                            self._check_cross(t, now)
                    elif et == 'last_trade_price':
                        t = it.get('asset_id')
                        if t in self.book:
                            try:
                                self._print(t, float(it['price']), float(it['size']), now)
                            except Exception:
                                pass
                    else:
                        continue
                self.n += 1; self.last = now

        while not self.stop:
            try:
                self.ws = websocket.WebSocketApp(PM_WS, on_open=on_open, on_message=on_message, on_close=on_down, on_error=on_down)
                self.ws.run_forever(ping_interval=10, ping_timeout=8)
            except Exception:
                pass
            on_down(None)
            if not self.stop:
                time.sleep(1)

    def close(self):
        self.stop = True
        try:
            self.ws.close()
        except Exception:
            pass
