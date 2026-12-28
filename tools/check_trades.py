"""check_trades.py - recomputes the paper trades of a bot from public results. Read only: no keys, no orders.

It asks Polymarket who won each market, works out the money again from the logged price and shares, and compares that with what
the bot wrote. Then it shows how much of the result rests on a few days or trades.

    python tools/check_trades.py data/average_price_spot/ledger.jsonl       a ledger of a bot from this repository
    python tools/check_trades.py my_trades.csv                              any other bot, as a CSV file

The CSV needs the columns coin, frame, market_open, side, price, shares. Optional: maker (1 for a resting order, no taker fee),
pnl (what the bot claims) and bot (to split the summary). frame is 5m, 15m or 4h; market_open is the opening time in UTC seconds.

    --fee 0.07     use this taker fee rate instead of today's (see bots/fees.py); older trades paid another rate
    --details      print every trade that does not match

Ledgers of the bots that use resting orders are counted as unreadable: put those trades in a CSV with maker = 1.
A correct ledger is not a profitable bot: this cannot tell whether a paper order would really have been filled.
"""
import argparse
import csv
import json
import math
import os
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'bots'))
import fees  # noqa: E402

FRAMES = ('5m', '15m', '4h')
S = requests.Session()
S.headers['User-Agent'] = 'pm-paper-bots/1.0'


def winner(market):
    """'Up' / 'Down', or None while the market is open or the answer cannot be read"""
    for wait in (1, 3, 0):
        try:
            r = S.get('https://gamma-api.polymarket.com/events', params={'slug': '%s-updown-%s-%d' % market}, timeout=15)
            if r.status_code == 200:
                d = r.json()
                if not d:
                    return None
                m = d[0]['markets'][0]
                p = [float(x) for x in json.loads(m['outcomePrices'])]
                return json.loads(m['outcomes'])[p.index(1.0)] if m.get('closed') and 1.0 in p else None
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
            pass
        time.sleep(wait)
    return None


