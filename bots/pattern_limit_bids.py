#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pattern_limit_bids.py - pattern bot for Polymarket crypto up/down markets (5m, 15m, 1h, 4h), executed like a real maker bot
so that it can be measured.  PAPER ONLY: public market websocket + gamma lookup + local result files.  No keys, no orders.

Accounts (separate, never pooled, 1,000 USD each on paper, 10 shares per order):
  A  chosen cells (pattern_limit_bids_cells.csv): BTC; for k = 1..4 the last-k pattern selects a side, a limit price and a wait time
  B  reversal bid: btc eth sol xrp bnb; last two results equal -> BUY the opposite side at 0.45
Execution: decision -> +0.5 s the order is live (post-only, tick and min size checked on the book at that moment) ->
  resting bid.  Queue ahead = visible size at L at that moment (+ own earlier orders of the same account at that level).
  Only prints at the unified level (token at L, complement token at 1-L) reduce it; we fill from the remainder; a print
  below L fills fully; a touch never fills.  Cancel at T + W min, effective +0.5 s.  Maker fee 0; filled shares are held
  to the official result.
IO: demand-driven subscriptions, one socket per timeframe plus one for the results, merged into one exchange-time stream.
Usage: PAPER_SAFE=1 python pattern_limit_bids.py      |  python pattern_limit_bids.py report
"""
import gzip, shutil
import os, sys, json, time, heapq, threading, logging, socket, queue, subprocess, collections, csv, glob, re, struct
from paths import DATA_DIR, CODE_DIR
import datetime as dt
from zoneinfo import ZoneInfo

VERSION = '1.3.3'
NICE = ['nice', '-n', '19'] if os.name == 'posix' else []
BASE = os.environ.get('PATTERN_BIDS_BASE', DATA_DIR + '/pattern_limit_bids')
DATA = os.path.join(BASE, 'data')
RAW_DIR = os.path.join(DATA, 'raw')
LOG_DIR = os.path.join(DATA, 'log')
LEDGER_F = os.path.join(DATA, 'events.jsonl')
STATUS_F = os.path.join(DATA, 'status.json')
REPORT_CSV = os.path.join(DATA, 'report_daily.csv')
REPORT_TXT = os.path.join(DATA, 'report_daily.txt')
CELLS_F = os.path.join(CODE_DIR, 'pattern_limit_bids_cells.csv')
HB_F = os.environ.get('PATTERN_BIDS_HB', (DATA_DIR + '/.pattern_limit_bids_heartbeat'))
LOCK_F = os.environ.get('PATTERN_BIDS_LOCK', (DATA_DIR + '/locks/pattern_limit_bids.lock'))
TRUTH_FILES = (((DATA_DIR + '/gamma_results.jsonl'), '5m'), ((DATA_DIR + '/gamma_results_mtf.jsonl'), 'mtf'),
               ((DATA_DIR + '/truth_1h.jsonl'), '1h'))
WS_URL = 'wss://ws-subscriptions-clob.polymarket.com/ws/market'
GAMMA = 'https://gamma-api.polymarket.com/events'
HDR = {'User-Agent': 'pm-paper-bots/1.0'}

SPAN = {'5m': 300, '15m': 900, '1h': 3600, '4h': 14400}
TFS = ('5m', '15m', '1h', '4h')
ET = ZoneInfo('America/New_York')
UTC = dt.timezone.utc

# ---------------------------------------------------------------- fixed parameters
SIZE = 10.0              # shares per order
BANKROLL = 1000.0        # USD per account
LAT = 0.5                # s: decision -> live at the exchange; cancel decision -> cancel effective
DEC_TIMEOUT = 60.0       # s after the open: the needed results still unknown -> skip with reason
PROXY_WIN = 90.0         # s after a market's end during which its own book may give the market-implied result
PROXY_HI = 970           # thousandths: winner best bid >= 0.97 (or loser best ask <= 0.03) at/after the end
VOID_AFTER = 48 * 3600   # s after the end without an official winner -> void (cost returned, PnL 0)
TRUTH_BACK = 4 * 86400   # at start the truth files are read from 4 days back (> the 48 h void horizon)
A_COINS = ('btc',)
A_KS = (1, 2, 3, 4)
B_COINS = ('btc', 'eth', 'sol', 'xrp', 'bnb')
B_LK = 450
B_W = {'5m': 2, '15m': 7, '1h': 30, '4h': 120}
TAKER_COEF = 0.07        # taker fee per share = 0.07 p (1-p); no taker order exists in A or B
COINS = tuple(sorted(set(A_COINS) | set(B_COINS)))
EXCH_REJECTS = ('post_only_cross', 'tick', 'min_size')   # the rest ('sim_*') are simulator limits


def pk(p):
    """price -> integer thousandths"""
    return int(round(float(p) * 1000))


def taker_fee(p, shares):
    return TAKER_COEF * p * (1 - p) * shares


def taker_walk(asks, shares):
    """a taker BUY walking the ask ladder [(price, size)...]: returns (filled, cost, fee); none in A/B"""
    got = cost = fee = 0.0
    for p, s in sorted(asks):
        q = min(s, shares - got)
        if q <= 0:
            break
        got += q; cost += q * p; fee += taker_fee(p, q)
    return got, cost, fee


# ---------------------------------------------------------------- market clock
def win4h(t):
    """start (UTC epoch) of the 4h market containing t: ET-midnight grid 00/04/08/12/16/20 America/New_York"""
    t = int(t)
    e = dt.datetime.fromtimestamp(t, ET)
    w = e.replace(hour=e.hour // 4 * 4, minute=0, second=0, microsecond=0)
    c = [x for x in (int(w.replace(fold=0).timestamp()), int(w.replace(fold=1).timestamp())) if x <= t]
    return min(c) if c else t - t % 14400


def next4h(t):
    b = win4h(t)
    for k in range(1, 7):
        c = b + 3600 * k
        if win4h(c) == c:
            return c
    return b + 14400


def start_of(tf, t):
    return win4h(t) if tf == '4h' else int(t) // SPAN[tf] * SPAN[tf]


def prev_start(tf, T):
    return win4h(T - 1) if tf == '4h' else T - SPAN[tf]


def end_of(tf, T):
    return next4h(T) if tf == '4h' else T + SPAN[tf]


def utcday(t):
    return time.strftime('%Y-%m-%d', time.gmtime(t))


def load_cells(path=CELLS_F):
    out = {}
    with open(path) as f:
        for r in csv.DictReader(f):
            out[(r['tf'], r['pattern'])] = (r['side'], pk(r['L']), int(float(r['W'])))
    return out


# ---------------------------------------------------------------- engine (pure: no network, no files)
class Book:
    __slots__ = ('bids', 'asks', 'tick', 't', 'tu')

    def __init__(self):
        self.bids = {}; self.asks = {}; self.tick = None; self.t = 0.0; self.tu = 0.0

    def bb(self):
        return max(self.bids) if self.bids else None

    def ba(self):
        return min(self.asks) if self.asks else None


class Account:
    def __init__(self, name):
        self.name = name; self.cash = BANKROLL; self.reserved = 0.0; self.fees = 0.0; self.realized = 0.0
        self.pos = {}      # (key, side) -> [shares, cost, end]

    def snap(self):
        return dict(cash=round(self.cash, 6), reserved=round(self.reserved, 6), realized=round(self.realized, 6),
                    fees=round(self.fees, 6), open_pos=len(self.pos),
                    open_cost=round(sum(v[1] for v in self.pos.values()), 6))


class Engine:
    """Event-driven paper exchange + strategies.  Feed it with tick(t) before every event (timers due <= t run
    first), then on_book / on_level / on_trade / on_tick_size / on_gap / add_market / drop_market / set_official.
    Every decision, order state change, fill and settlement is emitted as one ledger event."""

    def __init__(self, cells, emit=None, raw=None, log=None, accounts=('A', 'B')):
        self.cells = cells
        self.emit_cb = emit or (lambda ev: None)
        self.raw_cb = raw or (lambda r, kind, key, f: None)
        self.log = log or (lambda m: None)
        self.acct = {a: Account(a) for a in accounts}
        self.mk = {}          # key=(coin, tf, T) -> market dict
        self.tok = {}         # token -> (key, 'u'|'d')
        self.books = {}       # token -> Book
        self.orders = {}      # oid -> order dict (pending or live only)
        self.by_mk = {}       # key -> set(oid)
        self.groups = {}      # (acct, token, Lk) -> [oid] FIFO of live orders
        self.decided = set()  # (acct, key, k)
        self.pending = {}     # key -> decision deadline
        self.official = {}    # key -> (winner, t_seen)
        self.proxy = {}       # key -> (winner, t)
        self.pchecked = set() # keys whose proxy was compared with the official winner
        self.lastp = {}     # token -> (r, price key) of the last print
        self.gap_t = {}       # (coin, tf) -> time of the last socket gap
        self.timers = []; self.seq = 0; self.clock = 0.0; self.last_scan = -1e18; self.last_settle = -1e18
        self.n = collections.Counter()
        self.replaying = False

    # ------------------------------------------------ helpers
    def accts_for(self, coin, tf):
        out = []
        if 'A' in self.acct and coin in A_COINS and tf in TFS:
            out.append('A')
        if 'B' in self.acct and coin in B_COINS and tf in TFS:
            out.append('B')
        return out

    @staticmethod
    def units(a):
        return A_KS if a == 'A' else (2,)

    def _emit(self, ev, t):
        ev['t'] = round(t, 3)
        self.n[ev['ev']] += 1
        if not self.replaying:
            self.emit_cb(ev)

    def _raw(self, r, kind, key, *f):
        if not self.replaying:
            self.raw_cb(r, kind, key, f)

    def _push(self, t, kind, arg):
        self.seq += 1
        heapq.heappush(self.timers, (t, self.seq, kind, arg))

    # ------------------------------------------------ markets and books
    def add_market(self, r, key, up, dn, end, tick=0.01, min_size=5.0, slug=''):
        if key in self.mk:
            return
        coin, tf, T = key
        self.mk[key] = dict(up=up, dn=dn, end=float(end), tick=float(tick or 0.01), min_size=float(min_size or 5),
                            slug=slug, t_reg=r)
        self.tok[up] = (key, 'u'); self.tok[dn] = (key, 'd')
        self._raw(r, 'M', key, up, dn, int(end), tick, min_size, slug)
        if not self.accts_for(coin, tf):
            return
        if r > T + DEC_TIMEOUT:
            for a in self.accts_for(coin, tf):
                for k in self.units(a):
                    if (a, key, k) not in self.decided:
                        self._skip((a, key, k), r, 'registered_late')
            return
        self._push(max(T, r), 'open', key)

    def drop_market(self, r, key):
        for oid in list(self.by_mk.get(key, ())):
            self._cancel(oid, r, 'market_dropped')
        m = self.mk.pop(key, None)
        self.pending.pop(key, None)
        if m:
            for t in (m['up'], m['dn']):
                self.tok.pop(t, None); self.books.pop(t, None); self.lastp.pop(t, None)

    def on_book(self, r, token, bids, asks, tick=None):
        if token not in self.tok:
            return
        b = self.books.get(token)
        if b is None:
            b = self.books[token] = Book()
        b.bids = {}; b.asks = {}
        for p, s in bids:
            s = float(s)
            if s > 0:
                b.bids[pk(p)] = s
        for p, s in asks:
            s = float(s)
            if s > 0:
                b.asks[pk(p)] = s
        if tick:
            b.tick = float(tick)
        b.t = r; b.tu = r
        self._watch(r, token, 'bk')

    def on_level(self, r, token, side, price, size):
        b = self.books.get(token)
        if b is None:
            return                      # no snapshot yet: a partial ladder would be wrong
        k = pk(price); s = float(size)
        d = b.bids if side == 'BUY' else b.asks
        if s > 0:
            d[k] = s
        else:
            d.pop(k, None)
        b.tu = r
        self._watch(r, token, 'pc')

    def on_tick_size(self, r, token, tick):
        b = self.books.get(token)
        if b is not None:
            b.tick = float(tick)
        x = self.tok.get(token)
        if x:
            self._raw(r, 'Z', x[0], x[1], tick)

    def _watch(self, r, token, src):
        """log the visible size at the level of every live order on this token when it changes"""
        x = self.tok.get(token)
        if x is None or not self.by_mk.get(x[0]):
            return
        b = self.books[token]
        for oid in self.by_mk[x[0]]:
            o = self.orders.get(oid)
            if o is None or o['st'] != 'LIVE' or o['token'] != token:
                continue
            v = b.bids.get(o['Lk'], 0.0)
            if v != o['lvl']:
                o['lvl'] = v
                self._raw(r, 'Q', x[0], oid, src, v, b.bb(), b.ba())

    def on_gap(self, r, coin, tf, why=''):
        self.gap_t[(coin, tf)] = r
        self._raw(r, 'G', (coin, tf, 0), why)
        for key, oids in self.by_mk.items():
            if key[:2] != (coin, tf):
                continue
            for oid in oids:
                o = self.orders.get(oid)
                if o is not None and not o.get('gap'):
                    o['gap'] = 1
                    self._emit(dict(ev='GAP', oid=oid, acct=o['acct'], why=why[:60]), r)

    def _book_ok(self, key, token):
        b = self.books.get(token)
        return b is not None and b.t > self.gap_t.get(key[:2], -1.0)

    # ------------------------------------------------ trades and fills
    def on_trade(self, r, token, price, size, side='', ts=''):
        x = self.tok.get(token)
        if x is None:
            return
        key, ud = x
        p = pk(price); q = float(size)
        self._raw(r, 'T', key, ud, price, size, side, ts)
        self.lastp[token] = (r, p)
        try:
            tsx = float(ts) / 1000.0 if ts not in (None, '') else None
        except (TypeError, ValueError):
            tsx = None
        for oid in sorted(self.by_mk.get(key, ())):
            o = self.orders.get(oid)
            if o is None or o['st'] != 'LIVE':
                continue
            if tsx is not None and tsx < o['t_ack'] - 1e-9:
                continue                # printed at the exchange before our order was live (received late)
            if token == o['token']:
                px = p
            else:
                px = 1000 - p           # complement token: its print at 1-L is our unified level L
            if px < o['Lk']:
                self._fill(o, o['rem'], r, 'through', px, ud, q)
            elif px == o['Lk']:
                a = o['ahead']
                f = min(o['rem'], max(0.0, q - a))
                o['ahead'] = max(0.0, a - q)
                if f > 1e-9:
                    self._fill(o, f, r, 'queue', px, ud, q)

    def _fill(self, o, f, r, kind, px, ud, q):
        f = min(f, o['rem'])
        if f <= 1e-9:
            return
        acc = self.acct[o['acct']]
        L = o['Lk'] / 1000.0
        cost = f * L
        acc.cash -= cost; acc.reserved -= cost
        o['rem'] -= f; o['filled'] += f; o['cost'] += cost
        key = o['key']
        pos = acc.pos.setdefault((key, o['side']), [0.0, 0.0, self._end(key)])
        pos[0] += f; pos[1] += cost
        done = o['rem'] <= 1e-9
        self._emit(dict(ev='FILL', oid=o['oid'], acct=o['acct'], coin=key[0], tf=key[1], T=key[2], side=o['side'],
                        L=L, q=round(f, 6), cost=round(cost, 6), fee=0.0, kind=kind, print_px=px / 1000.0,
                        print_tok=ud, print_q=q, ahead=round(o['ahead'], 6), rem=round(max(o['rem'], 0.0), 6),
                        end=pos[2]), r)
        if done:
            o['rem'] = 0.0
            self._close(o)

    def _end(self, key):
        m = self.mk.get(key)
        return m['end'] if m else float(end_of(key[1], key[2]))

    def _close(self, o):
        g = self.groups.get((o['acct'], o['token'], o['Lk']))
        if g and o['oid'] in g:
            g.remove(o['oid'])
            if not g:
                self.groups.pop((o['acct'], o['token'], o['Lk']), None)
        s = self.by_mk.get(o['key'])
        if s:
            s.discard(o['oid'])
            if not s:
                self.by_mk.pop(o['key'], None)
        self.orders.pop(o['oid'], None)

    # ------------------------------------------------ timers, decisions
    def tick(self, now):
        if now < self.clock:
            now = self.clock
        self.clock = now
        while self.timers and self.timers[0][0] <= now:
            t, _, kind, arg = heapq.heappop(self.timers)
            if kind == 'open':
                if arg in self.mk:
                    self.pending[arg] = arg[2] + DEC_TIMEOUT
                    self._proxies(t)
                    self._decide_all(t)
            elif kind == 'ack':
                self._ack(arg, t)
            elif kind == 'cancel':
                self._cancel(arg, t, 'W')
        if now - self.last_scan >= 0.1:
            self.last_scan = now
            self._proxies(now)
            if self.pending:
                self._decide_all(now)
        if now - self.last_settle >= 1.0:
            self.last_settle = now
            self._settle(now)

    def results(self, coin, tf, T, k, now):
        """official (known at now) first, else the market-implied result; j = 1 is the market that ended at T"""
        out = []; t = T
        for j in range(k):
            t = prev_start(tf, t)
            kk = (coin, tf, t)
            o = self.official.get(kk)
            if o is not None and o[1] <= now:
                out.append((o[0], 'o', t)); continue
            p = self.proxy.get(kk)
            if p is not None and p[1] <= now:
                out.append((p[0], 'p', t)); continue
            out.append(None)
        return out

    def _decide_all(self, now):
        for key, deadline in list(self.pending.items()):
            coin, tf, T = key
            final = now >= deadline
            wait = False
            for a in self.accts_for(coin, tf):
                for k in self.units(a):
                    if (a, key, k) in self.decided:
                        continue
                    if self._try_unit(a, key, k, now, final) == 'wait':
                        wait = True
            if not wait:
                self.pending.pop(key, None)

    def _skip(self, u, now, reason, pat='', **kw):
        a, key, k = u
        self.decided.add(u)
        ev = dict(ev='SKIP', acct=a, coin=key[0], tf=key[1], T=key[2], k=k, reason=reason, pattern=pat)
        ev.update(kw)
        self._emit(ev, now)
        return 'skip'

    def _try_unit(self, a, key, k, now, final):
        coin, tf, T = key
        u = (a, key, k)
        m = self.mk.get(key)
        res = self.results(coin, tf, T, k, now)
        miss = [j for j, x in enumerate(res, 1) if x is None]
        if m is None or miss:
            if not final:
                return 'wait'
            return self._skip(u, now, 'no_market' if m is None else
                              'truth_missing_j' + '_'.join(str(j) for j in miss))
        pat = ''.join(res[j][0][0] for j in range(k - 1, -1, -1))          # oldest first
        src = ''.join(res[j][1] for j in range(k - 1, -1, -1))
        keys = [res[j][2] for j in range(k - 1, -1, -1)]
        if a == 'A':
            cell = self.cells.get((tf, pat))
            if cell is None:
                return self._skip(u, now, 'no_cell', pat)
            side, Lk, W = cell
        else:
            if pat[0] != pat[1]:
                self.decided.add(u)
                self._emit(dict(ev='NOSIGNAL', acct=a, coin=coin, tf=tf, T=T, k=k, pattern=pat, src=src), now)
                return 'done'
            side = 'Down' if pat[-1] == 'U' else 'Up'
            Lk = B_LK; W = B_W[tf]
        token = m['up'] if side == 'Up' else m['dn']
        b = self.books.get(token) if self._book_ok(key, token) else None
        bb = b.bb() if b else None
        ba = b.ba() if b else None
        if a == 'A':                    # side mid > L when the order is sent
            if bb is None or ba is None:
                if not final:
                    return 'wait'
                return self._skip(u, now, 'no_book', pat)
            if bb + ba <= 2 * Lk:
                return self._skip(u, now, 'no_opportunity', pat, bb=bb / 1000.0, ba=ba / 1000.0)
        cancel_at = T + 60 * W
        t_ack = now + LAT
        if t_ack >= cancel_at:
            return self._skip(u, now, 'late', pat)
        oid = '%s-%s-%s-%d-%d' % (a, coin, tf, T, k)
        o = dict(oid=oid, acct=a, key=key, k=k, pat=pat, side=side, token=token, Lk=Lk, W=W, size=SIZE, rem=SIZE,
                 filled=0.0, cost=0.0, st='PEND', t_dec=now, t_ack=t_ack, t_cxl=cancel_at + LAT, ahead=0.0, lvl=None)
        self.orders[oid] = o
        self.by_mk.setdefault(key, set()).add(oid)
        self.decided.add(u)
        self._emit(dict(ev='SUBMIT', oid=oid, acct=a, coin=coin, tf=tf, T=T, k=k, pattern=pat, src=src, keys=keys,
                        side=side, token=token, L=Lk / 1000.0, W=W, size=SIZE, t_ack=round(t_ack, 3),
                        cancel_at=cancel_at, bb=bb and bb / 1000.0, ba=ba and ba / 1000.0), now)
        self._raw(now, 'S', key, oid, 'DEC', bb, ba, b.bids.get(Lk, 0.0) if b else '', b.t if b else '')
        self._push(t_ack, 'ack', oid)
        self._push(cancel_at + LAT, 'cancel', oid)
        return 'done'

    def _ack(self, oid, t):
        o = self.orders.get(oid)
        if o is None or o['st'] != 'PEND':
            return
        key = o['key']
        m = self.mk.get(key)
        b = self.books.get(o['token'])
        reason = None; bb = ba = None; tk = None
        if m is None:
            reason = 'sim_no_market'
        elif b is None:
            reason = 'sim_no_book'
        elif not self._book_ok(key, o['token']):
            reason = 'sim_stale_book'
        else:
            bb = b.bb(); ba = b.ba()
            tick = b.tick or m['tick']
            tk = int(round(tick * 1000))
            if tk <= 0 or o['Lk'] % tk:
                reason = 'tick'
            elif o['size'] < m['min_size'] - 1e-9:
                reason = 'min_size'
            elif ba is not None and o['Lk'] >= ba:
                reason = 'post_only_cross'
        acc = self.acct[o['acct']]
        if reason:
            self._emit(dict(ev='REJECT', oid=oid, acct=o['acct'], reason=reason, bb=bb and bb / 1000.0,
                            ba=ba and ba / 1000.0, tick=tk and tk / 1000.0, min_size=m and m['min_size']), t)
            self._close(o)
            return
        vis = b.bids.get(o['Lk'], 0.0)
        g = self.groups.setdefault((o['acct'], o['token'], o['Lk']), [])
        own = sum(self.orders[x]['rem'] for x in g if x in self.orders)
        o['ahead'] = vis + own; o['st'] = 'LIVE'; o['lvl'] = vis
        g.append(oid)
        acc.reserved += o['rem'] * o['Lk'] / 1000.0
        avail = acc.cash - acc.reserved
        self._emit(dict(ev='PLACE', oid=oid, acct=o['acct'], bb=bb and bb / 1000.0, ba=ba and ba / 1000.0,
                        vis_at_L=vis, own_ahead=own, ahead=o['ahead'], tick=tk / 1000.0, min_size=m['min_size'],
                        avail_after=round(avail, 6), negative_avail=avail < 0), t)
        self._raw(t, 'S', key, oid, 'ACK', bb, ba, vis, b.tu)

    def _cancel(self, oid, t, why):
        o = self.orders.get(oid)
        if o is None:
            return
        rem = o['rem']
        if o['st'] == 'LIVE':
            acc = self.acct[o['acct']]
            acc.reserved -= rem * o['Lk'] / 1000.0
            g = self.groups.get((o['acct'], o['token'], o['Lk']), [])
            if oid in g:
                for x in g[g.index(oid) + 1:]:          # own shares ahead of later own orders are gone
                    ox = self.orders.get(x)
                    if ox:
                        ox['ahead'] = max(0.0, ox['ahead'] - rem)
        self._emit(dict(ev='CANCEL', oid=oid, acct=o['acct'], why=why, state=o['st'], rem=round(rem, 6),
                        filled=round(o['filled'], 6)), t)
        self._close(o)

    # ------------------------------------------------ results and settlement
    def set_official(self, key, winner, t, quiet=False):
        old = self.official.get(key)
        if old is not None and old[0] == winner:
            return
        self.official[key] = (winner, t)
        if old is not None and not quiet:
            self._emit(dict(ev='WINNER_CHANGED', coin=key[0], tf=key[1], T=key[2], old=old[0], new=winner),
                       max(t, self.clock))
        if key in self.proxy and key not in self.pchecked:
            self.pchecked.add(key)
            p = self.proxy[key][0]
            self._emit(dict(ev='PROXY_CHECK', coin=key[0], tf=key[1], T=key[2], proxy=p, official=winner,
                            agree=p == winner), max(t, self.clock))

    def _proxies(self, now):
        for key, m in self.mk.items():
            if key in self.proxy:
                continue
            e = m['end']
            if not (e <= now < e + PROXY_WIN):
                continue
            o = self.official.get(key)
            if o is not None and o[1] <= now:
                continue
            ub = ua = db = da = None
            if self._book_ok(key, m['up']):
                bu = self.books[m['up']]; ub = bu.bb(); ua = bu.ba()
            if self._book_ok(key, m['dn']):
                bd = self.books[m['dn']]; db = bd.bb(); da = bd.ba()
            lu = self.lastp.get(m['up']); ld = self.lastp.get(m['dn'])
            lu = lu[1] if lu and lu[0] >= e else None
            ld = ld[1] if ld and ld[0] >= e else None
            lo = 1000 - PROXY_HI
            up = ((ub is not None and ub >= PROXY_HI) or (da is not None and da <= lo) or
                  (lu is not None and lu >= PROXY_HI) or (ld is not None and ld <= lo))
            dn = ((db is not None and db >= PROXY_HI) or (ua is not None and ua <= lo) or
                  (ld is not None and ld >= PROXY_HI) or (lu is not None and lu <= lo))
            if up == dn:
                continue
            w = 'Up' if up else 'Down'
            self.proxy[key] = (w, now)
            self._emit(dict(ev='PROXY', coin=key[0], tf=key[1], T=key[2], winner=w, up_bb=ub, up_ba=ua, dn_bb=db,
                            dn_ba=da, up_last=lu, dn_last=ld, lag=round(now - e, 3)), now)
            self._raw(now, 'P', key, w, ub, ua, db, da, lu, ld)

    def _settle(self, now):
        for a, acc in self.acct.items():
            for (key, side), (sh, cost, end) in list(acc.pos.items()):
                if any(self.orders[x]['acct'] == a for x in self.by_mk.get(key, ()) if x in self.orders):
                    continue
                o = self.official.get(key)
                if o is not None and o[1] <= now:
                    payout = sh if side == o[0] else 0.0
                    pnl = payout - cost
                    acc.cash += payout; acc.realized += pnl
                    del acc.pos[(key, side)]
                    self._emit(dict(ev='SETTLE', acct=a, coin=key[0], tf=key[1], T=key[2], side=side,
                                    shares=round(sh, 6), cost=round(cost, 6), winner=o[0], payout=round(payout, 6),
                                    pnl=round(pnl, 6), cash_after=round(acc.cash, 6)), now)
                elif now > end + VOID_AFTER:
                    acc.cash += cost
                    del acc.pos[(key, side)]
                    self._emit(dict(ev='VOID', acct=a, coin=key[0], tf=key[1], T=key[2], side=side,
                                    shares=round(sh, 6), cost=round(cost, 6), cash_after=round(acc.cash, 6)), now)

    # ------------------------------------------------ restart: state from the own ledger
    def recover(self, events, now):
        """rebuild accounts, positions, decisions and proxies from the ledger; every order still open is cancelled
        (and logged) because a restarted bot cannot know its queue position any more"""
        self.replaying = True
        n = 0
        try:
            for ev in events:
                self._apply(ev); n += 1
        finally:
            self.replaying = False
        self.clock = max(self.clock, now)
        k = 0
        for oid in sorted(self.orders):
            self._cancel(oid, now, 'restart'); k += 1
        self._emit(dict(ev='RESTART', version=VERSION, events=n, cancelled=k,
                        accounts={a: acc.snap() for a, acc in self.acct.items()}), now)
        return n, k

    def _apply(self, ev):
        e = ev.get('ev')
        if e in ('SUBMIT', 'SKIP', 'NOSIGNAL'):
            key = (ev['coin'], ev['tf'], int(ev['T']))
            if ev['acct'] not in self.acct:
                return
            self.decided.add((ev['acct'], key, int(ev['k'])))
            if e == 'SUBMIT':
                o = dict(oid=ev['oid'], acct=ev['acct'], key=key, k=int(ev['k']), pat=ev['pattern'], side=ev['side'],
                         token=ev['token'], Lk=pk(ev['L']), W=ev['W'], size=float(ev['size']), rem=float(ev['size']),
                         filled=0.0, cost=0.0, st='PEND', t_dec=ev['t'], t_ack=ev['t_ack'],
                         t_cxl=ev['cancel_at'] + LAT, ahead=0.0, lvl=None)
                self.orders[o['oid']] = o
                self.by_mk.setdefault(key, set()).add(o['oid'])
        elif e == 'PLACE':
            o = self.orders.get(ev['oid'])
            if o:
                o['st'] = 'LIVE'; o['ahead'] = float(ev.get('ahead') or 0)
                self.groups.setdefault((o['acct'], o['token'], o['Lk']), []).append(o['oid'])
                self.acct[o['acct']].reserved += o['rem'] * o['Lk'] / 1000.0
        elif e == 'REJECT':
            o = self.orders.get(ev['oid'])
            if o:
                self._close(o)
        elif e == 'FILL':
            o = self.orders.get(ev['oid'])
            acc = self.acct.get(ev['acct'])
            if acc is None:
                return
            q = float(ev['q']); cost = float(ev['cost'])
            acc.cash -= cost
            key = (ev['coin'], ev['tf'], int(ev['T']))
            pos = acc.pos.setdefault((key, ev['side']), [0.0, 0.0, float(ev['end'])])
            pos[0] += q; pos[1] += cost
            if o:
                acc.reserved -= cost
                o['rem'] -= q; o['filled'] += q; o['cost'] += cost
                if o['rem'] <= 1e-9:
                    o['rem'] = 0.0
                    self._close(o)
        elif e == 'CANCEL':
            o = self.orders.get(ev['oid'])
            if o:
                if o['st'] == 'LIVE':
                    self.acct[o['acct']].reserved -= o['rem'] * o['Lk'] / 1000.0
                self._close(o)
        elif e in ('SETTLE', 'VOID'):
            acc = self.acct.get(ev['acct'])
            if acc is None:
                return
            key = (ev['coin'], ev['tf'], int(ev['T']))
            if e == 'SETTLE':
                acc.cash += float(ev['payout']); acc.realized += float(ev['pnl'])
            else:
                acc.cash += float(ev['cost'])
            acc.pos.pop((key, ev['side']), None)
        elif e == 'PROXY':
            self.proxy[(ev['coin'], ev['tf'], int(ev['T']))] = (ev['winner'], float(ev['t']))
        elif e == 'PROXY_CHECK':
            self.pchecked.add((ev['coin'], ev['tf'], int(ev['T'])))


# ---------------------------------------------------------------- report (reads the ledger only)
def iter_ledger(path):
    try:
        f = open(path)
    except OSError:
        return
    with f:
        for line in f:
            if not line.endswith('\n'):
                break
            try:
                yield json.loads(line)
            except Exception:
                continue


def build_report(ledger=LEDGER_F, out_csv=REPORT_CSV, out_txt=REPORT_TXT):
    orders = {}; cnt = collections.Counter(); settle = {}; void = set(); pchk = {}
    for ev in iter_ledger(ledger):
        e = ev.get('ev')
        if e in ('SUBMIT', 'SKIP', 'NOSIGNAL'):
            g = (utcday(ev['T']), ev['acct'], ev['coin'], ev['tf'])
            if e == 'SKIP':
                cnt[g + ('skip',)] += 1
            elif e == 'NOSIGNAL':
                cnt[g + ('nosignal',)] += 1
            else:
                orders[ev['oid']] = dict(g=g, st='SUB', filled=0.0, cost=0.0, side=ev['side'], acct=ev['acct'],
                                         mkey=(ev['coin'], ev['tf'], int(ev['T'])), src=ev['src'],
                                         keys=ev.get('keys', []), gap=0)
        elif e in ('PLACE', 'REJECT', 'FILL', 'CANCEL', 'GAP'):
            o = orders.get(ev['oid'])
            if o is None:
                continue
            if e == 'PLACE':
                o['st'] = 'LIVE'
            elif e == 'REJECT':
                o['st'] = 'REJ'; o['reason'] = ev['reason']
            elif e == 'FILL':
                o['filled'] += float(ev['q']); o['cost'] += float(ev['cost'])
            elif e == 'CANCEL':
                o['cxl'] = ev['why']
            else:
                o['gap'] = 1
        elif e == 'SETTLE':
            settle[(ev['acct'], ev['coin'], ev['tf'], int(ev['T']), ev['side'])] = ev['winner']
        elif e == 'VOID':
            void.add((ev['acct'], ev['coin'], ev['tf'], int(ev['T']), ev['side']))
        elif e == 'PROXY_CHECK':
            pchk[(ev['coin'], ev['tf'], int(ev['T']))] = bool(ev['agree'])
    agg = collections.defaultdict(lambda: collections.Counter())
    for oid, o in orders.items():
        a = agg[o['g']]
        a['submitted'] += 1
        if o['st'] == 'REJ':
            a['rejected_exchange' if o['reason'] in EXCH_REJECTS else 'rejected_sim'] += 1
            continue
        if o['st'] == 'SUB':
            continue                        # still pending at report time
        a['placed'] += 1
        a['gap_orders'] += o['gap']
        if 'p' in o['src']:
            a['pattern_used_proxy'] += 1
            coin, tf, _ = o['mkey']
            if any(s == 'p' and pchk.get((coin, tf, int(T))) is False for s, T in zip(o['src'], o['keys'])):
                a['pattern_proxy_wrong'] += 1
        if o['filled'] <= 1e-9:
            continue
        a['filled_orders'] += 1; a['shares'] += o['filled']; a['stake'] += o['cost']
        sk = (o['acct'],) + o['mkey'] + (o['side'],)
        if sk in settle:
            win = settle[sk] == o['side']
            a['settled'] += 1; a['wins'] += int(win)
            a['pnl'] += (o['filled'] if win else 0.0) - o['cost']
        elif sk in void:
            a['void'] += 1
        else:
            a['open_cost'] += o['cost']
    for g, c in cnt.items():
        agg[g[:4]][g[4]] += c
    cols = ['day', 'acct', 'coin', 'tf', 'submitted', 'placed', 'rejected_exchange', 'rejected_sim', 'skip', 'nosignal',
            'filled_orders', 'fill_rate', 'shares', 'stake', 'settled', 'wins', 'win_rate', 'pnl', 'fees', 'open_cost',
            'void', 'gap_orders', 'pattern_used_proxy', 'pattern_proxy_wrong', 'equity_acct_cum']
    rows = []
    eq = collections.defaultdict(float)
    day_pnl = collections.defaultdict(float)
    for g, a in agg.items():
        day_pnl[(g[0], g[1])] += a['pnl']
    cum = {}
    for acct in sorted(set(k[1] for k in day_pnl)):
        run = BANKROLL
        for d in sorted(k[0] for k in day_pnl if k[1] == acct):
            run += day_pnl[(d, acct)]; cum[(d, acct)] = run
    for g in sorted(agg):
        a = agg[g]
        r = dict(day=g[0], acct=g[1], coin=g[2], tf=g[3])
        for c in cols[4:]:
            r[c] = a.get(c, 0)
        r['fill_rate'] = round(a['filled_orders'] / a['placed'], 4) if a['placed'] else ''
        r['win_rate'] = round(a['wins'] / a['settled'], 4) if a['settled'] else ''
        for c in ('shares', 'stake', 'pnl', 'open_cost'):
            r[c] = round(a[c], 4)
        r['fees'] = 0.0
        r['equity_acct_cum'] = round(cum.get((g[0], g[1]), BANKROLL), 4)
        rows.append(r)
    tmp = out_csv + '.tmp'
    with open(tmp, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator='\n')
        w.writeheader(); w.writerows(rows)
    os.replace(tmp, out_csv)
    tot = collections.defaultdict(collections.Counter)
    for r in rows:
        t = tot[r['acct']]
        for c in ('submitted', 'placed', 'rejected_exchange', 'rejected_sim', 'skip', 'filled_orders', 'settled',
                  'wins', 'void', 'gap_orders', 'pattern_used_proxy', 'pattern_proxy_wrong'):
            t[c] += r[c]
        for c in ('stake', 'pnl', 'open_cost'):
            t[c] += r[c]
    agree = sum(pchk.values()); nchk = len(pchk)
    lines = ['pattern_limit_bids daily report (UTC days, by market open day). built %s UTC' %
             time.strftime('%Y-%m-%d %H:%M', time.gmtime()),
             'PnL = realised at the official settlement only; open_cost = filled, not settled yet; maker fee 0.',
             'market-implied result checks (proxy vs official): %d/%d agree' % (agree, nchk), '']
    for acct in sorted(tot):
        t = tot[acct]
        lines.append('%s: submitted %d placed %d rejected(exchange) %d rejected(sim) %d skipped %d filled %d '
                     'fill-rate %s settled %d wins %d win-rate %s stake %.2f pnl %+.2f open %.2f equity %.2f' % (
                         acct, t['submitted'], t['placed'], t['rejected_exchange'], t['rejected_sim'], t['skip'],
                         t['filled_orders'], ('%.3f' % (t['filled_orders'] / t['placed'])) if t['placed'] else '-',
                         t['settled'], t['wins'], ('%.3f' % (t['wins'] / t['settled'])) if t['settled'] else '-',
                         t['stake'], t['pnl'], t['open_cost'], BANKROLL + t['pnl']))
    lines.append('')
    lines.append('%-10s %-4s %-4s %-4s %6s %6s %5s %6s %7s %7s %5s %7s %9s %8s' % (
        'day', 'acct', 'coin', 'tf', 'placed', 'filled', 'rate', 'settl', 'winrate', 'stake', 'pnl', 'open', 'equity', 'rej/skip'))
    for r in rows:
        lines.append('%-10s %-4s %-4s %-4s %6d %6d %5s %6d %7s %7.2f %+5.2f %7.2f %9.2f %4d/%d' % (
            r['day'], r['acct'], r['coin'], r['tf'], r['placed'], r['filled_orders'], r['fill_rate'], r['settled'],
            r['win_rate'], r['stake'], r['pnl'], r['open_cost'], r['equity_acct_cum'],
            r['rejected_exchange'] + r['rejected_sim'], r['skip']))
    with open(out_txt + '.tmp', 'w') as f:
        f.write('\n'.join(lines) + '\n')
    os.replace(out_txt + '.tmp', out_txt)
    return rows


# ---------------------------------------------------------------- IO: ledger, raw log, logs, truth files
class Ledger:
    def __init__(self, path):
        self.path = path
        self.f = open(path, 'a')

    def write(self, ev):
        self.f.write(json.dumps(ev, separators=(',', ':')) + '\n')

    def flush(self):
        self.f.flush()


def gz_file(path):
    try:
        with open(path, 'rb') as src, gzip.open(path + '.gz', 'wb', 6) as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        os.remove(path)
    except Exception as e:
        log.error('gzip: %s' % type(e).__name__)


def gz_later(path):
    threading.Thread(target=gz_file, args=(path,), daemon=True).start()


def quiet(now):
    """mid-5m: >= 150 s after and >= 60 s before any 5m/15m/1h/4h open (all opens are multiples of 300 s)"""
    return 150 <= now % 300 < 240


class DailyFiles:
    """file per UTC day: switched at the day change (a cheap open), gzipped later at a quiet moment"""

    def __init__(self, d, prefix, ext):
        self.d = d; self.prefix = prefix; self.ext = ext; self.fh = None; self.day = None; self.todo = []
        today = time.strftime('%Y%m%d', time.gmtime())
        for f in sorted(glob.glob(os.path.join(d, prefix + '*' + ext))):
            if not f.endswith(today + ext):
                self.todo.append(f)

    def get(self, t):
        day = time.strftime('%Y%m%d', time.gmtime(t))
        if day != self.day:
            if self.fh:
                self.fh.close()
                self.todo.append(os.path.join(self.d, self.prefix + self.day + self.ext))
            self.fh = open(os.path.join(self.d, self.prefix + day + self.ext), 'a')
            self.day = day
        return self.fh

    def maybe_gz(self, now):
        if self.todo and quiet(now):
            for p in self.todo:
                if os.path.exists(p):
                    gz_later(p)
            self.todo = []

    def flush(self):
        if self.fh:
            self.fh.flush()


class RawLog:
    """r_ms,kind,coin,tf,T,f1..fn  (kinds: M market, T trade print, S order state at decision/ack, Q visible size
    at a live order's level while the token is in BOOK mode, P market-implied result, G socket gap, Z tick change,
    X subscription mode of a market: old,new with B = book, T = trade (prints only), - = not subscribed
    + wall time, socket; K condition id of a market; H socket hole: conn, id, h0, h1 (exchange stamps))"""

    def __init__(self, d):
        self.df = DailyFiles(d, 'raw_', '.csv'); self.n = 0

    def write(self, r, kind, key, f):
        fh = self.df.get(r)
        fh.write('%d,%s,%s,%s,%d,%s\n' % (int(r * 1000), kind, key[0], key[1], key[2],
                                          ','.join('' if x is None else str(x) for x in f)))
        self.n += 1


class BookLog:
    """every book item the engine applies, at the engine clock (ms) it was applied at:
      r_ms,B,coin,tf,T,ud,bids,asks,tick,ts_ms     snapshot; bids/asks 'price:size;...' exactly as received
      r_ms,L,coin,tf,T,ud,side,price,size,ts_ms    one price_change item (BUY = bid side, SELL = ask side)
      r_ms,U,coin,tf,T,ud,why                      the engine forgot the token's book (BOOK-mode change, px drop)
    With the raw log's G rows (socket gaps: a book is stale until its next snapshot) these rows rebuild every ladder
    the engine used: queue start at the ack, post-only check, A's mid rule, market-implied results."""

    def __init__(self, d):
        self.df = DailyFiles(d, 'book_', '.csv'); self.n = 0

    def row(self, r, kind, x, f):
        """x = (coin, tf, T, ud) from TOK / Engine.tok"""
        self.df.get(r).write('%d,%s,%s,%s,%d,%s,%s\n' % (int(r * 1000), kind, x[0][0], x[0][1], x[0][2], x[1], f))
        self.n += 1


