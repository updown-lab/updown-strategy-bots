#!/usr/bin/env python3
"""daily_hit_98.py - PAPER bot. Buys the near-certain side of "what price will BTC / ETH hit" markets near their end.

Rule
  Markets: "reach $K" / "dip to $K" markets of BTC and ETH, daily and weekly. Each is settled by Binance 1-minute candles.
  Decision time B: the window end minus 2 h (daily, arm last_2h) or minus 24 h (weekly, arm last_24h), rounded down to
  15 minutes. Kept only if the market is at least 4 h (daily) / 12 h (weekly) old and Binance has not touched the strike
  between the window start and B. If the Yes mid price is >= 0.98 buy Yes, if it is <= 0.02 buy No, else do nothing.
  One 10 USD buy per market, held until the market resolves.

How fills are assumed (and why this is optimistic)
  About 5 s after B the 10 USD walk the real asks of that moment (asks up to 0.999), with the taker fee on each level.
  A real order can arrive later, find the cheap size gone or be rejected. A partial fill is kept as it is.

Old paper result (research/paper_bots.csv, 4 to 24 October 2026, old taker fee 0.07)
  158 trades, 158 won, 1,580 USD staked, +5.34 USD (+0.34 % per USD). No profit is shown: at these prices one loss costs
  about as much as hundreds of wins make, and a few hundred trades without a loss do not tell how often a loss comes.

Run:  PAPER_SAFE=1 python daily_hit_98.py          (no other program is needed; Ctrl+C stops it)
Keep it running: the daily moment is 22:00 New York time, the weekly one 00:00 New York time on Sunday.
No keys, no orders, no accounts: public data only."""
import os, re, sys, json, time, datetime as dt
from zoneinfo import ZoneInfo
import requests
import fees, oslock
from paths import DATA_DIR

if os.environ.get('PAPER_SAFE') != '1':
    raise SystemExit('PAPER_SAFE=1 required (paper only)')
D = DATA_DIR + '/daily_hit_98'
LED = D + '/ledger.jsonl'
ARMS = {                                          # hours before the end, minimum market age (s), gamma series ids
    'last_2h': {'weekly': False, 'hours': 2, 'age': 4 * 3600, 'series': {'btc': 10200, 'eth': 11297}},
    'last_24h': {'weekly': True, 'hours': 24, 'age': 12 * 3600, 'series': {'btc': 10151, 'eth': 10152}},
}
COINS = {'btc': ('BTCUSDT', 'BTC/USDT', 'Bitcoin'), 'eth': ('ETHUSDT', 'ETH/USDT', 'Ethereum')}
THR, MAX_PX, USD = 0.98, 0.999, 10.0
DEC_FROM, DEC_LATEST = -8, -2                     # the decision book is read in [B-8, B-2]
ENTRY_FROM, ENTRY_LATEST = 5, 60                  # the entry book is read in [B+5, B+60]
VOID_AFTER = 14 * 86400
EPS = 1e-9
ET = ZoneInfo('America/New_York')
MONTHS = {dt.date(2000, i, 1).strftime('%B'): i for i in range(1, 13)}
KLINES = ('https://api.binance.com/api/v3/klines', 'https://data-api.binance.vision/api/v3/klines')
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


# ---------------------------------------------------------------- market text
def et(y, month, day, hour=0, minute=0):
    return int(dt.datetime(y, month, day, hour, minute, tzinfo=ET).timestamp())


def day_end(y, month, day):
    """24:00 New York time of that date"""
    d = dt.date(y, month, day) + dt.timedelta(days=1)
    return et(d.year, d.month, d.day)


def near_year(month, day, ref):
    """the year that puts month/day closest to the timestamp ref"""
    y = dt.datetime.fromtimestamp(ref, ET).year
    return min((abs(et(k, month, day) - ref), k) for k in (y - 1, y, y + 1))[1]


def iso(s):
    return int(dt.datetime.fromisoformat(str(s).replace('Z', '+00:00')).timestamp())


def hour24(h, ampm):
    return int(h) % 12 + (12 if ampm == 'PM' else 0)


