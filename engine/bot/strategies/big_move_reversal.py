"""Reference plug-in: big_move_reversal . UU -> buy Down, DD -> buy Up, |z| >= z_thr at T-120.
Evidence: NOT PROVEN."""
from .base import Strategy, Context, Decision


class BigMoveReversal(Strategy):
    name = 'big_move_reversal'
    evidence = 'reference: NOT PROVEN'

    def __init__(self, z_thr: float = 1.0):
        self.z_thr = z_thr

    def pattern(self, ctx: Context):
        if ctx.j2 is None:
            return None
        if ctx.j1_prov is None or ctx.z is None:
            return None
        return ('U' if ctx.j2 == 'Up' else 'D') + ('U' if ctx.j1_prov == 'Up' else 'D')

    def decide(self, ctx: Context) -> Decision:
        if ctx.j2 is None:
            return Decision(None, 'truth_missing_j2')
        if ctx.z is None or ctx.sigma is None:
            return Decision(None, 'no_sigma')
        pat = self.pattern(ctx)
        if pat not in ('UU', 'DD'):
            return Decision(None, 'no_signal', tags=dict(pat2=pat))
        if abs(ctx.z) < self.z_thr:
            return Decision(None, 'small_move', tags=dict(pat2=pat, signal_side='Down' if pat == 'UU' else 'Up'))
        return Decision('Down' if pat == 'UU' else 'Up', 'signal', tags=dict(pat2=pat))
