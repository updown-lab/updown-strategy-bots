#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""big_move_reversal_guarded.py - PAPER bot "big_move_reversal_guarded" = two_candle_reversal big_move_reversal restricted to 5m, btc + eth,
PLUS cost guards: decision at T - 120 s with the provisional Binance bit, 0.75 <= |z| <= 2.0 gate,
then skip if the side token's spread > 2 c or the 10 USD walk vwap (fee excluded) > mid + 1 c.  big_move_reversal.py and
two_candle_reversal.py are imported read-only (unchanged).  PAPER ONLY.  Usage: big_move_reversal_guarded.py [--dry MINUTES] | --status"""
import os, sys, json, time, threading, collections
import fees
from paths import DATA_DIR
import oslock as fcntl

_argv = sys.argv[:]
sys.argv = [sys.argv[0]] + [a for a in _argv[1:] if a == '--dry']
import big_move_reversal as Z
P = Z.P
sys.argv = _argv

VERSION = 'big_move_reversal_guarded 1.3.1'
NAME = 'big_move_reversal_guarded'
MODE = Z.MODE
BASE = P.BASE
Z_LO = 0.75                # |z| below this -> NOTRADE small_move
Z_HI = 2.0                 # |z| > 2.0 -> NOTRADE big_move
CAP050 = 0.50              # secondary virtual variant flag: walked ask (10 USD vwap) <= 0.50
SPREAD_MAX = 0.02
WALK_OVER_MID = 0.01
TOL = 1e-6

Z.ZNAME = NAME
P.TAG = 'two_candle_reversal_%s' % NAME
P.TFS = ('5m',)
P.OUT = '%s/two_candle_reversal%s/%s' % (BASE, '_dry' if MODE == 'dry' else '', NAME)
P.LED = P.OUT + '/ledger.jsonl'
P.HBJ = P.OUT + '/heartbeat.json'
P.FIRSTF = P.OUT + '/first_start.txt'
P.HB = (DATA_DIR + '/.two_candle_reversal_%s_heartbeat%s') % (NAME, '_dry' if MODE == 'dry' else '')
P.LOCK = (DATA_DIR + '/locks/two_candle_reversal_%s%s.lock') % (NAME, '_dry' if MODE == 'dry' else '')
P.SESS.headers.update(P.HDR)


# ---------------------------------------------------------------- pure rules (replayed by the self-test)
def gate(zi):
    """big_move_reversal gate on the zinfo dict -> (passes, reason)"""
    if zi is None or zi.get('z') is None:
        return False, 'no_sigma'
    if abs(zi['z']) < Z_LO:
        return False, 'small_move'
    if abs(zi['z']) > Z_HI + 1e-12:
        return False, 'big_move'
    return True, None


def guards(v, fee_rate=P.FEE):
    """cost guards on the side token view at the decision book -> (ok, reason, info)"""
    if v is None or v['ba'] is None or v['bb'] is None:
        return False, 'no_bid_or_ask', {'spread': None, 'mid': None, 'vwap10': None, 'vwap_minus_mid': None}
    spread = v['ba'] - v['bb']
    mid = (v['ba'] + v['bb']) / 2
    w = P.walk(v['_asks'], fee_rate=fee_rate)
    vwap = w['vwap']
    info = {'spread': round(spread, 6), 'mid': round(mid, 6), 'vwap10': vwap,
            'vwap_minus_mid': round(vwap - mid, 6) if vwap is not None else None, 'walk10': w,
            'spread_max': SPREAD_MAX, 'walk_over_mid': WALK_OVER_MID}
    if spread > SPREAD_MAX + TOL:
        return False, 'spread_gt_2c', info
    if vwap is None:
        return False, 'no_ask_le_max', info
    if vwap - mid > WALK_OVER_MID + TOL:
        return False, 'walk_gt_mid_1c', info
    return True, None, info


# ---------------------------------------------------------------- B decision = big_move_reversal.do_B + guards
def do_B(units, now):
    work = []
    for coin, tf, T in units:
        D = T - P.PRE_S
        m = P.mk(coin, tf, T)
        if now > D + P.PRE_WIN:
            P.skip(coin, tf, T, D, now, 'no_market' if m is None else 'late')
            continue
        if m is None or now - P.BTRY.get((coin, tf, T), 0) < 2.0:
            continue
        P.BTRY[(coin, tf, T)] = now
        bit, info = P.provisional(coin, tf, T, now)
        if bit is None:
            continue
        pats, srcp, sl = P.patterns(coin, tf, T, now, j1=(bit, 'b'))
        info['bn_server_ms'] = P.bn_server_time()
        work.append((coin, tf, T, D, m, pats, srcp, sl, info))
    if not work:
        return
    cur = [P.mk(c, tf, P.prev_start(tf, T)) for c, tf, T, *_ in work]
    toks = []
    for w, cm in zip(work, cur):
        toks += [w[4]['up'], w[4]['dn']]
        if cm:
            toks += [cm['up'], cm['dn']]
    bk, t_req, t_resp = P.books(toks)
    now2 = time.time()
    for (coin, tf, T, D, m, pats, srcp, sl, info), cm in zip(work, cur):
        final = now2 > D + P.PRE_WIN
        miss = [j for j in (2,) if pats['2'][0] == '?']
        zi = Z.zinfo(coin, tf, info)
        zi['z_thr'] = Z_LO                      # log the thresholds this bot applies
        zi['z_hi'] = Z_HI
        extra = {'binance': info, 'provisional_bit': pats['1'], 'running_market': None, 'zgate': zi,
                 'z': zi['z'], 'sigma': zi['sigma'], 'guards': None}
        if cm is not None and bk is not None:
            ru, rd = P.view(bk.get(cm['up'])), P.view(bk.get(cm['dn']))
            extra['running_market'] = {'slug': cm['slug'], 'up_bb': ru and ru['bb'], 'up_ba': ru and ru['ba'],
                                       'dn_bb': rd and rd['bb'], 'dn_ba': rd and rd['ba'], 'ts': ru and ru['ts']}
        if miss:
            if final:
                P.skip(coin, tf, T, D, now2, 'truth_missing_j2', pats, srcp, sl, extra)
            continue
        side = P.side_of(pats['2'])
        if side is None:
            row = P.decision_row(coin, tf, T, m, D, now2, t_req, t_resp, pats, srcp, sl, None, bk, 'NOTRADE',
                                 'no_signal', extra)
            row['cap050'] = None
            P.emit_decision(row, m, now2)
            continue
        vs = P.view(bk.get(m['up'] if side == 'Up' else m['dn'])) if bk else None
        w10 = P.walk(vs['_asks'], fee_rate=fees.rate(coin, tf)) if vs and vs['_asks'] else None
        extra['walk10_side'] = w10
        extra['cap050'] = (w10['vwap'] <= CAP050 + 1e-9) if (w10 and w10['vwap'] is not None) else None
        ok, reason = gate(zi)
        if not ok:
            row = P.decision_row(coin, tf, T, m, D, now2, t_req, t_resp, pats, srcp, sl, None, bk,
                                 'SKIP' if reason == 'no_sigma' else 'NOTRADE', reason, extra)
            row['signal_side'] = side
            P.emit_decision(row, m, now2)
            continue
        if bk is None:
            if final:
                P.skip(coin, tf, T, D, now2, 'no_book', pats, srcp, sl, extra)
            continue
        v = vs
        gok, greason, ginfo = guards(v, fees.rate(coin, tf))
        extra['guards'] = dict(ginfo, ok=gok, reason=greason)
        if not gok:
            row = P.decision_row(coin, tf, T, m, D, now2, t_req, t_resp, pats, srcp, sl, side, bk, 'NOTRADE', greason, extra)
            row['signal_side'] = side
            P.emit_decision(row, m, now2)
            continue
        action, reason, f = P.do_fill(None, m, bk, side)
        if action == 'SKIP' and not final:
            continue
        row = P.decision_row(coin, tf, T, m, D, now2, t_req, t_resp, pats, srcp, sl, side, bk, action, reason, extra)
        row['fill'] = f
        P.emit_decision(row, m, now2)


P.do_B = do_B


def settle(now):
    """two_candle_reversal.settle + cap050 : walked ask of the trade <= 0.50"""
    for ik, d in list(P.PEND.items()):
        c, tf, T = d['coin'], d['tf'], int(d['T'])
        key = (c, tf, T)
        end = d.get('T_end') or P.end_of(tf, T)
        o = P.OFF.get(key)
        w, src = (o[0], o[2]) if o else (None, None)
        if w is None and now > end + P.GAMMA_FALLBACK:
            if now - d.get('_gtry', 0) >= 1800:
                d['_gtry'] = now
                g = P.gamma_winner(c, tf, T)
                if g in ('Up', 'Down'):
                    w, src = g, 'gamma_api'
                    P.OFF[key] = (g, now, 'gamma_api')
        if w in ('Up', 'Down'):
            f = d['fill']
            won = int(w == d['side'])
            payout = f['shares'] * won
            pnl = payout - f['notional'] - f['fee']
            op = P.official_patterns(c, tf, T)
            row = {'ev': 'SETTLE', 'ikey': ik, 'coin': c, 'tf': tf, 'T': T, 'side': d['side'], 'winner': w,
                   'settle_src': src, 'won': won, 'shares': f['shares'], 'notional': f['notional'], 'fee': f['fee'],
                   'payout': round(payout, 6), 'pnl': round(pnl, 6), 'pat2_used': d.get('pat2'),
                   'official_pats': op, 'pattern_ok': (None if '?' in op['2'] else d.get('pat2') == op['2']),
                   'cap050': (f['vwap'] <= CAP050 + 1e-9) if f.get('vwap') is not None else None, 'fill_vwap': f.get('vwap')}
            Z.wr(row)
            P.CNT['settle'] += 1
            del P.PEND[ik]
        elif now > end + P.VOID_AFTER:
            Z.wr({'ev': 'VOID', 'ikey': ik, 'coin': c, 'tf': tf, 'T': T, 'side': d['side'], 'why': 'no_winner',
                  'notional': d['fill']['notional'], 'fee': d['fill']['fee']})
            P.CNT['void'] += 1
            del P.PEND[ik]


P.settle = settle


def heartbeat(now):
    P.atomic_write(P.HB, str(int(now)))
    P.atomic_write(P.HBJ, json.dumps({'ts': int(now), 'version': VERSION, 'base_version': Z.ZVERSION, 'variant': NAME,
                                      'mode': MODE, 'first_start': P.FIRST[0], 'counts': dict(P.CNT),
                                      'pending_settle': len(P.PEND), 'errors': dict(P.ERRC), 'markets_known': len(P.MK),
                                      'tfs': P.TFS, 'sigma_ref_t': {'%s_%s' % k: v['ref_t'] for k, v in Z.SIG.items()}}))


P.heartbeat = heartbeat


def status():
    led = '%s/two_candle_reversal/%s/ledger.jsonl' % (BASE, NAME)
    c = collections.Counter(); reasons = collections.Counter()
    if os.path.exists(led):
        for line in open(led):
            try:
                r = json.loads(line)
            except Exception:
                continue
            e = r.get('ev'); c[e] += 1
            if e == 'DECISION':
                c['dec_%s_%s' % (r['tf'], r['action'])] += 1
                reasons[r.get('reason')] += 1
    hb = None
    try:
        h = json.load(open('%s/two_candle_reversal/%s/heartbeat.json' % (BASE, NAME)))
        hb = {'age_s': int(time.time() - h['ts']), 'pending_settle': h['pending_settle'], 'errors': h['errors']}
    except Exception:
        pass
    print(json.dumps({NAME: {'counts': dict(c), 'reasons': dict(reasons), 'heartbeat': hb}}, indent=1))


def main():
    if '--status' in sys.argv:
        status(); return
    if os.environ.get('PAPER_SAFE') != '1':
        sys.exit('PAPER_SAFE=1 required (paper only) - exit')
    os.makedirs(P.OUT, exist_ok=True)
    os.makedirs((DATA_DIR + '/locks'), exist_ok=True)
    lk = open(P.LOCK, 'w')
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        sys.exit('another %s instance runs' % NAME)
    now0 = time.time()
    run_until = None
    if MODE == 'dry':
        a = [x for x in sys.argv[1:] if not x.startswith('--')]
        run_until = now0 + 60 * (float(a[0]) if a else 10.0)
    if os.path.exists(P.FIRSTF):
        P.FIRST[0] = float(open(P.FIRSTF).read().strip())
    else:
        P.FIRST[0] = now0
        P.atomic_write(P.FIRSTF, str(now0))
    n = P.restore()
    since = P.LAST_ALIVE[0]
    Z.wr({'ev': 'START', 'version': VERSION, 'base_version': Z.ZVERSION, 'mode': MODE, 'bot_sha256': P.sha256_file(os.path.abspath(__file__)),
          'big_move_reversal_sha256': P.sha256_file(os.path.abspath(Z.__file__)), 'two_candle_reversal_sha256': P.sha256_file(os.path.abspath(P.__file__)),
          'paper_safe': os.environ.get('PAPER_SAFE'), 'pid': os.getpid(),
          'first_start': P.FIRST[0], 'ledger_rows': n, 'decided': len(P.DECIDED), 'pending_settle': len(P.PEND),
          'last_alive': since, 'run_until': run_until, 'coins': P.COINS, 'tfs': P.TFS, 'stake': P.STAKE,
          'z_thr': Z_LO, 'z_hi': Z_HI, 'cap050': CAP050, 'sig_days': Z.SIG_DAYS,
          'spread_max': SPREAD_MAX, 'walk_over_mid': WALK_OVER_MID})
    ref0 = time.time()
    Z.refresh_sigma(ref0)
    threading.Thread(target=Z.sigma_thread, args=(ref0,), daemon=True).start()
    threading.Thread(target=P.market_thread, daemon=True).start()
    P.missed(now0, since)
    P.main_loop(run_until)


if __name__ == '__main__':
    main()
