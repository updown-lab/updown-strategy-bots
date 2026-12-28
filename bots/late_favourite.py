#!/usr/bin/env python3
"""late_favourite.py - PAPER forward test of the late-favourite rule (btc 15m, ask 0.90-0.97). No keys, no orders.
Arms MAIN / CTRL_LOW / ETH15 / BTC5, window E-120..E-30, decision book + fresh book walk to ask + 0.01, 5 USD."""
import os, json, time, requests
import fees
from paths import DATA_DIR
if os.environ.get('PAPER_SAFE') != '1':
    raise SystemExit('PAPER_SAFE=1 required')
VERSION = 'late_favourite 1.0.1'
D = os.environ.get('LATE_FAVOURITE_DIR', (DATA_DIR + '/late_favourite')); LED = D + '/ledger.jsonl'; HB = os.environ.get('LATE_FAVOURITE_HB', (DATA_DIR + '/.late_favourite_heartbeat'))
ARMS = {'MAIN': ('btc', '15m', 0.90, 0.97), 'CTRL_LOW': ('btc', '15m', 0.80, 0.89),
        'ETH15': ('eth', '15m', 0.90, 0.97), 'BTC5': ('btc', '5m', 0.90, 0.97)}
LEN = {'5m': 300, '15m': 900}
W0, W1, USD = 120, 30, 5.0
S = requests.Session()


def wr(d):
    d['t'] = round(time.time(), 3); d['version'] = VERSION
    with open(LED, 'a') as f:
        f.write(json.dumps(d) + '\n')


def get(url, params=None, js=None):
    for _ in range(2):
        try:
            r = S.post(url, json=js, timeout=4) if js is not None else S.get(url, params=params, timeout=6)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
    return None


def market(c, f, T):
    d = get('https://gamma-api.polymarket.com/events', {'slug': '%s-updown-%s-%d' % (c, f, T)})
    try:
        m = d[0]['markets'][0]; outs = json.loads(m['outcomes']); toks = json.loads(m['clobTokenIds'])
        return {'Up': toks[outs.index('Up')], 'Down': toks[outs.index('Down')], 'm': m}
    except Exception:
        return None


def books(tk):
    b = get('https://clob.polymarket.com/books', js=[{'token_id': tk['Up']}, {'token_id': tk['Down']}])
    if not b:
        return None
    out = {}
    for x in b:
        side = 'Up' if x.get('asset_id') == tk['Up'] else 'Down'
        out[side] = sorted((float(a['price']), float(a['size'])) for a in x.get('asks') or []
                           if a.get('price') and a.get('size') and 0 < float(a['price']) < 1)
    return out if len(out) == 2 else None


def walk(asks, lim):
    sh = usd = 0.0
    for p, s in asks:
        if p > lim + 1e-9:
            break
        take = min(s, (USD - usd) / p)
        if take <= 1e-9:
            break
        sh += take; usd += take * p
    return sh, usd


def main():
    os.makedirs(D, exist_ok=True)
    import hashlib
    wr({'ev': 'START', 'pid': os.getpid(), 'sha256': hashlib.sha256(open(os.path.abspath(__file__), 'rb').read()).hexdigest()})
    toks, done, opn = {}, set(), {}          # opn: key -> trade row awaiting settlement
    try:                                      # resume after a restart
        for l in open(LED):
            try:
                r = json.loads(l)
            except ValueError:               # half-written line after a crash
                continue
            if r['ev'] in ('TRADE', 'MISSED'):
                done.add((r['arm'], r['c'], r['f'], r['T']))
                if r['ev'] == 'TRADE':
                    opn[(r['arm'], r['c'], r['f'], r['T'])] = r
            elif r['ev'] == 'SETTLE':
                opn.pop((r['arm'], r['c'], r['f'], r['T']), None)
    except FileNotFoundError:
        pass
    last_settle = 0
    while True:
        now = time.time()
        open(HB, 'w').write(str(int(now)))
        for cf in {(a[0], a[1]) for a in ARMS.values()}:
            c, f = cf; L = LEN[f]; T = int(now // L * L); E = T + L
            if not (E - W0 <= now <= E - W1):
                continue
            if (c, f, T) not in toks:
                toks[(c, f, T)] = market(c, f, T)
            tk = toks[(c, f, T)]
            if not tk:
                continue
            b = books(tk)
            if not b:
                continue
            for arm, (ac, af, lo, hi) in ARMS.items():
                key = (arm, c, f, T)
                if (ac, af) != cf or key in done:
                    continue
                for side in ('Up', 'Down'):
                    asks = b[side]
                    if not asks:
                        continue
                    a = asks[0][0]
                    if lo - 1e-9 <= a <= hi + 1e-9 and sum(s for p, s in asks if p <= a + 0.01 + 1e-9) >= 5:
                        done.add(key)
                        b2 = books(tk)
                        sh, usd = walk(b2[side], round(a + 0.01, 2)) if b2 else (0, 0)
                        row = dict(arm=arm, c=c, f=f, T=T, E=E, side=side, rel=round(E - now, 1), ask_dec=a,
                                   ask_fill=b2[side][0][0] if b2 and b2[side] else None, shares=round(sh, 4), usd=round(usd, 4),
                                   vwap=round(usd / sh, 4) if sh else None)
                        if usd >= 1.0:
                            row['ev'] = 'TRADE'; wr(row); opn[key] = row
                        else:
                            row['ev'] = 'MISSED'; wr(row)
                        break
        if now - last_settle > 60:
            last_settle = now
            for key, r in list(opn.items()):
                if now < r['E'] + 120:
                    continue
                mk = market(r['c'], r['f'], r['T'])
                try:
                    m = mk['m']; op = [float(x) for x in json.loads(m['outcomePrices'])]; outs = json.loads(m['outcomes'])
                except Exception:
                    continue
                if not m.get('closed') or max(op) < 0.99:
                    continue
                win = outs[op.index(max(op))]; p = r['vwap']; fee = fees.rate(r['c'], r['f']) * p * (1 - p) * r['shares']
                pnl = (r['shares'] if win == r['side'] else 0) - r['usd'] - fee
                wr({'ev': 'SETTLE', 'arm': r['arm'], 'c': r['c'], 'f': r['f'], 'T': r['T'], 'side': r['side'], 'winner': win,
                    'won': int(win == r['side']), 'vwap': p, 'shares': r['shares'], 'fee': round(fee, 5), 'pnl': round(pnl, 5)})
                opn.pop(key)
            for k in [k for k in toks if k[2] + LEN[k[1]] < now - 3600]:
                toks.pop(k)
        time.sleep(max(0.0, 1.0 - (time.time() - now)))


if __name__ == '__main__':
    main()
