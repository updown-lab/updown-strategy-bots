"""Append-only jsonl ledger. The ledger is the state: idempotency keys of decided markets, open positions, settlements.
`resettle()` re-checks every SETTLE row against gamma and reports disagreements."""
import json, os, time
from typing import Dict


class Ledger:
    def __init__(self, path: str):
        self.path = path; os.makedirs(os.path.dirname(path), exist_ok=True)
        self.decided = set(); self.open: Dict[str, dict] = {}; self.settled: Dict[str, dict] = {}
        self._load()

    def _load(self):
        if not os.path.exists(self.path):
            return
        for l in open(self.path, encoding='utf-8'):
            try:
                r = json.loads(l)
            except Exception:
                continue
            ev = r.get('ev'); k = r.get('ikey')
            if ev == 'DECISION':
                self.decided.add(k)
                if r.get('action') == 'TRADE':
                    self.open[k] = r
            elif ev == 'SETTLE':
                self.open.pop(k, None); self.settled[k] = r

    def write(self, row: dict):
        row = dict(row); row.setdefault('t', time.time())
        with open(self.path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(row, default=str) + '\n')
        ev = row.get('ev'); k = row.get('ikey')
        if ev == 'DECISION':
            self.decided.add(k)
            if row.get('action') == 'TRADE':
                self.open[k] = row
        elif ev == 'SETTLE':
            self.open.pop(k, None); self.settled[k] = row
        return row

    def day_pnl(self, day0: int) -> float:
        return sum(r['pnl'] for r in self.settled.values() if day0 <= r.get('T', 0) < day0 + 86400)

    def resettle(self, gamma):
        """Compare every SETTLE row's winner with gamma now. Returns (checked, disagreements list)."""
        bad = []; n = 0
        for k, r in self.settled.items():
            w = gamma.winner(r['coin'], r['T'])
            if w is None:
                continue
            n += 1
            if w != r.get('winner'):
                bad.append(dict(ikey=k, ledger=r.get('winner'), gamma=w))
        return n, bad
