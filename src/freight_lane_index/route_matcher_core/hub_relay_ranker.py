"""Two-segment hub-relay continuation engine for direct-corridor halt fallback.

When the direct OD inverted posting yields no live shift (e.g. the whole direct
corridor is halted by a blizzard), the entry point must keep fulfillment alive by
chaining an origin->hub leg and a hub->destination leg through the *same* hub.

Hard admission rules (any failure rejects the combination outright):
  * both legs are ACTIVE, non-tombstoned catalog shifts;
  * both legs individually hold enough remaining tons AND cbm for the whole waybill;
  * the same-hub cross-dock buffer ``second.depart - first.arrive >= MIN_HUB_TRANSFER_BUFFER_MIN``;
  * each leg independently satisfies the query departure/arrival window and
    cold-chain / hazmat special-cargo requirements.

Ranking must never be distorted by how tight remaining capacity is: capacity is a
hard filter only, and fused scores are built exclusively from lexical corridor
signals, timeliness vector similarity, on-time SLA (no slack-margin term), and
deterministic handling-delay / relay penalties.
"""

from __future__ import annotations

import math
from typing import Any

from freight_lane_index.corridor_dual_index.contracts import (
    CorridorIndexPolicy,
    DualIndexSegment,
)
from freight_lane_index.route_matcher_core.contracts import (
    MatchResponse,
    RelayCombinationHit,
    RelayLeg,
    RouteQuery,
)
from freight_lane_index.route_matcher_core.hybrid_ranker import (
    cosine_similarity,
    encode_query_vector,
    normalized_entropy,
    stable_softmax_probabilities,
)

#: Same canonical feature order as the dual-segment builder's 6-dim shift vectors.
RELAY_FEATURE_KEYS = (
    "transit_speed_norm",
    "weight_slack_norm",
    "volume_slack_norm",
    "on_time_rate_norm",
    "special_cargo_norm",
    "rate_competitiveness_norm",
)

#: Minimum same-hub cross-dock (unload + reload) buffer between two relay legs.
MIN_HUB_TRANSFER_BUFFER_MIN: int = 45


def encode_relay_shift_vector(shift: dict[str, Any], policy: CorridorIndexPolicy) -> list[float]:
    """Encode a relay leg with capacity-slack features pinned to zero.

    The standard shift vector embeds remaining-capacity slack ratios; reusing it would
    re-introduce capacity tightness into relay ranking through the vector channel. The
    relay vector therefore keeps transit speed, on-time SLA, special cargo and rate
    competitiveness while neutralizing both slack dimensions.
    """
    transit_minutes = max(1, int(shift["arrive_epoch_min"]) - int(shift["depart_epoch_min"]))
    transit_hours = max(0.5, transit_minutes / 60.0)
    cap_hours = max(1.0, policy.max_transit_hours_cap)
    speed_norm = max(0.05, min(1.0, 1.0 - (transit_hours / cap_hours)))
    sla_norm = max(0.0, min(1.0, float(shift["on_time_rate"])))
    special_cargo = 0.25 + (0.45 if bool(shift.get("cold_chain")) else 0.0) \
        + (0.30 if bool(shift.get("hazmat_certified")) else 0.0)
    ref_rate = max(1.0, policy.reference_rate_per_ton)
    rate_comp = max(0.05, min(1.0, ref_rate / max(ref_rate * 0.5, float(shift["rate_per_ton"]))))

    # weight_slack_norm and volume_slack_norm are deliberately zeroed (capacity-free ranking).
    raw_features = (speed_norm, 0.0, 0.0, sla_norm, special_cargo, rate_comp)
    scaled = [
        val * max(0.0, float(policy.vector_scales.get(key, 1.0)))
        for val, key in zip(raw_features, RELAY_FEATURE_KEYS)
    ]
    norm = math.sqrt(sum(v * v for v in scaled))
    if norm <= 1e-12:
        return [0.0 for _ in scaled]
    return [v / norm for v in scaled]


def _leg_is_admissible(
    shift: dict[str, Any],
    query: RouteQuery,
    tomb_set: set[str],
) -> bool:
    """Apply the same hard filters a direct shift must pass, including full-waybill capacity."""
    sid = str(shift["shift_id"])
    if sid in tomb_set:
        return False
    if shift.get("status") != "ACTIVE":
        return False
    # Whole waybill must fit on EACH leg; insufficient remaining capacity rejects the combination.
    if float(shift["remaining_tons"]) < query.cargo_tons:
        return False
    if float(shift["remaining_cbm"]) < query.cargo_cbm:
        return False
    if int(shift["depart_epoch_min"]) < query.earliest_depart_min:
        return False
    if int(shift["arrive_epoch_min"]) > query.latest_arrive_min:
        return False
    if query.require_cold_chain and not bool(shift["cold_chain"]):
        return False
    if query.require_hazmat and not bool(shift["hazmat_certified"]):
        return False
    return True


