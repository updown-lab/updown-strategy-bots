#!/usr/bin/env python3
"""truth_collector.py - writes the official winners of finished up/down markets, which every bot needs to settle.
Run it beside the bots. Public gamma API only: no keys, no orders.
Files in the data folder: gamma_results.jsonl (5m), gamma_results_mtf.jsonl (15m, 4h), truth_1h.jsonl (1h).
Usage: python truth_collector.py [--hours N] [--once]     N = hours of history to fill at the start (default 2)"""
import sys, json, time, argparse

_argv = sys.argv[:]
sys.argv = [sys.argv[0]]                      # two_candle_reversal must not see our flags at import
import two_candle_reversal as P
sys.argv = _argv
from paths import DATA_DIR

COINS = ('btc', 'eth', 'sol', 'xrp', 'bnb', 'doge', 'hype')
FILES = {'5m': 'gamma_results.jsonl', '15m': 'gamma_results_mtf.jsonl', '4h': 'gamma_results_mtf.jsonl', '1h': 'truth_1h.jsonl'}


def winner(coin, tf, T):
    r = P.SESS.get(P.GAMMA, params={'slug': P.slug_of(coin, tf, T)}, headers=P.HDR, timeout=10)
    ev = r.json() if r.status_code == 200 else []
    if not ev or not ev[0].get('markets'):
        return None
    m = ev[0]['markets'][0]
    if not m.get('closed'):
        return None
    px = [float(x) for x in json.loads(m.get('outcomePrices') or '[]')]; names = json.loads(m.get('outcomes') or '[]')
    if len(px) != 2 or max(px) < 0.99:
        return None
    return names[px.index(max(px))]


def load():
    done = set()
    for fn in set(FILES.values()):
        try:
            for l in open(DATA_DIR + '/' + fn):
                r = json.loads(l); done.add((r['coin'], r.get('tf') or r.get('frame') or '5m', r['ts']))
        except FileNotFoundError:
            pass
    return done


def write(coin, tf, T, w):
    row = {'coin': coin, 'ts': T, 'winner': w}
    if tf == '1h':
        row['frame'] = tf
    elif tf != '5m':
        row['tf'] = tf
    with open(DATA_DIR + '/' + FILES[tf], 'a', newline='\n') as f:
        f.write(json.dumps(row) + '\n')


def main():
    a = argparse.ArgumentParser(); a.add_argument('--hours', type=float, default=2); a.add_argument('--once', action='store_true')
    a = a.parse_args()
    done = load(); start = time.time() - a.hours * 3600; tries = {}
    while True:
        now = time.time(); start = max(start, now - 2 * 86400); n = 0
        for tf in FILES:
            T = P.prev_start(tf, P.start_of(tf, now))
            while T >= start - P.end_of(tf, T) + T:
                for c in COINS:
                    k = (c, tf, T); age = now - P.end_of(tf, T)
                    if k in done or age < 5 or now < tries.get(k, 0):
                        continue
                    tries[k] = now + (10 if age < 900 else 600)      # not resolved yet: ask again later
                    try:
                        w = winner(c, tf, T)
                    except Exception:
                        w = None
                    if w in ('Up', 'Down'):
                        write(c, tf, T, w); done.add(k); tries.pop(k, None); n += 1
                T = P.prev_start(tf, T)
        if n:
            print(time.strftime('%H:%M:%S'), 'new results:', n, flush=True)
        if a.once:
            return
        time.sleep(2)


if __name__ == '__main__':
    main()
