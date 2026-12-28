"""Fee and fill model shared by every paper fill.
Taker fee on Polymarket crypto markets: rate * p * (1 - p) per share, paid on top. Maker fee 0.
Rates read on 28 December 2026 from https://docs.polymarket.com/trading/fees. The same numbers are in bots/fees.py."""
from dataclasses import dataclass
from typing import List, Tuple


BTC_SHORT = 0.05        # btc 5m and 15m up/down
CRYPTO = 0.01           # every other crypto market


def rate(coin: str, tf_seconds: int) -> float:
    return BTC_SHORT if coin == 'btc' and tf_seconds in (300, 900) else CRYPTO


def taker_fee_per_share(p: float, coef: float) -> float:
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


def walk_asks(asks: List[Tuple[float, float]], usd: float, coef: float, max_px: float = 0.999, min_size: float = 0.0) -> 'Fill|None':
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
