#!/usr/bin/env python3
"""late_follow_4h.py - PAPER bot: in the last third of a 4h Up/Down market (btc, eth), follow a move that is already
large. No keys, no orders.

Rule
  Minute m of the candle that starts at T (m = 1..240). Binance spot 1m klines, closed bars only:
    z(m) = ln(close of the bar opening at T+60(m-2) / open of the bar opening at T) / (sigma * sqrt(240 - (m-1)))
    sigma = root mean square of the 1m close-to-close log returns of the two hours before T (at least 60 of them).
  The first m in 160..239 with |z| > 1 is the signal: Up if z > 0, else Down. One decision per market.
  The buy is made at T + 60(m+1) + 14 seconds (never later than T + 14399), about two minutes after the signal bar.
  Money: 10 USD per 4h candle, shared by the two coins. Stake = what is left of the 10 USD, split over the coins that
  can still signal in that candle (so 5 + 5 when both can, 10 when the other one is already out).
  Price cap: if the average ask for the stake is above 0.90 the market is not traded.
  No asks in the book at buy time: that minute is dropped and the next minute with |z| > 1 is used.
  A signal whose buy time had already passed when it was seen (bot was off) is logged as MISSED and not traded.

How fills are assumed, and why that is optimistic
  The stake is walked over the asks of one public order book read at buy time, with the taker fee from fees.py. A
  partial fill is kept. This assumes the shown size was still there when an order arrived; a real order takes time and
  can be rejected or get a worse price. Rows with "late_fill": true were bought in the last 30 seconds of the market;
  treat them as unreliable (the old analysis left them out).

Old result (research/paper_bots.csv, old fee 0.07 for every market, counted at 10 USD a trade)
  This version (late_follow_4h): 64 trades, 58 won, +33.24 USD, +5.2 % per USD, day t 1.05: NOT SHOWN.
  First version (late_follow_4h_first: five coins, 10 USD per coin, no price cap): 208 trades, 190 won, -34.24 USD,
  -1.6 % per USD: NOT SHOWN.
  The coins and the price cap of this version were chosen after the first version had started, so its result is weaker
  evidence than the numbers suggest. It is not a proven profit. The old bot read the book from a websocket; this one
  reads the REST book.

Run:     PAPER_SAFE=1 python late_follow_4h.py            (settles by itself, no collector needed)
         python late_follow_4h.py --status                totals from the ledger
Data:    <data>/late_follow_4h/ledger.jsonl, one JSON row per event."""
import os, sys, json, time, math, bisect
import datetime as dt
from zoneinfo import ZoneInfo
import requests
import fees
import oslock as fcntl
from paths import DATA_DIR

VERSION = 'late_follow_4h 1.0.0'
OUT = DATA_DIR + '/late_follow_4h'
LED = OUT + '/ledger.jsonl'
HB = DATA_DIR + '/.late_follow_4h_heartbeat'
LOCK = DATA_DIR + '/locks/late_follow_4h.lock'
COINS = ('btc', 'eth')
L4 = 14400
M0, M1 = 160, 239                  # minutes that may signal
ZTHR = 1.0
LAG_B = 14                         # buy at T + 60 (m+1) + 14 s
BUDGET, PRICE_CAP = 10.0, 0.90
KL_URLS = ('https://api.binance.com/api/v3/klines', 'https://data-api.binance.vision/api/v3/klines')
GAMMA = 'https://gamma-api.polymarket.com/events'
BOOK = 'https://clob.polymarket.com/book'
ET = ZoneInfo('America/New_York')
S = requests.Session()
S.headers.update({'User-Agent': 'pm-paper-bots/1.0'})


