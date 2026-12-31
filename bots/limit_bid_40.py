#!/usr/bin/env python3
"""limit_bid_40.py - PAPER bot. A resting buy at 0.40 at the open of BTC 5m, 15m, 1h and 4h Up/Down markets.

Rule
  At the open T, take the results of the previous 2, 3 and 4 markets of the same length (patterns such as "UD", oldest
  first). Each pattern has a fixed side in limit_bid_40_sides.csv (the side that followed it more often in past data).
  The majority of the three sides is bought. If only two patterns are known at T+60 s and they disagree, both sides are
  bought. Order: buy 12.5 shares at 0.40, cancelled after 120 s (5m), 300 s (15m), 1800 s (1h) or 7200 s (4h).
  A result is the official one, or, for the market that has just ended, the one its own order book shows (bid >= 0.97).

How fills are assumed (and why this is optimistic)
  If the best ask is 0.40 or less when the order is placed, those asks are bought at once and pay the taker fee.
  The rest is filled by any later public trade of that token at 0.40 or less, before the cancel time. Maker fee 0.
  This is generous: it ignores the orders queued ahead of yours, it also counts buy trades, and trade time stamps run
  about 2 s late, so a trade made just before the order can count. A second, stricter result (cons_pnl) is saved too:
  trades below 0.40, and trades at 0.40 only after the size that was already resting there. Neither one is a real fill.

Old paper result (research/paper_bots.csv, 4 to 11 October 2026, old taker fee 0.07, optimistic fills)
  1,619 filled orders, 621 won, 7,883 USD staked, -263.73 USD (-3.3 % per USD). No profit was shown.
  Three variants of the same idea lost 7 to 10 % per USD.

Run:  PAPER_SAFE=1 python limit_bid_40.py          (no other program is needed; Ctrl+C stops it)
No keys, no orders, no accounts: public data only."""
import os, sys, csv, json, time, datetime as dt
from zoneinfo import ZoneInfo
import requests
import fees, dapi_v2, oslock
from paths import DATA_DIR, CODE_DIR

if os.environ.get('PAPER_SAFE') != '1':
    raise SystemExit('PAPER_SAFE=1 required (paper only)')
D = DATA_DIR + '/limit_bid_40'
LED = D + '/ledger.jsonl'
COIN, KS, LIMIT, SHARES = 'btc', (2, 3, 4), 0.40, 12.5
WAIT = {'5m': 120, '15m': 300, '1h': 1800, '4h': 7200}      # seconds the order rests
SPAN = {'5m': 300, '15m': 900, '1h': 3600, '4h': 14400}
DEC_TIMEOUT = 60                    # seconds after the open to get all three patterns
BOOK_WIN, BOOK_HI = 90, 0.97        # book-based result: up to 90 s after the end, winner bid >= 0.97
FETCH_AFTER, FETCH_RETRY = 600, 600                          # the public trade list arrives late
GIVE_UP, VOID_AFTER = 6 * 3600, 48 * 3600
EPS = 1e-9
ET = ZoneInfo('America/New_York')
S = requests.Session()
S.headers['User-Agent'] = 'pm-paper-bots/1.0'


def get(url, params=None, body=None):
    """parsed JSON or None"""
    for _ in range(2):
        try:
            r = S.post(url, json=body, timeout=6) if body is not None else S.get(url, params=params, timeout=8)
            if r.status_code == 200:
                return r.json()
        except (requests.RequestException, ValueError):
            pass
    return None


def wr(row):
    row.setdefault('t', round(time.time(), 3))
    with open(LED, 'a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n')
        f.flush()
        os.fsync(f.fileno())