BOOKLOG = [None]        # set in main(); tests leave it None


class DayLogHandler(logging.Handler):
    def __init__(self, d):
        super().__init__()
        self.df = DailyFiles(d, 'pattern_limit_bids_', '.log')

    def emit(self, record):
        try:
            fh = self.df.get(time.time())
            fh.write(self.format(record) + '\n'); fh.flush()
        except Exception:
            pass


class TruthTail:
    """follows one truth file (append-only jsonl); official winners -> engine.set_official"""

    def __init__(self, path, kind):
        self.path = path; self.kind = kind; self.off = 0; self.ino = None; self.rows = 0

    def poll(self, E, now, first=False):
        try:
            st = os.stat(self.path)
        except OSError:
            return 0
        if self.ino != st.st_ino or st.st_size < self.off:
            self.off = 0; self.ino = st.st_ino
        if st.st_size == self.off:
            return 0
        cut = now - 20 * 86400; n = 0
        with open(self.path, 'rb') as f:
            if first and self.off == 0:
                self.off = self.seek_back(f, st.st_size, now - TRUTH_BACK)
            f.seek(self.off)
            for line in f:
                if not line.endswith(b'\n'):
                    break
                self.off += len(line)
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                w = d.get('winner')
                if w not in ('Up', 'Down'):
                    continue
                coin = d.get('coin')
                if coin not in COINS:
                    continue
                if self.kind == '5m':
                    tf = '5m'
                elif self.kind == 'mtf':
                    tf = d.get('tf')
                    if tf not in ('15m', '4h'):
                        continue
                else:
                    if d.get('frame') != '1h':
                        continue
                    tf = '1h'
                try:
                    T = int(d['ts'])
                except Exception:
                    continue
                if T < cut:
                    continue
                E.set_official((coin, tf, T), w, 0.0 if first else now, quiet=first)
                n += 1
        self.rows += n
        return n

    @staticmethod
    def seek_back(f, size, target):
        """offset of a line boundary before the first line with ts >= target (binary search on the time-ordered
        file; parsing the whole file is slow)"""
        lo, hi = 0, size
        while hi - lo > 1 << 16:
            mid = (lo + hi) // 2
            f.seek(mid); f.readline()
            line = f.readline()
            try:
                ts = int(json.loads(line)['ts'])
            except Exception:
                return 0                 # unknown layout: read everything
            if ts < target:
                lo = mid
            else:
                hi = mid
        if lo == 0:
            return 0
        f.seek(lo); f.readline()
        return f.tell()


