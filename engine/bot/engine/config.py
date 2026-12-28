"""Engine configuration. Paper only: the engine refuses to start unless PAPER_SAFE=1 is set, and no order-placing code exists in this tree."""
import os
from dataclasses import dataclass, field
from .fees import rate

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def paper_safe() -> bool:
    return os.environ.get('PAPER_SAFE') == '1'


@dataclass
class Config:
    coins: tuple = ('btc', 'eth')                  # Polymarket slug prefixes; Binance symbols below
    symbols: dict = field(default_factory=lambda: {'btc': 'BTCUSDT', 'eth': 'ETHUSDT', 'sol': 'SOLUSDT'})
    tf: int = 300                                  # candle length in seconds (5m markets)
    decision_offset: int = 120                     # decide at T - 120 s (pre-open), as big_move_reversal
    decision_window: int = 20                      # later than T - 120 + 20 -> SKIP late
    stake_usd: float = 10.0
    fee_coef: float = None                         # None = the rate of each market from fees.py; a number replaces it
    max_px: float = 0.999
    z_thr: float = 1.0
    sigma_days: int = 30
    book_max_age_s: float = 1.0                    # local book older than this at the decision -> SKIP stale_book
    feed_silent_max_s: float = 3.0                 # no message from a feed for this long -> feed marked unhealthy
    binance_max_age_s: float = 2.0                 # last Binance trade older than this -> SKIP stale_binance
    daily_loss_cap_usd: float = 1000000.0               # off by default (never reached); set a real limit before any other use
    max_open_positions: int = 100
    kill_file: str = os.path.join(HERE, 'state', 'KILL')
    ledger_path: str = os.path.join(HERE, 'state', 'ledger.jsonl')
    heartbeat_path: str = os.path.join(HERE, 'state', 'heartbeat.json')
    pm_ws: str = 'wss://ws-subscriptions-clob.polymarket.com/ws/market'
    binance_ws: str = 'wss://stream.binance.com:9443/ws'
    binance_perp_ws: str = 'wss://fstream.binance.com/ws'
    gamma: str = 'https://gamma-api.polymarket.com'
    binance_rest: str = 'https://api.binance.com'
    strategies: tuple = ('big_move_reversal',)             # plug-in names from strategies/registry.py

    def fee_rate(self, coin):
        return rate(coin, self.tf) if self.fee_coef is None else self.fee_coef
