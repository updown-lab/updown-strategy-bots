#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pattern_price_table.py - PAPER bot "pattern_price_table": btc 5m only, price-cap table rule, k = 2 and k = 3 virtual bots.
For every btc 5m market T, at each of the three reads T-120, T-60, T-30: the k = 2, 3 patterns = slot j = 1 (the market
[T-300, T) still running) from the PROVISIONAL Binance bit (two_candle_reversal.provisional: last 1m close vs the 5m
candle open, as before_open / big_move_reversal_guarded) + slots j = 2..k from the OFFICIAL gamma winners (gamma_results.jsonl, slot-exact, missing
slot -> no pattern for that k); then the CLOB book of both tokens.  A (k, side) with a caps row MATCHES if the pattern is
the same at all three reads (a change -> NOMATCH pattern_changed) and |best ask of the side - cap[moment]| <= 0.02 at
all three moments.  After T a CHECK row per k compares the provisional pattern with the final official one.
A second virtual arm "dir" (tags pattern_price_table_dir_k2 / pattern_price_table_dir_k3) on the same markets: at each read T-120, T-60,
T-30, T+0 in order, the pattern of that k (same provisional j = 1 bit) selects a pattern_price_table_dir_caps.json row {side, caps};
best ask of that side <= caps[moment] -> paper BUY 10 USD at the walked ask (DIR_FILL, one per (k, market), later
moments not checked); else DIR_SKIP (ask_over_cap / no_pattern / no_caps_row / no_book / no_ask) and the next moment.  At T-30 per k: both sides matched -> SKIP both_sides; one side -> paper limit BUY 10 USD at
limit = cap["0"], filled when the 10 USD walk over the real asks (<= 0.999, two_candle_reversal.walk) has vwap <= limit (fee
0.07 p (1-p) per share), else re-checked at T-15 and T+0, unfilled at T+0 -> CANCEL.  One trade per (k, market).
Settlement: official winner (gamma_results.jsonl ts == T; gamma API fallback after 6 h; VOID after 48 h).
two_candle_reversal.py is imported read-only (market ids, books, walk, truth tail).  PAPER ONLY: public REST + local truth files,
no keys, no orders, no accounts; exits unless PAPER_SAFE=1.  Usage: pattern_price_table.py [--dry MINUTES] | --status"""
import os, sys, json, time, threading, collections
from paths import DATA_DIR, CODE_DIR
import oslock as fcntl

_argv = sys.argv[:]
sys.argv = [sys.argv[0]]                      # two_candle_reversal must not see our flags at import (its VARIANT stays None)
import two_candle_reversal as P
sys.argv = _argv

VERSION = 'pattern_price_table 1.3.0'
NAME = 'pattern_price_table'
MODE = 'dry' if '--dry' in sys.argv else ('status' if '--status' in sys.argv else 'paper')
BASE = P.BASE
DIR_OFF = True              # the dir arm (pattern_price_table_dir_k2 / k3) is switched off
DIR_CAPS_F = CODE_DIR + '/pattern_price_table_dir_caps.json'
CAPS_F = CODE_DIR + '/pattern_price_table_caps.json'
OUT = '%s/two_candle_reversal%s/%s' % (BASE, '_dry' if MODE == 'dry' else '', NAME)
LED = OUT + '/ledger.jsonl'
HBJ = OUT + '/heartbeat.json'
FIRSTF = OUT + '/first_start.txt'
HB = (DATA_DIR + '/.pattern_price_table_heartbeat') + ('_dry' if MODE == 'dry' else '')
LOCK = (DATA_DIR + '/locks/pattern_price_table%s.lock') % ('_dry' if MODE == 'dry' else '')
TRUTH = (DATA_DIR + '/gamma_results.jsonl')

# ---------------------------------------------------------------- fixed parameters
COIN, TF, SPAN = 'btc', '5m', 300
KS = (2, 3)                    # virtual bots pattern_price_table_k2, pattern_price_table_k3
STAKE = 10.0                   # USD per paper limit order
TOL = 0.02                     # |best ask - cap| <= TOL at every match moment
MOMENTS = (-120, -60, -30)     # match reads (s from the open T)
RECHECKS = (-15, 0)            # open-order re-checks; unfilled at 0 -> CANCEL
DIR_MOMENTS = (-120, -60, -30, 0)   # dir arm moments (the T+0 book is always read)
READ_WIN = 10.0                # s after a moment during which a failed /books read is retried
SLOT_J1 = 1                    # slot j = 1 = market starting at T - 300 (rule: markets T-300k .. T-300); j = 1 bit provisional
CHECK_WAIT = 1800.0            # s after T to wait for the official winner of slot j = 1 before the CHECK row
EPS = 1e-9

P.COINS = (COIN,)
P.TFS = (TF,)
P.VARIANT = NAME
P.TAG = NAME
P.OUT, P.LED, P.HBJ, P.FIRSTF, P.HB, P.LOCK = OUT, LED, HBJ, FIRSTF, HB, LOCK
P.SESS.headers.update(P.HDR)

CAPS = {}
DCAPS = {}                     # 'k|pattern' -> {side, win, n, caps}
ST = {}                        # T -> market state (this run)
OPEN = {}                      # oid -> open paper order
PEND = {}                      # oid -> filled trade awaiting settlement
CNT = collections.Counter()
KCNT = {k: collections.Counter() for k in KS}
DCNT = {k: collections.Counter() for k in KS}   # dir arm counts
FIRST = [0.0]
START0 = [0.0]
LAST_ALIVE = [0.0]


def wr(row, k=None, tag=None):
    row.setdefault('t', round(time.time(), 3))
    row['tag'] = tag or (NAME if k is None else 'pattern_price_table_k%d' % k)
    if k is not None:
        row['k'] = k
    row['variant'] = NAME
    with P.WLOCK:
        with open(LED, 'a') as f:
            f.write(json.dumps(row, separators=(',', ':')) + '\n')


P.wr = wr                       # MARKET / ERROR / WINNER_CHANGED rows of the imported helpers land in our ledger


# ---------------------------------------------------------------- pure rules
def load_caps(path=CAPS_F):
    d = json.load(open(path))
    out = {}
    for key, v in d.items():
        k, pat, side = key.split('|')
        if int(k) not in KS or side not in ('Up', 'Down') or set(pat) - set('UD') or len(pat) != int(k):
            raise ValueError('bad caps key %r' % key)
        out[key] = {m: float(v[m]) for m in ('-120', '-60', '-30', '0')}
    return out


def load_dir_caps(path=DIR_CAPS_F):
    d = json.load(open(path))
    out = {}
    for key, v in d.items():
        k, pat = key.split('|')
        if int(k) not in KS:
            continue
        if v['side'] not in ('Up', 'Down') or set(pat) - set('UD') or len(pat) != int(k):
            raise ValueError('bad dir caps row %r' % key)
        out[key] = {'side': v['side'], 'win': v.get('win'), 'n': v.get('n'), 'caps': {m: float(v['caps'][m]) for m in ('-120', '-60', '-30', '0')}}
    return out


def dir_rule(ask, cap):
    """best ask of the table side <= cap of the moment -> buy"""
    return ask is not None and ask <= cap + EPS


def slots_of(T, k):
    """slot starts, most recent first: T - 300 j, j = SLOT_J1 .. SLOT_J1 + k - 1"""
    return [T - SPAN * j for j in range(SLOT_J1, SLOT_J1 + k)]


def pattern_of(T, k, off=None, j1=None):
    """-> (pattern oldest first or None, {slot: bit or None}, missing slots); j1 = provisional 'U'/'D' for slot j = 1
    ; j1 None -> slot 1 official (CHECK rows)"""
    off = P.OFF if off is None else off
    sl = slots_of(T, k)
    bits = {t: ((off.get((COIN, TF, t)) or (None,))[0]) for t in sl}
    bits = {t: (b[0] if b in ('Up', 'Down') else None) for t, b in bits.items()}
    if j1 is not None:
        bits[sl[0]] = j1 if j1 in ('U', 'D') else None
    miss = [t for t in sl if bits[t] is None]
    pat = None if miss else ''.join(bits[t] for t in reversed(sl))
    return pat, {str(t): bits[t] for t in sl}, miss


def match_of(asks, caps, tol=TOL):
    """asks {moment: best ask or None}, caps {moment: cap} -> (matched, diffs, reason)"""
    diffs = {}
    for m in MOMENTS:
        a = asks.get(m)
        diffs[str(m)] = None if a is None else round(a - caps[str(m)], 6)
    if any(asks.get(m) is None for m in MOMENTS):
        return False, diffs, 'no_ask'
    ok = all(abs(asks[m] - caps[str(m)]) <= tol + EPS for m in MOMENTS)
    return ok, diffs, (None if ok else 'ask_off_cap')


def fill_of(asks_levels, limit):
    """10 USD walk (two_candle_reversal.walk: asks <= 0.999, fee 0.07 p (1-p) per share) -> (fillable, walk)"""
    if not asks_levels:
        return False, None
    w = P.walk(asks_levels, usd=STAKE)
    return bool(w['vwap'] is not None and w['shares'] > 0 and w['vwap'] <= limit + EPS), w


# ---------------------------------------------------------------- per-market engine
def state(T):
    s = ST.get(T)
    if s is None:
        s = ST[T] = {'T': T, 'reads': {}, 'pats': {}, 'decided': False, 'checked': False, 'dir_done': set()}
    return s


def ask_of(rec, side):
    v = rec and rec.get('_vu' if side == 'Up' else '_vd')
    return v['ba'] if v else None


def levels_of(rec, side):
    v = rec and rec.get('_vu' if side == 'Up' else '_vd')
    return v['_asks'] if v else None


def do_patterns(T, s, mom, now):
    """at each read moment the provisional j = 1 bit (two_candle_reversal.provisional) + official slots j = 2..k"""
    bit, info = P.provisional(COIN, TF, T, min(now, T - 1))   # at T+0 only the bars of the closed candle [T-300, T)
    pats, bits, miss = {}, {}, {}
    for k in KS:
        p, b, m = pattern_of(T, k, j1=bit)
        pats[k] = p; bits.update(b); miss[k] = m
    s['pats'][mom] = pats
    s.setdefault('prov', {})[mom] = bit
    prev = [x for x in DIR_MOMENTS if x < mom and x in s['prov']]
    changed = {str(k): ((pats[k] != s['pats'][prev[-1]][k]) if (prev and pats[k] and s['pats'][prev[-1]].get(k)) else None)
               for k in KS}
    wr({'ev': 'PATTERN', 'coin': COIN, 'tf': TF, 'T': T, 'moment': mom, 't_sched': T + mom, 'lat_from_sched': round(now - (T + mom), 3),
        'provisional_bit': bit, 'binance': info, 'pats': {str(k): pats[k] for k in KS}, 'slots': {str(k): slots_of(T, k) for k in KS},
        'bits': bits, 'missing': {str(k): miss[k] for k in KS}, 'changed_vs_prev': changed, 'slot_j1': SLOT_J1,
        'src': os.path.basename(TRUTH), 'official_known': len(P.OFF)})
    CNT['pattern'] += 1
    if any(changed.values()):
        CNT['pattern_changed'] += 1


def do_read(T, s, m, mom, now):
    """one /books read of both tokens at moment mom -> BOOK row; None result recorded after READ_WIN"""
    t_m = T + mom
    if mom in DIR_MOMENTS and mom not in s['pats']:
        do_patterns(T, s, mom, now)
    if m is None:
        if now > t_m + READ_WIN:
            s['reads'][mom] = {'ok': False, 'reason': 'no_market'}
            wr({'ev': 'BOOK', 'coin': COIN, 'tf': TF, 'T': T, 'moment': mom, 't_sched': t_m, 'ok': False, 'reason': 'no_market'})
            return True
        return False
    bk, t_req, t_resp = P.books([m['up'], m['dn']])
    if bk is None or (m['up'] not in bk and m['dn'] not in bk):
        if now > t_m + READ_WIN:
            s['reads'][mom] = {'ok': False, 'reason': 'no_book', 't_req': round(t_req, 3), 't_resp': round(t_resp, 3)}
            wr({'ev': 'BOOK', 'coin': COIN, 'tf': TF, 'T': T, 'moment': mom, 't_sched': t_m, 'ok': False, 'reason': 'no_book',
                't_req': round(t_req, 3), 't_resp': round(t_resp, 3)})
            return True
        return False
    vu, vd = P.view(bk.get(m['up'])), P.view(bk.get(m['dn']))
    rec = {'ok': True, 'moment': mom, 't_sched': t_m, 't_req': round(t_req, 3), 't_resp': round(t_resp, 3),
           'lat': round(t_resp - t_req, 3), 'lat_from_sched': round(t_resp - t_m, 3),
           'up_ba': vu and vu['ba'], 'up_bb': vu and vu['bb'], 'dn_ba': vd and vd['ba'], 'dn_bb': vd and vd['bb'],
           'book_up': P.strip(vu), 'book_dn': P.strip(vd), '_vu': vu, '_vd': vd}
    s['reads'][mom] = rec
    wr({'ev': 'BOOK', 'coin': COIN, 'tf': TF, 'T': T, 'slug': m['slug'], 'cid': m['cid'],
        **{k: v for k, v in rec.items() if not k.startswith('_')}})
    CNT['book'] += 1
    return True


def oid_of(m, T, k):
    return 'pattern_price_table_k%d|%s' % (k, (m or {}).get('cid') or P.slug_of(COIN, TF, T))


def do_fill(o, rec, mom, now, final):
    lv = levels_of(rec, o['side']) if rec and rec.get('ok') else None
    fillable, w = fill_of(lv, o['limit'])
    base = {'oid': o['oid'], 'coin': COIN, 'tf': TF, 'T': o['T'], 'side': o['side'], 'token': o['token'], 'limit': o['limit'],
            'stake_usd': STAKE, 'moment': mom, 't_req': rec and rec.get('t_req'), 't_resp': rec and rec.get('t_resp'),
            'walk': w, 'ask': ask_of(rec, o['side']) if rec and rec.get('ok') else None}
    k = o['k']
    if fillable:
        f = {'shares': w['shares'], 'notional': w['notional'], 'fee': w['fee'], 'vwap': w['vwap'], 'levels': w['levels'],
             'worst': w['worst'], 'partial': w['partial'], 'fill_frac': w['fill_frac']}
        wr({'ev': 'FILL', **base, 'fill': f, 'fee_coef': P.FEE, 'max_px': P.MAX_PX}, k)
        KCNT[k]['fill'] += 1
        PEND[o['oid']] = {'oid': o['oid'], 'k': k, 'T': o['T'], 'T_end': o['T_end'], 'side': o['side'], 'limit': o['limit'],
                          'fill': f, 'pattern': o['pattern']}
        OPEN.pop(o['oid'], None)
        return True
    if final:
        wr({'ev': 'CANCEL', **base, 'reason': 'unfilled_at_open' if (rec and rec.get('ok')) else 'no_book_at_open'}, k)
        KCNT[k]['cancel'] += 1
        OPEN.pop(o['oid'], None)
        return True
    wr({'ev': 'RECHECK', **base, 'fillable': False}, k)
    return False


def do_decide(T, s, m, now):
    s['decided'] = True
    r = s['reads']
    prov = {str(mom): (s.get('prov') or {}).get(mom) for mom in MOMENTS}
    for k in KS:
        per = {str(mom): (s['pats'].get(mom) or {}).get(k) for mom in MOMENTS}
        pat = per[str(MOMENTS[-1])]
        if any(per[str(mom)] is None for mom in MOMENTS):
            wr({'ev': 'NOMATCH', 'coin': COIN, 'tf': TF, 'T': T, 'pattern': pat, 'patterns': per, 'provisional_bits': prov, 'side': None,
                'reason': 'no_pattern', 'asks': None, 'caps': None}, k)
            KCNT[k]['nomatch'] += 1
            continue
        if len(set(per.values())) > 1:
            wr({'ev': 'NOMATCH', 'coin': COIN, 'tf': TF, 'T': T, 'pattern': pat, 'patterns': per, 'provisional_bits': prov, 'side': None,
                'reason': 'pattern_changed', 'pattern_changed': True, 'asks': None, 'caps': None}, k)
            KCNT[k]['nomatch'] += 1
            KCNT[k]['pattern_changed'] += 1
            continue
        matched = {}
        for side in ('Up', 'Down'):
            key = '%d|%s|%s' % (k, pat, side)
            caps = CAPS.get(key)
            asks = {mom: ask_of(r.get(mom), side) if (r.get(mom) or {}).get('ok') else None for mom in MOMENTS}
            asks_s = {str(mom): asks[mom] for mom in MOMENTS}
            if caps is None:
                wr({'ev': 'NOMATCH', 'coin': COIN, 'tf': TF, 'T': T, 'pattern': pat, 'side': side, 'caps_key': key,
                    'patterns': per, 'provisional_bits': prov, 'reason': 'no_caps_row', 'asks': asks_s, 'caps': None}, k)
                KCNT[k]['nomatch'] += 1
                continue
            ok, diffs, reason = match_of(asks, caps)
            wr({'ev': 'MATCH' if ok else 'NOMATCH', 'coin': COIN, 'tf': TF, 'T': T, 'pattern': pat, 'patterns': per,
                'provisional_bits': prov, 'side': side, 'caps_key': key, 'asks': asks_s, 'caps': caps, 'diffs': diffs, 'tol': TOL, 'reason': reason,
                'read_t_resp': {str(mom): (r.get(mom) or {}).get('t_resp') for mom in MOMENTS}}, k)
            KCNT[k]['match' if ok else 'nomatch'] += 1
            if ok:
                matched[side] = caps
        if not matched:
            continue
        if len(matched) == 2:
            wr({'ev': 'SKIP', 'coin': COIN, 'tf': TF, 'T': T, 'pattern': pat, 'reason': 'both_sides',
                'caps': {sd: matched[sd] for sd in matched}}, k)
            KCNT[k]['skip'] += 1
            continue
        side, caps = next(iter(matched.items()))
        s.setdefault('acted', {})[k] = side
        oid = oid_of(m, T, k)
        if oid in OPEN or oid in PEND or oid in DONE:
            continue
        o = {'oid': oid, 'k': k, 'T': T, 'T_end': (m or {}).get('end') or T + SPAN, 'side': side, 'limit': caps['0'],
             'token': (m or {}).get(('up' if side == 'Up' else 'dn')), 'pattern': pat, 'cid': (m or {}).get('cid'),
             'slug': (m or {}).get('slug'), 't_placed': round(now, 3)}
        OPEN[oid] = o
        DONE.add(oid)
        wr({'ev': 'ORDER', **{x: o[x] for x in o if not x.startswith('_')}, 'coin': COIN, 'tf': TF, 'stake_usd': STAKE,
            'caps': caps, 'placed_at_moment': -30}, k)
        KCNT[k]['order'] += 1
        do_fill(o, r.get(-30), -30, now, final=False)


DONE = set()                   # oids with an ORDER row (one trade per (k, market))


def process(T, s, now):
    if s.get('skipped'):
        return
    m = P.mk(COIN, TF, T)
    for mom in MOMENTS:
        if mom in s['reads'] or now < T + mom:
            continue
        if do_read(T, s, m, mom, now):
            if mom == -30 and not s['decided']:
                do_decide(T, s, m, now)
            do_dir(T, s, m, mom, now)
        break                                          # one read per loop pass
    if not s['decided'] and now > T - 30 + READ_WIN and all(x in s['reads'] for x in MOMENTS):
        do_decide(T, s, m, now)
    open_here = [o for o in OPEN.values() if o['T'] == T]
    for mom in RECHECKS:
        if mom in s['reads'] or now < T + mom:
            continue
        if not open_here and mom != 0:                 # the T+0 book is always read (dir arm + logging)
            s['reads'][mom] = {'ok': False, 'reason': 'no_open_order'}
            continue
        if do_read(T, s, m, mom, now):
            for o in open_here:
                do_fill(o, s['reads'][mom], mom, now, final=(mom == 0))
            if mom == 0:
                do_dir(T, s, m, mom, now)
        break
    if s['decided'] and not s['checked'] and now >= T:
        do_check(T, s, now)


def do_dir(T, s, m, mom, now):
    """dir arm at moment mom (after the read): table side, ask <= cap -> DIR_FILL at the walked ask"""
    if DIR_OFF:                 # arm switched off
        return
    rec = s['reads'].get(mom)
    for k in KS:
        if k in s['dir_done']:
            continue
        tag = 'pattern_price_table_dir_k%d' % k
        pat = (s['pats'].get(mom) or {}).get(k)
        base = {'coin': COIN, 'tf': TF, 'T': T, 'arm': 'dir', 'moment': mom, 'pattern': pat,
                'provisional_bit': (s.get('prov') or {}).get(mom)}
        if pat is None:
            wr({'ev': 'DIR_SKIP', **base, 'reason': 'no_pattern'}, k, tag); DCNT[k]['skip_no_pattern'] += 1
            continue
        row = DCAPS.get('%d|%s' % (k, pat))
        if row is None:
            wr({'ev': 'DIR_SKIP', **base, 'reason': 'no_caps_row'}, k, tag); DCNT[k]['skip_no_caps_row'] += 1
            continue
        side, cap = row['side'], row['caps'][str(mom)]
        base.update(side=side, cap=cap, table={'win': row['win'], 'n': row['n'], 'caps': row['caps']})
        if not (rec and rec.get('ok')):
            wr({'ev': 'DIR_SKIP', **base, 'reason': 'no_book'}, k, tag); DCNT[k]['skip_no_book'] += 1
            continue
        ask = ask_of(rec, side)
        base.update(ask=ask, t_req=rec.get('t_req'), t_resp=rec.get('t_resp'))
        if ask is None:
            wr({'ev': 'DIR_SKIP', **base, 'reason': 'no_ask'}, k, tag); DCNT[k]['skip_no_ask'] += 1
            continue
        if not dir_rule(ask, cap):
            wr({'ev': 'DIR_SKIP', **base, 'reason': 'ask_over_cap', 'diff': round(ask - cap, 6)}, k, tag); DCNT[k]['skip_ask_over_cap'] += 1
            continue
        w = P.walk(levels_of(rec, side), usd=STAKE)
        if w['shares'] <= 0:
            wr({'ev': 'DIR_SKIP', **base, 'reason': 'no_ask_le_max', 'walk': w}, k, tag); DCNT[k]['skip_no_ask_le_max'] += 1
            continue
        oid = 'pattern_price_table_dir_k%d|%s' % (k, (m or {}).get('cid') or P.slug_of(COIN, TF, T))
        if oid in DONE:
            s['dir_done'].add(k)
            continue
        f = {'shares': w['shares'], 'notional': w['notional'], 'fee': w['fee'], 'vwap': w['vwap'], 'levels': w['levels'],
             'worst': w['worst'], 'partial': w['partial'], 'fill_frac': w['fill_frac']}
        wr({'ev': 'DIR_FILL', **base, 'oid': oid, 'token': (m or {}).get('up' if side == 'Up' else 'dn'), 'stake_usd': STAKE,
            'fill': f, 'walk': w, 'fee_coef': P.FEE, 'max_px': P.MAX_PX}, k, tag)
        DCNT[k]['fill'] += 1
        DONE.add(oid)
        s['dir_done'].add(k)
        PEND[oid] = {'oid': oid, 'k': k, 'T': T, 'T_end': (m or {}).get('end') or T + SPAN, 'side': side, 'limit': cap, 'fill': f,
                     'pattern': pat, 'arm': 'dir', 'tag': tag, 'moment': mom}


def do_check(T, s, now):
    """CHECK row per k after T: final official pattern (slot j = 1 official) vs the provisional pattern used at T-30"""
    sl1 = T - SPAN * SLOT_J1
    o = P.OFF.get((COIN, TF, sl1))
    if o is None and now < T + CHECK_WAIT:
        return
    s['checked'] = True
    for k in KS:
        op, bits, miss = pattern_of(T, k)
        used = (s['pats'].get(MOMENTS[-1]) or {}).get(k)
        wr({'ev': 'CHECK', 'coin': COIN, 'tf': TF, 'T': T, 'provisional_pattern': used,
            'patterns': {str(mom): (s['pats'].get(mom) or {}).get(k) for mom in MOMENTS},
            'provisional_bits': {str(mom): (s.get('prov') or {}).get(mom) for mom in MOMENTS},
            'final_pattern': op, 'final_bits': bits, 'missing': miss, 'j1_official': (o[0][0] if o else None),
            'j1_provisional': (s.get('prov') or {}).get(MOMENTS[-1]),
            'pattern_changed': (None if (op is None or used is None) else op != used),
            'side_taken': (s.get('acted') or {}).get(k), 'lat_from_T': round(now - T, 3)}, k)
        KCNT[k]['check'] += 1
        if op is not None and used is not None and op != used:
            KCNT[k]['check_changed'] += 1


def settle(now):
    for oid, d in list(PEND.items()):
        T = int(d['T'])
        key = (COIN, TF, T)
        end = d.get('T_end') or T + SPAN
        o = P.OFF.get(key)
        w, src = (o[0], o[2]) if o else (None, None)
        if w is None and now > end + P.GAMMA_FALLBACK:
            if now - d.get('_gtry', 0) >= 1800:
                d['_gtry'] = now
                g = P.gamma_winner(COIN, TF, T)
                if g in ('Up', 'Down'):
                    w, src = g, 'gamma_api'
                    P.OFF[key] = (g, now, 'gamma_api')
        k = d['k']
        arm = d.get('arm') or 'match'
        tag = d.get('tag')
        C = DCNT[k] if arm == 'dir' else KCNT[k]
        if w in ('Up', 'Down'):
            f = d['fill']
            won = int(w == d['side'])
            payout = f['shares'] * won
            pnl = payout - f['notional'] - f['fee']
            wr({'ev': 'SETTLE', 'oid': oid, 'coin': COIN, 'tf': TF, 'T': T, 'arm': arm, 'side': d['side'], 'winner': w, 'settle_src': src,
                'won': won, 'shares': f['shares'], 'notional': f['notional'], 'fee': f['fee'], 'payout': round(payout, 6),
                'pnl': round(pnl, 6), 'limit': d['limit'], 'fill_vwap': f['vwap'], 'pattern_used': d.get('pattern'),
                'fill_moment': d.get('moment'), 'official_pattern': pattern_of(T, k)[0]}, k, tag)
            C['settle'] += 1
            C['pnl'] = round(C.get('pnl', 0.0) + pnl, 6)
            del PEND[oid]
        elif now > end + P.VOID_AFTER:
            wr({'ev': 'VOID', 'oid': oid, 'coin': COIN, 'tf': TF, 'T': T, 'arm': arm, 'side': d['side'], 'why': 'no_winner',
                'notional': d['fill']['notional'], 'fee': d['fill']['fee']}, k, tag)
            C['void'] += 1
            del PEND[oid]


# ---------------------------------------------------------------- state from the ledger
def restore():
    if not os.path.exists(LED):
        return 0
    n = 0
    orders = {}
    for line in open(LED):
        try:
            r = json.loads(line)
        except Exception:
            continue
        n += 1
        LAST_ALIVE[0] = max(LAST_ALIVE[0], float(r.get('t') or 0))
        e = r.get('ev')
        k = r.get('k')
        if k is not None and k not in KCNT:
            continue
        if e == 'MARKET':
            with P.MKL:
                P.MK.setdefault((r['coin'], r['tf'], int(r['T'])), {x: r[x] for x in ('up', 'dn', 'end', 'slug', 'tick', 'min_size', 'cid')})
        elif e == 'ORDER':
            orders[r['oid']] = r
            DONE.add(r['oid'])
            KCNT[k]['order'] += 1
        elif e == 'FILL':
            orders.pop(r['oid'], None)
            PEND[r['oid']] = {'oid': r['oid'], 'k': k, 'T': int(r['T']), 'T_end': None, 'side': r['side'], 'limit': r['limit'],
                              'fill': r['fill'], 'pattern': None}
            KCNT[k]['fill'] += 1
        elif e == 'CANCEL':
            orders.pop(r['oid'], None)
            KCNT[k]['cancel'] += 1
        elif e in ('SETTLE', 'VOID'):
            PEND.pop(r['oid'], None)
            C = DCNT[k] if r.get('arm') == 'dir' else KCNT[k]
            C[e.lower()] += 1
            if e == 'SETTLE':
                C['pnl'] = round(C.get('pnl', 0.0) + float(r['pnl']), 6)
        elif e == 'DIR_FILL':
            DONE.add(r['oid'])
            PEND[r['oid']] = {'oid': r['oid'], 'k': k, 'T': int(r['T']), 'T_end': None, 'side': r['side'], 'limit': r['cap'],
                              'fill': r['fill'], 'pattern': r.get('pattern'), 'arm': 'dir', 'tag': r['tag'], 'moment': r.get('moment')}
            DCNT[k]['fill'] += 1
        elif e == 'DIR_SKIP':
            DCNT[k]['skip_' + str(r.get('reason'))] += 1
        elif e == 'SKIP':
            KCNT[k]['skip'] += 1
        elif e in ('MATCH', 'NOMATCH'):
            KCNT[k][e.lower()] += 1
        elif e in ('PATTERN', 'BOOK'):
            CNT[e.lower()] += 1
        elif e == 'CHECK':
            KCNT[k]['check'] += 1
    for oid, r in orders.items():                      # open at the previous shutdown: cannot be re-checked -> CANCEL
        wr({'ev': 'CANCEL', 'oid': oid, 'coin': COIN, 'tf': TF, 'T': r['T'], 'side': r['side'], 'limit': r['limit'],
            'reason': 'restart'}, r['k'])
        KCNT[r['k']]['cancel'] += 1
    return n


# ---------------------------------------------------------------- main loop
def heartbeat(now):
    P.atomic_write(HB, str(int(now)))
    P.atomic_write(HBJ, json.dumps({'ts': int(now), 'version': VERSION, 'variant': NAME, 'mode': MODE, 'first_start': FIRST[0],
                                    'counts': dict(CNT), 'per_k': {**{'pattern_price_table_k%d' % k: dict(KCNT[k]) for k in KS}, **{'pattern_price_table_dir_k%d' % k: dict(DCNT[k]) for k in KS}},
                                    'open_orders': len(OPEN), 'pending_settle': len(PEND), 'errors': dict(P.ERRC),
                                    'markets_known': len(P.MK), 'official_known': len(P.OFF), 'caps_rows': len(CAPS), 'dir_caps_rows': len(DCAPS),
                                    'ks': KS}))


def main_loop(run_until=None):
    tail = P.TruthTail(TRUTH, '5m')
    tail.poll(time.time(), first=True)
    last = collections.defaultdict(float)
    while True:
        now = time.time()
        if run_until and now >= run_until:
            heartbeat(now)
            return
        if now - last['truth'] >= 5:
            last['truth'] = now
            try:
                tail.poll(now)
            except Exception as e:
                P.err('truth', repr(e))
            try:
                settle(now)
            except Exception as e:
                P.err('settle', repr(e))
        busy = False
        try:
            cur = int(now) // SPAN * SPAN
            for T in (cur, cur + SPAN):
                if T - 120 < START0[0] or now < T - 120 or now > T + 60:
                    continue
                if T not in ST and now > T - 120 + READ_WIN:   # window missed (loop stall): no late start
                    ST[T] = {'T': T, 'reads': {}, 'pats': None, 'decided': True, 'skipped': True}
                    wr({'ev': 'SKIP', 'coin': COIN, 'tf': TF, 'T': T, 'reason': 'missed_window', 'lat_from_sched': round(now - (T - 120), 3)})
                    CNT['missed_window'] += 1
                    continue
                s = state(T)
                if s['pats'] is None:                 # fresh truth before the pattern
                    try:
                        tail.poll(now)
                    except Exception as e:
                        P.err('truth', repr(e))
                process(T, s, now)
                busy = True
            for T, s in list(ST.items()):           # pending CHECK rows of past markets
                if s['decided'] and not s['checked'] and now >= T and T >= now - CHECK_WAIT - 300:
                    do_check(T, s, now)
            for T in [T for T in ST if T < now - CHECK_WAIT - 300]:
                del ST[T]
        except Exception as e:
            P.err('loop', repr(e))
        if now - last['hb'] >= 5:
            last['hb'] = now
            try:
                heartbeat(now)
            except Exception as e:
                P.err('heartbeat', repr(e))
        time.sleep(0.1 if busy else 0.25)


def status():
    led = '%s/two_candle_reversal/%s/ledger.jsonl' % (BASE, NAME)
    c = collections.Counter(); per = collections.defaultdict(collections.Counter)
    if os.path.exists(led):
        for line in open(led):
            try:
                r = json.loads(line)
            except Exception:
                continue
            e = r.get('ev'); c[e] += 1
            if r.get('k') is not None:
                per[r['tag']][e] += 1
                if e == 'NOMATCH' or e == 'SKIP' or e == 'CANCEL':
                    per[r['tag']]['%s_%s' % (e, r.get('reason'))] += 1
    hb = None
    try:
        h = json.load(open('%s/two_candle_reversal/%s/heartbeat.json' % (BASE, NAME)))
        hb = {'age_s': int(time.time() - h['ts']), 'pending_settle': h['pending_settle'], 'open_orders': h['open_orders'],
              'errors': h['errors']}
    except Exception:
        pass
    print(json.dumps({NAME: {'counts': dict(c), 'per_k': {t: dict(v) for t, v in per.items()}, 'heartbeat': hb}}, indent=1))


def main():
    global CAPS, DCAPS
    if MODE == 'status':
        status(); return
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required (paper only) - exit')
    os.makedirs(OUT, exist_ok=True)
    os.makedirs((DATA_DIR + '/locks'), exist_ok=True)
    lk = open(LOCK, 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another %s instance runs' % NAME)
    CAPS = load_caps()
    DCAPS = load_dir_caps()
    now0 = time.time()
    run_until = None
    if MODE == 'dry':
        a = [x for x in sys.argv[1:] if not x.startswith('--')]
        run_until = now0 + 60 * (float(a[0]) if a else 10.0)
    if os.path.exists(FIRSTF):
        FIRST[0] = float(open(FIRSTF).read().strip())
    else:
        FIRST[0] = now0
        P.atomic_write(FIRSTF, str(now0))
    START0[0] = now0
    n = restore()
    wr({'ev': 'START', 'version': VERSION, 'mode': MODE, 'bot_sha256': P.sha256_file(os.path.abspath(__file__)), 'dir_caps_rows': len(DCAPS), 'dir_moments': DIR_MOMENTS, 'caps_rows': len(CAPS),
        'two_candle_reversal_sha256': P.sha256_file(os.path.abspath(P.__file__)), 'paper_safe': os.environ.get('PAPER_SAFE'),
        'pid': os.getpid(), 'first_start': FIRST[0], 'ledger_rows': n, 'pending_settle': len(PEND), 'last_alive': LAST_ALIVE[0],
        'run_until': run_until, 'coin': COIN, 'tf': TF, 'ks': KS, 'stake': STAKE, 'tol': TOL, 'moments': MOMENTS,
        'rechecks': RECHECKS, 'slot_j1': SLOT_J1, 'j1_source': 'provisional_binance', 'check_wait': CHECK_WAIT, 'fee_coef': P.FEE, 'max_px': P.MAX_PX})
    threading.Thread(target=P.market_thread, daemon=True).start()
    main_loop(run_until)


if __name__ == '__main__':
    main()
