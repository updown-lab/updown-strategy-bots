#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""two_candle_reversal.py - two PAPER taker pattern bots on Polymarket crypto Up/Down (btc, eth; 5m 15m 1h 4h).

  at_open (A): at the open T, as soon as the k=2 pattern is final (official or market-implied result of the market
                 that just ended), buy the favoured side as a taker on the new market's real book of that poll.
  before_open   (B): at T-120 s, k=2 pattern with the provisional Binance result of the running candle; buy the favoured
                 side of the NEXT market on its real pre-open book; at T log whether the final pattern changed.
Pattern logic: slot-exact last results, oldest first; UU -> Down, DD -> Up.
Fill: 10 USD notional walked over the real asks (<= 0.999), fee from fees.py.  Settlement: official winner.
PAPER ONLY: public gamma / CLOB REST / Binance REST + local truth files.  No keys, no orders.
Usage: two_candle_reversal.py at_open|before_open [--dry MINUTES] | --status"""
import os, re, sys, json, time, math, hashlib, threading, collections
import fees
from paths import DATA_DIR
import oslock as fcntl
import datetime as dt
from zoneinfo import ZoneInfo
import requests

VERSION = 'two_candle_reversal 1.0.1'
VARIANTS = {'at_open': 'of', 'before_open': 'po'}
VARIANT = next((a for a in sys.argv[1:] if a in VARIANTS), None)
MODE = 'dry' if '--dry' in sys.argv else ('status' if '--status' in sys.argv else
                                          'paper')
TAG = 'two_candle_reversal_%s' % VARIANT
BASE = DATA_DIR
OUT = '%s/two_candle_reversal%s/%s' % (BASE, '_dry' if MODE == 'dry' else '', VARIANT)
LED = OUT + '/ledger.jsonl'
HBJ = OUT + '/heartbeat.json'
FIRSTF = OUT + '/first_start.txt'
HB = (DATA_DIR + '/.two_candle_reversal_%s_heartbeat%s') % (VARIANT, '_dry' if MODE == 'dry' else '')
LOCK = (DATA_DIR + '/locks/two_candle_reversal_%s%s.lock') % (VARIANT, '_dry' if MODE == 'dry' else '')

TRUTH_FILES = (((DATA_DIR + '/gamma_results.jsonl'), '5m'), ((DATA_DIR + '/gamma_results_mtf.jsonl'), 'mtf'),
               ((DATA_DIR + '/truth_1h.jsonl'), '1h'))
GAMMA = 'https://gamma-api.polymarket.com/events'
BOOKS = 'https://clob.polymarket.com/books'
KL_URLS = ('https://api.binance.com/api/v3/klines', 'https://data-api.binance.vision/api/v3/klines')
BN_TIME = 'https://api.binance.com/api/v3/time'
HDR = {'User-Agent': 'pm-paper-bots/1.0'}
COINS = ('btc', 'eth')
TFS = ('5m', '15m', '1h', '4h')
SPAN = {'5m': 300, '15m': 900, '1h': 3600, '4h': 14400}
ET = ZoneInfo('America/New_York')
UTC = dt.timezone.utc

# ---------------------------------------------------------------- fixed parameters
STAKE = 10.0             # USD notional per trade
MAX_PX = 0.999           # asks above this are not walked
FEE = fees.BTC_SHORT     # default taker fee rate; do_fill uses the rate of the market
K_TRADE = 2              # last two results equal -> buy the opposite side
K_LOG = 6                # patterns k = 1..6 are logged
DEC_TIMEOUT = 60.0       # A: s after T to get the final pattern
PRE_S = 120              # B: decision at T - 120 s
PRE_WIN = 20.0           # B: decision window D .. D + 20 s
PROXY_WIN = 90.0         # s after a market's end during which its books may give the market-implied result
PROXY_HI = 0.97          # winner bid >= 0.97 or loser ask <= 0.03
POLL_S = 0.5             # s between /books polls while a decision or proxy is pending
AFTER_S = 1.0            # s after a decision: second book (information)
GAMMA_FALLBACK = 6 * 3600
VOID_AFTER = 48 * 3600
TRUTH_BACK = 4 * 86400
LEAD = 1500              # s before an open: fetch the market ids
SESS = requests.Session()
EPS = 1e-9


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


def slug_of(coin, tf, T):
    return '%s-updown-%s-%d' % (coin, tf, T)


def iso_ts(s):
    try:
        return int(dt.datetime.fromisoformat(str(s).replace('Z', '+00:00')).timestamp())
    except Exception:
        return None


def slots(tf, T, k):
    """j = 1..k slot starts (j = 1 = the market that ends at T)"""
    out, t = [], T
    for _ in range(k):
        t = prev_start(tf, t)
        out.append(t)
    return out


def side_of(pat2):
    """reversal rule on the k = 2 pattern (oldest first)"""
    if len(pat2) != 2 or '?' in pat2 or pat2[0] != pat2[1]:
        return None
    return 'Down' if pat2[-1] == 'U' else 'Up'


# ---------------------------------------------------------------- io helpers
WLOCK = threading.Lock()


def sha256_file(fp):
    return hashlib.sha256(open(fp, 'rb').read()).hexdigest()


def wr(row):
    row.setdefault('t', round(time.time(), 3))
    row['tag'] = TAG
    row['variant'] = VARIANT
    with WLOCK:
        with open(LED, 'a') as f:
            f.write(json.dumps(row, separators=(',', ':')) + '\n')


def atomic_write(path, s):
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        f.write(s)
    os.replace(tmp, path)


def fnum(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


ERRC = collections.Counter()
_err_last = {}


def clean(msg):
    """error text without file paths and IP addresses, so that a shared ledger does not show where it ran"""
    s = re.sub(r"(['\"])(?:[A-Za-z]:[\\/]|/)[^'\"]*\1", '<path>', str(msg))
    return re.sub(r'(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])', '<ip>', s)


def err(kind, msg, **kw):
    ERRC[kind] += 1
    now = time.time()
    if now - _err_last.get(kind, 0) >= 300:
        _err_last[kind] = now
        try:
            r = {'ev': 'ERROR', 'what': kind, 'msg': clean(msg)[:300], 'count': ERRC[kind]}
            r.update(kw)
            wr(r)
        except Exception:
            pass


# ---------------------------------------------------------------- fills (taker walk)
def walk(asks, usd=STAKE, max_px=MAX_PX, fee_rate=FEE):
    """walk ascending ask levels [(p, s)] for `usd` of notional (price x shares); fee fee_rate p (1-p) per share on top"""
    rem, sh, notional, fee, lv, worst = usd, 0.0, 0.0, 0.0, 0, None
    for p, s in sorted(asks):
        if rem <= 1e-9:
            break
        if p is None or s is None or p <= 0 or s <= 0 or p > max_px + EPS:
            continue
        take = min(s, rem / p)
        sh += take
        notional += take * p
        fee += fee_rate * p * (1 - p) * take
        rem -= take * p
        lv += 1
        worst = p
    return {'usd': usd, 'shares': round(sh, 6), 'notional': round(notional, 6), 'fee': round(fee, 6),
            'vwap': round(notional / sh, 6) if sh > 0 else None, 'levels': lv, 'worst': worst,
            'partial': sh > 0 and rem > 1e-6, 'fill_frac': round(notional / usd, 6) if usd else None}


def view(b):
    """CLOB book json -> compact view"""
    if not b:
        return None
    bids = [(fnum(x.get('price')), fnum(x.get('size'))) for x in b.get('bids') or []]
    asks = [(fnum(x.get('price')), fnum(x.get('size'))) for x in b.get('asks') or []]
    bids = sorted([x for x in bids if x[0] is not None and x[1] and x[1] > 0], key=lambda x: -x[0])
    asks = sorted([x for x in asks if x[0] is not None and x[1] and x[1] > 0], key=lambda x: x[0])
    bb = bids[0][0] if bids else None
    ba = asks[0][0] if asks else None
    return {'bb': bb, 'ba': ba, 'mid': round((bb + ba) / 2, 6) if bb is not None and ba is not None else None,
            'bb_sz': bids[0][1] if bids else None, 'ba_sz': asks[0][1] if asks else None,
            'bids5': [[p, round(s, 4)] for p, s in bids[:5]], 'asks5': [[p, round(s, 4)] for p, s in asks[:5]],
            'n_bid_lv': len(bids), 'n_ask_lv': len(asks),
            'ask_usd_le999': round(sum(p * s for p, s in asks if p <= MAX_PX + EPS), 2),
            'ts': fnum(b.get('timestamp')), 'hash': b.get('hash'), 'tick': fnum(b.get('tick_size')),
            'min_size': fnum(b.get('min_order_size')), 'last': fnum(b.get('last_trade_price')), '_asks': asks}


def books(tokens):
    """POST /books for all tokens -> ({token: raw book}, t_req, t_resp)"""
    toks = sorted(set(x for x in tokens if x))
    t0 = time.time()
    if not toks:
        return {}, t0, t0
    try:
        r = SESS.post(BOOKS, json=[{'token_id': x} for x in toks], headers=HDR, timeout=5)
        t1 = time.time()
        if r.status_code != 200:
            err('books_http', '%s' % r.status_code)
            return None, t0, t1
        out = {}
        for b in r.json() or []:
            if isinstance(b, dict) and b.get('asset_id'):
                out[str(b['asset_id'])] = b
        return out, t0, t1
    except Exception as e:
        err('books_exc', repr(e))
        return None, t0, time.time()


def strip(v):
    if v is None:
        return None
    return {k: x for k, x in v.items() if not k.startswith('_')}


# ---------------------------------------------------------------- Binance
def klines(coin, start_s, end_s):
    """-> list of (open_s, open, close, close_time_ms) of 1m bars with open in [start_s, end_s] (the newest may be the
    bar in progress); None on failure"""
    sym = coin.upper() + 'USDT'
    for url in KL_URLS:
        try:
            r = SESS.get(url, params={'symbol': sym, 'interval': '1m', 'startTime': int(start_s) * 1000,
                                      'endTime': int(end_s) * 1000 + 59999, 'limit': 1000}, timeout=6)
            if r.status_code != 200:
                err('klines_http', '%s %s' % (url, r.status_code))
                continue
            out = [(int(k[0]) // 1000, float(k[1]), float(k[4]), int(k[6])) for k in r.json()]
            return sorted(x for x in out if start_s <= x[0] <= end_s)
        except Exception as e:
            err('klines_exc', '%s %r' % (url, e))
    return None


def bn_server_time():
    try:
        return SESS.get(BN_TIME, timeout=4).json().get('serverTime')
    except Exception:
        return None


def provisional(coin, tf, T, now):
    """B: Binance result of the slot [prev_start(T), T) running now -> (bit or None, info)"""
    s0 = prev_start(tf, T)
    t0 = time.time()
    bars = klines(coin, s0, int(now) // 60 * 60)
    t1 = time.time()
    info = {'slot_start': s0, 'req_t': round(t0, 3), 'resp_t': round(t1, 3)}
    if not bars or bars[0][0] != s0:
        info['ok'] = False
        info['n_bars'] = len(bars) if bars else 0
        return None, info
    o, last = bars[0][1], bars[-1][2]
    info.update(ok=True, open=o, last=last, first_bar=bars[0][0], last_bar=bars[-1][0], last_bar_close_ms=bars[-1][3],
                last_bar_in_progress=bars[-1][3] > t1 * 1000, n_bars=len(bars),
                logret=round(math.log(last / o), 8) if o > 0 and last > 0 else None,
                min_left=round((T - now) / 60.0, 3))
    return ('U' if last >= o else 'D'), info


def closed_bit(coin, tf, T):
    """information: Binance close of the last 1m bar of the slot ending at T vs the open of its first bar"""
    s0 = prev_start(tf, T)
    bars = klines(coin, s0, T - 60)
    if not bars or bars[0][0] != s0 or bars[-1][0] != T - 60:
        return None, {'ok': False}
    o, c = bars[0][1], bars[-1][2]
    return ('U' if c >= o else 'D'), {'ok': True, 'open': o, 'close': c, 'n_bars': len(bars)}


# ---------------------------------------------------------------- official results (btc, eth)
OFF = {}          # (coin, tf, T) -> (winner, t_seen, src)


class TruthTail:
    def __init__(self, path, kind):
        self.path = path; self.kind = kind; self.off = 0; self.ino = None

    def poll(self, now, first=False):
        try:
            st = os.stat(self.path)
        except OSError:
            return 0
        if self.ino != st.st_ino or st.st_size < self.off:
            self.off = 0; self.ino = st.st_ino
            first = True
        if st.st_size == self.off:
            return 0
        n = 0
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
                coin = d.get('coin')
                if w not in ('Up', 'Down') or coin not in COINS:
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
                key = (coin, tf, T)
                old = OFF.get(key)
                if old is None or old[0] != w:       # 5m: the last non-empty value of a key wins
                    OFF[key] = (w, 0.0 if first else now, os.path.basename(self.path))
                    if old is not None and not first:
                        wr({'ev': 'WINNER_CHANGED', 'coin': coin, 'tf': tf, 'T': T, 'old': old[0], 'new': w})
                n += 1
        return n

    @staticmethod
    def seek_back(f, size, target):
        lo, hi = 0, size
        while hi - lo > 1 << 16:
            mid = (lo + hi) // 2
            f.seek(mid); f.readline()
            line = f.readline()
            try:
                ts = int(json.loads(line)['ts'])
            except Exception:
                return 0
            if ts < target:
                lo = mid
            else:
                hi = mid
        if lo == 0:
            return 0
        f.seek(lo); f.readline()
        return f.tell()


def gamma_winner(coin, tf, T):
    try:
        r = SESS.get(GAMMA, params={'slug': slug_of(coin, tf, T)}, headers=HDR, timeout=8).json()
        m = r[0]['markets'][0]
        if not m.get('closed'):
            return None
        ou = json.loads(m.get('outcomes') or '[]')
        pr = [fnum(x) for x in json.loads(m.get('outcomePrices') or '[]')]
        if len(ou) == 2 and len(pr) == 2 and None not in pr and sorted(pr) == [0.0, 1.0]:
            return ou[pr.index(1.0)]
    except Exception as e:
        err('gamma_winner', repr(e), coin=coin, tf=tf, T=T)
    return None


# ---------------------------------------------------------------- markets
MK = {}           # (coin, tf, T) -> dict(up, dn, end, slug, tick, min_size, cid)
MKL = threading.Lock()
TRY = {}


def fetch(tf, T, coins):
    want = {slug_of(c, tf, T): c for c in coins}
    out = {}
    try:
        r = SESS.get(GAMMA, params=[('slug', s) for s in want] + [('limit', 20)], headers=HDR, timeout=10)
        evs = r.json() if r.status_code == 200 else []
    except Exception as e:
        err('gamma', '%s %d: %s' % (tf, T, str(e)[:80]))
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
        if len(tk) < 2 or len(ou) < 2 or 'Up' not in ou or 'Down' not in ou:
            continue
        st = iso_ts(m.get('eventStartTime') or ev.get('startTime'))
        en = iso_ts(m.get('endDate') or ev.get('endDate'))
        if st is None and en is not None and tf != '4h':
            st = en - SPAN[tf]
        if st != T:
            err('gamma_start', 'reject %s %s: start %s != %d' % (c, tf, st, T))
            continue
        ui = ou.index('Up')
        out[c] = dict(up=str(tk[ui]), dn=str(tk[1 - ui]), end=en or end_of(tf, T), slug=ev.get('slug'),
                      tick=float(m.get('orderPriceMinTickSize') or 0.01), min_size=float(m.get('orderMinSize') or 5),
                      cid=str(m.get('conditionId') or ''))
    return out


def want_markets(now):
    """(tf, T) whose ids are needed: the running market and the next one(s) within LEAD"""
    out = []
    for tf in TFS:
        cur = start_of(tf, now)
        out.append((tf, prev_start(tf, cur)))
        out.append((tf, cur))
        nx = end_of(tf, cur)
        while nx - now <= LEAD:
            out.append((tf, nx))
            nx = end_of(tf, nx)
    return out


def market_thread():
    while True:
        now = time.time()
        for tf, T in want_markets(now):
            need = [c for c in COINS if (c, tf, T) not in MK]
            if not need or now - TRY.get((tf, T), 0) < 20:
                continue
            TRY[(tf, T)] = now
            got = fetch(tf, T, need)
            for c, m in got.items():
                with MKL:
                    MK[(c, tf, T)] = m
                wr({'ev': 'MARKET', 'coin': c, 'tf': tf, 'T': T, **m})
        with MKL:
            for k in [k for k in MK if k[2] < now - 3 * 86400]:
                del MK[k]
        time.sleep(2)


def mk(coin, tf, T):
    with MKL:
        return MK.get((coin, tf, T))


# ---------------------------------------------------------------- state from the ledger
PROXY = {}        # (coin, tf, T) -> (winner, t)
PCHK = set()
DECIDED = {}      # ikey -> decision row (trimmed)
DEC_UNIT = {}     # (coin, tf, T) -> ikey
PEND = {}         # ikey -> trade row (awaiting settlement)
CHECKED = set()   # B: (coin, tf, T) with a CHECK row
BNDONE = set()    # A: (coin, tf, T) with a BN row
AFTER = {}        # ikey -> (due time, token, side, coin, tf, T)
CNT = collections.Counter()
LAST_ALIVE = [0.0]


KEEP = ('ikey', 'coin', 'tf', 'T', 'T_end', 'side', 'token', 'fill', 'pat2', 'action', 'reason')


def trim(r):
    """in-memory copy of a DECISION row without the books (the ledger keeps everything)"""
    return {k: r.get(k) for k in KEEP}


def ikey_of(m, coin, tf, T):
    return '%s|%s' % (VARIANT, (m or {}).get('cid') or slug_of(coin, tf, T))


def restore():
    if not os.path.exists(LED):
        return 0
    n = 0
    for line in open(LED):
        try:
            r = json.loads(line)
        except Exception:
            continue
        n += 1
        LAST_ALIVE[0] = max(LAST_ALIVE[0], float(r.get('t') or 0))
        e = r.get('ev')
        if e == 'MARKET':
            with MKL:
                MK.setdefault((r['coin'], r['tf'], int(r['T'])), {k: r[k] for k in ('up', 'dn', 'end', 'slug', 'tick',
                                                                                    'min_size', 'cid')})
        elif e == 'PROXY':
            PROXY[(r['coin'], r['tf'], int(r['T']))] = (r['winner'], float(r['t']))
        elif e == 'PROXY_CHECK':
            PCHK.add((r['coin'], r['tf'], int(r['T'])))
        elif e == 'DECISION':
            r = trim(r)
            DECIDED[r['ikey']] = r
            DEC_UNIT[(r['coin'], r['tf'], int(r['T']))] = r['ikey']
            CNT['dec_' + r['action']] += 1
            if r['action'] == 'TRADE':
                PEND[r['ikey']] = r
        elif e in ('SETTLE', 'VOID'):
            PEND.pop(r['ikey'], None)
            CNT[e.lower()] += 1
        elif e == 'CHECK':
            CHECKED.add((r['coin'], r['tf'], int(r['T'])))
        elif e == 'BN':
            BNDONE.add((r['coin'], r['tf'], int(r['T'])))
    return n


# ---------------------------------------------------------------- results and patterns
def result(coin, tf, t, now):
    o = OFF.get((coin, tf, t))
    if o is not None and o[1] <= now:
        return o[0][0], 'o'
    p = PROXY.get((coin, tf, t))
    if p is not None:
        return p[0][0], 'p'
    return None, None


def patterns(coin, tf, T, now, j1=None):
    """k = 1..K_LOG pattern strings (oldest first, '?' unknown) and source strings; j1 = (bit, src) overrides slot 1"""
    sl = slots(tf, T, K_LOG)
    bits, srcs = [], []
    for j, t in enumerate(sl, 1):
        if j == 1 and j1 is not None:
            b, s = j1
        else:
            b, s = result(coin, tf, t, now)
        bits.append(b or '?'); srcs.append(s or '-')
    pats = {str(k): ''.join(reversed(bits[:k])) for k in range(1, K_LOG + 1)}
    srcp = {str(k): ''.join(reversed(srcs[:k])) for k in range(1, K_LOG + 1)}
    return pats, srcp, sl


def official_patterns(coin, tf, T):
    sl = slots(tf, T, K_LOG)
    bits = [(OFF.get((coin, tf, t)) or ('?',))[0][0] for t in sl]
    return {str(k): ''.join(reversed(bits[:k])) for k in range(1, K_LOG + 1)}


def proxy_of(coin, tf, t, bk, now):
    """market-implied result from this poll's books of the market starting at t (must have ended)"""
    m = mk(coin, tf, t)
    if m is None or bk is None:
        return None, None
    e = m['end']
    bu, bd = view(bk.get(m['up'])), view(bk.get(m['dn']))
    if bu is None and bd is None:
        return None, None
    ts_ok = [x['ts'] for x in (bu, bd) if x is not None and x['ts'] is not None]
    if not ts_ok or max(ts_ok) < e * 1000:          # at or after the end only
        return None, None
    ub, ua = (bu['bb'], bu['ba']) if bu else (None, None)
    db, da = (bd['bb'], bd['ba']) if bd else (None, None)
    lo = 1 - PROXY_HI
    up = (ub is not None and ub >= PROXY_HI - EPS) or (da is not None and da <= lo + EPS)
    dn = (db is not None and db >= PROXY_HI - EPS) or (ua is not None and ua <= lo + EPS)
    info = {'up_bb': ub, 'up_ba': ua, 'dn_bb': db, 'dn_ba': da, 'book_ts': max(ts_ok), 'lag': round(now - e, 3)}
    if up == dn:
        return None, info
    return ('Up' if up else 'Down'), info