# ---------------------------------------------------------------- IO: markets and websockets
Q = queue.Queue()
MK = {}        # (coin, tf, T) -> dict(up, dn, end, slug, tick, min_size, seen)
TOK = {}       # token -> (coin, tf, T, 'u'/'d')
HAVE = {}
RETRY = {}
AHEAD = {'5m': 2, '15m': 1, '1h': 1, '4h': 1}
LEAD = {'5m': 600, '15m': 900, '1h': 900, '4h': 900}
KEEP_AFTER_END = 150
PING_EVERY = 3          # the PONG watermark of a quiet socket holds the merge back
STALE_S = 30
SILENT_MIN, SILENT_MAX, SILENT_K = 60, 900, 60
PENDING_S = 45
CHUNK = 24
SOCKOPT = ()   # no SO_RCVBUF: setting it turns off TCP autotuning
log = logging.getLogger('pattern_limit_bids')


def brief(e):
    """error text for the log; a file error is reduced to its type, because its text holds the full path"""
    return type(e).__name__ if isinstance(e, OSError) and e.filename else str(e)
# demand-driven subscriptions
PRE_BOOK = 6                        # s before an open: BOOK mode (the decision and the ack need the full ladder) ...
                                    # time to connect and get the first frame
OPEN_GRACE = 2                      # ... until 2 s after the open (engine clock), then while a unit is undecided or
POST_BOOK = DEC_TIMEOUT + LAT + 3   #     an order is not acked yet, at most until 3 s after the last possible ack
PROXY_PRE = 10                      # s before a market's end: BOOK mode for its market-implied result, until known
                                    # (no 10 s re-subscribe any more; the price_change items keep the book)
