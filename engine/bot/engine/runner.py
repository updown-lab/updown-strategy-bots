"""The engine: schedules one decision per coin per 5m market at T-120 s, builds the Context from live feeds, asks each
strategy plug-in, fills on the fresh local book with the shared fee model (paper), writes the ledger, settles on gamma.
Latency is measured on every decision: scheduled time -> context ready -> fill -> ledger write, plus book age and lag."""
import asyncio, math, time, logging
from .book import LocalBook
from .execution import PaperExecutor
from .ledger import Ledger
from .risk import Risk
from .health import Heartbeat
from .markets import Gamma
from .sigma import BinanceRef
from .fees import walk_asks
from ..strategies.base import Context, Decision

log = logging.getLogger('engine')


class Engine:
    def __init__(self, cfg, strategies, pm_feed, bn_feed, executor=None, gamma=None, ref=None, ledger=None):
        self.cfg = cfg; self.strategies = strategies; self.pm = pm_feed; self.bn = bn_feed
        self.exe = executor or PaperExecutor(cfg); self.gamma = gamma or Gamma(cfg.gamma); self.ref = ref or BinanceRef(cfg.binance_rest, cfg.sigma_days)
        self.ledger = ledger or Ledger(cfg.ledger_path); self.risk = Risk(cfg, self.ledger); self.hb = Heartbeat(cfg.heartbeat_path)
        self.markets = {}      # (coin, T) -> info
        self.streamed = {}     # (coin, T) -> tokens on the market feed (dropped long after the end)
        self.winners = {}      # (coin, T) -> 'Up'/'Down'
        self.opens = {}        # (coin, T) -> Binance open of the slot starting at T (prefetched in a thread)
        self.winner_src = {}   # (coin, T) -> 'gamma' | 'book_proxy'
        self._settling = False
        self.proxy_cache = {}  # (coin, T) -> proxy winner captured within 90 s after the market's end (at T-120 the ended book is empty)

    # ---------- market preparation ----------
    async def prepare(self, coin, T):
        info = await asyncio.to_thread(self.gamma.market, coin, T)
        if info:
            self.markets[(coin, T)] = info; self.pm.subscribe(info['tokens'].values()); self.streamed[(coin, T)] = list(info['tokens'].values())
        for i in range(4):                                                   # keeps sigma warm, off the event loop
            try:
                await asyncio.to_thread(self.ref.sigma, self.cfg.symbols[coin]); break
            except Exception as e:
                log.warning('sigma %s retry %d: %s', coin, i, type(e).__name__); await asyncio.sleep(3)
        return info

    async def prefetch_open(self, coin, T):
        """open of the 1m bar at the slot start T, fetched in a thread a few seconds after T (klines REST)."""
        for i in range(5):
            try:
                o = await asyncio.to_thread(self.ref.open_at, self.cfg.symbols[coin], T)
            except Exception as e:
                log.warning('open %s retry %d: %s', coin, i, type(e).__name__); o = None
            if o:
                self.opens[(coin, T)] = o; return o
            await asyncio.sleep(2)
        return None

    def book_proxy(self, coin, T):
        """market-implied result of an ENDED market from its own fresh book: a side with best bid >= 0.97 (two_candle_reversal's PROXY rule)."""
        info = self.markets.get((coin, T))
        if not info or time.time() < T + self.cfg.tf:
            return None
        ub = self.pm.books.get(info['tokens']['Up']); db = self.pm.books.get(info['tokens']['Down'])
        if ub is None or db is None or not ub.bids or not db.bids:
            return None            # an ended market's book stops updating: use its last state, not a freshness test
        up = (ub.best_bid() or 0) >= 0.97 or (db.best_ask() or 1) <= 0.03
        dn = (db.best_bid() or 0) >= 0.97 or (ub.best_ask() or 1) <= 0.03
        return 'Up' if up and not dn else 'Down' if dn and not up else None

    async def official(self, coin, T, allow_proxy=True):
        if (coin, T) in self.winners:
            return self.winners[(coin, T)]
        w = await asyncio.to_thread(self.gamma.winner, coin, T)
        if w:
            self.winners[(coin, T)] = w; self.winner_src[(coin, T)] = 'gamma'; return w
        if allow_proxy and (coin, T) in self.proxy_cache:
            self.winner_src[(coin, T)] = 'book_proxy'; return self.proxy_cache[(coin, T)]
        if allow_proxy:
            w = self.book_proxy(coin, T)
            if w:
                self.winner_src[(coin, T)] = 'book_proxy'; return w   # not cached: the official result replaces it later and PROXY_CHECK compares
        return None

    # ---------- one decision ----------
    def build_context(self, coin, T, now, j2):
        sym = self.cfg.symbols[coin]
        px = self.bn.price(sym)
        if not px or now - px[2] > self.cfg.binance_max_age_s:
            return None, 'stale_binance'
        last = px[0]
        open_ = self.opens.get((coin, T - self.cfg.tf))
        if not open_:
            return None, 'no_open'
        sigma = self.ref.sig.get(sym)
        z = (math.log(last / open_) / sigma) if (open_ and sigma) else None
        j1 = ('Up' if last >= open_ else 'Down') if open_ else None
        info = self.markets.get((coin, T))
        if not info:
            return None, 'no_market'
        ub = self.pm.books.get(info['tokens']['Up']); db = self.pm.books.get(info['tokens']['Down'])
        if ub is None or db is None:
            return None, 'no_book'
        ctx = Context(coin=coin, T=T, now=now, j2=j2, j1_prov=j1, z=z, sigma=sigma, up_book=ub.snapshot(), dn_book=db.snapshot(), hour_utc=int((T % 86400) // 3600), weekday=int(((T // 86400) + 3) % 7),
                      extra=dict(binance_last=last, binance_open=open_, binance_age_s=now - px[2], logret=math.log(last / open_) if open_ else None))
        return ctx, None

    async def decide(self, coin, T):
        t_sched = T - self.cfg.decision_offset; now = time.time()
        j2 = await self.official(coin, T - 2 * self.cfg.tf)
        t_ctx = time.time()
        ctx, err = self.build_context(coin, T, t_ctx, j2)
        info = self.markets.get((coin, T)) or {}
        base = dict(coin=coin, T=T, cid=info.get('cid'), slug=info.get('slug'), t_sched=t_sched, lat_from_sched=t_ctx - t_sched, lat_from_T=t_ctx - T)
        if t_ctx - t_sched > self.cfg.decision_window:
            err = 'late'
        for st in self.strategies:
            ikey = '%s|%s|%s' % (st.name, coin, info.get('cid') or T)
            if ikey in self.ledger.decided:
                continue
            row = dict(ev='DECISION', ikey=ikey, strategy=st.name, **base)
            if err:
                self.ledger.write(dict(row, action='SKIP', reason=err)); self.hb.bump('skip_' + err); continue
            risk = self.risk.check(t_ctx)
            d: Decision = st.decide(ctx)
            row.update(pat2=d.tags.get('pat2'), z=ctx.z, sigma=ctx.sigma, j2=j2, j2_src=self.winner_src.get((coin, T - 2 * self.cfg.tf)), j1_prov=ctx.j1_prov, book_up=ctx.up_book, book_dn=ctx.dn_book, binance=ctx.extra, tags=d.tags)
            if d.side is None:
                self.ledger.write(dict(row, action='NOTRADE', reason=d.reason)); self.hb.bump('notrade'); continue
            if risk:
                self.ledger.write(dict(row, action='SKIP', reason=risk, side=d.side)); self.hb.bump('skip_' + risk); continue
            book = self.pm.books[info['tokens'][d.side]]
            t_fill0 = time.time()
            fill, meta = self.exe.buy(book, d.stake_usd or self.cfg.stake_usd, info.get('min_size', 5.0), t_fill0, coin)
            if fill is None:
                self.ledger.write(dict(row, action='SKIP', reason=meta['reason'], side=d.side, book_age_s=meta.get('book_age_s'))); self.hb.bump('skip_' + meta['reason']); continue
            self.ledger.write(dict(row, action='TRADE', side=d.side, token=info['tokens'][d.side], vwap=fill.vwap, shares=fill.shares, notional=fill.notional, fee=fill.fee, partial=fill.partial,
                                   book_age_s=meta['book_age_s'], server_lag_s=meta['server_lag_s'], latency=dict(sched_to_ctx=t_ctx - t_sched, ctx_to_fill=time.time() - t_ctx, decision_to_fill=time.time() - t_fill0)))
            self.hb.bump('trade')

    async def check_flip(self, coin, T):
        """At T: record whether the provisional running-candle direction used at T-120 survived (CHECK row)."""
        sym = self.cfg.symbols[coin]; px = self.bn.price(sym)
        for st in self.strategies:
            ikey = '%s|%s|%s' % (st.name, coin, (self.markets.get((coin, T)) or {}).get('cid') or T)
            r = self.ledger.open.get(ikey)
            if r and px and r.get('binance', {}).get('binance_open'):
                final = 'Up' if px[0] >= r['binance']['binance_open'] else 'Down'
                self.ledger.write(dict(ev='CHECK', ikey=ikey, coin=coin, T=T, j1_prov=r.get('j1_prov'), j1_final_binance=final, flipped=final != r.get('j1_prov')))

    def rest_proxy(self, coin, T):
        """same 0.97 rule on the public REST book of an ended market (two_candle_reversal polled /books for 90 s after the end)."""
        import requests
        info = self.markets.get((coin, T))
        if not info:
            return None
        bb = {}
        for side, tok in info['tokens'].items():
            try:
                r = requests.get('https://clob.polymarket.com/book', params={'token_id': tok}, timeout=5).json()
                bids = [float(x['price']) for x in r.get('bids', [])]; asks = [float(x['price']) for x in r.get('asks', [])]
                bb[side] = (max(bids) if bids else 0.0, min(asks) if asks else 1.0)
            except Exception:
                return None
        if 'Up' not in bb or 'Down' not in bb:
            return None
        up = bb['Up'][0] >= 0.97 or bb['Down'][1] <= 0.03; dn = bb['Down'][0] >= 0.97 or bb['Up'][1] <= 0.03
        return 'Up' if up and not dn else 'Down' if dn and not up else None

    async def capture_proxy(self, coin, T):
        """poll from the market's end to end + 90 s; keep the first clear result (WS book first, REST book as fallback)."""
        end = T + self.cfg.tf; src = None
        while time.time() < end + 90 and (coin, T) not in self.proxy_cache:
            p = self.book_proxy(coin, T); src = 'ws'
            if not p:
                p = await asyncio.to_thread(self.rest_proxy, coin, T); src = 'rest'
            if p:
                self.proxy_cache[(coin, T)] = p
                self.ledger.write(dict(ev='PROXY', coin=coin, T=T, winner=p, src=src, after_end_s=time.time() - end)); break
            await asyncio.sleep(1.0)

    async def proxy_check(self, coin, T):
        await self.capture_proxy(coin, T)
        p = self.proxy_cache.get((coin, T))
        for i in range(20):
            await asyncio.sleep(30)
            w = await self.official(coin, T, allow_proxy=False)
            if w:
                self.ledger.write(dict(ev='PROXY_CHECK', coin=coin, T=T, proxy=p, official=w, agree=(p == w) if p else None)); return

    async def settle(self):
        self._settling = True
        try:
            await self._settle()
        finally:
            self._settling = False

    async def _settle(self):
        now = time.time()
        for ikey, r in list(self.ledger.open.items()):
            if now < r['T'] + self.cfg.tf + 20:
                continue
            w = await self.official(r['coin'], r['T'])
            if w is None:
                continue
            won = int(w == r['side']); pnl = r['shares'] * won - r['notional'] - r['fee']
            self.ledger.write(dict(ev='SETTLE', ikey=ikey, strategy=r.get('strategy'), coin=r['coin'], T=r['T'], side=r['side'], winner=w, won=won, shares=r['shares'], notional=r['notional'], fee=r['fee'], pnl=pnl,
                                   settle_src='gamma outcomePrices', resolution=(self.markets.get((r['coin'], r['T'])) or {}).get('resolution')))
            self.hb.bump('settle')


    # ---------- reversal watcher (measurement only: no orders, paper fills logged at several delays) ----------
    REV_LEVELS = (0.40, 0.30, 0.20)
    REV_DELAYS = (0.0, 0.25, 0.5, 1.0, 2.0)
    # frozen thresholds from development-sample terciles at level 0.40 (top tercile of each mark)
    REV_CUTS = dict(r_side=-0.808, mom10=-0.95, flow10=0.227, zreq_max=0.145)

    async def rev_snap(self, coin, ikey, tok, delay, t_trig):
        await asyncio.sleep(max(0.0, t_trig + delay - time.time()))
        b = self.pm.books.get(tok); now = time.time()
        if b is None:
            self.ledger.write(dict(ev='REV_SNAP', ikey=ikey, delay=delay, ok=False)); return
        fill = walk_asks(b.asks_sorted(), self.cfg.stake_usd, self.cfg.fee_rate(coin), self.cfg.max_px)
        self.ledger.write(dict(ev='REV_SNAP', ikey=ikey, delay=delay, at=now - t_trig, ok=True, ba=b.best_ask(), bb=b.best_bid(), ask_sz=b.asks.get(b.best_ask()) if b.best_ask() else None,
                               book_age=b.age_s(now), vwap=fill.vwap if fill else None, shares=fill.shares if fill else None, fee=fill.fee if fill else None, notional=fill.notional if fill else None))

    async def rev_settle(self, coin, S, keys):
        await asyncio.sleep(max(0.0, S + self.cfg.tf + 30 - time.time()))
        for i in range(30):
            w = await self.official(coin, S, allow_proxy=False)
            if w:
                for k, side in keys:
                    self.ledger.write(dict(ev='REV_SETTLE', ikey=k, coin=coin, T=S, side=side, winner=w, won=int(w == side)))
                return
            await asyncio.sleep(30)

    async def rev_watch(self, coin, S):
        info = self.markets.get((coin, S))
        if not info:
            return
        sym = self.cfg.symbols[coin]; toks = info['tokens']; sig = self.ref.sig.get(sym)
        open_mid, maxp, last_half, fired, keys = {}, {'Up': 0.0, 'Down': 0.0}, {'Up': float(S), 'Down': float(S)}, set(), []
        while time.time() < S + 180:
            now = time.time()
            for side in ('Up', 'Down'):
                b = self.pm.books.get(toks[side])
                if b is None or b.age_s(now) > 3:
                    continue
                m = b.mid()
                if m is None:
                    continue
                if side not in open_mid:
                    if now - S < 10:
                        open_mid[side] = m
                    else:
                        continue
                maxp[side] = max(maxp[side], m)
                if m >= 0.5:
                    last_half[side] = now
                if now - S < 3:
                    continue
                for L in self.REV_LEVELS:
                    if (side, L) in fired or open_mid[side] <= L + 0.05 or m > L + 1e-9:
                        continue
                    fired.add((side, L)); s = 1 if side == 'Up' else -1
                    px = self.bn.price(sym); open_ = self.opens.get((coin, S))
                    p10, f10 = self.bn.window(sym, 10, now)
                    marks = dict(r_side=None, mom10=None, flow10=None, zreq=None)
                    if px and open_:
                        marks['r_side'] = s * math.log(px[0] / open_) * 1e4
                        if sig:
                            marks['zreq'] = -marks['r_side'] / 1e4 / (sig / math.sqrt(300) * math.sqrt(max(300 - (now - S), 1)))
                    if px and p10:
                        marks['mom10'] = s * math.log(px[0] / p10) * 1e4
                    if f10 is not None:
                        marks['flow10'] = f10 if s == 1 else 1 - f10
                    c = self.REV_CUTS
                    hits = sum([marks['r_side'] is not None and marks['r_side'] > c['r_side'], marks['mom10'] is not None and marks['mom10'] > c['mom10'],
                                marks['flow10'] is not None and marks['flow10'] > c['flow10'], marks['zreq'] is not None and marks['zreq'] < c['zreq_max']])
                    ikey = 'rev|%s|%d|%s|%.2f' % (coin, S, side, L)
                    self.ledger.write(dict(ev='REV_TRIGGER', ikey=ikey, coin=coin, T=S, side=side, L=L, t_in=now - S, mid=m, bb=b.best_bid(), ba=b.best_ask(), open_mid=open_mid[side],
                                           max_before=maxp[side], fall_s=now - last_half[side], binance=px[0] if px else None, binance_open=open_, binance_age=(now - px[2]) if px else None,
                                           **marks, hits=hits, signal=int(hits >= 3), book_age=b.age_s(now)))
                    keys.append((ikey, side))
                    for d in self.REV_DELAYS:
                        asyncio.create_task(self.rev_snap(coin, ikey, toks[side], d, now))
            await asyncio.sleep(0.1)
        if keys:
            asyncio.create_task(self.rev_settle(coin, S, keys))

    # ---------- main loop ----------
    async def run(self):
        for st in self.strategies:
            self.ledger.write(dict(ev='START', strategy=st.name, evidence=st.evidence, mode='paper', executor=self.exe.name, cfg={k: v for k, v in vars(self.cfg).items() if isinstance(v, (int, float, str, tuple)) and not k.endswith(('_path', '_file'))}))
        asyncio.create_task(self.pm.run()); asyncio.create_task(self.bn.run())
        prepared = set(); decided = set(); checked = set(); opened = set(); proxied = set(); watched = set(); last_settle = 0
        while True:
            now = time.time(); T_next = int(now // self.cfg.tf) * self.cfg.tf + self.cfg.tf
            for coin in self.cfg.coins:
                for T in (T_next - 2 * self.cfg.tf, T_next - self.cfg.tf, T_next, T_next + self.cfg.tf):   # two earlier markets too: their books give the j2 proxy at startup
                    if (coin, T) not in prepared and T - now <= 2 * self.cfg.tf:
                        prepared.add((coin, T)); asyncio.create_task(self.prepare(coin, T))
                T = T_next
                if (coin, T) not in decided and now >= T - self.cfg.decision_offset:
                    decided.add((coin, T)); asyncio.create_task(self.decide(coin, T))
                if (coin, T - self.cfg.tf) not in checked and now >= T - self.cfg.tf:
                    checked.add((coin, T - self.cfg.tf)); asyncio.create_task(self.check_flip(coin, T - self.cfg.tf))
                S = T - self.cfg.tf                                   # the slot running now started at S
                if (coin, S) not in opened and now >= S + 3:
                    opened.add((coin, S)); asyncio.create_task(self.prefetch_open(coin, S))
                if (coin, S) not in watched and S <= now < S + 60:
                    watched.add((coin, S)); asyncio.create_task(self.rev_watch(coin, S))
                E = T - 2 * self.cfg.tf                               # the market that just ended: compare its book proxy with gamma later
                if (coin, E) not in proxied and now >= E + self.cfg.tf + 1:
                    proxied.add((coin, E)); asyncio.create_task(self.proxy_check(coin, E))
            if int(now) % 30 == 0 and int(now) != last_settle and not self._settling:   # one settle pass at a time (duplicate SETTLE rows)
                last_settle = int(now); asyncio.create_task(self.settle())
            if int(now) % 5 == 0:
                self.hb.write(self.pm, self.bn, self.ledger, extra=dict(feeds_ok=self.pm.age_s() < self.cfg.feed_silent_max_s and self.bn.age_s() < self.cfg.feed_silent_max_s))
            for k in [k for k in self.streamed if k[1] < T_next - 6 * self.cfg.tf]:
                self.pm.unsubscribe(self.streamed.pop(k))   # ended long ago
            await asyncio.sleep(0.2)
