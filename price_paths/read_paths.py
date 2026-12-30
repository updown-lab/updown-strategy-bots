"""read_paths.py - how often did Up win at each price? Reads the price path files with the standard library only.

    python price_paths/read_paths.py --coin btc --second 60
    python price_paths/read_paths.py --coin eth --second 0 --start 2026-10-01 --end 2026-10-31
"""
import argparse
import csv
import datetime as dt
import gzip
import math
import os
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))


def rows(coin):
    with gzip.open(os.path.join(HERE, coin + '_5m_price_paths.csv.gz'), 'rt', newline='') as f:
        yield from csv.DictReader(f)


def main():
    a = argparse.ArgumentParser()
    a.add_argument('--coin', choices=('btc', 'eth'), default='btc')
    a.add_argument('--second', type=int, default=60, choices=range(-120, 300, 10), metavar='SECOND', help='-120 to 290, in steps of 10')
    a.add_argument('--start', default='2026-01-01')
    a.add_argument('--end', default='2026-12-31')
    a = a.parse_args()
    cells, empty = defaultdict(list), 0
    for r in rows(a.coin):
        day = dt.datetime.fromtimestamp(int(r['market_open']), dt.timezone.utc).strftime('%Y-%m-%d')
        if not a.start <= day <= a.end:
            continue
        p = r['p%+d' % a.second]
        if p == '':
            empty += 1
            continue
        p = float(p)
        cells[min(int(p * 10 + 1e-9), 9)].append((day, p, r['winner'] == 'Up'))
    print('price of Up   markets  mean price  Up won    gap   error (by day)')
    for k in sorted(cells):
        c = cells[k]
        n = len(c)
        gap = sum(w - p for _, p, w in c) / n
        by = defaultdict(float)
        for d, p, w in c:
            by[d] += w - p - gap
        err = math.sqrt(sum(x * x for x in by.values())) / n
        print('%.1f - %.1f    %8d  %10.3f  %6.3f  %+.3f  %.3f' % (k / 10, (k + 1) / 10, n, sum(p for _, p, _ in c) / n, sum(w for *_, w in c) / n, gap, err))
    print('%d markets without a price at that second' % empty)


if __name__ == '__main__':
    main()
