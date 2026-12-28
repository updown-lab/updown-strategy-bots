#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pattern_table_1h.py - PAPER bot. btc and eth 1h markets, table of past results against the real cost.
At the open the last 1 to 6 hourly results give a probability of Up from a frozen table (pattern_table_1h.json). Both
tokens are priced by walking 5 USD over their asks, fee included. The side with the larger edge (probability - cost) is
bought if the edge is above a margin. Ten versions (C1 to C10, see pattern_table_1h_core.py) run together, so one market
can give several rows. C6 and C7 are the same rule live. Held to the official result.
Needs truth_collector.py running. Usage: PAPER_SAFE=1 python pattern_table_1h.py [--dry MINUTES] | --probe | --status"""
import os, sys, json, time, threading, collections
from paths import DATA_DIR, CODE_DIR
import oslock as fcntl

_argv = sys.argv[:]
sys.argv = [sys.argv[0]]
import two_candle_reversal as P
sys.argv = _argv
import pattern_table_1h_core as V

VERSION = 'pattern_table_1h 1.0.1'
MODE = 'dry' if '--dry' in sys.argv else ('status' if '--status' in sys.argv else ('probe' if '--probe' in sys.argv else 'live'))
BASE = DATA_DIR + '/pattern_table_1h'
TAB_F = CODE_DIR + '/pattern_table_1h.json'
OUT = BASE + ('_dry' if MODE == 'dry' else '')
LED = OUT + '/ledger.jsonl'
HBJ = OUT + '/heartbeat.json'
FIRSTF = OUT + '/first_start.txt'
HB = DATA_DIR + '/.pattern_table_1h_heartbeat' + ('_dry' if MODE == 'dry' else '')
LOCK = DATA_DIR + '/locks/pattern_table_1h' + ('_dry' if MODE == 'dry' else '') + '.lock'
TF = '1h'
DEC_TIMEOUT = 60.0

P.COINS = ('btc', 'eth')
P.TFS = (TF,)
P.VARIANT = 'pattern_table_1h'
P.TAG = 'pattern_table_1h'
P.SESS.headers.update(P.HDR)


def wr(row):
    row.setdefault('t', round(time.time(), 3))
    row['tag'] = 'pattern_table_1h'
    with P.WLOCK:
        with open(LED, 'a') as f:
            f.write(json.dumps(row, separators=(',', ':'), default=float) + '\n')


P.wr = wr
err = P.err
TAB = {}
DONE = set()          # (coin, T) decided
PEND = {}             # ikey -> trade record (awaiting settlement)
CNT = collections.Counter()
LAST_ALIVE = [0.0]
FIRST = [0.0]


def mid_of(m, coin, T):
    return 'pattern_table_1h|%s' % ((m or {}).get('cid') or P.slug_of(coin, TF, T))


def restore():
    if not os.path.exists(LED):
        return 0
    n = 0
    for line in open(LED):
        try:
            r = json.loads(line)
        except Exception:
            continue
        n += 1
        LAST_ALIVE[0] = max(LAST_ALIVE[0], float(r.get('t') or 0))
        e = r.get('ev')
        if e == 'MARKET':
            with P.MKL:
                P.MK.setdefault((r['coin'], r['tf'], int(r['T'])), {k: r[k] for k in ('up', 'dn', 'end', 'slug', 'tick',
                                                                                      'min_size', 'cid')})
        elif e == 'PROXY':
            P.PROXY[(r['coin'], r['tf'], int(r['T']))] = (r['winner'], float(r['t']))
        elif e == 'PROXY_CHECK':
            P.PCHK.add((r['coin'], r['tf'], int(r['T'])))
        elif e == 'POOLED':
            DONE.add((r['coin'], int(r['T'])))
            CNT['pooled_' + r['action']] += 1
        elif e == 'CELL':
            CNT['cell_' + r['action']] += 1
            if r['action'] == 'TRADE':
                PEND[r['ikey']] = {k: r.get(k) for k in ('ikey', 'cell', 'coin', 'T', 'T_end', 'side', 'fill')}
        elif e in ('SETTLE', 'VOID'):
            PEND.pop(r['ikey'], None)
            CNT[e.lower()] += 1
    return n


def book5(v):
    return v and {k: v[k] for k in ('bb', 'ba', 'mid', 'bids5', 'asks5', 'ts', 'n_ask_lv', 'ask_usd_le999')}


def decide_market(coin, T, now, bk, t_req, t_resp, force_skip=None):
    m = P.mk(coin, TF, T)
    mid = mid_of(m, coin, T)
    base = {'coin': coin, 'tf': TF, 'T': T, 'T_end': (m or {}).get('end') or P.end_of(TF, T),
            'slug': (m or {}).get('slug') or P.slug_of(coin, TF, T), 'cid': (m or {}).get('cid'),
            'up': (m or {}).get('up'), 'dn': (m or {}).get('dn'), 't_dec': round(now, 3)}
    cells = [c for c in V.CELLS if c[3] in ('ALL', coin)]
    if force_skip or (m is None and now >= T + DEC_TIMEOUT):
        reason = force_skip or 'no_market'
        for cid, est, mg, grp in cells:
            wr(dict(base, ev='CELL', ikey='%s|%s' % (mid, cid), cell=cid, est=est, margin=mg, action='SKIP', reason=reason))
        wr(dict(base, ev='POOLED', ikey=mid, action='SKIP', reason=reason, sides=[]))
        DONE.add((coin, T)); CNT['pooled_SKIP'] += 1
        return
    if m is None:
        return
    pats, srcp, sl = P.patterns(coin, TF, T, now)
    final = now >= T + DEC_TIMEOUT
    if any('?' in pats[str(k)] for k in range(1, 7)) and not final:
        return                                             # wait until j = 1..6 are known (L* may need 6)
    vu = P.view(bk.get(m['up'])) if bk else None
    vd = P.view(bk.get(m['dn'])) if bk else None
    wu = V.walk(vu['_asks']) if vu and vu['_asks'] else None
    wd = V.walk(vd['_asks']) if vd and vd['_asks'] else None
    if (wu is None or wd is None) and not final:
        return                                             # retry the books until T + 60 s
    recs = V.decide(TAB, coin, pats, wu, wd)
    lat = round(t_resp - T, 3) if t_resp else None
    sides = collections.OrderedDict()
    for r in recs:
        row = dict(base, ev='CELL', ikey='%s|%s' % (mid, r['cell']), pats=pats, srcs=srcp, lat_from_T=lat,
                   t_resp=t_resp and round(t_resp, 3), **r)
        if r['action'] == 'TRADE':
            row['fill'] = wu if r['side'] == 'Up' else wd
            row['token'] = m['up'] if r['side'] == 'Up' else m['dn']
            PEND[row['ikey']] = {k: row.get(k) for k in ('ikey', 'cell', 'coin', 'T', 'T_end', 'side', 'fill')}
            sides.setdefault(r['side'], []).append(r['cell'])
        wr(row)
        CNT['cell_' + r['action']] += 1
    act = 'TRADE' if sides else 'NOTRADE'
    wr(dict(base, ev='POOLED', ikey=mid, action=act, sides=[{'side': s, 'cells': c} for s, c in sides.items()],
            two_sides=len(sides) == 2, pats=pats, srcs=srcp, slots=sl, lat_from_T=lat,
            t_req=t_req and round(t_req, 3), t_resp=t_resp and round(t_resp, 3),
            book_up=book5(vu), book_dn=book5(vd), walk_up=wu, walk_dn=wd,
            p_hat={e: V.estimate(TAB, coin, e, pats)[0] for e in ('CHOSEN_b4', 'CHOSEN_b5', 'BASE_b5')}))
    DONE.add((coin, T)); CNT['pooled_' + act] += 1


def units(now):
    T = P.start_of(TF, now)
    if now - T > DEC_TIMEOUT + 5 or T < FIRST[0]:
        return []
    return [(c, T) for c in P.COINS if (c, T) not in DONE]


def settle(now):
    for ik, d in list(PEND.items()):
        key = (d['coin'], TF, int(d['T']))
        end = d.get('T_end') or P.end_of(TF, d['T'])
        o = P.OFF.get(key)
        w, src = (o[0], o[2]) if o else (None, None)
        if w is None and now > end + P.GAMMA_FALLBACK and now - d.get('_g', 0) >= 1800:
            d['_g'] = now
            g = P.gamma_winner(d['coin'], TF, int(d['T']))
            if g in ('Up', 'Down'):
                w, src = g, 'gamma_api'
                P.OFF[key] = (g, now, 'gamma_api')
        if w in ('Up', 'Down'):
            f = d['fill']
            won = int(w == d['side'])
            pnl = f['shares'] * won - f['tot']
            wr({'ev': 'SETTLE', 'ikey': ik, 'cell': d['cell'], 'coin': d['coin'], 'tf': TF, 'T': d['T'], 'side': d['side'],
                'winner': w, 'settle_src': src, 'won': won, 'shares': f['shares'], 'tot': f['tot'],
                'payout': round(f['shares'] * won, 6), 'pnl': round(pnl, 6)})
            del PEND[ik]; CNT['settle'] += 1
        elif now > end + P.VOID_AFTER:
            wr({'ev': 'VOID', 'ikey': ik, 'cell': d['cell'], 'coin': d['coin'], 'tf': TF, 'T': d['T'], 'why': 'no_winner'})
            del PEND[ik]; CNT['void'] += 1


def missed(now, since):
    if since <= 0:
        return
    T = P.start_of(TF, max(since, now - 2 * 86400, FIRST[0]))
    while T <= now:
        if T + DEC_TIMEOUT > since and T + DEC_TIMEOUT < now and T >= FIRST[0]:
            for c in P.COINS:
                if (c, T) not in DONE:
                    decide_market(c, T, now, None, None, None, force_skip='missed_downtime')
        T = P.end_of(TF, T)


def heartbeat(now):
    P.atomic_write(HB, str(int(now)))
    P.atomic_write(HBJ, json.dumps({'ts': int(now), 'version': VERSION, 'mode': MODE, 'first_start': FIRST[0],
                                    'counts': dict(CNT), 'pending_settle': len(PEND), 'errors': dict(P.ERRC),
                                    'markets_known': len(P.MK), 'official_known': len(P.OFF)}))


def main_loop(run_until=None):
    tails = [P.TruthTail(p, k) for p, k in P.TRUTH_FILES]
    now = time.time()
    for t in tails:
        t.poll(now, first=True)
    last = collections.defaultdict(float)
    while True:
        now = time.time()
        if run_until and now >= run_until:
            heartbeat(now)
            return
        if now - last['truth'] >= 5:
            last['truth'] = now
            for t in tails:
                try:
                    t.poll(now)
                except Exception as e:
                    err('truth', '%s %s' % (os.path.basename(t.path), type(e).__name__))
            try:
                P.proxy_checks(now)
                settle(now)
            except Exception as e:
                err('settle', repr(e))
        busy = False
        try:
            us = units(now)
            toks = list(P.proxy_tokens(now))
            for c, T in us:
                m = P.mk(c, TF, T)
                if m:
                    toks += [m['up'], m['dn']]
            if toks:
                bk, t_req, t_resp = P.books(toks)
                now = time.time()
                if bk is not None:
                    P.proxies(now, bk)
                for c, T in us:
                    decide_market(c, T, now, bk, t_req, t_resp)
                busy = True
            else:
                for c, T in us:
                    decide_market(c, T, now, None, None, None)
        except Exception as e:
            err('loop', repr(e))
        if now - last['hb'] >= 5:
            last['hb'] = now
            try:
                heartbeat(now)
            except Exception as e:
                err('heartbeat', repr(e))
        time.sleep(P.POLL_S if busy else 0.25)


def status():
    led = BASE + '/ledger.jsonl'
    c = collections.Counter(); reasons = collections.Counter()
    if os.path.exists(led):
        for line in open(led):
            try:
                r = json.loads(line)
            except Exception:
                continue
            e = r.get('ev'); c[e] += 1
            if e == 'CELL':
                c['cell_%s_%s' % (r['cell'], r['action'])] += 1
                reasons[r.get('reason')] += 1
            if e == 'POOLED':
                c['pooled_' + r['action']] += 1
    hb = None
    try:
        h = json.load(open(BASE + '/heartbeat.json'))
        hb = {'age_s': int(time.time() - h['ts']), 'pending_settle': h['pending_settle'], 'errors': h['errors']}
    except Exception:
        pass
    print(json.dumps({'pattern_table_1h': {'counts': dict(c), 'reasons': dict(reasons), 'heartbeat': hb}}, indent=1))


def probe():
    """mechanics check on the RUNNING hour's market with the current books (writes nothing)"""
    TAB.update(V.load_tables(TAB_F))
    P.TRUTH_BACK = 3 * 86400
    for p, k in P.TRUTH_FILES:
        P.TruthTail(p, k).poll(time.time(), first=True)
    now = time.time()
    T = P.start_of(TF, now)
    out = {}
    for c in P.COINS:
        m = P.fetch(TF, T, [c]).get(c)
        bk, t0, t1 = P.books([m['up'], m['dn']])
        pats, srcp, _ = P.patterns(c, TF, T, now + 10 ** 6)
        vu, vd = P.view(bk.get(m['up'])), P.view(bk.get(m['dn']))
        wu, wd = V.walk(vu['_asks']), V.walk(vd['_asks'])
        out[c] = {'T': T, 'pats': pats, 'srcs': srcp, 'cost_up': wu['cps'], 'cost_dn': wd['cps'],
                  'cells': [{k: r.get(k) for k in ('cell', 'p_hat', 'edge_up', 'edge_dn', 'action', 'reason', 'side')}
                            for r in V.decide(TAB, c, pats, wu, wd)]}
    print(json.dumps(out, indent=1, default=str))


def main():
    if MODE == 'status':
        status(); return
    if MODE == 'probe':
        probe(); return
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required (paper only) - exit')
    os.makedirs(OUT, exist_ok=True)
    lk = open(LOCK, 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another pattern_table_1h instance runs')
    TAB.update(V.load_tables(TAB_F))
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
    n = restore()
    since = LAST_ALIVE[0]
    wr({'ev': 'START', 'version': VERSION, 'mode': MODE, 'code_sha256': P.sha256_file(os.path.abspath(__file__)), 'paper_safe': os.environ.get('PAPER_SAFE'),
        'pid': os.getpid(), 'first_start': FIRST[0], 'ledger_rows': n, 'pending_settle': len(PEND),
        'last_alive': since, 'run_until': run_until, 'cells': V.CELLS, 'stake': V.STAKE, 'fee': V.FEE})
    threading.Thread(target=P.market_thread, daemon=True).start()
    missed(now0, since)
    main_loop(run_until)


if __name__ == '__main__':
    main()
