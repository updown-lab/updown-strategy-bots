"""Risk limits: daily loss cap, max open positions, kill file."""
import os, time


class Risk:
    def __init__(self, cfg, ledger):
        self.cfg = cfg; self.ledger = ledger

    def check(self, now: float = None) -> 'str|None':
        now = now or time.time()
        if os.path.exists(self.cfg.kill_file):
            return 'kill_file'
        day0 = int(now // 86400) * 86400
        if self.ledger.day_pnl(day0) <= -abs(self.cfg.daily_loss_cap_usd):
            return 'daily_loss_cap'
        if len(self.ledger.open) >= self.cfg.max_open_positions:
            return 'max_open_positions'
        return None