LIVE_KEYS = frozenset()             # markets with a pending or live order   } published by the engine thread
RESOLVED = frozenset()              # markets whose result the engine knows  } every 0.2 s (plan() reads them)
DECIDING = frozenset()              # markets with an undecided unit or an order not acked yet }
ECLOCK = [0.0]                      # engine clock                           }
MODE = {}                           # (coin, tf, T) -> (mode 'B' | 'T', socket name) (roller thread)
PX_REBOOK = collections.deque()     # series whose px books a trade-socket gap made stale (engine -> roller)


def windows(tf, t):
    if tf == '4h':
        cur = win4h(t); out = [cur]; x = cur
        for k in range(1, 12):
            w = win4h(cur + 3600 * k)
            if w > x:
                out.append(w); x = w
            if len(out) > AHEAD[tf]:
                break
    else:
        s = SPAN[tf]; cur = int(t) // s * s
        out = [cur + s * j for j in range(AHEAD[tf] + 1)]
    return [out[0]] + [w for w in out[1:] if w - t <= LEAD[tf]]


def slug_of(coin, tf, T):
    return '%s-updown-%s-%d' % (coin, tf, T)


def iso_ts(s):
    try:
        return int(dt.datetime.fromisoformat(str(s).replace('Z', '+00:00')).timestamp())
    except Exception:
        return None