def proxies(now, bk):
    """record market-implied results of markets that ended within PROXY_WIN"""
    for coin in COINS:
        for tf in TFS:
            t = prev_start(tf, start_of(tf, now))
            key = (coin, tf, t)
            m = mk(coin, tf, t)
            if m is None or key in PROXY or not (m['end'] <= now < m['end'] + PROXY_WIN):
                continue
            w, info = proxy_of(coin, tf, t, bk, now)
            if w is None:
                continue
            PROXY[key] = (w, now)
            wr({'ev': 'PROXY', 'coin': coin, 'tf': tf, 'T': t, 'winner': w, **info})
            CNT['proxy'] += 1


def proxy_tokens(now):
    out = []
    for coin in COINS:
        for tf in TFS:
            t = prev_start(tf, start_of(tf, now))
            m = mk(coin, tf, t)
            o = OFF.get((coin, tf, t))
            need_check = VARIANT == 'before_open' and (coin, tf, start_of(tf, now)) in DEC_UNIT and \
                (coin, tf, start_of(tf, now)) not in CHECKED
            if m is None or (coin, tf, t) in PROXY or not (m['end'] <= now < m['end'] + PROXY_WIN):
                continue
            if o is not None and o[1] <= now and not need_check:
                continue
            out += [m['up'], m['dn']]
    return out


