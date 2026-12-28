"""eth_reversal_test.py - replays the big_move_reversal rule on ETH 5m from public data. Read only: no keys, no orders.

    python tools/eth_reversal_test.py --start 2026-11-15 --end 2026-12-27          (about 3 minutes)

Rule: two minutes before a 5-minute candle opens, look at the candle that ended last and at the one still running.
Both up, and the running one moved at least 1 sigma: buy Down. Both down, at least 1 sigma: buy Up. Hold to settlement.
Sigma is the standard deviation of 5-minute log returns over the 30 days before that UTC day.

Price: the first public BUY trade of that side 3 to 60 seconds after the decision, plus 1 cent. Trades show what others paid,
not how much was on offer. Signals without such a trade are kept, because dropping them makes the result look better than it is.
They get the last earlier price plus 1 cent ("last"), or the average price if there was none ("mean").

Data: Binance 1-minute klines (data.binance.vision), Polymarket gamma (winners) and data-api (trades).
"""
import argparse
import csv
import datetime as dt
import io
import json
import math
import os
import random
import statistics
import threading
import time
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import requests

DATA_DIR = os.environ.get('PMBOTS_DATA') or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data')
local = threading.local()


def get(url, params=None, raw=False):
    if not hasattr(local, 's'):
        local.s = requests.Session()
        local.s.headers['User-Agent'] = 'pm-paper-bots/1.0'
    wait = 0.5
    for _ in range(9):
        try:
            r = local.s.get(url, params=params, timeout=25)
            if r.status_code == 200:
                return r.content if raw else r.json()
            if r.status_code in (400, 404):
                return None
        except (requests.RequestException, ValueError):
            pass
        time.sleep(wait)
        wait = min(wait * 2, 15)
    raise RuntimeError('no answer from ' + url)


