#!/usr/bin/env python3
"""big_move_reversal_eth_bid.py - PAPER bot. The eth 5m signals of big_move_reversal, entered with a resting bid.
It reads new TRADE decisions from the ledger of big_move_reversal.py, which must run at the same time. At each decision it
posts virtual post-only bids of 6 shares on the signal side and cancels them 5 s before the open:
  REF: 0.50 | A: 0.51 | B: 0.50, only if the best ask of that side was >= 0.515 at the decision.
Fills by the strict model of market_book.py on the live public websocket. No maker fee. Held to the official outcome.
Usage: PAPER_SAFE=1 python big_move_reversal_eth_bid.py"""
import os, sys, json, time, math, hashlib, requests
if os.environ.get('PAPER_SAFE') != '1':
    raise SystemExit('PAPER_SAFE=1 required')
from paths import DATA_DIR
import oslock as fcntl
import market_book
VERSION = 'big_move_reversal_eth_bid 1.0.0'
D = DATA_DIR + '/big_move_reversal_eth_bid'; LED = D + '/ledger.jsonl'; HB = DATA_DIR + '/.big_move_reversal_eth_bid_heartbeat'
SRC = DATA_DIR + '/two_candle_reversal/big_move_reversal/ledger.jsonl'
ARMS = (('REF', 0.50, None), ('A', 0.51, None), ('B', 0.50, 0.515))
N, CANCEL_AT, MIN_LEAD = 6, -5, 20
S = requests.Session(); S.headers.update({'User-Agent': 'pm-paper-bots/1.0'})


def wr(d):
    d['t'] = round(time.time(), 3); d['version'] = VERSION
    with open(LED, 'a') as f:
        f.write(json.dumps(d, separators=(',', ':')) + '\n')


def outcome(T):
    try:
        d = S.get('https://gamma-api.polymarket.com/events', params={'slug': 'eth-updown-5m-%d' % T}, timeout=6).json()
        m = d[0]['markets'][0]; op = [float(x) for x in json.loads(m['outcomePrices'])]; outs = json.loads(m['outcomes'])
        if m.get('closed') and max(op) >= 0.99:
            return outs[op.index(max(op))]
    except Exception:
        pass
    return None