_SESS = []


def fetch(tf, T, coins):
    import requests
    want = {slug_of(c, tf, T): c for c in coins}
    out = {}
    try:
        if not _SESS:                   # one keep-alive session (market thread only), not a TLS handshake per call
            _SESS.append(requests.Session())
        r = _SESS[0].get(GAMMA, params=[('slug', s) for s in want] + [('limit', 20)], headers=HDR, timeout=10)
        evs = r.json() if r.status_code == 200 else []
    except Exception as e:
        log.error('gamma %s %d: %s' % (tf, T, brief(e)[:80]))
        try:
            _SESS.pop().close()
        except Exception:
            pass
        return out
    for ev in evs if isinstance(evs, list) else []:
        c = want.get(ev.get('slug'))
        if not c or not ev.get('markets'):
            continue
        m = ev['markets'][0]
        try:
            tk = json.loads(m.get('clobTokenIds') or '[]'); ou = json.loads(m.get('outcomes') or '[]')
        except Exception:
            continue
        if len(tk) < 2 or len(ou) < 2:
            continue
        st = iso_ts(m.get('eventStartTime') or ev.get('startTime'))
        en = iso_ts(m.get('endDate') or ev.get('endDate'))
        if st is None and en is not None and tf != '4h':
            st = en - SPAN[tf]
        if st != T:
            log.error('reject %s %s: start %s != %d' % (c, tf, st, T))
            continue
        ui = ou.index('Up') if 'Up' in ou else 0
        out[c] = dict(up=str(tk[ui]), dn=str(tk[1 - ui]), end=en or end_of(tf, T), slug=ev.get('slug'),
                      tick=float(m.get('orderPriceMinTickSize') or 0.01), min_size=float(m.get('orderMinSize') or 5),
                      cid=str(m.get('conditionId') or ''))       # for the data-api backfill of holes
    return out


