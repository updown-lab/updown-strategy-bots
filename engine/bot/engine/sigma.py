"""Binance reference data: 30-day sigma of 5m log returns (refreshed daily) and the open price of the running slot, from public REST klines."""
import math, time, logging, requests

log = logging.getLogger('sigma')


class BinanceRef:
    def __init__(self, base: str, days: int = 30):
        self.base = base; self.days = days; self.s = requests.Session(); self.sig = {}; self.sig_t = {}

    def klines(self, symbol, interval, start_ms, end_ms, limit=1000):
        out = []
        while start_ms < end_ms:
            r = self.s.get(self.base + '/api/v3/klines', params=dict(symbol=symbol, interval=interval, startTime=start_ms, endTime=end_ms, limit=limit), timeout=15)
            d = r.json()
            if not isinstance(d, list) or not d:
                break
            out += d; start_ms = d[-1][0] + 1
            if len(d) < limit:
                break
        return out

    def sigma(self, symbol: str, now: float = None) -> 'float|None':
        """sample std (n-1) of ln(close/open) of the 5m candles of the last `days` days, refreshed every 24 h (SIGMA event returned as dict)."""
        now = now or time.time()
        if symbol in self.sig and now - self.sig_t[symbol] < 86400:
            return self.sig[symbol]
        ref = int(now // 86400) * 86400
        k = self.klines(symbol, '5m', (ref - self.days * 86400) * 1000, ref * 1000 - 1)
        lr = [math.log(float(x[4]) / float(x[1])) for x in k if int(x[6]) < ref * 1000]
        if len(lr) < 30:
            return None
        m = sum(lr) / len(lr); s = math.sqrt(sum((x - m) ** 2 for x in lr) / (len(lr) - 1))
        self.sig[symbol] = s; self.sig_t[symbol] = now
        log.info('SIGMA %s %.6f n %d ref %d', symbol, s, len(lr), ref)
        return s

    def open_at(self, symbol: str, t: int) -> 'float|None':
        """open of the 1m kline that opens at t (the running slot's start)."""
        k = self.klines(symbol, '1m', t * 1000, t * 1000 + 59999, limit=1)
        return float(k[0][1]) if k else None
