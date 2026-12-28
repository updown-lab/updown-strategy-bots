#!/usr/bin/env python3
"""read_sample.py - example for the data sample. No packages needed. Usage: python read_sample.py [seconds after the open]
For every 5m market it takes the Up mid price at that second and shows how often Up won in each price group."""
import collections
import csv
import glob
import gzip
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
AT = int(sys.argv[1]) if len(sys.argv) > 1 else 60

with open(os.path.join(HERE, 'btc_markets.csv'), newline='') as f:
    winner = {(r['frame'], r['open_ts']): r['winner'] for r in csv.DictReader(f)}

groups = collections.defaultdict(list)
for path in sorted(glob.glob(os.path.join(HERE, 'btc_book_1s_*.csv.gz'))):
    with gzip.open(path, 'rt', newline='') as f:
        for r in csv.DictReader(f):
            if r['frame'] == '5m' and int(r['t']) == AT and r['up_bid'] and r['up_ask']:
                mid = (float(r['up_bid']) + float(r['up_ask'])) / 2
                groups[min(int(mid * 10), 9)].append((mid, winner[r['frame'], r['open_ts']] == 'Up'))

print('5m markets, %d s after the open' % AT)
print('price group  markets  average price  Up won')
for g in sorted(groups):
    x = groups[g]
    print('%.1f - %.1f    %7d  %13.3f  %5.1f%%' % (g / 10, (g + 1) / 10, len(x), sum(a for a, _ in x) / len(x),
                                                   100 * sum(w for _, w in x) / len(x)))