def _leg_lexical_score(
    shift: dict[str, Any],
    segment: DualIndexSegment,
    policy: CorridorIndexPolicy,
    preferred_tier: str,
) -> float:
    corridor_idf = float(segment.corridor_idf.get(shift["corridor_code"], 1.0))
    tier_idf = float(segment.tier_idf.get(shift["service_tier"], 1.0))
    tier_bonus = 0.28 if shift["service_tier"] == preferred_tier else 0.0
    relay_penalty = policy.hub_relay_penalty if shift["service_tier"] == "hub_relay" else 0.0
    return round(0.55 * corridor_idf + 0.25 * tier_idf + tier_bonus - relay_penalty, 10)


def _leg_vector_score(shift: dict[str, Any], query_vec: list[float],
                      policy: CorridorIndexPolicy) -> float:
    # Capacity-neutral relay vector instead of the slack-encoded segment route vector.
    shift_vec = encode_relay_shift_vector(shift, policy)
    return round(cosine_similarity(query_vec, shift_vec), 10)


def _leg_sla_score(shift: dict[str, Any]) -> float:
    # Deliberately capacity-free: remaining-capacity slack must never distort relay ranking.
    return round(0.78 * float(shift["on_time_rate"]), 10)


def _build_relay_leg(shift: dict[str, Any], sequence: int) -> RelayLeg:
    return RelayLeg(
        leg_sequence=sequence,
        shift_id=str(shift["shift_id"]),
        corridor_code=str(shift["corridor_code"]),
        origin_city=str(shift["origin_city"]),
        dest_city=str(shift["dest_city"]),
        hub_city=str(shift["hub_city"]),
        service_tier=str(shift["service_tier"]),
        depart_epoch_min=int(shift["depart_epoch_min"]),
        arrive_epoch_min=int(shift["arrive_epoch_min"]),
        remaining_tons=float(shift["remaining_tons"]),
        remaining_cbm=float(shift["remaining_cbm"]),
        rate_per_ton=float(shift["rate_per_ton"]),
    )


