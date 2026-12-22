#!/usr/bin/env python3
"""Paper-mode entry point. Refuses to start without PAPER_SAFE=1. No keys, no orders, public feeds only.
usage: PAPER_SAFE=1 python run_paper.py [--strategies big_move_reversal,big_move_reversal_thin] [--coins btc,eth] [--minutes N]"""
import argparse, asyncio, logging, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot.engine.config import Config, paper_safe
from bot.engine.feeds import PolymarketMarketFeed, BinanceTradeFeed
from bot.engine.runner import Engine
from bot.strategies.registry import make


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--strategies', default='big_move_reversal'); ap.add_argument('--coins', default='btc,eth'); ap.add_argument('--minutes', type=float, default=0)
    ap.add_argument('--no-perp', action='store_true'); a = ap.parse_args()
    if not paper_safe():
        print('refusing to start: set PAPER_SAFE=1 (this tree has no live order path anyway)'); sys.exit(2)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(levelname)s %(message)s')
    cfg = Config(coins=tuple(a.coins.split(',')), strategies=tuple(a.strategies.split(',')))
    strategies = [make(n, z_thr=cfg.z_thr) for n in cfg.strategies]
    for st in strategies:
        print('plug-in %-16s evidence: %s' % (st.name, st.evidence))
    pm = PolymarketMarketFeed(cfg.pm_ws); bn = BinanceTradeFeed(cfg.binance_ws, [cfg.symbols[c] for c in cfg.coins], None if a.no_perp else cfg.binance_perp_ws)
    eng = Engine(cfg, strategies, pm, bn)

    async def go():
        task = asyncio.create_task(eng.run())
        if a.minutes > 0:
            await asyncio.sleep(a.minutes * 60); task.cancel(); print('stopped after %.1f minutes; heartbeat:' % a.minutes, open(cfg.heartbeat_path).read())
        else:
            await task
    asyncio.run(go())


if __name__ == '__main__':
    main()
