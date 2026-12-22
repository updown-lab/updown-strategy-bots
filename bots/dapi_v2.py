"""Public trades of one market from the Polymarket data API v2 (cursor paging, newest first)."""
URL = 'https://data-api.polymarket.com/v2/trades'


def market_trades(get, cid, taker_only, stop_before=None, max_rows=10000):
    """get(url, params) -> parsed json or None. Returns a list of trades, or None if a page could not be read.
    stop_before: stop paging once a page reaches a trade older than this unix second."""
    rows, cur = [], None
    while len(rows) < max_rows:
        params = {'condition': cid, 'limit': 500, 'taker_only': 'true' if taker_only else 'false'}
        if cur:
            params['cursor'] = cur
        d = get(URL, params)
        if not isinstance(d, dict) or not isinstance(d.get('data'), list):
            return None
        for x in d['data']:
            x['asset'] = x.get('token_id'); x['conditionId'] = x.get('condition_id')
        rows += d['data']
        pg = d.get('pagination') or {}
        cur = pg.get('next_cursor')
        if not d['data'] or not pg.get('has_more') or not cur:
            break
        if stop_before is not None and int(d['data'][-1].get('timestamp', 0)) < stop_before:
            break
    return rows[:max_rows]
