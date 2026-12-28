#!/usr/bin/env python3
"""pattern_price_table_wide.py - PAPER only (no keys, no orders, no network). A looser version of the 3-candle table bot (pattern_price_table_k3):
besides its own matches, also buy when, at T-30 s,
  'at30'  : the market ask of the table side is within 0.02 of the table price (but did not match at T-120 / T-60), or
  'above' : the ask is more than 0.02 ABOVE the table price (the market confirms the pattern), ask <= 0.90 (now switched off).
It tails pattern_price_table's ledger (read-only): every pattern_price_table_k3 NOMATCH(ask_off_cap) row in those two groups becomes a virtual buy of
10 USD at the recorded T-30 ask (taker fee from fees.py); every pattern_price_table_k3 FILL is copied as group 'match'
at its own walked price. Settlement on the official winner (data/gamma_results.jsonl).
Ledger data/pattern_price_table_wide/ledger.jsonl; heartbeat data/.pattern_price_table_wide_heartbeat. Starts at the current end of
pattern_price_table's ledger (no replay); restart restores open virtual buys from its own ledger.
Usage: PAPER_SAFE=1 python3 pattern_price_table_wide.py"""
import os, sys, json, time
import fees
from paths import DATA_DIR
import oslock as fcntl
VERSION = 'pattern_price_table_wide 1.1.1'
SRC = (DATA_DIR + '/two_candle_reversal/pattern_price_table/ledger.jsonl')
TRUTH = (DATA_DIR + '/gamma_results.jsonl')
OUT = (DATA_DIR + '/pattern_price_table_wide')
LED = OUT + '/ledger.jsonl'
HB = (DATA_DIR + '/.pattern_price_table_wide_heartbeat')
STAKE, FEE, MAXP, TOL = 10.0, fees.rate('btc', '5m'), 0.90, 0.02


def wr(row):
    row.setdefault('t', round(time.time(), 3)); row['version'] = VERSION
    with open(LED, 'a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n')


def group_of(r):
    a = (r.get('asks') or {}).get('-30'); c = (r.get('caps') or {}).get('-30')
    if a is None or c is None or not r.get('side'):
        return None, a, c
    if abs(a - c) <= TOL + 1e-9:
        g = 'at30'
    elif a > c + TOL + 1e-9:
        return None, a, c          # 'above' is switched off
    else:
        return None, a, c
    return (g if 0.02 <= a <= MAXP else None), a, c


def main():
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required')
    os.makedirs(OUT, exist_ok=True)
    lk = open((DATA_DIR + '/locks/pattern_price_table_wide.lock'), 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another pattern_price_table_wide runs')
    openb, done = {}, set()
    if os.path.exists(LED):
        for l in open(LED):
            try:
                r = json.loads(l)
            except Exception:
                continue
            if r.get('ev') == 'FILL':
                openb[r['key']] = r; done.add(r['key'])
            elif r.get('ev') == 'SETTLE':
                openb.pop(r['key'], None)
    while not os.path.exists(SRC):              # start pattern_price_table.py too: this bot reads its ledger
        time.sleep(5)
    off = os.path.getsize(SRC)
    toff = 0; truth = {}
    wr({'ev': 'START', 'pid': os.getpid(), 'src_offset': off, 'open_restored': len(openb),
        'sha256': __import__('hashlib').sha256(open(os.path.abspath(__file__), 'rb').read()).hexdigest()})
    buf = b''
    while True:
        # 1) new pattern_price_table rows
        if os.path.getsize(SRC) < off:
            wr({'ev': 'ERROR', 'err': 'source shrank; offset reset'}); off = os.path.getsize(SRC)
        with open(SRC, 'rb') as f:
            f.seek(off); chunk = f.read()
        off += len(chunk); buf += chunk
        *lines, buf = buf.split(b'\n')
        for raw in lines:
            try:
                r = json.loads(raw)
            except Exception:
                continue
            ev = r.get('ev')
            if ev == 'NOMATCH' and r.get('tag') == 'pattern_price_table_k3' and r.get('reason') == 'ask_off_cap':
                g, a, c = group_of(r)
                key = 'x|%s' % r.get('T')
                if g and key not in done:
                    sh = STAKE / a
                    row = {'ev': 'FILL', 'key': key, 'T': r['T'], 'group': g, 'pattern': r.get('pattern'), 'side': r['side'],
                           'price': a, 'table_price': c, 'shares': round(sh, 6), 'fee': round(FEE * a * (1 - a) * sh, 6)}
                    wr(row); openb[key] = row; done.add(key)
            elif ev == 'FILL' and str(r.get('oid', '')).startswith('pattern_price_table_k3|'):
                key = 'm|%s' % r.get('T')
                w = r.get('walk') or {}
                p = (w.get('notional') / w.get('shares')) if w.get('shares') and w.get('notional') else r.get('limit')
                if key not in done and p:
                    sh = float(w.get('shares') or STAKE / p)
                    row = {'ev': 'FILL', 'key': key, 'T': r['T'], 'group': 'match', 'side': r['side'], 'price': p,
                           'shares': round(sh, 6), 'fee': round(float(w.get('fee') or FEE * p * (1 - p) * sh), 6)}
                    wr(row); openb[key] = row; done.add(key)
        # 2) settlement
        if os.path.exists(TRUTH):
            with open(TRUTH) as f:
                f.seek(toff)
                for line in f:
                    if not line.endswith('\n'):
                        break
                    toff += len(line)
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    if d.get('coin') == 'btc' and 'tf' not in d and d.get('winner') in ('Up', 'Down'):
                        truth[int(d['ts'])] = d['winner']
        for key, o in list(openb.items()):
            w = truth.get(int(o['T']))
            if w is None:
                continue
            won = int(w == o['side'])
            pnl = o['shares'] * won - STAKE - o['fee'] if o['group'] != 'match' else o['shares'] * won - o['shares'] * o['price'] - o['fee']
            wr({'ev': 'SETTLE', 'key': key, 'T': o['T'], 'group': o['group'], 'side': o['side'], 'winner': w, 'won': won,
                'price': o['price'], 'pnl': round(pnl, 6)})
            del openb[key]
        try:
            with open(HB + '.tmp', 'w') as f:
                f.write(str(int(time.time())))
            os.replace(HB + '.tmp', HB)
        except OSError:                      # another program has the file open (Windows)
            pass
        time.sleep(2)


if __name__ == '__main__':
    main()
