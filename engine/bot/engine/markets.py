"""Market lookup and official results from gamma (public REST). Settlement truth = gamma outcomePrices of the closed market,
which follows the market's resolution source (btc 5m: Chainlink 60 s average). We never compute the Chainlink
average ourselves; we read the official result and keep the resolutionSource string in the ledger."""
import json, time, logging, requests

log = logging.getLogger('markets')


class Gamma:
    def __init__(self, base: str):
        self.base = base; self.s = requests.Session(); self.s.headers['User-Agent'] = 'pm-paper-bots/1.0'; self.cache = {}

    @staticmethod
    def slug(coin: str, T: int) -> str:
        return '%s-updown-5m-%d' % (coin, T)

    def market(self, coin: str, T: int, closed=None):
        key = (coin, T, closed)
        if key in self.cache and self.cache[key] is not None:
            return self.cache[key]
        params = {'slug': self.slug(coin, T)}
        if closed is not None:
            params['closed'] = 'true' if closed else 'false'
        for i in range(4):
            try:
                r = self.s.get(self.base + '/markets', params=params, timeout=15)
                if r.status_code == 200:
                    d = r.json()
                    if d:
                        m = d[0]; toks = json.loads(m['clobTokenIds']); outs = json.loads(m['outcomes'])
                        info = dict(T=T, coin=coin, cid=m['conditionId'], slug=m['slug'], tokens=dict(zip(outs, toks)), tick=float(m.get('orderPriceMinTickSize') or 0.01),
                                    min_size=float(m.get('orderMinSize') or 5), end=m.get('endDate'), resolution=m.get('resolutionSource'), closed=m.get('closed'),
                                    outcome_prices=[float(x) for x in json.loads(m.get('outcomePrices') or '[]')] if m.get('outcomePrices') else None)
                        self.cache[key] = info
                        return info
                    return None
            except Exception as e:
                log.warning('gamma %s retry %d: %r', params, i, e); time.sleep(1 + i)
        return None

    def winner(self, coin: str, T: int):
        """Official winner of the market that opened at T, or None if not resolved yet. closed=true is required for closed markets."""
        info = self.market(coin, T, closed=True)
        if not info or not info.get('outcome_prices'):
            return None
        outs = list(info['tokens'].keys()); p = info['outcome_prices']
        if max(p) < 0.9:
            return None
        return outs[p.index(max(p))]
