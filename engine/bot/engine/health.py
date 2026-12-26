"""Heartbeat file with counts and feed ages (no money figures)."""
import json, os, time


class Heartbeat:
    def __init__(self, path: str):
        self.path = path; os.makedirs(os.path.dirname(path), exist_ok=True); self.counts = {}

    def bump(self, key: str, n: int = 1):
        self.counts[key] = self.counts.get(key, 0) + n

    def write(self, pm_feed, bn_feed, ledger, extra=None):
        d = dict(t=time.time(), pm_age_s=round(pm_feed.age_s(), 3), pm_msgs=pm_feed.n_msgs, pm_books=len(pm_feed.books), bn_age_s=round(bn_feed.age_s(), 3), bn_msgs=bn_feed.n_msgs,
                 open_positions=len(ledger.open), decided=len(ledger.decided), settled=len(ledger.settled), counts=self.counts)
        if extra:
            d.update(extra)
        tmp = self.path + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(d, f)
            os.replace(tmp, self.path)
        except OSError:                      # another program has the file open (Windows); the next write comes in seconds
            pass
        return d