# ---------------------------------------------------------------- decisions
def book_block(m, bk):
    vu, vd = view(bk.get(m['up'])), view(bk.get(m['dn']))
    return vu, vd


def decision_row(coin, tf, T, m, sched, now, t_req, t_resp, pats, srcp, sl, side, bk, action, reason, extra):
    row = {'ev': 'DECISION', 'ikey': ikey_of(m, coin, tf, T), 'coin': coin, 'tf': tf, 'T': T,
           'T_end': (m or {}).get('end') or end_of(tf, T), 'slug': (m or {}).get('slug') or slug_of(coin, tf, T),
           'cid': (m or {}).get('cid'), 'up': (m or {}).get('up'), 'dn': (m or {}).get('dn'),
           't_sched': sched, 't_req': round(t_req, 3) if t_req else None, 't_resp': round(t_resp, 3) if t_resp else None,
           'lat_from_T': round(t_resp - T, 3) if t_resp else None,
           'lat_from_sched': round(t_resp - sched, 3) if t_resp else None,
           'pat2': pats.get('2'), 'pats': pats, 'srcs': srcp, 'slots': sl, 'side': side, 'action': action,
           'reason': reason, 'stake_usd': STAKE, 'fee_coef': fees.rate(coin, tf), 'max_px': MAX_PX, 't': round(now, 3)}
    if m is not None and bk is not None:
        vu, vd = book_block(m, bk)
        row['book_up'] = strip(vu); row['book_dn'] = strip(vd)
        if side:
            v = vu if side == 'Up' else vd
            row['token'] = m['up'] if side == 'Up' else m['dn']
            if v is not None:
                row.update(p_bid=v['bb'], p_ask=v['ba'], p_mid=v['mid'], ask_top_sz=v['ba_sz'],
                           depth_usd=v['ask_usd_le999'], book_ts=v['ts'],
                           book_age_s=round(t_resp - v['ts'] / 1000.0, 3) if v['ts'] else None)
    row.update(extra)
    return row