def rank_hub_relay_combinations(
    query: RouteQuery,
    segment: DualIndexSegment,
    policy: CorridorIndexPolicy,
    tombstoned_ids: set[str] | None = None,
) -> MatchResponse:
    """Build and rank admissible origin->hub->dest two-segment continuations.

    Returns a MatchResponse whose direct ``hits`` stay empty; relay combinations are
    exposed via ``relay_hits``. Called only after the direct OD posting produces no
    live candidate so direct service always takes precedence.
    """
    tomb_set = set(tombstoned_ids or set())
    query_vec = encode_query_vector(query, policy)
    w_lex = float(policy.channel_weights.get("corridor_lexical", 0.42))
    w_vec = float(policy.channel_weights.get("timeliness_vector", 0.36))
    w_sla = float(policy.channel_weights.get("sla_reliability", 0.22))

    # Rebuild endpoint postings from the live, already tombstone-filtered segment catalog.
    origin_out: dict[str, list[str]] = {}
    dest_in: dict[str, list[str]] = {}
    for sid, shift in segment.shift_catalog.items():
        origin_out.setdefault(str(shift["origin_city"]), []).append(sid)
        dest_in.setdefault(str(shift["dest_city"]), []).append(sid)

    first_leg_ids = origin_out.get(query.origin_city, [])
    second_leg_ids = dest_in.get(query.dest_city, [])

    scored_rows: list[dict[str, Any]] = []
    chain_vertices_present = False
    # Deterministic hub enumeration: intersect transfer hubs reachable from both sides.
    candidate_hubs = sorted(
        {
            str(segment.shift_catalog[sid]["hub_city"])
            for sid in first_leg_ids
            if sid in segment.shift_catalog
        }
        & {
            str(segment.shift_catalog[sid]["hub_city"])
            for sid in second_leg_ids
            if sid in segment.shift_catalog
        }
    )

    for hub in candidate_hubs:
        if hub in (query.origin_city, query.dest_city):
            continue
        first_legs = [
            segment.shift_catalog[sid]
            for sid in first_leg_ids
            if sid in segment.shift_catalog
            and str(segment.shift_catalog[sid]["dest_city"]) == hub
        ]
        second_legs = [
            segment.shift_catalog[sid]
            for sid in second_leg_ids
            if sid in segment.shift_catalog
            and str(segment.shift_catalog[sid]["origin_city"]) == hub
        ]
        if first_legs and second_legs:
            chain_vertices_present = True

        admissible_first = [s for s in first_legs if _leg_is_admissible(s, query, tomb_set)]
        admissible_second = [s for s in second_legs if _leg_is_admissible(s, query, tomb_set)]

        for first in admissible_first:
            for second in admissible_second:
                buffer_min = int(second["depart_epoch_min"]) - int(first["arrive_epoch_min"])
                # Same-hub cross-dock needs at least the mandatory unload/reload buffer.
                if buffer_min < MIN_HUB_TRANSFER_BUFFER_MIN:
                    continue

                lex_1 = _leg_lexical_score(first, segment, policy, query.preferred_tier)
                lex_2 = _leg_lexical_score(second, segment, policy, query.preferred_tier)
                vec_1 = _leg_vector_score(first, query_vec, policy)
                vec_2 = _leg_vector_score(second, query_vec, policy)
                sla_1 = _leg_sla_score(first)
                sla_2 = _leg_sla_score(second)

                lexical_score = round((lex_1 + lex_2) / 2.0, 10)
                vector_score = round((vec_1 + vec_2) / 2.0, 10)
                sla_score = round((sla_1 + sla_2) / 2.0, 10)

                # Extra handling delay beyond the mandatory 45-minute cross-dock buffer.
                handling_delay = max(0, buffer_min - MIN_HUB_TRANSFER_BUFFER_MIN)
                handling_penalty = policy.hub_relay_penalty + handling_delay / 6000.0
                fused = (
                    w_lex * lexical_score
                    + w_vec * vector_score
                    + w_sla * sla_score
                    - handling_penalty
                    + query.score_logit_bias
                )
                if not math.isfinite(fused):
                    fused = 0.0

                combined_rate = round(
                    (float(first["rate_per_ton"]) + float(second["rate_per_ton"])) / 2.0, 6
                )
                scored_rows.append({
                    "hub": hub,
                    "first": first,
                    "second": second,
                    "buffer_min": buffer_min,
                    "handling_min": (
                        int(second["arrive_epoch_min"]) - int(first["depart_epoch_min"])
                    ),
                    "combined_rate": combined_rate,
                    "lexical_score": lexical_score,
                    "vector_score": vector_score,
                    "sla_score": sla_score,
                    "fused_score": fused,
                })

    if not scored_rows:
        reason = (
            "no_relay_combination_meets_buffer_capacity_or_window"
            if chain_vertices_present
            else "relay_unserved_no_hub_chain"
        )
        return _empty_relay_response(query, segment, reason)

    # Total-order tie-break mirrors TRAP-53 and stays independent of remaining-capacity slack.
    scored_rows.sort(
        key=lambda row: (
            -round(row["fused_score"], 12),
            int(row["first"]["depart_epoch_min"]),
            row["buffer_min"],
            row["combined_rate"],
            str(row["first"]["shift_id"]),
            str(row["second"]["shift_id"]),
        )
    )

    logits = [row["fused_score"] for row in scored_rows]
    probs = stable_softmax_probabilities(logits, temperature=policy.softmax_temperature)
    ent = normalized_entropy(probs)
    top_rows = scored_rows[: query.top_k]
    top_probs = probs[: query.top_k]

    relay_hits = [
        RelayCombinationHit(
            rank=idx,
            relay_type="two_segment_hub_relay",
            hub_city=row["hub"],
            first_leg=_build_relay_leg(row["first"], 1),
            second_leg=_build_relay_leg(row["second"], 2),
            origin_depart_epoch_min=int(row["first"]["depart_epoch_min"]),
            final_arrive_epoch_min=int(row["second"]["arrive_epoch_min"]),
            hub_connection_buffer_min=row["buffer_min"],
            total_handling_min=row["handling_min"],
            combined_rate_per_ton=row["combined_rate"],
            lexical_score=round(row["lexical_score"], 6),
            vector_score=round(row["vector_score"], 6),
            sla_score=round(row["sla_score"], 6),
            fused_score=round(row["fused_score"], 6),
            calibrated_prob=round(prob, 8),
        )
        for idx, (row, prob) in enumerate(zip(top_rows, top_probs), start=1)
    ]

    return MatchResponse(
        query_id=query.query_id,
        active_generation=segment.generation_id,
        policy_digest=segment.policy_digest,
        candidate_count=0,
        hits=[],
        calibrated_entropy=ent,
        empty_reason="direct_corridor_halted_fallback_to_hub_relay",
        relay_candidate_count=len(scored_rows),
        relay_hits=relay_hits,
        relay_empty_reason="",
    )


def _empty_relay_response(
    query: RouteQuery,
    segment: DualIndexSegment,
    reason: str,
) -> MatchResponse:
    return MatchResponse(
        query_id=query.query_id,
        active_generation=segment.generation_id,
        policy_digest=segment.policy_digest,
        candidate_count=0,
        hits=[],
        calibrated_entropy=0.0,
        empty_reason="corridor_unserved_or_halted",
        relay_candidate_count=0,
        relay_hits=[],
        relay_empty_reason=reason,
    )