# ---------------------------------------------------------------- market clock
def start_of(tf, t):
    """start of the market that contains time t. 4h markets start at 00, 04, 08 ... New York time."""
    if tf != '4h':
        return int(t) // SPAN[tf] * SPAN[tf]
    e = dt.datetime.fromtimestamp(int(t), ET)
    return int(e.replace(hour=e.hour // 4 * 4, minute=0, second=0, microsecond=0).timestamp())


def prev_start(tf, T):
    return start_of(tf, T - 1)


def end_of(tf, T):
    if tf != '4h':
        return T + SPAN[tf]
    return next(T + 3600 * k for k in range(1, 9) if start_of(tf, T + 3600 * k) == T + 3600 * k)


# ---------------------------------------------------------------- Polymarket
MARKETS, WINNERS, BOOK_WINNERS, TRIED = {}, {}, {}, {}


def due(key, every):
    if time.time() - TRIED.get(key, 0) < every:
        return False
    TRIED[key] = time.time()
    return True


def gamma(tf, T):
    d = get('https://gamma-api.polymarket.com/events', {'slug': '%s-updown-%s-%d' % (COIN, tf, T)})
    try:
        return d[0]['markets'][0]
    except (TypeError, KeyError, IndexError):
        return None


def market(tf, T):
    """{'Up': token, 'Down': token, 'cid': condition id} or None"""
    if (tf, T) not in MARKETS and due(('m', tf, T), 10):
        try:
            m = gamma(tf, T)
            names, tok = json.loads(m['outcomes']), json.loads(m['clobTokenIds'])
            MARKETS[(tf, T)] = {'Up': str(tok[names.index('Up')]), 'Down': str(tok[names.index('Down')]),
                                'cid': str(m['conditionId'])}
        except (TypeError, KeyError, ValueError, IndexError):
            pass
    return MARKETS.get((tf, T))


def official(tf, T):
    """'Up' / 'Down' once the market is resolved, else None"""
    age = time.time() - end_of(tf, T)
    if (tf, T) not in WINNERS and age > 5 and due(('w', tf, T), 15 if age < 900 else 300):
        try:
            m = gamma(tf, T)
            names, px = json.loads(m['outcomes']), [float(x) for x in json.loads(m['outcomePrices'])]
            if m.get('closed') and len(px) == 2 and max(px) >= 0.99 and names[px.index(max(px))] in ('Up', 'Down'):
                WINNERS[(tf, T)] = names[px.index(max(px))]
        except (TypeError, KeyError, ValueError, IndexError):
            pass
    return WINNERS.get((tf, T))


def levels(book, side):
    """[(price, size)] of 'bids' or 'asks', best first"""
    out = []
    for x in (book or {}).get(side) or []:
        try:
            p, s = float(x['price']), float(x['size'])
        except (TypeError, KeyError, ValueError):
            continue
        if 0 < p < 1 and s > 0:
            out.append((p, s))
    return sorted(out, reverse=side == 'bids')


def books(tokens):
    d = get('https://clob.polymarket.com/books', body=[{'token_id': t} for t in tokens])
    if not isinstance(d, list):
        return {}
    return {str(b.get('asset_id')): b for b in d if isinstance(b, dict)}


def book_winner(m, end):
    """result of a market that has just ended, read from its own book"""
    b = books([m['Up'], m['Down']])
    up, dn = b.get(m['Up']), b.get(m['Down'])
    try:
        if max(float(x['timestamp']) for x in (up, dn) if x) < end * 1000:
            return None
    except (TypeError, KeyError, ValueError):
        return None

    def won(own, other):
        bid, ask = levels(own, 'bids'), levels(other, 'asks')
        return bool((bid and bid[0][0] >= BOOK_HI - EPS) or (ask and ask[0][0] <= 1 - BOOK_HI + EPS))
    u, d = won(up, dn), won(dn, up)
    return None if u == d else ('Up' if u else 'Down')


# ---------------------------------------------------------------- the rule and the money
def load_sides():
    with open(CODE_DIR + '/limit_bid_40_sides.csv', newline='') as f:
        return {(r['tf'], r['pattern']): r['side'] for r in csv.DictReader(f)}


def majority(votes):
    """votes: sides of the known patterns -> list of sides to buy"""
    if len(votes) < 2:
        return []
    if len(votes) == 3:
        return ['Up'] if votes.count('Up') >= 2 else ['Down']
    return [votes[0]] if votes[0] == votes[1] else ['Up', 'Down']


def new_order(side, book, coin, tf):
    """the part that crosses the book at once, the part that rests, and the size already resting at 0.40"""
    shares = cost = fee = 0.0
    for p, s in levels(book, 'asks'):
        if p > LIMIT + EPS or shares >= SHARES - EPS:
            break
        q = min(s, SHARES - shares)
        shares += q
        cost += q * p
        fee += fees.rate(coin, tf) * p * (1 - p) * q
    queue = sum(s for p, s in levels(book, 'bids') if abs(p - LIMIT) < EPS) if book else None
    return {'side': side, 'taker_shares': round(shares, 6), 'taker_cost': round(cost, 6), 'taker_fee': round(fee, 6),
            'rest': round(SHARES - shares, 6), 'queue': queue}


def maker_fill(trades, token, t_place, t_cancel, rest, queue, strict):
    """shares of the resting part filled by public trades of this token in (t_place, t_cancel]"""
    rows = []
    for x in trades:
        try:
            ts, p, s = float(x['timestamp']), float(x['price']), float(x['size'])
        except (TypeError, KeyError, ValueError):
            continue
        if str(x.get('asset')) == token and t_place < ts <= t_cancel and p <= LIMIT + EPS:
            rows.append((ts, p, s))
    got, ahead = 0.0, queue
    for ts, p, s in sorted(rows, key=lambda r: r[0]):
        if strict and p > LIMIT - EPS:            # at 0.40: the orders that were there first are served first
            if ahead is None:
                continue
            used = min(ahead, s)
            ahead, s = ahead - used, s - used
        got += min(s, rest - got)
        if got >= rest - EPS:
            break
    return round(got, 6)


def pnl(order, maker_shares, won):
    """(shares, USD paid incl. fee, profit)"""
    shares = order['taker_shares'] + maker_shares
    cost = order['taker_cost'] + order['taker_fee'] + LIMIT * maker_shares
    return round(shares, 6), round(cost, 6), round((shares if won else 0.0) - cost, 6)


# ---------------------------------------------------------------- ledger state
def load():
    """-> (first start time, decided (tf, T), open orders by (tf, T, side))"""
    first, done, orders = None, set(), {}
    try:
        with open(LED) as f:
            lines = f.read().split('\n')
    except FileNotFoundError:
        return first, done, orders
    for line in lines:
        try:
            r = json.loads(line)
            ev = r['ev']
            if ev == 'START':
                first = first or r['t']
            elif ev == 'BOOK_RESULT':
                BOOK_WINNERS[(r['tf'], r['T'])] = r['winner']
            elif ev == 'DECISION':
                done.add((r['tf'], r['T']))
                for o in r.get('orders', []):
                    orders[(r['tf'], r['T'], o['side'])] = o
            elif ev == 'FILL':
                orders[(r['tf'], r['T'], r['side'])]['fill'] = r
            elif ev in ('SETTLE', 'VOID'):
                orders.pop((r['tf'], r['T'], r['side']), None)
        except (ValueError, KeyError, TypeError):     # half written line after a crash
            continue
    if lines[-1]:                                     # close it, so the next row starts on a new line
        with open(LED, 'a') as f:
            f.write('\n')
    return first, done, orders


# ---------------------------------------------------------------- main steps
def record_book_results(now):
    for tf in SPAN:
        T = start_of(tf, now)
        p = prev_start(tf, T)
        if now - T < BOOK_WIN and (tf, p) not in BOOK_WINNERS and (tf, p) not in WINNERS and market(tf, p):
            w = book_winner(MARKETS[(tf, p)], T)
            if w:
                BOOK_WINNERS[(tf, p)] = w
                wr({'ev': 'BOOK_RESULT', 'tf': tf, 'T': p, 'winner': w})


def decide(tf, T, sides_table, done, orders):
    now = time.time()
    m = market(tf, T)
    final = now >= T + DEC_TIMEOUT
    bits, t = [], T
    for _ in range(max(KS)):
        t = prev_start(tf, t)
        w = official(tf, t) or BOOK_WINNERS.get((tf, t))
        bits.append(w[0] if w else '?')
    pats = {k: ''.join(reversed(bits[:k])) for k in KS}
    known = {k: p for k, p in pats.items() if '?' not in p}
    if not final and (m is None or len(known) < len(KS)):
        return
    row = {'ev': 'DECISION', 'tf': tf, 'T': T, 'patterns': pats, 'orders': []}
    if m is None:
        row['why'] = 'no_market'
    else:
        sides = majority([sides_table[(tf, p)] for p in known.values()])
        if not sides:
            row['why'] = 'fewer_than_2_patterns'
        else:
            b = books([m['Up'], m['Down']])
            t_place = round(time.time(), 3)
            for side in sides:
                o = new_order(side, b.get(m[side]), COIN, tf)
                o.update(tf=tf, T=T, token=m[side], cid=m['cid'], t_place=t_place, t_cancel=T + WAIT[tf])
                row['orders'].append(o)
            print(time.strftime('%H:%M:%S'), tf, 'order', '+'.join(sides), 'at', LIMIT, flush=True)
    wr(row)
    done.add((tf, T))
    for o in row['orders']:
        orders[(tf, T, o['side'])] = o


def fill_step(key, o):
    """read the trades twice, at least FETCH_RETRY apart; write the FILL row when both reads agree"""
    now = time.time()
    tf, T, side = key
    end = max(o['t_cancel'], end_of(tf, T))
    if now < end + FETCH_AFTER or not due(('f',) + key, FETCH_RETRY):
        return
    trades = [] if o['rest'] <= EPS else dapi_v2.market_trades(get, o['cid'], True, stop_before=o['t_place'],
                                                               max_rows=100000)
    agreed = o['rest'] <= EPS
    if trades is not None and not agreed:
        sig = []
        for x in trades:
            try:
                if o['t_place'] < float(x['timestamp']) <= o['t_cancel']:
                    sig.append(float(x['size']))
            except (TypeError, KeyError, ValueError):
                continue
        sig = (len(sig), round(sum(sig), 4))
        agreed = o.get('seen') == sig
        o['seen'], o['trades'] = sig, trades
    if not agreed and now < end + GIVE_UP:
        return
    if trades is None:
        trades = o.get('trades')
        if trades is None:
            return                                   # no data yet; the order is voided after VOID_AFTER
    args = (trades, o['token'], o['t_place'], o['t_cancel'], o['rest'], o['queue'])
    row = {'ev': 'FILL', 'tf': tf, 'T': T, 'side': side, 'maker_shares': maker_fill(*args, strict=False),
           'cons_maker_shares': maker_fill(*args, strict=True), 'complete': agreed}
    wr(row)
    o['fill'] = row
    o.pop('trades', None)


def settle_step(key, o, orders):
    tf, T, side = key
    f = o.get('fill')
    w = official(tf, T) if f else None
    if w:
        shares, cost, profit = pnl(o, f['maker_shares'], w == side)
        cshares, ccost, cprofit = pnl(o, f['cons_maker_shares'], w == side)
        wr({'ev': 'SETTLE', 'tf': tf, 'T': T, 'side': side, 'winner': w, 'shares': shares, 'cost': cost, 'pnl': profit,
            'cons_shares': cshares, 'cons_cost': ccost, 'cons_pnl': cprofit})
        print(time.strftime('%H:%M:%S'), tf, side, 'won' if w == side else 'lost', 'shares', shares, 'pnl', profit,
              flush=True)
        del orders[key]
    elif time.time() > max(o['t_cancel'], end_of(tf, T)) + VOID_AFTER:
        wr({'ev': 'VOID', 'tf': tf, 'T': T, 'side': side, 'why': 'no_winner' if f else 'no_trades'})
        del orders[key]


def main():
    os.makedirs(D, exist_ok=True)
    lock = open(DATA_DIR + '/locks/limit_bid_40.lock', 'w')
    try:
        oslock.flock(lock, oslock.LOCK_EX | oslock.LOCK_NB)
    except OSError:
        sys.exit('another limit_bid_40 is running')
    table = load_sides()
    first, done, orders = load()
    first = first or time.time()
    wr({'ev': 'START', 'pid': os.getpid(), 'open_orders': len(orders)})
    print('limit_bid_40 started, ledger:', LED, flush=True)
    last_slow = 0
    while True:
        try:
            now = time.time()
            record_book_results(now)
            for tf in SPAN:
                T = start_of(tf, now)
                if now - T <= DEC_TIMEOUT + 5 and T >= first and (tf, T) not in done:
                    decide(tf, T, table, done, orders)
                nxt = end_of(tf, T)
                if nxt - now < 120:                      # have the next market and its history ready at the open
                    market(tf, nxt)
                    t = T
                    for _ in range(max(KS) - 1):
                        t = prev_start(tf, t)
                        official(tf, t)
            if now - last_slow >= 10:
                last_slow = now
                for key, o in list(orders.items()):
                    try:
                        if 'fill' not in o:
                            fill_step(key, o)
                        settle_step(key, o, orders)
                    except Exception as e:               # one bad record must not stop the others
                        print('order error', key, repr(e)[:200], flush=True)
        except Exception as e:
            print('error', repr(e)[:200], flush=True)
            time.sleep(5)
        time.sleep(0.5)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('stopped')