def do_fill(row, m, bk, side):
    """-> (action, reason, fill)"""
    v = view(bk.get(m['up'] if side == 'Up' else m['dn']))
    if v is None or not v['_asks']:
        return 'SKIP', 'no_book', None
    f = walk(v['_asks'], fee_rate=fees.rate_of_slug(m.get('slug')))
    if f['shares'] <= 0:
        return 'NOTRADE', 'no_ask_le_max', f
    mins = v['min_size'] or m.get('min_size') or 5.0
    if f['shares'] + EPS < mins:
        return 'NOTRADE', 'below_min_size', f
    return 'TRADE', None, f


def emit_decision(row, m, now):
    wr(row)
    row = trim(row)
    DECIDED[row['ikey']] = row
    DEC_UNIT[(row['coin'], row['tf'], row['T'])] = row['ikey']
    CNT['dec_' + row['action']] += 1
    if row['action'] == 'TRADE':
        PEND[row['ikey']] = row
        AFTER[row['ikey']] = (now + AFTER_S, row['token'], row['side'], row['coin'], row['tf'], row['T'])


def skip(coin, tf, T, sched, now, reason, pats=None, srcp=None, sl=None, extra=None):
    m = mk(coin, tf, T)
    row = decision_row(coin, tf, T, m, sched, now, None, None, pats or {}, srcp or {}, sl or [], None, None,
                       'SKIP', reason, extra or {})
    emit_decision(row, m, now)