def main():
    os.makedirs(D, exist_ok=True)
    lk = open(DATA_DIR + '/locks/big_move_reversal_eth_bid.lock', 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another big_move_reversal_eth_bid runs')
    if not os.path.exists(SRC):
        print('waiting for the ledger of big_move_reversal.py', flush=True)
    while not os.path.exists(SRC):
        time.sleep(2)
    wr({'ev': 'START', 'pid': os.getpid(), 'sha256': hashlib.sha256(open(os.path.abspath(__file__), 'rb').read()).hexdigest(),
        'market_book_sha256': hashlib.sha256(open(market_book.__file__, 'rb').read()).hexdigest()})
    done, opn = set(), {}
    try:
        for l in open(LED):
            try:
                r = json.loads(l)
            except ValueError:               # half-written line after a crash
                continue
            if r['ev'] in ('DEC', 'SKIPDEC'):
                done.add(r['T'])
            elif r['ev'] == 'RESULT' and r['state'] == 'FILLED':
                opn[(r['arm'], r['T'])] = r
            elif r['ev'] == 'SETTLE':
                opn.pop((r['arm'], r['T']), None)
    except FileNotFoundError:
        pass
    fh = open(SRC); fh.seek(0, 2); buf = ''
    mk, books, dec, live = {}, {}, [], []          # mk: T -> (up, dn); books: T -> market_book.Books; live: (T, arm, Order, row)
    last_settle = last_hb = 0
    while True:
        now = time.time()
        if now - last_hb >= 5:
            last_hb = now
            try:
                with open(HB, 'w') as f:
                    f.write(str(int(now)))
            except OSError:                  # another program has the file open (Windows)
                pass
        chunk = fh.read()
        if chunk:
            buf += chunk; lines = buf.split('\n'); buf = lines.pop()
            for l in lines:
                try:
                    r = json.loads(l)
                except Exception:
                    continue
                if r.get('coin') != 'eth' or r.get('tf', '5m') != '5m':
                    continue
                if r.get('ev') == 'MARKET':
                    mk[int(r['T'])] = (r['up'], r['dn'])
                elif r.get('ev') == 'DECISION' and r.get('action') == 'TRADE' and int(r['T']) not in done:
                    dec.append(r)
        for T, (up, dn) in list(mk.items()):          # websocket from T-200 to T+10
            if T - 200 <= now <= T + 10 and T not in books:
                books[T] = market_book.Books([up, dn]).start()
            if now > T + 10:
                mk.pop(T)
        for T in [T for T in books if now > T + 10]:
            books.pop(T).close()
        for r in list(dec):
            T = int(r['T']); side = r['side']; tok = r['up'] if side == 'Up' else r['dn']
            b = books.get(T)
            if now > T - MIN_LEAD:
                dec.remove(r); done.add(T)
                wr({'ev': 'SKIPDEC', 'T': T, 'side': side, 'why': 'late' if b is not None else 'no_book'}); continue
            if b is None:                              # MARKET row seen before our start: open the socket now
                books[T] = market_book.Books([r['up'], r['dn']]).start(); continue
            if not b.ready([tok]):
                continue                               # wait for the book snapshot (at most until T-20)
            dec.remove(r); done.add(T)
            bkd = r.get('book_up' if side == 'Up' else 'book_dn') or {}
            ba_dec = bkd.get('ba')
            bb, bbs, ba, bas = b.best(tok)
            wr({'ev': 'DEC', 'T': T, 'side': side, 'token': tok, 'ask_dec': ba_dec, 'bid_dec': bkd.get('bb'), 'ws_bb': bb,
                'ws_ba': ba, 'lead_s': round(T - now, 2), 'dec_t': r.get('t')})
            for arm, px, need in ARMS:
                if need is not None and not (ba_dec is not None and ba_dec >= need - 1e-9):
                    wr({'ev': 'RESULT', 'arm': arm, 'T': T, 'side': side, 'state': 'SKIP', 'px': px, 'ask_dec': ba_dec}); continue
                o = b.post(arm, tok, px, N, T + CANCEL_AT)
                if o.state == 'REJECTED':
                    wr({'ev': 'RESULT', 'arm': arm, 'T': T, 'side': side, 'state': 'REJECTED', 'px': px, 'ws_ba': ba})
                else:
                    live.append((T, arm, o, {'side': side, 'px': px}))
        for item in list(live):
            T, arm, o, x = item
            if now < T + CANCEL_AT + 1 and o.state == 'LIVE':
                continue
            live.remove(item)
            row = {'ev': 'RESULT', 'arm': arm, 'T': T, 'side': x['side'], 'px': x['px'], 'state': 'FILLED' if o.state == 'FILLED' else 'NOFILL',
                   'how': o.how, 'queue': round(o.queue, 2), 'vol_at_px': round(o.vol, 2),
                   'fill_rel': round(o.t_fill - T, 2) if o.t_fill else None, 'shares': N if o.state == 'FILLED' else 0,
                   'ws_drops': books[T].drops if T in books else None}
            wr(row)
            if row['state'] == 'FILLED':
                opn[(arm, T)] = row
        if now - last_settle > 60:
            last_settle = now
            for key, r in list(opn.items()):
                if now < r['T'] + 300 + 120:
                    continue
                w = outcome(r['T'])
                if w is None:
                    continue
                won = int(w == r['side'])
                wr({'ev': 'SETTLE', 'arm': r['arm'], 'T': r['T'], 'side': r['side'], 'winner': w, 'won': won, 'px': r['px'],
                    'shares': N, 'pnl': round(N * won - N * r['px'], 4)})
                opn.pop(key)
        time.sleep(0.1)


if __name__ == '__main__':
    main()