def parse_market(m, ev, coin, weekly):
    """one gamma market -> dict, or None if its text is not exactly the expected kind (then it is not traded)"""
    try:
        q = m['question']
        desc = m.get('description') or ev['description']
        end, start = iso(m.get('endDate') or ev['endDate']), iso(m.get('startDate') or ev['startDate'])
        tokens = json.loads(m['clobTokenIds'])
        sym, pair, name = COINS[coin]
        if len(tokens) != 2 or json.loads(m['outcomes']) != ['Yes', 'No'] or name not in q or pair not in desc:
            return None
        hit = re.search(r'(reach|dip to) \$?([\d,.]+[kK]?)', q)
        word, num = hit.group(1), hit.group(2).replace(',', '')
        strike = float(num.rstrip('kK')) * (1000 if num[-1] in 'kK' else 1)
        if ('High' if word == 'reach' else 'Low') not in desc:
            return None
        if not weekly:
            on = re.search(r'on (\w+) (\d+)\?', q)
            w = re.search(r'between (\d+):(\d+) (AM|PM) ET and 11:59 PM ET', desc)
            month, day = MONTHS[on.group(1)], int(on.group(2))
            y = near_year(month, day, end - 86400)
            a, b = et(y, month, day, hour24(w.group(1), w.group(3)), int(w.group(2))), day_end(y, month, day)
        else:
            between = re.search(r'between (\w+) (\d+), (\d{4}), (\d+):(\d+) and (\w+) (\d+), (\d{4}), 23:59 in the ET',
                                desc)
            if between:
                g = between.groups()
                a = et(int(g[2]), MONTHS[g[0]], int(g[1]), int(g[3]), int(g[4]))
                b = day_end(int(g[7]), MONTHS[g[5]], int(g[6]))
            else:
                r = re.search(r'(\w+) (\d+)-(?:(\w+) )?(\d+)(?:, (\d{4}))?\?', q)
                m1, d1, d2 = MONTHS[r.group(1)], int(r.group(2)), int(r.group(4))
                m2 = MONTHS[r.group(3)] if r.group(3) else (m1 if d2 >= d1 else m1 % 12 + 1)
                y2 = near_year(m2, d2, end - 86400)
                b = day_end(y2, m2, d2)
                first = re.search(r'from (\d+):(\d+) (AM|PM) ET on the first date to 11:59 PM ET on the last', desc)
                if first:
                    a = et(y2 if m1 <= m2 else y2 - 1, m1, d1, hour24(first.group(1), first.group(3)),
                           int(first.group(2)))
                elif 'from the creation of this market through 11:59 PM ET on the last day' in desc:
                    a = start
                else:
                    return None
        return {'id': str(m['id']), 'q': q, 'coin': coin, 'strike': strike, 'up': word == 'reach', 'win_a': a, 'win_b': b,
                'start': start, 'yes': str(tokens[0]), 'no': str(tokens[1]), 'closed': bool(m.get('closed'))}
    except (TypeError, KeyError, ValueError, IndexError, AttributeError):
        return None


# ---------------------------------------------------------------- Binance and books
def touched(coin, up, strike, a, b):
    """has a 1-minute candle opening in [a, b] reached the strike? True / False, None if candles are missing"""
    a, b = a - a % 60, b - b % 60
    seen, s = 0, a
    while s <= b:
        e = min(b, s + 999 * 60)
        params = {'symbol': COINS[coin][0], 'interval': '1m', 'startTime': s * 1000, 'endTime': e * 1000 + 59999,
                  'limit': 1000}
        rows = get(KLINES[0], params) or get(KLINES[1], params)
        for k in rows if isinstance(rows, list) else []:
            try:
                open_s, high, low, close_ms = int(k[0]) // 1000, float(k[2]), float(k[3]), int(k[6])
            except (TypeError, KeyError, ValueError, IndexError):
                continue
            if close_ms >= time.time() * 1000 or not s <= open_s <= e:
                continue
            seen += 1
            if (up and high >= strike) or (not up and low <= strike):
                return True
        s = e + 60
    return False if seen == (b - a) // 60 + 1 else None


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
    out = {}
    for i in range(0, len(tokens), 40):
        d = get('https://clob.polymarket.com/books', body=[{'token_id': t} for t in tokens[i:i + 40]])
        for b in d if isinstance(d, list) else []:
            if isinstance(b, dict):
                out[str(b.get('asset_id'))] = b
    return out


