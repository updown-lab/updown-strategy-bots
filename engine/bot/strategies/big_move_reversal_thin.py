"""EXPERIMENTAL plug-in: big_move_reversal only in thin-liquidity conditions:
weekend, or 03-07 UTC, or spread of the side token >= 0.02 at the decision. Evidence: weak lead only.
Runs as a paper shadow next to the reference; not proven."""
from .base import Strategy, Context, Decision
from .big_move_reversal import BigMoveReversal


class BigMoveReversalThin(Strategy):
    name = 'big_move_reversal_thin'
    evidence = 'experimental: NOT PROVEN'

    def __init__(self, z_thr: float = 1.0, min_spread: float = 0.02, hours=(3, 4, 5, 6, 7)):
        self.ref = BigMoveReversal(z_thr); self.min_spread = min_spread; self.hours = set(hours)

    def decide(self, ctx: Context) -> Decision:
        d = self.ref.decide(ctx)
        if d.side is None:
            return d
        book = ctx.up_book if d.side == 'Up' else ctx.dn_book
        spr = (book.get('ba') or 0) - (book.get('bb') or 0) if book.get('ba') is not None and book.get('bb') is not None else None
        thin = []
        if ctx.weekday >= 5:
            thin.append('weekend')
        if ctx.hour_utc in self.hours:
            thin.append('hours_03_07')
        if spr is not None and spr >= self.min_spread:
            thin.append('wide_spread')
        if not thin:
            return Decision(None, 'not_thin', tags=dict(**d.tags, spread=spr))
        return Decision(d.side, 'signal', tags=dict(**d.tags, thin=thin, spread=spr))
