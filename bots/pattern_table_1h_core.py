#!/usr/bin/env python3
"""pattern_table_1h_core.py - rule engine of pattern_table_1h (no network, no files except the frozen tables).
The tables hold the share of Up results after each pattern of the last 1 to 6 hourly results, learned on data before June
2026 and shrunk towards 0.5. CHOSEN_b4 / CHOSEN_b5 pick, for each pattern of 4 or 5 results, the pattern length that
predicted best; BASE_b5 always uses 5. Cost of a side = 5 USD walked over its asks, with the fee from fees.py.
edge_up = p - cost_up, edge_down = (1 - p) - cost_down; the larger edge is traded if it is above the margin."""
import json

import fees

FEE = fees.CRYPTO
STAKE = 5.0
CELLS = [('C1', 'CHOSEN_b4', 0.00, 'ALL'), ('C2', 'CHOSEN_b5', 0.02, 'eth'),
         ('C3', 'CHOSEN_b5', 0.02, 'ALL'), ('C4', 'CHOSEN_b5', 0.04, 'eth'),
         ('C5', 'CHOSEN_b5', 0.04, 'ALL'), ('C6', 'CHOSEN_b5', 0.08, 'ALL'),
         ('C7', 'CHOSEN_b5', 0.08, 'ALL'), ('C8', 'BASE_b5', 0.02, 'eth'),
         ('C9', 'BASE_b5', 0.04, 'eth'), ('C10', 'BASE_b5', 0.02, 'ALL')]


def load_tables(path):
    return json.load(open(path))['tables']


def estimate(tab, coin, est, pats):
    """pats: {'1'..'6': pattern string (oldest first) or containing '?'} -> (p_hat or None, info)"""
    t = tab[coin]
    fam, b = est.split('_b')
    b = int(b)
    pb = pats.get(str(b), '?')
    if '?' in pb:
        return None, {'reason': 'pattern_missing_b%d' % b}
    if fam == 'BASE':
        return t['p'][str(b)][pb], {'L': b, 'pattern_used': pb, 'n': t['n'][str(b)][pb]}
    Ls = t['Lstar'][str(b)].get(pb)
    if Ls is None:
        return None, {'reason': 'lstar_undefined', 'base': pb}
    pl = pats.get(str(Ls), '?')
    if '?' in pl:
        return None, {'reason': 'pattern_missing_L%d' % Ls, 'base': pb, 'L': Ls}
    return t['p'][str(Ls)][pl], {'L': Ls, 'base': pb, 'pattern_used': pl, 'n': t['n'][str(Ls)][pl]}


def walk(asks, stake=STAKE):
    """asks [(price, size)] (any order) -> dict shares, notional, fee, tot (= notional + fee), cps, partial, levels"""
    spend, sh, notional, fee, tot, lv = stake, 0.0, 0.0, 0.0, 0.0, []
    for p, s in sorted((float(p), float(s)) for p, s in asks if 0 < float(p) < 1 and float(s) > 0):
        if spend <= 1e-9:
            break
        q = min(s, spend / p)
        sh += q; notional += q * p; fee += q * FEE * p * (1 - p)
        tot += q * p + q * FEE * p * (1 - p)
        spend -= q * p
        lv.append([p, round(q, 6)])
    return {'shares': sh, 'notional': notional, 'fee': fee, 'tot': tot, 'cps': tot / sh if sh > 0 else None,
            'partial': spend > 1e-6, 'levels': lv}


def decide(tab, coin, pats, wu, wd):
    """wu / wd: walks of the Up / Down token (None = no book). -> list of per-cell dicts (cells of this coin only)"""
    out = []
    cache = {}
    for cid, est, mg, grp in CELLS:
        if grp != 'ALL' and grp != coin:
            continue
        if est not in cache:
            cache[est] = estimate(tab, coin, est, pats)
        p, info = cache[est]
        r = {'cell': cid, 'est': est, 'margin': mg, 'group': grp, 'p_hat': p, 'est_info': info,
             'cost_up': wu and wu['cps'], 'cost_dn': wd and wd['cps']}
        if p is None:
            r.update(action='NOTRADE', reason=info.get('reason'), side=None)
        elif not (wu and wu['cps'] is not None and wd and wd['cps'] is not None):
            r.update(action='NOTRADE', reason='no_cost_both_sides', side=None)
        else:
            eu, ed = p - wu['cps'], (1 - p) - wd['cps']
            side = 'Up' if eu >= ed else 'Down'
            edge = eu if side == 'Up' else ed
            r.update(edge_up=eu, edge_dn=ed, best_side=side, edge=edge)
            if edge > mg:
                r.update(action='TRADE', reason=None, side=side)
            else:
                r.update(action='NOTRADE', reason='edge_below_margin', side=None)
        out.append(r)
    return out
