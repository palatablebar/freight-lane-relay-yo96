"""M4: Numerically stable dual-mode route retrieval, calibration, and batch-invariant ranking."""

from freight_lane_index.route_matcher_core.contracts import (
    BatchMatchResponse,
    MatchHit,
    MatchResponse,
    RelayCombinationHit,
    RelayLeg,
    RouteQuery,
)
from freight_lane_index.route_matcher_core.hub_relay_ranker import (
    MIN_HUB_TRANSFER_BUFFER_MIN,
    rank_hub_relay_combinations,
)
from freight_lane_index.route_matcher_core.service import RouteMatcherService

__all__ = [
    "BatchMatchResponse",
    "MIN_HUB_TRANSFER_BUFFER_MIN",
    "MatchHit",
    "MatchResponse",
    "RelayCombinationHit",
    "RelayLeg",
    "RouteMatcherService",
    "RouteQuery",
    "rank_hub_relay_combinations",
]