class LeanWS:
    """a minimal RFC 6455 websocket client for the market channel.  websocket-client was too slow per
    frame; this reader takes many frames out of one buffer.  Frames: text/binary (with continuation), ping ->
    pong, pong, close.  Client frames are masked (RFC 6455 5.3).  Sends are serialised by a lock."""
    GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'

    def __init__(self, sock=None, buf=b''):
        self.sock = sock; self.buf = bytearray(buf); self.wl = threading.Lock(); self.closed = False
        self.frag = None; self.frag_op = 0

    @classmethod
    def connect(cls, url, timeout=15.0):
        import ssl
        u = url.split('://', 1)[1]
        host, path = (u.split('/', 1) + [''])[:2]
        raw = socket.create_connection((host, 443), timeout=timeout)
        try:
            s = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            rest = cls.handshake(s, host, path)
            s.settimeout(1.0)
            return cls(s, rest)
        except Exception:
            raw.close()
            raise

    @classmethod
    def handshake(cls, s, host, path, key=None):
        """HTTP upgrade on a connected socket; returns the bytes received after the header (first frames)"""
        import base64
        key = key or base64.b64encode(os.urandom(16)).decode()
        req = ('GET /%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
               'Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\nUser-Agent: %s\r\n\r\n'
               % (path, host, key, HDR['User-Agent']))
        s.sendall(req.encode())
        resp = b''
        while b'\r\n\r\n' not in resp:
            c = s.recv(4096)
            if not c:
                raise ConnectionError('handshake: connection closed')
            resp += c
            if len(resp) > 65536:
                raise ConnectionError('handshake: header too long')
        head, rest = resp.split(b'\r\n\r\n', 1)
        lines = head.decode('latin-1').split('\r\n')
        if ' 101 ' not in lines[0] + ' ':
            raise ConnectionError('handshake: ' + lines[0][:60])
        hd = {k.strip().lower(): v.strip() for k, v in (x.split(':', 1) for x in lines[1:] if ':' in x)}
        if hd.get('sec-websocket-accept') != cls.accept(key):
            raise ConnectionError('handshake: bad Sec-WebSocket-Accept')
        return rest

    @classmethod
    def accept(cls, key):
        import base64, hashlib
        return base64.b64encode(hashlib.sha1((key + cls.GUID).encode()).digest()).decode()

    @staticmethod
    def encode(opcode, payload, mask=None):
        """one client frame (FIN set, masked)"""
        if isinstance(payload, str):
            payload = payload.encode()
        n = len(payload)
        if n < 126:
            h = struct.pack('!BB', 0x80 | opcode, 0x80 | n)
        elif n < 65536:
            h = struct.pack('!BBH', 0x80 | opcode, 0x80 | 126, n)
        else:
            h = struct.pack('!BBQ', 0x80 | opcode, 0x80 | 127, n)
        m = mask if mask is not None else os.urandom(4)
        k = int.from_bytes((m * (n // 4 + 1))[:n], 'big') if n else 0
        body = (int.from_bytes(payload, 'big') ^ k).to_bytes(n, 'big') if n else b''
        return h + m + body

    def send_frame(self, opcode, payload):
        data = self.encode(opcode, payload)
        with self.wl:
            if self.closed:
                raise ConnectionError('socket is already closed')
            self.sock.sendall(data)

    def send(self, text):
        self.send_frame(0x1, text)

    def close(self):
        if not self.closed:
            try:
                self.send_frame(0x8, struct.pack('!H', 1000))
            except Exception:
                pass
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

    def parse(self):
        """cut every complete frame out of the buffer: [(opcode, payload bytes)]; data frames are reassembled"""
        out = []; b = self.buf; i = 0; L = len(b)
        while L - i >= 2:
            b0 = b[i]; b1 = b[i + 1]; n = b1 & 0x7f; hl = 2
            if n == 126:
                if L - i < 4:
                    break
                n = struct.unpack_from('!H', b, i + 2)[0]; hl = 4
            elif n == 127:
                if L - i < 10:
                    break
                n = struct.unpack_from('!Q', b, i + 2)[0]; hl = 10
            mk = None
            if b1 & 0x80:
                if L - i < hl + 4:
                    break
                mk = bytes(b[i + hl:i + hl + 4]); hl += 4
            if L - i < hl + n:
                break
            p = bytes(b[i + hl:i + hl + n]); i += hl + n
            if mk:
                k = int.from_bytes((mk * (n // 4 + 1))[:n], 'big') if n else 0
                p = (int.from_bytes(p, 'big') ^ k).to_bytes(n, 'big') if n else b''
            op = b0 & 0x0f; fin = b0 & 0x80
            if op >= 0x8:
                out.append((op, p))                      # control frames are never fragmented
            elif op == 0x0:
                if self.frag is not None:
                    self.frag += p
                    if fin:
                        out.append((self.frag_op, bytes(self.frag))); self.frag = None
            elif fin:
                out.append((op, p))
            else:
                self.frag = bytearray(p); self.frag_op = op
        if i:
            del b[:i]
        return out

    def frames(self):
        """generator of (opcode, payload) until the peer closes; socket.timeout between chunks is ignored"""
        for f in self.parse():
            yield f
        while not self.closed:
            try:
                c = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError as e:
                if self.closed:
                    return
                raise ConnectionError(str(e) or type(e).__name__)
            if not c:
                raise ConnectionError('Connection to remote host was lost.')
            self.buf += c
            for f in self.parse():
                yield f


ASSET_RE = re.compile(r'"asset_id"\s*:\s*"([0-9]+)"')


class Conn:
    """one market socket for a group of (coin, timeframe) series.  a single socket carries every series; it subscribes only the tokens
    plan() wants     (self.want), connects only when it wants one, and drops book/price_change frames without a BOOK-mode token"""

    def __init__(self, name, series, role='trade'):
        self.series = frozenset(series); self.name = name; self.err = ''; self.ws = None
        self.role = role                  # 'trade' (opens + live orders of its series) or 'px' (results)
        self.conn = 0.0; self.last_msg = 0.0; self.last_data = 0.0
        self.resub = False; self.pending = {}; self.reconn = 0; self.nmsg = 0
        self.want = set()                 # tokens needed now (roller: plan / apply_plan)
        self.book_toks = frozenset()      # tokens in BOOK mode (read by the socket thread's prefilter)
        self.subbed = set()               # tokens subscribed on the open socket
        self.sub_since = 0.0; self.nprefilt = 0; self.nall = 0
        self.pings = collections.deque()  # send times of the PINGs not answered yet (FIFO)
        self.wm_put = 0.0                 # wall time of the last watermark item from a prefiltered frame
        self.lk = threading.Lock()

    def tokens(self):
        """wanted tokens, nearest market first (called from the socket thread too: MK may shrink meanwhile)"""
        now = time.time(); out = []
        for t in list(self.want):
            k = TOK.get(t)
            out.append((abs(k[2] - now) if k else 1e18, k[2] if k else 0, t))
        return [t for _, _, t in sorted(out)]

    def mine(self, t):
        return t in self.want

    def send(self, obj, what):
        try:
            self.ws.send(json.dumps(obj))
            return True
        except Exception as e:
            log.error('%s %s: %s' % (self.name, what, brief(e)[:80]))
            return False

    def sub_done(self, toks):
        t0 = time.time()
        for t in toks:
            k = TOK.get(t)
            if k is not None and MK.get(k[:3], {}).get('end', 0) > t0:
                self.pending[t] = t0

    def subscribe(self, toks, what='subscribe+'):
        """operation subscribe on the open socket (a new token, or a re-subscribe: the server re-sends the book)"""
        for i in range(0, len(toks), CHUNK):
            part = toks[i:i + CHUNK]
            if not self.send({'assets_ids': part, 'operation': 'subscribe'}, what):
                self.resub = True
                return False
            if not self.subbed:
                self.sub_since = time.time()
            self.subbed.update(part)
            self.sub_done(part)
        return True

    def unsubscribe(self, toks):
        if self.send({'assets_ids': toks, 'operation': 'unsubscribe'}, 'unsubscribe'):
            for t in toks:
                self.subbed.discard(t); self.pending.pop(t, None)

    def on_open(self, ws):
        self.conn = time.time(); self.last_msg = time.time(); self.last_data = time.time(); self.nmsg = 0
        self.pings.clear()
        with self.lk:
            toks = self.tokens()
            if not toks:
                self.resub = True
                return
            if self.send({'assets_ids': toks[:CHUNK], 'type': 'market'}, 'subscribe'):
                self.resub = False
                self.subbed = set(toks[:CHUNK]); self.sub_since = time.time()   # the rest: next apply_plan
                self.sub_done(toks[:CHUNK])
                if self.reconn:
                    log.info('%s reconnected: %d tokens' % (self.name, len(toks)))

    def on_close(self, ws, code, reason):
        self.conn = 0.0
        if code or reason:
            self.err = ('close %s %s' % (code, reason))[:80]

    def on_error(self, ws, e):
        self.err = str(e)[:80]

    def on_message(self, ws, msg):
        r = time.time()
        self.last_msg = r
        if isinstance(msg, (bytes, bytearray)):
            msg = msg.decode('utf-8', 'replace')     # C decode instead of the pure-Python UTF-8 check
        if msg == 'PONG':                # every frame the server sent before our PING has now been read
            if self.pings:               # the raw PING time and the socket; the merge subtracts WM_MARGIN
                Q.put(('wm', r, self.pings.popleft(), self.name))
            return
        if not msg or msg[0] not in '[{':
            return
        self.last_data = r; self.nmsg += 1; self.nall += 1
        ids = ASSET_RE.findall(msg)      # the frame's token ids, found in C
        if self.pending:                 # a subscribed token has spoken; checked here, not after the queue
            for t in ids:
                self.pending.pop(t, None)
        bk = self.book_toks              # prefilter: only prints/tick changes, or frames of a BOOK-mode token
        if (ids and '"last_trade_price"' not in msg and '"tick_size_change"' not in msg
                and not any(t in bk for t in ids)):
            self.nprefilt += 1
            if r - self.wm_put >= 1.0:   # a dropped frame still tells how far this socket's stream has come
                m = TS_RE.search(msg)
                if m:
                    self.wm_put = r
                    x = m.group(1)
                    Q.put(('wm', r, int(x) / (1000.0 if len(x) >= 13 else 1.0), self.name))
            return
        Q.put(('msg', r, msg, self, bk))  # parse in the engine thread, keep the socket read loop fast

    def gap(self, why, toks=()):
        """one item per socket drop; the merge turns it into GAPs (trade sockets) or unbooks (px) after the
        frames this socket delivered before the drop, and into a HOLE row once the socket's stream is back"""
        self.reconn += 1
        why = why.replace(',', ';').replace('\n', ' ')
        Q.put(('cgap', time.time(), self.name, why, tuple(toks)))
        log.error('%s gap: %s' % (self.name, why))

    def close(self, why):
        self.err = 'closed by bot: ' + why
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:
            pass

    def busy(self, now=None):
        """subscribed for > 90 s to a market that is open now"""
        n = now or time.time()
        if not self.subbed or n - self.sub_since < 90:
            return False
        for t in list(self.subbed):
            k = TOK.get(t)
            d = MK.get(k[:3]) if k else None
            if d and k[2] <= n < d['end']:
                return True
        return False

    def silent_limit(self, now):
        rate = self.nmsg / max(1.0, now - self.conn)
        return min(SILENT_MAX, max(SILENT_MIN, SILENT_K / max(rate, 1e-9)))

    def health(self, now):
        conn = self.ws is not None and self.conn
        if conn and self.resub and self.want:
            self.close('map filled after empty connect')
        elif conn and now - self.last_msg > STALE_S:
            self.close('no message for %d s' % (now - self.last_msg))
        elif conn and now - self.conn > SILENT_MIN and now - self.last_data > self.silent_limit(now) and self.busy(now):
            self.close('silent %d s > %d s' % (now - self.last_data, self.silent_limit(now)))
        elif conn:
            late = [t for t, t0 in list(self.pending.items()) if now - t0 > PENDING_S]
            if len(late) >= 4 and len(late) * 2 > max(1, len(self.pending)):
                self.pending.clear()
                self.close('%d subscribed tokens silent for %d s' % (len(late), PENDING_S))
            else:
                for t in late:
                    self.pending.pop(t, None)

    def handle(self, ws, op, p):
        """one frame from LeanWS; False on a close frame"""
        if op in (0x1, 0x2):
            self.on_message(ws, p)
        elif op == 0x9:                                  # server ping -> pong
            self.last_msg = time.time()
            try:
                ws.send_frame(0xA, p)
            except Exception:
                pass
        elif op == 0xA:
            self.last_msg = time.time()
        elif op == 0x8:
            code = struct.unpack('!H', p[:2])[0] if len(p) >= 2 else ''
            self.err = ('close %s %s' % (code, p[2:].decode('utf-8', 'replace'))).strip()[:80]
            return False
        return True

    def run(self):
        delay = 2
        while True:
            while not self.want:         # connect only when the series needs a token
                time.sleep(0.5)
            t0 = time.time()
            self.err = ''; ws = None
            try:
                ws = LeanWS.connect(WS_URL)                   # own reader
                self.ws = ws
                self.on_open(ws)
                for op, p in ws.frames():
                    if not self.handle(ws, op, p):
                        break
            except Exception as e:
                if not self.err:
                    self.err = str(e)[:80]
            finally:
                if ws is not None:
                    ws.close()
            self.conn = 0.0
            with self.lk:
                had = bool(self.subbed) or bool(self.want)
                toks = tuple(self.subbed)
                self.subbed = set(); self.pending = {}
            if had:
                self.gap('socket ended: ' + (self.err or 'no reason'), toks)
            else:
                log.info('%s idle socket ended: %s' % (self.name, self.err or 'no reason'))
            # a connection that delivered data is reopened after 1 s; failures without data back off to 30 s
            delay = 1 if self.nmsg > 0 or time.time() - t0 > 120 else min(max(delay, 1) * 2, 30)
            time.sleep(delay)


# one socket per timeframe for the markets being opened and the live orders, so a
# 5m burst cannot gap the 1h / 4h orders, plus one socket
# 'px' for the end windows (market-implied results), which never hold a live order (every W < the market's span).
SOCKET_GROUPS = {tf: [(c, tf) for c in COINS] for tf in TFS}
CONNS = {g: Conn(g, ser) for g, ser in SOCKET_GROUPS.items()}
CONNS['px'] = Conn('px', [(c, tf) for tf in TFS for c in COINS], role='px')
GROUP = {s: g for g, ser in SOCKET_GROUPS.items() for s in ser}   # series -> its trade socket
SERIES = list(GROUP)


def pinger():
    while True:
        time.sleep(PING_EVERY)
        for c in CONNS.values():
            if c.ws is not None and c.conn:
                try:
                    c.pings.append(time.time())
                    c.ws.send('PING')
                except Exception:
                    pass


def roll_markets(now):
    for tf in TFS:
        for T in windows(tf, now):
            have = HAVE.setdefault((tf, T), set())
            miss = [c for c in COINS if c not in have]
            if not miss:
                continue
            nxt, delay = RETRY.get((tf, T), (0, 5))
            if now < nxt:
                continue
            got = fetch(tf, T, miss)
            for c, d in got.items():
                d['seen'] = now; MK[(c, tf, T)] = d; have.add(c)
                TOK[d['up']] = (c, tf, T, 'u'); TOK[d['dn']] = (c, tf, T, 'd')
                Q.put(('market', time.time(), (c, tf, T), d))     # subscribed by plan() when needed
            if len(have) < len(COINS):
                RETRY[(tf, T)] = (now + delay, min(delay * 2, 120))
            else:
                RETRY.pop((tf, T), None)
            time.sleep(0.2)
    gone = [k for k, d in MK.items() if d['end'] + KEEP_AFTER_END < now]
    for k in gone:
        d = MK.pop(k)
        for t in (d['up'], d['dn']):
            TOK.pop(t, None)
            for cn in CONNS.values():
                cn.pending.pop(t, None)
        Q.put(('drop', time.time(), k))                  # apply_plan unsubscribes the gone tokens
    for key in [x for x in HAVE if x[1] + 2 * 14400 < now]:
        HAVE.pop(key, None); RETRY.pop(key, None)


def plan(now, eclock=None, live=None, resolved=None, deciding=None):
    """the tokens each series needs now.  BOOK mode (full ladder: book and price_change frames parsed):
    from PRE_BOOK s before the open until OPEN_GRACE s after it, and longer while a unit of the market is undecided
    or an order is not acked yet (at most POST_BOOK s after the open); and from PROXY_PRE s before the end until the
    market's result is known (at most PROXY_WIN s after the end).  TRADE mode (prints only): while the engine has a
    pending or live order on the market.  A window opens on the wall clock (subscribe early) and closes on the engine
    clock (never unsubscribe before the engine has processed everything up to the window's end).
    the open window and the live orders go to the market's timeframe socket, the end window
    to the 'px' socket (a live order is never in an end window: every W is shorter than the market's span; if one
    were, it stays on its timeframe socket in BOOK mode).  No periodic re-subscribe any more.
    Returns want {socket: set(tokens)}, book {socket: set(tokens)}."""
    ec = ECLOCK[0] if eclock is None else eclock
    live = LIVE_KEYS if live is None else live
    res = RESOLVED if resolved is None else resolved
    dec = DECIDING if deciding is None else deciding
    want = collections.defaultdict(set); book = collections.defaultdict(set)
    for k, d in list(MK.items()):
        T = k[2]; e = d['end']; toks = (d['up'], d['dn'])
        bm = T - PRE_BOOK <= now and ec < T + POST_BOOK and (ec < T + OPEN_GRACE or k in dec)
        pm = e - PROXY_PRE <= now and ec < e + PROXY_WIN and k not in res
        if bm or k in live:
            g = GROUP[k[:2]]
            want[g].update(toks)
            if bm or pm:
                book[g].update(toks)
        elif pm:
            want['px'].update(toks); book['px'].update(toks)
    return want, book


def apply_plan(now, want, book):
    """roller thread: set each socket's wanted and BOOK-mode tokens, then subscribe / re-subscribe / unsubscribe.
    A token entering or leaving BOOK mode gets an 'unbook' item first (through its socket's stream): the engine
    forgets its book, so a book is only used after the fresh snapshot that the (re-)subscribe brings.
    after a trade-socket gap the px books of its series are stale (the engine's gap is per series): they are
    re-subscribed once for a fresh snapshot (PX_REBOOK)."""
    for k in [k for k in list(MODE) if k not in MK]:
        MODE.pop(k, None)
    where = {}
    for g in CONNS:
        for t in want.get(g, ()):
            where[t] = g
    for k in list(MK):
        d = MK.get(k)
        if d is None:
            continue
        g = where.get(d['up'])
        m = '-' if g is None else ('B' if d['up'] in book.get(g, ()) else 'T')
        old, og = MODE.get(k, ('-', ''))
        if (m, g or '') != (old, og):
            MODE[k] = (m, g or '')
            Q.put(('xmode', now, k, old, m, g or og))
    reb = set()
    while PX_REBOOK:
        reb.add(PX_REBOOK.popleft())
    for g, cn in CONNS.items():
        w = set(want.get(g, ())); b = frozenset(book.get(g, ()))
        with cn.lk:
            old_b = cn.book_toks
            enter = b - old_b; leave = old_b - b
            for t in enter:
                Q.put(('unbook', now, t, g))
            cn.book_toks = b
            for t in leave:
                Q.put(('unbook', now, t, g))
            cn.want = w
            if not (cn.ws is not None and cn.conn and not cn.resub):
                continue                                   # on_open subscribes cn.want
            add = [t for t in cn.tokens() if t not in cn.subbed]
            again = [t for t in enter if t in cn.subbed]
            if reb and cn.role == 'px':
                again += [t for t in cn.subbed if t in b and t not in again and TOK.get(t, ('', ''))[:2] in reb]
            drop = [t for t in cn.subbed if t not in w]
            if add:
                cn.subscribe(add)
            if again:
                cn.subscribe(again, 'refresh-book')
            if drop:
                cn.unsubscribe(drop)


def market_roller():
    """gamma lookups in their own thread (a slow or timed-out gamma request used to block the subscriptions,
    and new windows appear exactly at the opens)"""
    while True:
        try:
            roll_markets(time.time())
        except Exception as e:
            log.error('markets: %s %s' % (type(e).__name__, brief(e)[:120]))
        time.sleep(1)


def roller():
    while True:
        try:
            now = time.time()
            apply_plan(now, *plan(now))                 # no open_refresh (it re-sent every book in the burst)
            for cn in CONNS.values():
                cn.health(now)
        except Exception as e:
            log.error('roller: %s %s' % (type(e).__name__, brief(e)[:120]))
        time.sleep(0.5)


def rss_mib():
    try:
        with open('/proc/self/status') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) / 1024.0
    except Exception:
        pass
    return -1.0


def parse_msg(E, r, msg, cn, bk=None, xt=False):
    """one websocket text frame -> engine calls (engine thread).  bk: the socket's BOOK-mode tokens when the
    frame was received; book and price_change items of other tokens are ignored (their frames are not all delivered,
    so a ladder built from them would be wrong).  Prints and tick changes are always used.  bk None = all tokens.
    xt: the engine is ticked at each item's exchange `timestamp` and the item is applied at the
    engine clock (an item without a timestamp at the current engine clock); r stays the receive time (lag only)."""
    try:
        m = json.loads(msg)
    except Exception:
        return
    rr = r
    for it in (m if isinstance(m, list) else [m]):
        if not isinstance(it, dict):
            continue
        et = it.get('event_type') or ''
        if xt:
            try:
                ts = float(it.get('timestamp')) / 1000.0
            except (TypeError, ValueError):
                ts = None
            if ts is not None:
                if ts < E.clock - 1.0:
                    XSTAT['late_items'] += 1
                E.tick(ts)
            else:
                XSTAT['no_ts_items'] += 1
            r = E.clock
        bl = BOOKLOG[0]
        if et == 'price_change':
            for x in it.get('price_changes') or []:
                a = x.get('asset_id')
                if a in E.tok and (bk is None or a in bk) and x.get('price') is not None and x.get('size') is not None:
                    cn.pending.pop(a, None)
                    if bl is not None:           # every item the engine applies
                        bl.row(r, 'L', E.tok[a], '%s,%s,%s,%s' % (x.get('side'), x.get('price'), x.get('size'),
                                                                   it.get('timestamp') or ''))
                    E.on_level(r, a, x.get('side'), x.get('price'), x.get('size'))
        elif et == 'book':
            a = it.get('asset_id')
            if a not in E.tok or (bk is not None and a not in bk):
                continue
            try:
                bids = [(z['price'], z['size']) for z in (it.get('bids') or it.get('buys') or [])]
                asks = [(z['price'], z['size']) for z in (it.get('asks') or it.get('sells') or [])]
            except Exception:
                continue
            cn.pending.pop(a, None)
            if bl is not None:
                bl.row(r, 'B', E.tok[a], '%s,%s,%s,%s' % (';'.join('%s:%s' % z for z in bids),
                                                         ';'.join('%s:%s' % z for z in asks),
                                                         it.get('tick_size') or '', it.get('timestamp') or ''))
            E.on_book(r, a, bids, asks, it.get('tick_size'))
        elif et == 'last_trade_price':
            a = it.get('asset_id')
            if a in E.tok and it.get('price') is not None and it.get('size') is not None:
                try:
                    LAGS.append(rr - float(it.get('timestamp')) / 1000.0)  # receive lag (status only)
                except (TypeError, ValueError):
                    pass
                cn.pending.pop(a, None)
                E.on_trade(r, a, it.get('price'), it.get('size'), it.get('side') or '', it.get('timestamp') or '')
        elif et == 'tick_size_change':
            a = it.get('asset_id')
            if a in E.tok and it.get('new_tick_size'):
                E.on_tick_size(r, a, it.get('new_tick_size'))


LAGS = collections.deque(maxlen=500)    # receive time - exchange time of the last prints
XSTAT = collections.Counter()           # items stamped > 1 s before the engine clock; items without a stamp
WM_MARGIN = 1.0                         # a PONG moves the engine clock to its PING's send time - 1 s
TS_RE = re.compile(r'"timestamp"\s*:\s*"?([0-9]{10,16})')


def lag_q(q):
    v = sorted(LAGS)
    return round(v[min(len(v) - 1, int(q * len(v)))], 2) if v else None


OVERLOAD_LAG = 90.0     # s: the engine this far behind the sockets sheds its backlog
                        # (the prefilter bounds the backlog and the bursts at the opens last only seconds)
OVERLOAD_Q = 30000      # queued items: the same (keeps the RSS bounded)


SHED_SHARE = 0.10       # a socket holding at least this share of the queued frames (and >= SHED_MIN) is shed
SHED_MIN = 500


def shed(E, q, first, series, why='engine_overload'):
    """the engine is too far behind (CPU starvation). Drop the queued websocket frames, keep the control
    items (markets, drops, socket gaps) in order, and mark a gap from the first dropped frame: live orders get GAP
    (prints may have been missed), orders acked inside the span are rejected (stale book), and every book stays stale
    until a new snapshot arrives.  Returns (dropped frames, receive time of the first, of the last).
    only the sockets that fill the backlog are shed, so a 5m / px open burst no longer gaps the
    1h / 4h orders.  Each shed socket gets a hole through the merge (trade socket: GAP rows on its series, named
    'hole ...'; px: its books forgotten), closed by its next stamp; its queued frames and watermarks are dropped; the
    other sockets' frames and every control item go on through the merge.  If every socket is shed, the merge is
    flushed and the engine clock moves to the last dropped stamp."""
    r0 = r1 = first[1]
    with q.mutex:                       # take the whole backlog at once
        items = list(q.queue)
        q.queue.clear()
    items = [first] + items
    cnt = collections.Counter(MG.name(ev) for ev in items if ev[0] == 'msg')
    tot = sum(cnt.values())
    heavy = set(g for g, c in cnt.items() if c >= max(SHED_MIN, SHED_SHARE * tot)) or set(cnt)
    full = heavy >= set(cnt)
    if full:
        MG.flush(E)                     # frames received before the backlog are applied first
    for g in sorted(heavy):
        cn = CONNS.get(g)
        MG.put(E, ('cgap', r0, g, why, tuple(cn.subbed) if cn is not None else ()))
    n = 0; xs = []; kept = 0
    for ev in items:
        k = ev[0]; g = MG.name(ev)
        if k in ('msg', 'wm') and g in heavy:
            if k == 'msg':
                n += 1; r1 = max(r1, ev[1]); xs.append(ev)
            continue
        if k == 'msg':
            kept += 1
        else:
            r1 = max(r1, ev[1])
        MG.put(E, ev)
    if full:
        MG.flush(E)
        ts = [int(x) / (1000.0 if len(x) >= 13 else 1.0) for ev in xs[-50:] for x in TS_RE.findall(ev[2] or '')]
        if ts:
            E.tick(max(ts))             # the dropped frames were stamped up to here
    else:
        MG.release(E)
    E._emit(dict(ev='OVERLOAD', dropped=n, kept=kept, sockets={g: cnt[g] for g in sorted(heavy)},
                 r_first=round(r0, 3), r_last=round(r1, 3)), E.clock)
    return n, r0, r1


UNTIMED = ('unbook', 'xmode')   # control items that do not move the engine clock (state only)


def run_item(E, ev):
    """one queue item on the exchange clock.  Frames tick the engine at their own stamps (parse_msg xt);
    a PONG watermark ticks it to its PING's send time; control items (markets, drops, gaps) act at the engine clock,
    never at the wall clock (the stream may still hold older frames).  main() hands the items to the merge
    (MG), which calls this in exchange-time order across the sockets."""
    k = ev[0]
    if k == 'msg':
        parse_msg(E, ev[1], ev[2], ev[3], ev[4] if len(ev) > 4 else None, xt=True)
    elif k == 'wm':
        E.tick(ev[2] - WM_MARGIN if len(ev) > 3 else ev[2])     # items carry the raw stamp and the socket
    elif k == 'cgap':
        MG.gap(E, ev)
    elif k in UNTIMED:
        dispatch(E, ev)
    else:
        dispatch(E, (k, E.clock) + tuple(ev[2:]))


class Merge:
    """the sockets' items merged into ONE exchange-time stream.  Each socket delivers its own
    frames in server order; a socket's watermark is the latest exchange stamp it has delivered (frames, the stamps of
    prefiltered frames, and PONGs: the PING's send time).  A frame is applied only when every other socket that is
    connected and subscribed has passed its stamp (min of the watermarks - WM_MARGIN), smallest stamp first, so a
    print never reaches the engine after a later-stamped item of another socket (the cancel at T + W + 0.5 s and the
    ack stay exact).  A socket without a watermark (just reconnected) does not hold the others back; a head item that
    waited MERGE_WAIT s of wall time, or more than MERGE_MAX buffered items, is released anyway (counted: forced).
    Socket drops: the drop item waits in its socket's order, then trade sockets give GAPs (Engine.on_gap per
    series, hole id and first stamp in the reason), the px socket forgets its books; when the socket's stream is back
    (its first stamp >= the hole's start) a HOLE ledger row gives h0 (last stamp before the drop) and h1."""

    def __init__(self):
        self.buf = collections.defaultdict(collections.deque)   # socket -> deque of (stamp, receive time, item)
        self.wm = {}; self.last = {}; self.hole = {}; self.nh = collections.Counter()
        self.forced = 0; self.holes = 0; self.hole_s = 0.0; self.n = 0

    @staticmethod
    def name(ev):
        k = ev[0]
        if k == 'msg':
            return getattr(ev[3], 'name', '_')
        if k in ('wm', 'cgap'):
            return ev[3] if k == 'wm' else ev[2]
        if k == 'unbook':
            return ev[3] if len(ev) > 3 else '_'
        if k == 'xmode':
            return ev[5] if len(ev) > 5 else '_'
        return None

    def _seen(self, E, g, s):
        if s is None:
            return
        if self.wm.get(g) is None or s > self.wm[g]:
            self.wm[g] = s
        if s > self.last.get(g, -1e18):
            self.last[g] = s
        for h in list(self.hole.get(g, ())):       # a copy: _done removes closed holes from the list
            if h['h1'] is None and s >= h['h0']:
                h['h1'] = s
                self._done(E, g, h)

    def _open(self, E, g, why, wall):
        """a drop of socket g: the hole starts at the last stamp g delivered; it ends at g's next stamp"""
        self.nh[g] += 1
        h = dict(id='%s-%d' % (g, self.nh[g]), h0=self.last.get(g, E.clock), h1=None, why=why, wall0=wall,
                 applied=False, oids=[], keys=[])
        self.hole.setdefault(g, []).append(h)
        self.wm[g] = None
        return h

    def _done(self, E, g, h):
        """HOLE row once the drop was applied (orders known) and the socket's stream is back (h1 known)"""
        if not h['applied'] or h['h1'] is None:
            return
        self.hole[g].remove(h)
        if not self.hole[g]:
            del self.hole[g]
        h1 = h['h1']; self.holes += 1; self.hole_s += h1 - h['h0']
        E._emit(dict(ev='HOLE', id=h['id'], conn=g, h0=round(h['h0'], 3), h1=round(h1, 3),
                     dur=round(h1 - h['h0'], 3), why=h['why'][:80], oids=h['oids'],
                     keys=[list(k) for k in h['keys']], wall0=round(h['wall0'], 3)), E.clock)
        E._raw(E.clock, 'H', ('-', g, 0), h['id'], round(h['h0'], 3), round(h1, 3), len(h['oids']))

    def put(self, E, ev):
        """one queue item (engine thread)"""
        g = self.name(ev)
        k = ev[0]
        if g is None:                   # markets and drops: at the engine clock now (they do not depend on a socket)
            run_item(E, ev)
            return
        if k == 'wm':
            self._seen(E, g, ev[2])
            return
        if k == 'msg':
            m = TS_RE.search(ev[2] or '')
            s = int(m.group(1)) / (1000.0 if len(m.group(1)) >= 13 else 1.0) if m else self.last.get(g, E.clock)
            self._seen(E, g, s)
        else:
            s = self.last.get(g, E.clock)
            if k == 'cgap':                 # the hole opens now (the next stamp of g closes it); applied in g's order
                ev = tuple(ev[:5]) + ((),) * (5 - len(ev)) + (self._open(E, g, ev[3], ev[1]),)
        self.buf[g].append((s, ev[1], ev)); self.n += 1

    def horizon(self):
        """min watermark of the sockets that are connected, subscribed and have a watermark"""
        h = None
        for g, cn in CONNS.items():
            w = self.wm.get(g)
            if w is not None and cn.conn and cn.subbed:
                h = w if h is None else min(h, w)
        return None if h is None else h - WM_MARGIN

    def release(self, E, now=None, force=False):
        now = time.time() if now is None else now
        G = self.horizon()
        while True:
            best = None; bs = None
            for g, b in self.buf.items():
                if b and (bs is None or b[0][0] < bs):
                    best = g; bs = b[0][0]
            if best is None:
                break
            s, r, ev = self.buf[best][0]
            if not force and G is not None and s > G:
                if now - r < MERGE_WAIT and self.n <= MERGE_MAX:
                    break
                self.forced += 1
            self.buf[best].popleft(); self.n -= 1
            run_item(E, ev)
        if G is not None and G > E.clock:
            E.tick(G)

    def flush(self, E):
        self.release(E, force=True)

    def reset_wm(self):
        self.wm = {}

    def gap(self, E, ev):
        """ev = ('cgap', wall, socket, why, tokens subscribed at the drop[, hole]), applied in the socket's order"""
        g = ev[2]; why = ev[3]; toks = ev[4] if len(ev) > 4 else ()
        h = ev[5] if len(ev) > 5 else self._open(E, g, why, ev[1])      # run_item directly: open it now
        cn = CONNS.get(g)
        if cn is not None and cn.role == 'px':
            keys = set(); oids = []
            for t in toks:
                x = E.tok.get(t)
                if x is not None:
                    keys.add(x[0])
                    if t in E.books:
                        del E.books[t]
                        if BOOKLOG[0] is not None:
                            BOOKLOG[0].row(E.clock, 'U', x, 'px_gap')
        else:
            series = cn.series if cn is not None else frozenset(SERIES)
            oids = sorted(o for key, s in E.by_mk.items() if key[:2] in series for o in s)
            keys = set(E.orders[o]['key'] for o in oids if o in E.orders)
            for coin, tf in sorted(series):
                E.on_gap(E.clock, coin, tf, 'hole %s h0=%.3f %s' % (h['id'], h['h0'], why))
            PX_REBOOK.extend(sorted(series))
        h['oids'] = oids; h['keys'] = sorted(keys); h['applied'] = True
        self._done(E, g, h)


MERGE_WAIT = 45.0       # s (wall): a stalled socket holds the others back at most this long (health closes it at 30 s)
MERGE_MAX = 20000       # buffered items: the same (keeps the RSS bounded)
MG = Merge()


def dispatch(E, ev):
    k = ev[0]; r = ev[1]
    if k == 'msg':
        parse_msg(E, r, ev[2], ev[3], ev[4] if len(ev) > 4 else None)
    elif k == 'unbook':
        x = E.tok.get(ev[2])
        if E.books.pop(ev[2], None) is not None and x is not None and BOOKLOG[0] is not None:
            BOOKLOG[0].row(E.clock, 'U', x, 'mode')       # logged, so the ladders can be rebuilt
        # the token entered or left BOOK mode: wait for a fresh snapshot
    elif k == 'xmode':
        E._raw(E.clock, 'X', ev[2], ev[3], ev[4], round(r, 3), *(ev[5:6]))   # engine clock + wall; + socket
    elif k == 'pc':
        for a, sd, p, s in ev[2]:
            if p is not None and s is not None:
                E.on_level(r, a, sd, p, s)
    elif k == 'book':
        E.on_book(r, ev[2], ev[3], ev[4], ev[5])
    elif k == 'trade':
        E.on_trade(r, ev[2], ev[3], ev[4], ev[5], ev[6])
    elif k == 'tick':
        E.on_tick_size(r, ev[2], ev[3])
    elif k == 'gap':
        E.on_gap(r, ev[2], ev[3], ev[4])
    elif k == 'market':
        d = ev[3]
        new = ev[2] not in E.mk
        E.add_market(r, ev[2], d['up'], d['dn'], d['end'], d['tick'], d['min_size'], d.get('slug', ''))
        if new and d.get('cid'):
            E._raw(r, 'K', ev[2], d['cid'])              # condition id (data-api backfill of holes)
    elif k == 'drop':
        E.drop_market(r, ev[2])


def publish(E):
    """engine thread: what plan() needs from the engine, as immutable snapshots"""
    global LIVE_KEYS, RESOLVED, DECIDING
    LIVE_KEYS = frozenset(E.by_mk)
    DECIDING = frozenset(set(E.pending) | set(o['key'] for o in list(E.orders.values()) if o['st'] == 'PEND'))
    RESOLVED = frozenset(k for k in list(E.mk) if k in E.proxy or (k in E.official and E.official[k][1] <= E.clock))
    ECLOCK[0] = E.clock


_lock = None


def main():
    global _lock
    import oslock as fcntl
    for d in (DATA, RAW_DIR, LOG_DIR, os.path.dirname(LOCK_F)):
        os.makedirs(d, exist_ok=True)
    h = DayLogHandler(LOG_DIR)
    h.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    log.addHandler(h); log.setLevel(logging.INFO)
    for x in ('urllib3', 'requests', 'websocket'):
        logging.getLogger(x).setLevel(logging.WARNING)
    try:
        _lock = open(LOCK_F, 'w')
        fcntl.flock(_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        log.error('another pattern_limit_bids holds the lock - exit')
        return
    if os.environ.get('PAPER_SAFE') != '1':
        log.error('PAPER_SAFE=1 is required - exit')
        return
    cells = load_cells()
    raw = RawLog(RAW_DIR)
    bl = BookLog(RAW_DIR); BOOKLOG[0] = bl          # book items the engine applies
    led = Ledger(LEDGER_F)
    E = Engine(cells, emit=led.write, raw=raw.write, log=log.info)
    t0 = time.time()
    n, k = E.recover(iter_ledger(LEDGER_F), t0)
    led.flush()
    tails = [TruthTail(p, kind) for p, kind in TRUTH_FILES]
    for t in tails:
        t.poll(E, t0, first=True)
    log.info('pattern_limit_bids %s start: ledger %d events, %d open orders cancelled, cells %d, official %d, %s'
             % (VERSION, n, k, len(cells), len(E.official), {a: x.snap() for a, x in E.acct.items()}))
    publish(E)                          # plan() needs the engine clock before the first roller pass; the
                                        # roller registers the markets (the blocking gamma pass here delayed the loop)
    threading.Thread(target=market_roller, daemon=True).start()
    threading.Thread(target=roller, daemon=True).start()
    threading.Thread(target=pinger, daemon=True).start()
    for cn in list(CONNS.values()):
        threading.Thread(target=cn.run, daemon=True).start()
        time.sleep(0.3)
    last = collections.defaultdict(float)
    nev = 0; rep = None; lag = 0.0; n_over = 0; n_drop = 0
    while True:
        try:
            ev = Q.get(timeout=0.1)
        except queue.Empty:
            ev = None
        now = time.time()
        try:
            if ev is not None and ev[0] == 'msg' and (now - ev[1] > OVERLOAD_LAG or Q.qsize() > OVERLOAD_Q):
                d, r0, r1 = shed(E, Q, ev, SERIES)
                n_over += 1; n_drop += d; lag = 0.0
                log.error('overload: %d frames dropped (%.1f s of data, engine lag %.1f s)' % (d, r1 - r0, now - r0))
                # no mass re-subscribe here (it added a burst of book frames at the worst moment); books come
                # back with the next trade's book message and with the re-subscribe around every open
            elif ev is not None:
                lag = now - ev[1]
                MG.put(E, ev); nev += 1        # exchange clock; merged across the sockets
                MG.release(E, now)
            else:
                lag = 0.0                       # no wall-clock tick; the stream (stamps, PONGs) moves the clock
                MG.release(E, now)              # (after a reconnect the new frames carry the new times)
        except Exception as e:
            log.error('engine: %s %s' % (type(e).__name__, brief(e)[:160]))
        if now - last['pub'] >= 0.2:
            last['pub'] = now
            publish(E)
        if now - last['truth'] >= 5:
            last['truth'] = now
            for t in tails:
                try:
                    t.poll(E, now)
                except Exception as e:
                    log.error('truth %s: %s' % (os.path.basename(t.path), brief(e)[:80]))
        if now - last['flush'] >= 1:
            last['flush'] = now
            led.flush(); raw.df.flush(); bl.df.flush()
            raw.df.maybe_gz(now); h.df.maybe_gz(now); bl.df.maybe_gz(now)
        if now - last['status'] >= 10:
            last['status'] = now
            up = sum(1 for c in CONNS.values() if c.conn)
            need = [c for c in CONNS.values() if c.want]           # sockets that want a token now
            nup = sum(1 for c in need if c.conn)
            data_age = now - max(c.last_data for c in CONNS.values())
            msg_age = (now - max(c.last_msg for c in need)) if need else 0.0     # PONG included
            st = dict(t=int(now), version=VERSION, sockets_up=up, sockets=len(CONNS), sockets_needed=len(need),
                      needed_up=nup, tokens_subscribed=sum(len(c.subbed) for c in CONNS.values()),
                      tokens_book=sum(len(c.book_toks) for c in CONNS.values()),
                      frames_prefiltered=sum(c.nprefilt for c in CONNS.values()),
                      frames_received=sum(c.nall for c in CONNS.values()), markets=len(E.mk),
                      books=len(E.books), orders_open=len(E.orders), queue=Q.qsize(), events=nev,
                      data_age_s=round(data_age, 1), engine_lag_s=round(lag, 2), overloads=n_over,
                      dropped_frames=n_drop, rss_mib=round(rss_mib(), 1), raw_rows=raw.n,
                      official=len(E.official), proxies=len(E.proxy), print_lag_p50=lag_q(0.5),
                      print_lag_p90=lag_q(0.9), clock_behind_s=round(now - E.clock, 2),
                      late_items=XSTAT['late_items'], no_ts_items=XSTAT['no_ts_items'],
                      holes=MG.holes, hole_s=round(MG.hole_s, 1), holes_open=sum(len(v) for v in MG.hole.values()),
                      merge_buffered=MG.n, merge_forced=MG.forced, book_rows=bl.n,
                      conns={g: dict(up=bool(c.conn), subbed=len(c.subbed), book=len(c.book_toks),
                                     reconn=c.reconn, wm_behind=(round(now - MG.wm[g], 1)
                                                                 if MG.wm.get(g) is not None else None))
                             for g, c in CONNS.items()},
                      counts=dict(E.n))
            try:
                with open(STATUS_F + '.tmp', 'w') as f:
                    json.dump(st, f)
                os.replace(STATUS_F + '.tmp', STATUS_F)
                if nup * 2 >= len(need) and msg_age < 120 and lag < 2 * OVERLOAD_LAG:
                    with open(HB_F, 'w') as f:
                        f.write(str(int(now)))
            except Exception as e:
                log.error('status: %s' % brief(e)[:80])
            if now - last['log'] >= 600:
                last['log'] = now
                log.info('status %s' % json.dumps(st, separators=(',', ':')))
                if st['rss_mib'] > 150:
                    log.error('RSS %.1f MiB above the memory budget' % st['rss_mib'])
        if now - last['report'] >= 600 and (rep is None or rep.poll() is not None):
            last['report'] = now
            try:
                rep = subprocess.Popen(NICE + [sys.executable, os.path.abspath(__file__), 'report'],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception as e:
                log.error('report: %s' % brief(e)[:80])


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'report':
        build_report()
    else:
        main()