def klines(day):
    """{minute: (open, close)} for one UTC day"""
    b = get(f'https://data.binance.vision/data/spot/daily/klines/ETHUSDT/1m/ETHUSDT-1m-{day}.zip', raw=True)
    if b is None:
        print('no Binance file for', day)
        return {}
    out = {}
    with zipfile.ZipFile(io.BytesIO(b)) as z:
        for line in z.read(z.namelist()[0]).decode().splitlines():
            x = line.split(',')
            if x[0].isdigit():
                t = int(x[0])
                out[t // (10 ** 6 if t > 10 ** 14 else 1000)] = (float(x[1]), float(x[4]))
    return out


def markets(times):
    """{open time: (condition id, winner)}"""
    q = [('slug', f'eth-updown-5m-{t}') for t in times] + [('closed', 'true'), ('limit', len(times))]
    out = {}
    for m in get('https://gamma-api.polymarket.com/markets', q) or []:
        p = [float(x) for x in json.loads(m['outcomePrices'])]
        win = json.loads(m['outcomes'])[p.index(max(p))] if max(p) > 0.9 else ''
        out[int(m['slug'].rsplit('-', 1)[1])] = (m['conditionId'], win)
    return out


def price(T, condition, side):
    rows, cursor = [], None
    while True:
        q = {'condition': condition, 'limit': 1000}
        if cursor:
            q['cursor'] = cursor
        d = get('https://data-api.polymarket.com/v2/trades', q)
        if d is None:
            raise RuntimeError('no trades answer')
        rows += [(int(x['timestamp']) - T, x['side'], x['outcome'], float(x['price'])) for x in d['data']]
        cursor = (d.get('pagination') or {}).get('next_cursor')
        if not cursor or not d['data']:
            break
    rows.sort(key=lambda r: r[0])
    later = [r for r in rows if r[1] == 'BUY' and r[2] == side and -117 <= r[0] <= -60]
    if later:
        return later[0][3], 'trade'
    before = [r for r in rows if -240 <= r[0] < -120]
    if before:
        return (before[-1][3] if before[-1][2] == side else 1 - before[-1][3]), 'last'
    return None, 'mean'


def summary(rows, usd):
    by = defaultdict(float)
    for r in rows:
        by[r['day']] += r['net_usd']
    v = [by[d] for d in sorted(by)]
    n, net = len(v), sum(v)
    if n < 2:
        return print('too few days')
    t = net / n / (statistics.stdev(v) / math.sqrt(n))
    rnd = random.Random(1)
    boot = sorted(sum(rnd.choices(v, k=n)) for _ in range(5000))
    stake = usd * len(rows)
    won = 100 * sum(r['won'] for r in rows) / len(rows)
    need = 100 * sum(r['price_paid'] + r['fee_per_share'] for r in rows) / len(rows)
    print(f'{len(rows)} signals on {n} days, won {won:.1f}%, needed {need:.1f}%, net {net:+.0f} USD = {100 * net / stake:+.1f}% per USD, '
          f'day t {t:+.2f}, 95% range {100 * boot[125] / stake:+.1f}% to {100 * boot[4875] / stake:+.1f}%, '
          f'halves {sum(v[:n // 2]):+.0f} / {sum(v[n // 2:]):+.0f}')


def main():
    a = argparse.ArgumentParser()
    a.add_argument('--start', required=True, help='first UTC day, YYYY-MM-DD')
    a.add_argument('--end', required=True, help='last UTC day, included')
    a.add_argument('--fee', type=float, default=0.01, help='taker fee rate (0.01 in December 2026, 0.07 before)')
    a.add_argument('--usd', type=float, default=10.0)
    a.add_argument('--out', default=os.path.join(DATA_DIR, 'eth_reversal_test.csv'))
    a = a.parse_args()
    d0, d1 = dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)
    epoch = dt.date(1970, 1, 1)
    A, B = (d0 - epoch).days * 86400, ((d1 - epoch).days + 1) * 86400
    pool = ThreadPoolExecutor(6)

    K = {}
    for k in pool.map(klines, [d0 + dt.timedelta(i) for i in range(-31, (d1 - d0).days + 1)]):
        K.update(k)
    ret = {t: math.log(K[t + 240][1] / K[t][0]) for t in K if t % 300 == 0 and t + 240 in K}
    sigma = {}
    for day in range(A, B, 86400):
        x = [ret[t] for t in range(day - 30 * 86400, day, 300) if t in ret]
        if len(x) > 1000:
            sigma[day] = statistics.stdev(x)
    M, times = {}, list(range(A - 600, B, 300))
    for m in pool.map(markets, [times[i:i + 40] for i in range(0, len(times), 40)]):
        M.update(m)

    S, skipped = [], 0
    for T in range(A, B, 300):
        before = M.get(T - 600, ('', ''))[1]
        s = sigma.get(T // 86400 * 86400)
        if not before or not s or T - 300 not in K or T - 180 not in K or not M.get(T, ('', ''))[1]:
            skipped += 1
            continue
        z = math.log(K[T - 180][1] / K[T - 300][0]) / s
        side = 'Down' if before == 'Up' and z >= 1 else 'Up' if before == 'Down' and z <= -1 else ''
        if side:
            S.append(dict(day=(epoch + dt.timedelta(T // 86400)).isoformat(), market_open=T, side=side, z=round(z, 3), winner=M[T][1]))
    print(f'{(B - A) // 300} candles, {skipped} skipped, {len(S)} signals; reading trades', flush=True)
    if not S:
        return
    P = list(pool.map(lambda s: price(s['market_open'], M[s['market_open']][0], s['side']), S))
    seen = [p for p, src in P if src == 'trade']
    if not seen:
        raise SystemExit('no trades found')
    for s, (p, src) in zip(S, P):
        p = min((sum(seen) / len(seen) if p is None else p) + 0.01, 0.99)
        fee = a.fee * p * (1 - p)
        s['won'] = int(s['winner'] == s['side'])
        s.update(price_source=src, price_paid=round(p, 4), fee_per_share=round(fee, 6), net_usd=round(a.usd / p * (s['won'] - fee) - a.usd, 4))
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, 'w', newline='') as f:
        w = csv.DictWriter(f, list(S[0]), lineterminator='\n')
        w.writeheader()
        w.writerows(S)
    summary(S, a.usd)
    print('rows in', os.path.basename(a.out))


if __name__ == '__main__':
    main()
