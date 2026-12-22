from .big_move_reversal import BigMoveReversal
from .big_move_reversal_thin import BigMoveReversalThin

REGISTRY = {
    'big_move_reversal': BigMoveReversal,            # reference, evidence: NOT PROVEN
    'big_move_reversal_thin': BigMoveReversalThin,   # experimental, evidence: NOT PROVEN
}


def make(name: str, **kw):
    return REGISTRY[name](**kw)
