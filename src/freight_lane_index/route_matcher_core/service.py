"""Public service facade for M4 route_matcher_core."""

from __future__ import annotations

from freight_lane_index.corridor_dual_index.contracts import CorridorIndexPolicy, DualIndexSegment
from freight_lane_index.corridor_dual_index.service import CorridorDualIndexService
from freight_lane_index.lane_version_ring.service import LaneVersionRingService
from freight_lane_index.orphan_route_pruner.service import OrphanRoutePrunerService
from freight_lane_index.route_matcher_core.contracts import (
    BatchMatchResponse,
    MatchResponse,
    RouteQuery,
)
from freight_lane_index.route_matcher_core.hub_relay_ranker import (
    rank_hub_relay_combinations,
)
from freight_lane_index.route_matcher_core.hybrid_ranker import (
    score_and_rank_query,
    stable_log_sum_exp,
    stable_softmax_probabilities,
)


class RouteMatcherService:
    """Active-generation route retrieval service with batch invariance and numerical stability."""

    def __init__(
        self,
        ring_service: LaneVersionRingService,
        index_service: CorridorDualIndexService,
        pruner_service: OrphanRoutePrunerService,
    ) -> None:
        self._ring = ring_service
        self._index = index_service
        self._pruner = pruner_service

    def _load_active_context(
        self,
        policy_override: CorridorIndexPolicy | None = None,
    ) -> tuple[DualIndexSegment, CorridorIndexPolicy, set[str]]:
        active_gen, shifts = self._ring.get_active_shifts()
        tomb_ids = self._pruner.get_tombstoned_shift_ids(active_gen)
        policy = policy_override or self._index.policy
        segment = self._index.materialize_segment(
            generation_id=active_gen,
            shifts=shifts,
            policy=policy,
            tombstoned_shift_ids=tomb_ids,
            persist=True,
        )
        return segment, policy, tomb_ids

    def _match_query_on_context(
        self,
        query: RouteQuery,
        segment: DualIndexSegment,
        policy: CorridorIndexPolicy,
        tomb_ids: set[str],
    ) -> MatchResponse:
        """Direct OD posting first; only when it yields no live hit do we chain hub relay legs."""
        direct = score_and_rank_query(
            query=query,
            segment=segment,
            policy=policy,
            tombstoned_ids=tomb_ids,
        )
        if direct.hits:
            # Direct service always takes precedence; relay fallback must not inflate direct responses.
            return direct
        relay = rank_hub_relay_combinations(
            query=query,
            segment=segment,
            policy=policy,
            tombstoned_ids=tomb_ids,
        )
        # Preserve the original direct empty_reason while attaching the relay continuation payload.
        return MatchResponse(
            query_id=direct.query_id,
            active_generation=direct.active_generation,
            policy_digest=direct.policy_digest,
            candidate_count=0,
            hits=[],
            calibrated_entropy=relay.calibrated_entropy,
            empty_reason=direct.empty_reason,
            relay_candidate_count=relay.relay_candidate_count,
            relay_hits=relay.relay_hits,
            relay_empty_reason=relay.relay_empty_reason,
        )

    def match_single(
        self,
        query: RouteQuery,
        policy_override: CorridorIndexPolicy | None = None,
    ) -> MatchResponse:
        """Execute a single waybill route lookup against the current active generation."""
        segment, policy, tomb_ids = self._load_active_context(policy_override)
        return self._match_query_on_context(query, segment, policy, tomb_ids)

    def match_batch(
        self,
        queries: list[RouteQuery],
        policy_override: CorridorIndexPolicy | None = None,
    ) -> BatchMatchResponse:
        """Execute a batch of queries against one pinned generation snapshot without cross-query leakage."""
        segment, policy, tomb_ids = self._load_active_context(policy_override)
        results = [
            self._match_query_on_context(query, segment, policy, tomb_ids)
            for query in queries
        ]
        return BatchMatchResponse(
            active_generation=segment.generation_id,
            policy_digest=segment.policy_digest,
            query_count=len(results),
            results=results,
        )

    def calibrate_logits(self, logits: list[float], temperature: float = 1.0) -> list[float]:
        """Public calibration helper exposing numerically stable softmax (TRAP-31)."""
        return stable_softmax_probabilities(logits, temperature=temperature)

    def log_sum_exp(self, logits: list[float]) -> float:
        """Public log-sum-exp helper for diagnostic score checks (TRAP-31)."""
        return stable_log_sum_exp(logits)