def win4h(t):
    """Start (UTC epoch) of the 4h market containing t: the 00/04/08/12/16/20 grid of America/New_York."""
    t = int(t)
    e = dt.datetime.fromtimestamp(t, ET)
    w = e.replace(hour=e.hour // 4 * 4, minute=0, second=0, microsecond=0)
    c = [x for x in (int(w.replace(fold=0).timestamp()), int(w.replace(fold=1).timestamp())) if x <= t]
    return min(c) if c else t - t % L4


# ---------------------------------------------------------------- the rule and the money
def zcalc(bars, T, m):
    """bars: sorted (open_time, open, close). -> z, or 0.0 when a needed bar is missing."""
    opens = [b[0] for b in bars]
    pos = {o: i for i, o in enumerate(opens)}
    last = T + 60 * (m - 2)
    lo, hi = bisect.bisect_left(opens, T - 7200), bisect.bisect_left(opens, T)
    r2 = [math.log(bars[i][2] / bars[i - 1][2]) ** 2 for i in range(max(lo, 1), hi)]
    if T not in pos or last not in pos or len(r2) < 60:
        return 0.0
    sigma = math.sqrt(max(sum(r2) / len(r2), 1e-12))
    z = math.log(bars[pos[last]][2] / bars[pos[T]][1]) / (sigma * math.sqrt(max(240 - (m - 1), 1)))
    return z if math.isfinite(z) else 0.0


def buy_time(T, m):
    return min(T + 60 * (m + 1) + LAG_B, T + L4 - 1)


def walk(asks, usd, rate):
    """Buy `usd` of shares from ask levels [(price, size)]; fee rate * p * (1-p) per share on top."""
    rem, sh, notional, fee = usd, 0.0, 0.0, 0.0
    for p, s in sorted(asks):
        if rem <= 1e-9:
            break
        take = min(s, rem / p)
        sh += take
        notional += take * p
        fee += rate * p * (1 - p) * take
        rem -= take * p
    return {'shares': round(sh, 6), 'usd': round(notional, 6), 'fee': round(fee, 6),
            'avg': round(notional / sh, 6) if sh > 0 else None, 'full': rem <= 1e-6}


def stake_for(spent, coins_waiting):
    """spent: USD already bought in this candle; coins_waiting: coins that can still buy, the deciding one included."""
    return max(0.0, BUDGET - spent) / max(coins_waiting, 1)


def pnl_of(bet, winner):
    return (bet['shares'] if winner == bet['side'] else 0.0) - bet['usd'] - bet['fee']


# ---------------------------------------------------------------- ledger
def wr(ev, **row):
    row = dict(ev=ev, t=round(time.time(), 3), version=VERSION, **row)
    with open(LED, 'a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n')


def read_ledger():
    """All complete rows. A half written line (crash, full disk) is ignored."""
    rows = []
    try:
        with open(LED, errors='replace') as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if isinstance(r, dict) and 'ev' in r:
                        rows.append(r)
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return rows


def end_partial_line():
    """If the last write was cut off, close that line so that the next row is not glued to it."""
    try:
        with open(LED, 'rb+') as f:
            f.seek(-1, 2)
            if f.read(1) != b'\n':
                f.write(b'\n')
    except OSError:
        pass                                   # no ledger yet, or an empty one


# ---------------------------------------------------------------- public data (any failure -> None)
def get(url, params):
    try:
        r = S.get(url, params=params, timeout=6)
        return r.json() if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None


def klines(coin, start, end):
    """Closed 1m bars with open time in [start, end] as (open_time, open, close)."""
    for url in KL_URLS:
        d = get(url, {'symbol': coin.upper() + 'USDT', 'interval': '1m', 'startTime': start * 1000,
                      'endTime': end * 1000 + 59999, 'limit': 1000})
        try:
            now_ms = time.time() * 1000
            out = sorted((int(k[0]) // 1000, float(k[1]), float(k[4])) for k in d
                         if int(k[6]) < now_ms and int(k[0]) // 1000 <= end)
            if out and all(o > 0 and c > 0 for _, o, c in out):
                return out
        except (TypeError, ValueError, KeyError, IndexError):
            pass
    return None


def market(coin, T):
    """-> gamma market dict of the 4h market, or None."""
    d = get(GAMMA, {'slug': '%s-updown-4h-%d' % (coin, T)})
    try:
        return d[0]['markets'][0]
    except (TypeError, KeyError, IndexError):
        return None


def tokens(coin, T):
    """-> ({'Up': token, 'Down': token}, market ends at T+4h) or None."""
    m = market(coin, T)
    try:
        ids, outs = json.loads(m['clobTokenIds']), json.loads(m['outcomes'])
        tk = {'Up': ids[outs.index('Up')], 'Down': ids[outs.index('Down')]}
    except (TypeError, KeyError, ValueError, IndexError):
        return None
    try:
        end_ok = dt.datetime.fromisoformat(m['endDate'].replace('Z', '+00:00')).timestamp() == T + L4
    except (KeyError, ValueError, AttributeError):
        end_ok = None
    return tk, end_ok


def winner(coin, T):
    """Official winner 'Up' / 'Down', or None while the market is not resolved."""
    m = market(coin, T)
    try:
        if not m['closed']:
            return None
        px = [float(x) for x in json.loads(m['outcomePrices'])]
        return json.loads(m['outcomes'])[px.index(1.0)] if sorted(px) == [0.0, 1.0] else None
    except (TypeError, KeyError, ValueError, IndexError):
        return None


def asks_of(token):
    d = get(BOOK, {'token_id': token})
    try:
        a = [(float(x['price']), float(x['size'])) for x in d.get('asks') or []]
    except (AttributeError, TypeError, KeyError, ValueError):
        return []
    return sorted((p, s) for p, s in a if 0 < p < 1 and s > 0)


# ---------------------------------------------------------------- the bot
MK = {}          # (coin, T) -> state of a candle not decided or not over yet
SPENT = {}       # T -> USD bought in that candle
OPEN = {}        # (coin, T) -> BET row waiting for the winner


def new_state():
    return {'done': False, 'last_m': M0 - 1, 'skipped': [], 'cand': None, 'tok': None, 'end_ok': None,
            'tok_try': 0.0, 'next_poll': 0.0, 'wait_since': None}


def state(coin, T):
    return MK.setdefault((coin, T), new_state())


def restore():
    for r in read_ledger():
        try:
            key = (r['coin'], int(r['T']))
            if r['ev'] == 'SETTLE':
                OPEN.pop(key, None)
                continue
            if r['ev'] == 'NOBOOK':
                st = state(*key)
                st['skipped'].append(r['m'])
                st['last_m'] = max(st['last_m'], r['m'])
            elif r['ev'] in ('BET', 'CAPPED', 'MISSED'):
                state(*key)['done'] = True
                if r['ev'] == 'BET':
                    OPEN[key] = {k: r[k] for k in ('side', 'shares', 'usd', 'fee')}
                    SPENT[key[1]] = SPENT.get(key[1], 0.0) + float(r['stake'])
        except (KeyError, TypeError, ValueError):
            pass                               # START rows and anything unreadable


def poll_signal(coin, T, st, now):
    """Look at the bars that have closed since the last look."""
    m_need = min(M1, int((now - 2 - T) // 60) + 1)
    if m_need <= st['last_m'] or now < st['next_poll']:
        return
    st['next_poll'] = now + 1
    last_bar = T + 60 * (m_need - 2)
    bars = klines(coin, T - 7800, last_bar)
    if bars is None:
        st['next_poll'] = now + 3
        return
    if bars[-1][0] != last_bar:                # not published yet: wait up to 45 s, then it counts as missing
        st['wait_since'] = st['wait_since'] or now
        if now - st['wait_since'] < 45:
            st['next_poll'] = now + 3
            return
    st['wait_since'] = None
    for m in range(st['last_m'] + 1, m_need + 1):
        st['last_m'] = m
        z = zcalc(bars, T, m)
        if abs(z) > ZTHR:
            side = 'Up' if z > 0 else 'Down'
            if time.time() >= buy_time(T, m):
                wr('MISSED', coin=coin, T=T, m=m, z=round(z, 4), side=side)
                st['done'] = True
            else:
                st['cand'] = {'m': m, 'z': round(z, 4), 'side': side}
                wr('SIGNAL', coin=coin, T=T, **st['cand'])
                print('%s %s signal %s m=%d z=%.2f' % (time.strftime('%H:%M:%S'), coin, side, m, z), flush=True)
            return


def buy(coin, T, st, now):
    c = st['cand']
    asks = asks_of(st['tok'][c['side']]) if st['tok'] else []
    if not asks:
        wr('NOBOOK', coin=coin, T=T, **c)
        st['skipped'].append(c['m'])
        st['last_m'] = c['m']                  # look again from the next minute
        st['cand'] = None
        return
    waiting = sum(1 for x in COINS if not state(x, T)['done'])
    stake = stake_for(SPENT.get(T, 0.0), waiting)
    if stake <= 1e-9:
        wr('CAPPED', coin=coin, T=T, why='budget_used', **c)
        st['done'] = True
        return
    w = walk(asks, stake, fees.rate(coin, '4h'))
    if w['avg'] > PRICE_CAP + 1e-9:
        wr('CAPPED', coin=coin, T=T, why='price_cap', stake=stake, avg=w['avg'], best_ask=asks[0][0], **c)
    else:
        row = dict(coin=coin, T=T, stake=stake, best_ask=asks[0][0], late_fill=now >= T + L4 - 30,
                   end_ok=st['end_ok'], **c, **w)
        wr('BET', **row)
        OPEN[(coin, T)] = {k: row[k] for k in ('side', 'shares', 'usd', 'fee')}
        SPENT[T] = SPENT.get(T, 0.0) + stake
        print('%s %s BET %s %.2f USD at %.3f' % (time.strftime('%H:%M:%S'), coin, c['side'], w['usd'], w['avg']),
              flush=True)
    st['done'] = True


def step(coin, T, now):
    st = state(coin, T)
    if st['done'] or now < T + 60 * 150:
        return
    if st['tok'] is None and now - st['tok_try'] >= 30:
        st['tok_try'] = now
        tk = tokens(coin, T)
        if tk:
            st['tok'], st['end_ok'] = tk
    if st['cand'] is None and now >= T + 60 * (M0 - 1) + 2:
        poll_signal(coin, T, st, now)
    if st['cand'] is not None and now >= buy_time(T, st['cand']['m']):
        if now < T + L4:
            buy(coin, T, st, now)
        else:
            wr('MISSED', coin=coin, T=T, **st['cand'])
            st['done'] = True


def settle(next_try, now):
    for key in sorted(OPEN):
        coin, T = key
        if now < T + L4 + 90 or now < next_try.get(key, 0):
            continue
        next_try[key] = now + (60 if now < T + L4 + 86400 else 1800)
        w = winner(coin, T)
        if w:
            pnl = pnl_of(OPEN[key], w)
            wr('SETTLE', coin=coin, T=T, winner=w, won=int(w == OPEN[key]['side']), pnl=round(pnl, 5))
            print('%s %s settled: %s, pnl %+.3f' % (time.strftime('%H:%M:%S'), coin, w, pnl), flush=True)
            del OPEN[key]


def status():
    rows = read_ledger()
    bets = [r for r in rows if r['ev'] == 'BET']
    done = [r for r in rows if r['ev'] == 'SETTLE']
    print(json.dumps({'bets': len(bets), 'settled': len(done), 'won': sum(r.get('won', 0) for r in done),
                      'pnl_usd': round(sum(r.get('pnl', 0) for r in done), 3),
                      'capped': sum(r['ev'] == 'CAPPED' for r in rows),
                      'missed': sum(r['ev'] == 'MISSED' for r in rows)}))


def main():
    if '--status' in sys.argv:
        return status()
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required (paper only)')
    os.makedirs(OUT, exist_ok=True)
    lock = open(LOCK, 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit('another late_follow_4h is already running')
    end_partial_line()
    restore()
    wr('START', open_bets=len(OPEN))
    print('%s started, open bets: %d' % (VERSION, len(OPEN)), flush=True)
    next_try = {}
    while True:
        now = time.time()
        try:
            with open(HB, 'w') as f:
                f.write(str(int(now)))
            T = win4h(now)
            for coin in COINS:
                state(coin, T)                 # both exist before any stake is split
            for coin in COINS:
                try:
                    step(coin, T, time.time())
                except Exception as e:         # keep running; only the error type is logged
                    wr('ERROR', coin=coin, T=T, what=type(e).__name__)
                    time.sleep(5)
            settle(next_try, now)
            for key in [k for k in MK if k[1] < T]:
                del MK[key]
        except Exception as e:
            print('error:', type(e).__name__, flush=True)
            time.sleep(5)
        time.sleep(1)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('stopped')