def units_A(now):
    """at_open units pending now: (coin, tf, T)"""
    out = []
    for tf in TFS:
        T = start_of(tf, now)
        if now - T > DEC_TIMEOUT + 5:
            continue
        for c in COINS:
            if (c, tf, T) not in DEC_UNIT and T >= FIRST[0]:
                out.append((c, tf, T))
    return out


def try_A(units, now, bk, t_req, t_resp):
    for coin, tf, T in units:
        m = mk(coin, tf, T)
        sl1 = slots(tf, T, 1)[0]
        final = now >= T + DEC_TIMEOUT
        if m is None:
            if final:
                skip(coin, tf, T, T, now, 'no_market')
            continue
        pats, srcp, sl = patterns(coin, tf, T, now)
        miss = [j for j in (1, 2) if pats['2'][2 - j] == '?']
        if miss:
            if final:
                skip(coin, tf, T, T, now, 'truth_missing_j' + '_'.join(map(str, miss)), pats, srcp, sl)
            continue
        side = side_of(pats['2'])
        extra = {'j1_proxy': PROXY.get((coin, tf, sl1)), 'j1_official': OFF.get((coin, tf, sl1))}
        if side is None:
            row = decision_row(coin, tf, T, m, T, now, t_req, t_resp, pats, srcp, sl, None, bk, 'NOTRADE',
                               'no_signal', extra)
            emit_decision(row, m, now)
            continue
        if bk is None or (m['up'] not in bk and m['dn'] not in bk):
            if final:
                skip(coin, tf, T, T, now, 'no_book', pats, srcp, sl)
            continue
        action, reason, f = do_fill(None, m, bk, side)
        if action == 'SKIP' and not final:
            continue
        row = decision_row(coin, tf, T, m, T, now, t_req, t_resp, pats, srcp, sl, side, bk, action, reason, extra)
        row['fill'] = f
        emit_decision(row, m, now)