# ---------------------------------------------------------------- the rule and the money
def mid_price(book):
    """Polymarket style: a missing bid counts as 0, a missing ask as 1"""
    bid, ask = levels(book, 'bids'), levels(book, 'asks')
    return ((bid[0][0] if bid else 0.0) + (ask[0][0] if ask else 1.0)) / 2


def side_of(mid):
    if mid >= THR - EPS:
        return 'Yes'
    return 'No' if 1 - mid >= THR - EPS else None


def walk(asks, coin, usd=USD):
    """buy `usd` worth over the ascending asks -> (shares, cost without fee, fee)"""
    rate = fees.rate(coin, '1d')
    left, shares, cost, fee = usd, 0.0, 0.0, 0.0
    for p, s in asks:
        if left <= 1e-9 or p > MAX_PX + EPS:
            break
        take = min(s, left / p)
        shares += take
        cost += take * p
        fee += rate * p * (1 - p) * take
        left -= take * p
    return round(shares, 6), round(cost, 6), round(fee, 8)


def pnl(trade, won):
    return round((trade['shares'] if won else 0.0) - trade['cost'] - trade['fee'], 6)


# ---------------------------------------------------------------- moments
def discover(arm, moments, done):
    """add the open markets of one arm to moments[(arm, B)]"""
    a = ARMS[arm]
    now = time.time()
    for coin, sid in a['series'].items():
        evs = get('https://gamma-api.polymarket.com/events',
                  {'series_id': sid, 'closed': 'false', 'limit': 50, 'order': 'endDate', 'ascending': 'false'})
        for ev in evs if isinstance(evs, list) else []:
            for m in (ev.get('markets') or []) if isinstance(ev, dict) else []:
                r = parse_market(m, ev, coin, a['weekly'])
                if r is None:
                    continue
                B = (r['win_b'] - a['hours'] * 3600) // 900 * 900
                if B + DEC_LATEST < now or (arm, B) in done:
                    continue
                mo = moments.setdefault((arm, B), {'markets': {}, 'mids': None})
                if mo['mids'] is None:                    # no new strikes after the decision
                    mo['markets'][r['id']] = r


def decide(mo):
    live = [r for r in mo['markets'].values() if not r['closed']]
    b = books([r['yes'] for r in live])
    if b or not live:                             # no answer: try again while there is time
        mo['mids'] = {r['id']: mid_price(b[r['yes']]) for r in live if r['yes'] in b}


def enter(arm, B, mo, positions):
    age = ARMS[arm]['age']
    cand = []
    for i, mid in mo['mids'].items():
        r = mo['markets'][i]
        side = side_of(mid)
        if side and r['win_a'] <= B < r['win_b'] and B - r['start'] >= age:
            cand.append((r, side, mid))
    b = books([r['yes' if side == 'Yes' else 'no'] for r, side, _ in cand])
    trades, skipped = [], {}
    for r, side, mid in cand:
        t = touched(r['coin'], r['up'], r['strike'], r['win_a'], B - 60)
        if t is not False:
            why = 'touch_unknown' if t is None else 'touched'
        else:
            shares, cost, fee = walk(levels(b.get(r['yes' if side == 'Yes' else 'no']), 'asks'), r['coin'])
            why = None if shares > 0 else 'no_ask'
        if why:
            skipped[why] = skipped.get(why, 0) + 1
            continue
        trades.append({'market': r['id'], 'q': r['q'], 'coin': r['coin'], 'side': side, 'mid': round(mid, 4),
                       'shares': shares, 'cost': cost, 'fee': fee, 'win_b': r['win_b']})
    wr({'ev': 'MOMENT', 'arm': arm, 'B': B, 'markets': len(mo['markets']), 'books': len(mo['mids']), 'trades': trades,
        'skipped': skipped})
    print(time.strftime('%H:%M:%S'), arm, 'markets', len(mo['markets']), 'trades', len(trades), flush=True)
    for x in trades:
        positions[(arm, x['market'])] = x