def from_csv(path):
    out, bad = [], 0
    with open(path, newline='', encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            try:
                out.append(dict(bot=r.get('bot') or 'trades', key=None, coin=r['coin'].lower(), frame=r['frame'], T=int(float(r['market_open'])),
                                side=r['side'].capitalize(), price=float(r['price']), shares=float(r['shares']),
                                maker=str(r.get('maker') or '0').lower() in ('1', 'true', 'yes'), fee=None,
                                pnl=float(r['pnl']) if r.get('pnl') else None, said=None))
            except (KeyError, ValueError, AttributeError):
                bad += 1
    return out, bad


def ident(r):
    """one name per trade; some bots log no key"""
    return r.get('ikey') or r.get('key') or '%s|%s|%s' % (r.get('arm') or r.get('leg'), r.get('coin') or r.get('c'), r.get('T', r.get('b')))


def from_ledger(path):
    """ledgers of the bots here: one fill row and one SETTLE row per trade, or a SETTLE row that holds both"""
    fills, settles, bad = {}, [], 0
    with open(path, encoding='utf-8') as f:
        for line in f:
            try:
                r = json.loads(line)
                k = ident(r)
                if r['ev'] == 'SETTLE':
                    settles.append(r)
                elif (r['ev'] in ('FILL', 'BET', 'ENTRY', 'SHADOW') or r['ev'] == 'DECISION' and r.get('action') == 'TRADE'):
                    fills[k] = r
            except (ValueError, KeyError, AttributeError, TypeError):
                bad += 1
    out = []
    for r in settles:
        k = ident(r)
        x = fills.get(k) or r
        x = dict(x, **x['fill']) if isinstance(x.get('fill'), dict) else x
        try:
            sh = float(x.get('shares') or 0)
            paid = x.get('usd') or x.get('notional')
            price = float(paid) / sh if paid and sh else float(x.get('vwap') or x.get('price') or 0)
            coin = r.get('coin') or r.get('c') or x.get('coin')
            frame = r.get('tf') or r.get('f') or x.get('tf')
            if not coin or not frame:              # single-market bots do not log it
                name = str(r.get('version', ''))
                coin = coin or ('sol' if '_sol' in name else 'eth' if '_eth' in name else 'btc')
                found = re.search(r'_(5m|15m|1h|4h)\b', name)
                frame = frame or (found.group(1) if found else '5m')
            if not sh or not 0 < price < 1:
                bad += 1
                continue
            bot = str(r.get('arm') or '%s %s' % (r.get('leg', ''), r.get('book', ''))).strip() or 'all'
            side = r.get('side') or x.get('side') or {True: 'Up', False: 'Down'}.get(r.get('up'))
            out.append(dict(bot=bot, key=k, coin=coin, frame=frame, T=int(r.get('T', r.get('b'))), side=side, price=price, shares=sh,
                            maker=False, fee=x.get('fee'), pnl=r.get('pnl'), said=r.get('winner')))
        except (KeyError, ValueError, TypeError, AttributeError):
            bad += 1
    still_open = len(set(fills) - {ident(r) for r in settles})
    if still_open:
        print('%d fills have no settlement in the ledger yet; they are not counted' % still_open)
    return out, bad


def summary(name, rows):
    by = defaultdict(float)
    for r in rows:
        by[time.strftime('%Y-%m-%d', time.gmtime(r['T']))] += r['net']
    v = list(by.values())
    n, net, cost = len(rows), sum(v), sum(r['price'] * r['shares'] for r in rows)
    need = sum(r['price'] + r['fee_now'] / r['shares'] for r in rows) / n
    print('\n%s: %d trades on %d day(s), paid %.2f USD, net %+.2f USD (%+.1f%%)' % (name, n, len(v), cost, net, 100 * net / cost))
    print('  won %.1f%%, needed %.1f%% to break even; fees %.2f USD' % (100 * sum(r['won'] for r in rows) / n, 100 * need, sum(r['fee_now'] for r in rows)))
    top = sorted((r['net'] for r in rows), reverse=True)
    if len(v) > 1 and n > 3:
        print('  without the best day %+.2f, without the best 3 trades %+.2f' % (net - max(v), net - sum(top[:3])))
    if len(v) >= 5 and statistics.stdev(v) > 0:
        print('  day t %+.2f (below 2 is not shown)' % (statistics.mean(v) / statistics.stdev(v) * math.sqrt(len(v))))
    else:
        print('  fewer than 5 days: far too short to judge')


def main():
    a = argparse.ArgumentParser(description='Recompute paper trades from public results.')
    a.add_argument('file')
    a.add_argument('--fee', type=float, help='taker fee rate for every trade')
    a.add_argument('--details', action='store_true')
    a = a.parse_args()
    if not os.path.isfile(a.file):
        raise SystemExit('No such file: ' + a.file)
    rows, bad = from_csv(a.file) if a.file.lower().endswith('.csv') else from_ledger(a.file)
    known = [r for r in rows if r['frame'] in FRAMES and r['side'] in ('Up', 'Down') and 0 < r['price'] < 1 and r['shares'] > 0]
    other = len(rows) - len(known)
    if not known:
        raise SystemExit('No settled 5m, 15m or 4h trades to check (%d unreadable, %d of another kind).' % (bad, other))
    markets = sorted({(r['coin'], r['frame'], r['T']) for r in known})
    with ThreadPoolExecutor(6) as ex:
        W = dict(zip(markets, ex.map(winner, markets)))
    done, count = [], Counter()
    for r in known:
        w = W[(r['coin'], r['frame'], r['T'])]
        if w is None:
            count['no result yet'] += 1
            continue
        rate = 0.0 if r['maker'] else a.fee if a.fee is not None else fees.rate(r['coin'], r['frame'])
        r['won'] = int(w == r['side'])
        r['fee_now'] = rate * r['price'] * (1 - r['price']) * r['shares']
        r['net'] = r['shares'] * (r['won'] - r['price']) - r['fee_now']
        slack = 0.01 + 0.0001 * r['shares']        # prices are logged with four decimals
        wrong = []
        if r['said'] and r['said'] != w:
            wrong.append('winner: bot %s, official %s' % (r['said'], w))
        if r['fee'] is not None and abs(float(r['fee']) - r['fee_now']) > slack:
            wrong.append('fee: bot %.4f, here %.4f' % (float(r['fee']), r['fee_now']))
        if r['pnl'] is not None and abs(float(r['pnl']) - r['net']) > slack:
            wrong.append('money: bot %+.4f, here %+.4f' % (float(r['pnl']), r['net']))
        for x in wrong:
            count[x.split(':')[0] + ' differs'] += 1
        if wrong and a.details:
            print('%s %s %d %s: %s' % (r['coin'], r['frame'], r['T'], r['side'], '; '.join(wrong)))
        done.append(r)
    twice = sum(n - 1 for n in Counter(r['key'] for r in done if r['key']).values())
    print('%d trades checked. Winner differs: %d, fee differs: %d, money differs: %d, settled twice: %d' % (
        len(done), count['winner differs'], count['fee differs'], count['money differs'], twice))
    print('Not checked: %d without a result yet, %d unreadable, %d of another kind' % (count['no result yet'], bad, other))
    groups = defaultdict(list)
    for r in done:
        groups[r['bot']].append(r)
    for g in sorted(groups):
        summary(g, groups[g])


if __name__ == '__main__':
    main()