def units_B(now):
    out = []
    for tf in TFS:
        T = end_of(tf, start_of(tf, now))
        D = T - PRE_S
        if not (D <= now <= D + PRE_WIN + 5):
            continue
        for c in COINS:
            if (c, tf, T) not in DEC_UNIT and D >= FIRST[0]:
                out.append((c, tf, T))
    return out


BTRY = {}


def do_B(units, now):
    """B decisions: Binance provisional bit per unit, then one /books for all signalled units"""
    work = []
    for coin, tf, T in units:
        D = T - PRE_S
        m = mk(coin, tf, T)
        if now > D + PRE_WIN:
            skip(coin, tf, T, D, now, 'no_market' if m is None else 'late')
            continue
        if m is None or now - BTRY.get((coin, tf, T), 0) < 2.0:
            continue                                   # retried until the window ends
        BTRY[(coin, tf, T)] = now
        bit, info = provisional(coin, tf, T, now)
        if bit is None:
            continue
        pats, srcp, sl = patterns(coin, tf, T, now, j1=(bit, 'b'))
        info['bn_server_ms'] = bn_server_time()
        work.append((coin, tf, T, D, m, pats, srcp, sl, info))
    if not work:
        return
    cur = [mk(c, tf, prev_start(tf, T)) for c, tf, T, *_ in work]
    toks = []
    for w, cm in zip(work, cur):
        toks += [w[4]['up'], w[4]['dn']]
        if cm:
            toks += [cm['up'], cm['dn']]
    bk, t_req, t_resp = books(toks)
    now2 = time.time()
    for (coin, tf, T, D, m, pats, srcp, sl, info), cm in zip(work, cur):
        final = now2 > D + PRE_WIN
        miss = [j for j in (2,) if pats['2'][0] == '?']
        extra = {'binance': info, 'provisional_bit': pats['1'], 'running_market': None}
        if cm is not None and bk is not None:
            ru, rd = view(bk.get(cm['up'])), view(bk.get(cm['dn']))
            extra['running_market'] = {'slug': cm['slug'], 'up_bb': ru and ru['bb'], 'up_ba': ru and ru['ba'],
                                       'dn_bb': rd and rd['bb'], 'dn_ba': rd and rd['ba'], 'ts': ru and ru['ts']}
        if miss:
            if final:
                skip(coin, tf, T, D, now2, 'truth_missing_j2', pats, srcp, sl, extra)
            continue
        side = side_of(pats['2'])
        if side is None:
            row = decision_row(coin, tf, T, m, D, now2, t_req, t_resp, pats, srcp, sl, None, bk, 'NOTRADE',
                               'no_signal', extra)
            emit_decision(row, m, now2)
            continue
        if bk is None:
            if final:
                skip(coin, tf, T, D, now2, 'no_book', pats, srcp, sl, extra)
            continue
        action, reason, f = do_fill(None, m, bk, side)
        if action == 'SKIP' and not final:
            continue
        row = decision_row(coin, tf, T, m, D, now2, t_req, t_resp, pats, srcp, sl, side, bk, action, reason, extra)
        row['fill'] = f
        emit_decision(row, m, now2)


