"""funding_scanner.py - compares perpetual funding rates on five exchanges. Read only: no keys, no orders.

Every 5 minutes it reads BTC, ETH, SOL and XRP on Binance, Bybit, OKX, Bitget and Hyperliquid and writes one JSON row to
data/funding_scan.jsonl with the funding rate, its yearly equivalent, the gap to Binance spot and the widest pair.

    python funding_scanner.py --once     one snapshot
    python funding_scanner.py            keep running

Read the numbers with care: the yearly figure repeats one funding period for a whole year, which never happens. It is
before fees, spread, borrowing and the risk that one leg is liquidated. A wide pair is a thing to study, not a profit.
"""
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

DATA_DIR = os.environ.get('PMBOTS_DATA') or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data')
OUT = os.path.join(DATA_DIR, 'funding_scan.jsonl')
EVERY_S = 300
COINS = ('BTC', 'ETH', 'SOL', 'XRP')


def get(url, **params):
    r = requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    return r.json()


# each function returns {coin: (funding rate for one period, hours in the period, mark price)}
def binance():
    hours = {x['symbol']: int(x['fundingIntervalHours']) for x in get('https://fapi.binance.com/fapi/v1/fundingInfo')}
    rows = {x['symbol']: x for x in get('https://fapi.binance.com/fapi/v1/premiumIndex')}
    return {c: (float(rows[c + 'USDT']['lastFundingRate']), hours.get(c + 'USDT', 8), float(rows[c + 'USDT']['markPrice']))
            for c in COINS}


def bybit():
    out = {}
    for c in COINS:
        x = get('https://api.bybit.com/v5/market/tickers', category='linear', symbol=c + 'USDT')['result']['list'][0]
        out[c] = (float(x['fundingRate']), int(x['fundingIntervalHour']), float(x['markPrice']))
    return out


def okx():
    out = {}
    for c in COINS:
        inst = c + '-USDT-SWAP'
        f = get('https://www.okx.com/api/v5/public/funding-rate', instId=inst)['data'][0]
        m = get('https://www.okx.com/api/v5/public/mark-price', instType='SWAP', instId=inst)['data'][0]
        hours = round((int(f['nextFundingTime']) - int(f['fundingTime'])) / 3600000)
        out[c] = (float(f['fundingRate']), hours, float(m['markPx']))
    return out


def bitget():
    out = {}
    for c in COINS:
        q = {'symbol': c + 'USDT', 'productType': 'USDT-FUTURES'}
        f = get('https://api.bitget.com/api/v2/mix/market/current-fund-rate', **q)['data'][0]
        m = get('https://api.bitget.com/api/v2/mix/market/ticker', **q)['data'][0]
        out[c] = (float(f['fundingRate']), int(f['fundingRateInterval']), float(m['markPrice']))
    return out


def hyperliquid():
    r = requests.post('https://api.hyperliquid.xyz/info', json={'type': 'metaAndAssetCtxs'}, timeout=15)
    r.raise_for_status()
    meta, ctx = r.json()
    return {u['name']: (float(x['funding']), 1, float(x['markPx'])) for u, x in zip(meta['universe'], ctx) if u['name'] in COINS}


def spot():
    return {c: float(get('https://api.binance.com/api/v3/ticker/price', symbol=c + 'USDT')['price']) for c in COINS}


VENUES = {'binance': binance, 'bybit': bybit, 'okx': okx, 'bitget': bitget, 'hyperliquid': hyperliquid}


def snapshot():
    row = {'t': round(time.time(), 1), 'spot': {}, 'venues': {}, 'widest': {}, 'errors': []}
    with ThreadPoolExecutor(6) as ex:
        jobs = {name: ex.submit(f) for name, f in list(VENUES.items()) + [('spot', spot)]}
        for name, job in jobs.items():
            try:
                if name == 'spot':
                    row['spot'] = job.result()
                else:
                    row['venues'][name] = {c: {'rate': r, 'hours': h, 'year_pct': round(r * 8760 / h * 100, 2), 'mark': m}
                                           for c, (r, h, m) in job.result().items()}
            except Exception as e:
                row['errors'].append('%s: %s' % (name, type(e).__name__))
    for c in COINS:
        v = {name: d[c] for name, d in row['venues'].items() if c in d}
        s = row['spot'].get(c)
        for d in v.values():
            d['basis_pct'] = round(100 * (d['mark'] / s - 1), 4) if s else None
        if len(v) >= 2:
            hi = max(v, key=lambda n: v[n]['year_pct'])
            lo = min(v, key=lambda n: v[n]['year_pct'])
            row['widest'][c] = {'short': hi, 'long': lo, 'gap_year_pct': round(v[hi]['year_pct'] - v[lo]['year_pct'], 2)}
    with open(OUT, 'a', encoding='utf-8') as f:
        f.write(json.dumps(row) + '\n')
    return row


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    while True:
        t = time.time()
        try:
            row = snapshot()
            print(time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime()), '%d/%d exchanges' % (len(row['venues']), len(VENUES)),
                  ' '.join('%s %.1f%%/y (short %s, long %s)' % (c, w['gap_year_pct'], w['short'], w['long']) for c, w in row['widest'].items()),
                  row['errors'] or '', flush=True)
        except Exception as e:
            print('snapshot failed:', type(e).__name__, flush=True)
        if '--once' in sys.argv:
            return
        time.sleep(max(1, EVERY_S - (time.time() - t)))


if __name__ == '__main__':
    main()
