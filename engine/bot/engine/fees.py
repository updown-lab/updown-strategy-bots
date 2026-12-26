"""Fee and fill model shared by every paper fill.
Taker fee on Polymarket crypto Up/Down markets: 0.07 * p * (1 - p) per share, paid on top. Maker fee 0."""
from dataclasses import dataclass
from typing import List, Tuple


def taker_fee_per_share(p: float, coef: float = 0.07) -> float:
    return coef * p * (1.0 - p)


@dataclass
class Fill:
    vwap: float
    shares: float
    notional: float
    fee: float
    levels: int
    worst: float
    partial: bool
    fill_frac: float

    def pnl(self, won: bool) -> float:
        return self.shares * (1.0 if won else 0.0) - self.notional - self.fee


def walk_asks(asks: List[Tuple[float, float]], usd: float, coef: float = 0.07, max_px: float = 0.999, min_size: float = 0.0) -> 'Fill|None':
    """Walk ask levels (price, size) ascending until `usd` notional is used. Same arithmetic as two_candle_reversal (verified: reproduces every paper vwap/pnl to 0.0000)."""
    asks = sorted((float(p), float(s)) for p, s in asks if p and s and 0 < float(p) <= max_px and float(s) > 0)
    left = usd; shares = 0.0; fee = 0.0; levels = 0; worst = 0.0
    for p, s in asks:
        if left <= 1e-9:
            break
        take = min(s, left / p)
        shares += take; fee += taker_fee_per_share(p, coef) * take; left -= take * p; levels += 1; worst = p
    if shares <= 0 or shares < min_size:
        return None
    notional = usd - left
    return Fill(vwap=notional / shares, shares=shares, notional=notional, fee=fee, levels=levels, worst=worst, partial=left > 1e-6, fill_frac=notional / usd)