def checks_B(now):
    """CHECK rows at T: final k = 2 pattern vs the provisional one"""
    for tf in TFS:
        T = start_of(tf, now)
        for c in COINS:
            key = (c, tf, T)
            if key in CHECKED or key not in DEC_UNIT:
                continue
            d = DECIDED.get(DEC_UNIT[key])
            if d is None or d.get('action') == 'SKIP' and not d.get('pat2'):
                CHECKED.add(key)
                continue
            sl1 = slots(tf, T, 1)[0]
            b, s = result(c, tf, sl1, now)
            if b is None and now < T + PROXY_WIN:
                continue
            pats, srcp, _ = patterns(c, tf, T, now)
            fs = side_of(pats['2'])
            prov = d.get('pat2')
            wr({'ev': 'CHECK', 'ikey': d['ikey'], 'coin': c, 'tf': tf, 'T': T, 'provisional_pat2': prov,
                'final_pat2': pats['2'], 'final_src2': srcp['2'], 'final_pats': pats,
                'pattern_changed': (None if ('?' in pats['2'] or not prov or '?' in prov) else prov != pats['2']),
                'j1_provisional': prov[-1] if prov else None, 'j1_final': b, 'j1_final_src': s,
                'side_taken': d.get('side'), 'final_side': fs,
                'side_changed': (None if ('?' in pats['2'] or d.get('action') == 'SKIP') else d.get('side') != fs),
                'action': d.get('action'),
                'lat_from_T': round(now - T, 3)})
            CHECKED.add(key)
            CNT['check'] += 1


def bn_info_A(now):
    """A: Binance closed-candle bit of j = 1 (information), a few seconds after the decision"""
    for tf in TFS:
        T = start_of(tf, now)
        if now < T + 3 or now > T + 600:
            continue
        for c in COINS:
            key = (c, tf, T)
            if key in BNDONE or key not in DEC_UNIT:
                continue
            BNDONE.add(key)
            d = DECIDED.get(DEC_UNIT[key]) or {}
            b, info = closed_bit(c, tf, T)
            pat = d.get('pat2')
            wr({'ev': 'BN', 'ikey': d.get('ikey'), 'coin': c, 'tf': tf, 'T': T, 'j1_binance': b, 'binance': info,
                'j1_used': pat[-1] if pat and '?' not in pat else None,
                'agree': (b == pat[-1]) if b and pat and '?' not in pat else None, 'bn_server_ms': bn_server_time()})


def afters(now):
    due = [(k, v) for k, v in AFTER.items() if now >= v[0]]
    if not due:
        return
    bk, t_req, t_resp = books([v[1] for _, v in due])
    for k, (_, tok, side, c, tf, T) in due:
        del AFTER[k]
        v = view(bk.get(tok)) if bk else None
        wr({'ev': 'AFTER', 'ikey': k, 'coin': c, 'tf': tf, 'T': T, 'side': side, 't_resp': round(t_resp, 3),
            'lat_from_T': round(t_resp - T, 3), 'book': strip(v), 'walk': walk(v['_asks'], fee_rate=fees.rate(c, tf)) if v else None})


# ---------------------------------------------------------------- settlement
def settle(now):
    for ik, d in list(PEND.items()):
        c, tf, T = d['coin'], d['tf'], int(d['T'])
        key = (c, tf, T)
        end = d.get('T_end') or end_of(tf, T)
        o = OFF.get(key)
        w, src = (o[0], o[2]) if o else (None, None)
        if w is None and now > end + GAMMA_FALLBACK:
            if now - d.get('_gtry', 0) >= 1800:
                d['_gtry'] = now
                g = gamma_winner(c, tf, T)
                if g in ('Up', 'Down'):
                    w, src = g, 'gamma_api'
                    OFF[key] = (g, now, 'gamma_api')
        if w in ('Up', 'Down'):
            f = d['fill']
            won = int(w == d['side'])
            payout = f['shares'] * won
            pnl = payout - f['notional'] - f['fee']
            op = official_patterns(c, tf, T)
            row = {'ev': 'SETTLE', 'ikey': ik, 'coin': c, 'tf': tf, 'T': T, 'side': d['side'], 'winner': w,
                   'settle_src': src, 'won': won, 'shares': f['shares'], 'notional': f['notional'], 'fee': f['fee'],
                   'payout': round(payout, 6), 'pnl': round(pnl, 6), 'pat2_used': d.get('pat2'),
                   'official_pats': op, 'pattern_ok': (None if '?' in op['2'] else d.get('pat2') == op['2'])}
            wr(row)
            CNT['settle'] += 1
            del PEND[ik]
        elif now > end + VOID_AFTER:
            wr({'ev': 'VOID', 'ikey': ik, 'coin': c, 'tf': tf, 'T': T, 'side': d['side'], 'why': 'no_winner',
                'notional': d['fill']['notional'], 'fee': d['fill']['fee']})
            CNT['void'] += 1
            del PEND[ik]


def proxy_checks(now):
    for key, (p, _) in list(PROXY.items()):
        if key in PCHK:
            continue
        o = OFF.get(key)
        if o is None:
            continue
        PCHK.add(key)
        wr({'ev': 'PROXY_CHECK', 'coin': key[0], 'tf': key[1], 'T': key[2], 'proxy': p, 'official': o[0],
            'agree': p == o[0]})


# ---------------------------------------------------------------- downtime
def missed(now, since):
    """decision moments in (since, now) that were never decided -> SKIP missed_downtime"""
    if since <= 0:
        return
    since = max(since, now - 2 * 86400, FIRST[0])
    for tf in TFS:
        T = start_of(tf, since)
        while T <= now:
            sched = T if VARIANT == 'at_open' else T - PRE_S
            win = DEC_TIMEOUT if VARIANT == 'at_open' else PRE_WIN
            if sched + win > since and sched + win < now and sched >= FIRST[0]:
                for c in COINS:
                    if (c, tf, T) not in DEC_UNIT:
                        skip(c, tf, T, sched, now, 'missed_downtime')
            T = end_of(tf, T)


