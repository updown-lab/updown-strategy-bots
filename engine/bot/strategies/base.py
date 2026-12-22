"""Strategy plug-in interface. A strategy sees a frozen Context at the decision moment and returns a Decision.
It never touches feeds, books, fills or the ledger. Evidence tag is mandatory and printed in every START row."""
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Context:
    coin: str
    T: int                      # open time of the market to trade
    now: float                  # local time of the decision
    j2: Optional[str]           # official winner of the finished candle [T-600, T-300): 'Up'/'Down'/None
    j1_prov: Optional[str]      # provisional direction of the running candle [T-300, T) from Binance: 'Up'/'Down'/None
    z: Optional[float]          # ln(last/open)/sigma of the running candle
    sigma: Optional[float]
    up_book: dict               # snapshot dicts of the next market's books (bb, ba, mid, asks5, bids5, age_s)
    dn_book: dict
    hour_utc: int
    weekday: int                # 0 = Monday
    extra: dict = field(default_factory=dict)


@dataclass
class Decision:
    side: Optional[str]         # 'Up' / 'Down' / None
    reason: str                 # 'signal' or the no-trade reason
    stake_usd: Optional[float] = None
    tags: dict = field(default_factory=dict)


class Strategy:
    name = 'base'
    evidence = 'experimental'   # e.g. 'reference: NOT PROVEN'

    def decide(self, ctx: Context) -> Decision:
        raise NotImplementedError
