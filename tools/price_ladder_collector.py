"""price_ladder_collector.py - records Polymarket "above $K" and "price between" crypto markets. Read only: no keys, no orders.

Once an hour, for BTC, ETH, SOL and XRP, it writes one JSON row to data/price_ladders.jsonl with
  - every open "above $K" ladder: strike, mid price, best bid and best ask
  - every open "price between A and B" group that ends at the same time as a ladder
  - two consistency checks:
      order: "above" must not cost more at a higher strike. Reported only when the bid of the higher strike is over the
             ask of the lower strike, so a stale mid price does not count.
      range: the price of a range against the difference between its two ladder strikes, in mid prices.

    python price_ladder_collector.py --once     one snapshot
    python price_ladder_collector.py            keep running

A gap between mid prices is not a profit: you pay the ask, sell at the bid and pay fees on each leg.
"""
import json
import os
import re
import sys
import time

import requests

DATA_DIR = os.environ.get('PMBOTS_DATA') or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data')
OUT = os.path.join(DATA_DIR, 'price_ladders.jsonl')
GAMMA = 'https://gamma-api.polymarket.com'
EVERY_S = 3600
COINS = {'BTC': ('bitcoin', 'btc-multi-strikes-weekly'), 'ETH': ('ethereum', 'ethereum-multi-strikes-weekly'),
         'SOL': ('solana', 'solana-multi-strikes-weekly'), 'XRP': ('xrp', 'xrp-multi-strikes-weekly')}
MONEY = re.compile(r'\$\s*([\d,]+(?:\.\d+)?)\s*(k)?', re.I)


def get(url, **params):
    for i in range(3):
        try:
            r = requests.get(url, params=params, timeout=15)
            r.raise_for_status()
            return r.json()
        except requests.RequestException:
            if i == 2:
                raise
            time.sleep(2 * (i + 1))


def money(text):
    return [float(a.replace(',', '')) * (1000 if k else 1) for a, k in MONEY.findall(text or '')]


def quote(m):
    try:
        bid, ask = float(m['bestBid']), float(m['bestAsk'])
    except (KeyError, TypeError, ValueError):
        return None
    return (bid, ask) if 0 <= bid < ask <= 1 else None


def ladder(event):
    out = []
    for m in event.get('markets') or []:
        text = m.get('question') or ''
        k, q = money(text), quote(m)
        if not m.get('closed') and ' above ' in text.lower() and len(k) == 1 and q:
            out.append({'strike': k[0], 'bid': q[0], 'ask': q[1], 'mid': round(sum(q) / 2, 4)})
    return sorted(out, key=lambda x: x['strike'])


def ranges(event):
    out = []
    for m in event.get('markets') or []:
        text = m.get('question') or ''
        k, q = money(text), quote(m)
        if not m.get('closed') and 'between' in text.lower() and len(k) == 2 and q:
            out.append({'low': min(k), 'high': max(k), 'bid': q[0], 'ask': q[1], 'mid': round(sum(q) / 2, 4)})
    return sorted(out, key=lambda x: x['low'])


def one_coin(name, slug):
    series = get(GAMMA + '/series', slug=slug)
    if not series:
        return {'ladders': [], 'note': 'series not found'}
    events = get(GAMMA + '/events', series_id=series[0]['id'], active='true', closed='false', limit=20)
    found = get(GAMMA + '/public-search', q=name + ' price on', limit_per_type=20) or {}
    groups = {}
    for e in found.get('events') or []:
        full = get(GAMMA + '/events', slug=e['slug']) if e.get('slug') and not e.get('closed') else None
        if full and name in (full[0].get('title') or '').lower():
            r = ranges(full[0])
            if len(r) >= 2:
                groups[full[0].get('endDate')] = r
    out = []
    for e in events:
        lad = ladder(e)
        if len(lad) < 3:
            continue
        order = [{'low': a['strike'], 'high': b['strike'], 'gap': round(b['bid'] - a['ask'], 4)}
                 for i, a in enumerate(lad) for b in lad[i + 1:] if b['bid'] > a['ask']]
        mid = {x['strike']: x['mid'] for x in lad}
        rng = groups.get(e.get('endDate'), [])
        check = [{'low': r['low'], 'high': r['high'], 'range_mid': r['mid'], 'ladder_mid': round(mid[r['low']] - mid[r['high']], 4)}
                 for r in rng if r['low'] in mid and r['high'] in mid]
        out.append({'title': e.get('title'), 'end': e.get('endDate'), 'strikes': lad, 'ranges': rng, 'order_breaks': order,
                    'range_check': check})
    return {'ladders': out}


def snapshot():
    row = {'t': round(time.time(), 1), 'spot': {}, 'coins': {}, 'errors': []}
    for coin, (name, slug) in COINS.items():
        try:
            row['spot'][coin] = float(get('https://api.binance.com/api/v3/ticker/price', symbol=coin + 'USDT')['price'])
            row['coins'][coin] = one_coin(name, slug)
        except Exception as e:
            row['errors'].append('%s: %s' % (coin, type(e).__name__))
    with open(OUT, 'a', encoding='utf-8') as f:
        f.write(json.dumps(row) + '\n')
    return row


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    while True:
        t = time.time()
        row = snapshot()
        lads = {c: d['ladders'] for c, d in row['coins'].items()}
        print(time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime()),
              ' '.join('%s: %d ladders, %d order breaks, %d ranges checked' % (
                  c, len(l), sum(len(x['order_breaks']) for x in l), sum(len(x['range_check']) for x in l)) for c, l in lads.items()),
              row['errors'] or '', flush=True)
        if '--once' in sys.argv:
            return
        time.sleep(max(1, EVERY_S - (time.time() - t)))


if __name__ == '__main__':
    main()