# ---------------------------------------------------------------- main loop
FIRST = [0.0]


def heartbeat(now):
    atomic_write(HB, str(int(now)))
    atomic_write(HBJ, json.dumps({'ts': int(now), 'version': VERSION, 'variant': VARIANT, 'mode': MODE,
                                  'first_start': FIRST[0], 'counts': dict(CNT), 'pending_settle': len(PEND),
                                  'errors': dict(ERRC), 'markets_known': len(MK), 'official_known': len(OFF),
                                  'proxies': len(PROXY)}))


def main_loop(run_until=None):
    tails = [TruthTail(p, k) for p, k in TRUTH_FILES]
    now = time.time()
    for t in tails:
        t.poll(now, first=True)
    last = collections.defaultdict(float)
    while True:
        now = time.time()
        if run_until and now >= run_until:
            heartbeat(now)
            return
        if now - last['truth'] >= 5:
            last['truth'] = now
            for t in tails:
                try:
                    t.poll(now)
                except Exception as e:
                    err('truth', '%s %r' % (os.path.basename(t.path), type(e).__name__))
            try:
                proxy_checks(now)
                settle(now)
            except Exception as e:
                err('settle', repr(e))
        busy = False
        try:
            ua = units_A(now) if VARIANT == 'at_open' else []
            ptoks = proxy_tokens(now)
            toks = list(ptoks)
            for c, tf, T in ua:
                m = mk(c, tf, T)
                if m:
                    toks += [m['up'], m['dn']]
            if toks:
                bk, t_req, t_resp = books(toks)
                now = time.time()
                if bk is not None:
                    proxies(now, bk)
                if ua:
                    try_A(ua, now, bk, t_req, t_resp)
                busy = True
            elif ua:
                try_A(ua, now, None, None, None)
            if VARIANT == 'before_open':
                ub = units_B(now)
                if ub:
                    do_B(ub, now)
                    busy = True
                checks_B(now)
            else:
                bn_info_A(now)
            afters(time.time())
        except Exception as e:
            err('loop', repr(e))
        if now - last['hb'] >= 5:
            last['hb'] = now
            try:
                heartbeat(now)
            except Exception as e:
                err('heartbeat', repr(e))
        time.sleep(POLL_S if busy else 0.25)


def status():
    out = {}
    for v in VARIANTS:
        led = '%s/two_candle_reversal/%s/ledger.jsonl' % (BASE, v)
        c = collections.Counter()
        reasons = collections.Counter()
        if os.path.exists(led):
            for line in open(led):
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                e = r.get('ev')
                c[e] += 1
                if e == 'DECISION':
                    c['dec_' + r['action']] += 1
                    c['dec_%s_%s' % (r['tf'], r['action'])] += 1
                    if r['reason']:
                        reasons[r['reason']] += 1
                if e == 'CHECK' and r.get('pattern_changed'):
                    c['pattern_changed'] += 1
                if e == 'PROXY_CHECK' and not r.get('agree'):
                    c['proxy_disagree'] += 1
        hb = None
        try:
            hb = json.load(open('%s/two_candle_reversal/%s/heartbeat.json' % (BASE, v)))
            hb = {'age_s': int(time.time() - hb['ts']), 'pending_settle': hb['pending_settle'], 'errors': hb['errors']}
        except Exception:
            pass
        out[v] = {'counts': dict(c), 'reasons': dict(reasons), 'heartbeat': hb}
    print(json.dumps(out, indent=1))


def main():
    if MODE == 'status':
        status()
        return
    if VARIANT is None:
        sys.exit('usage: two_candle_reversal.py at_open|before_open [--dry MINUTES] | --status')
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required (paper only) - exit')
    os.makedirs(OUT, exist_ok=True)
    os.makedirs((DATA_DIR + '/locks'), exist_ok=True)
    lk = open(LOCK, 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another two_candle_reversal %s instance runs' % VARIANT)
    now0 = time.time()
    run_until = None
    if MODE == 'dry':
        args = [a for a in sys.argv[1:] if not a.startswith('--') and a not in VARIANTS]
        run_until = now0 + 60 * (float(args[0]) if args else 10.0)
    if os.path.exists(FIRSTF):
        FIRST[0] = float(open(FIRSTF).read().strip())
    else:
        FIRST[0] = now0
        atomic_write(FIRSTF, str(now0))
    n = restore()
    since = LAST_ALIVE[0]
    wr({'ev': 'START', 'version': VERSION, 'mode': MODE, 'bot_sha256': sha256_file(os.path.abspath(__file__)),
        'paper_safe': os.environ.get('PAPER_SAFE'), 'pid': os.getpid(),
        'first_start': FIRST[0], 'ledger_rows': n, 'decided': len(DECIDED), 'pending_settle': len(PEND),
        'last_alive': since, 'run_until': run_until, 'coins': COINS, 'tfs': TFS, 'stake': STAKE})
    threading.Thread(target=market_thread, daemon=True).start()
    missed(now0, since)
    main_loop(run_until)


if __name__ == '__main__':
    main()
