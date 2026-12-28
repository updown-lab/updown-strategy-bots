"""fees.py - Polymarket taker fee, shared by all bots. If Polymarket changes its fees, change the two numbers here.
fee per share = rate * p * (1 - p), paid on top of the price. A maker (resting order) pays nothing.
Rates read on 28 December 2026 from https://docs.polymarket.com/trading/fees
The results in research/ are older and used 0.07 for every market."""
BTC_SHORT = 0.05        # btc 5m and 15m up/down
CRYPTO = 0.01           # every other crypto market


def rate(coin, tf):
    return BTC_SHORT if coin == 'btc' and tf in ('5m', '15m') else CRYPTO


def rate_of_slug(slug):
    """'btc-updown-5m-1793059200' -> 0.05"""
    p = str(slug or '').split('-')
    return rate(p[0], p[2]) if len(p) >= 4 and p[1] == 'updown' else CRYPTO