def resolution(m):
    """gamma market -> 'Yes', 'No', 'void' (resolved without a winner) or None (not resolved yet)"""
    try:
        if not m['closed'] or (m.get('resolutionStatus') or m.get('umaResolutionStatus')) != 'resolved':
            return None
        px = m['outcomePrices']
        px = [float(x) for x in (json.loads(px) if isinstance(px, str) else px)]
    except (TypeError, KeyError, ValueError):
        return None
    return 'Yes' if px == [1.0, 0.0] else 'No' if px == [0.0, 1.0] else 'void'


def settle(positions):
    now = time.time()
    for key, x in list(positions.items()):
        if now < x.get('next', 0):
            continue
        x['next'] = now + (1200 if now >= x['win_b'] else 3600)
        arm, mid = key
        res = resolution(get('https://gamma-api.polymarket.com/markets/' + mid))
        if res in ('Yes', 'No'):
            profit = pnl(x, res == x['side'])
            wr({'ev': 'SETTLE', 'arm': arm, 'market': mid, 'side': x['side'], 'winner': res, 'pnl': profit})
            print(time.strftime('%H:%M:%S'), arm, 'won' if res == x['side'] else 'LOST', 'pnl', profit, x['q'], flush=True)
        elif res == 'void' or now > x['win_b'] + VOID_AFTER:
            wr({'ev': 'VOID', 'arm': arm, 'market': mid, 'why': 'no_winner'})
        else:
            continue
        del positions[key]


# ---------------------------------------------------------------- ledger state
def load():
    """-> (moments already handled, open positions by (arm, market id))"""
    done, positions = set(), {}
    try:
        with open(LED) as f:
            lines = f.read().split('\n')
    except FileNotFoundError:
        return done, positions
    for line in lines:
        try:
            r = json.loads(line)
            if r['ev'] in ('MOMENT', 'MISSED'):
                done.add((r['arm'], r['B']))
                for x in r.get('trades', []):
                    positions[(r['arm'], x['market'])] = x
            elif r['ev'] in ('SETTLE', 'VOID'):
                positions.pop((r['arm'], r['market']), None)
        except (ValueError, KeyError, TypeError):     # half written line after a crash
            continue
    if lines[-1]:                                     # close it, so the next row starts on a new line
        with open(LED, 'a') as f:
            f.write('\n')
    return done, positions


def main():
    os.makedirs(D, exist_ok=True)
    lock = open(DATA_DIR + '/locks/daily_hit_98.lock', 'w')
    try:
        oslock.flock(lock, oslock.LOCK_EX | oslock.LOCK_NB)
    except OSError:
        sys.exit('another daily_hit_98 is running')
    done, positions = load()
    wr({'ev': 'START', 'pid': os.getpid(), 'open_positions': len(positions)})
    print('daily_hit_98 started, ledger:', LED, flush=True)
    moments, refreshed, last_disc, last_settle = {}, set(), 0, 0
    while True:
        try:
            now = time.time()
            busy = any(B - 200 <= now <= B + ENTRY_LATEST for _, B in moments)
            if now - last_disc >= 600 and not busy:
                last_disc = now
                for arm in ARMS:
                    discover(arm, moments, done)
            for key in sorted(moments, key=lambda k: k[1]):
                arm, B = key
                mo = moments[key]
                now = time.time()
                if B - 150 <= now < B - 20 and key not in refreshed:
                    refreshed.add(key)
                    discover(arm, moments, done)
                elif mo['mids'] is None and B + DEC_FROM <= now <= B + DEC_LATEST:
                    decide(mo)
                elif mo['mids'] is not None and B + ENTRY_FROM <= now <= B + ENTRY_LATEST:
                    enter(arm, B, mo, positions)
                    done.add(key)
                    del moments[key]
                elif (mo['mids'] is None and now > B + DEC_LATEST) or now > B + ENTRY_LATEST:
                    wr({'ev': 'MISSED', 'arm': arm, 'B': B, 'why': 'window_passed'})
                    done.add(key)
                    del moments[key]
            busy = any(B - 200 <= time.time() <= B + ENTRY_LATEST for _, B in moments)
            if time.time() - last_settle >= 60 and not busy:
                last_settle = time.time()
                settle(positions)
        except Exception as e:
            print('error', repr(e)[:200], flush=True)
            time.sleep(1)
        time.sleep(0.5)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('stopped')
