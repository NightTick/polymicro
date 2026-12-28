"""PolyMicro: Orderbook microstructure and post-trade execution TCA engine."""

from .core import (
    CanonicalRoundTape,
    CexImpulse,
    DataError,
    ExecutionFrictionMetrics,
    ForensicsEngine,
    LevelDepletionEvent,
    OrderAttemptInput,
    OrderMicrostructureVerdict,
    RoundMeta,
    SettlementWindowMetrics,
    TapePort,
    UnifiedBookReplayer,
    parse_attempt,
)

__version__ = "0.2.0"

__all__ = [
    "__version__",
    "CanonicalRoundTape",
    "CexImpulse",
    "DataError",
    "ExecutionFrictionMetrics",
    "ForensicsEngine",
    "LevelDepletionEvent",
    "OrderAttemptInput",
    "OrderMicrostructureVerdict",
    "RoundMeta",
    "SettlementWindowMetrics",
    "TapePort",
    "UnifiedBookReplayer",
    "parse_attempt",
]
