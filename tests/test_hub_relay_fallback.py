"""Unit tests for M4 two-segment hub-relay continuation when the direct corridor is halted."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from freight_lane_index.core.lane_wal_repo import LaneWalRepository
from freight_lane_index.corridor_dual_index.contracts import CorridorIndexPolicy
from freight_lane_index.corridor_dual_index.service import CorridorDualIndexService
from freight_lane_index.lane_version_ring.service import LaneVersionRingService
from freight_lane_index.orphan_route_pruner.service import OrphanRoutePrunerService
from freight_lane_index.route_matcher_core.contracts import RouteQuery
from freight_lane_index.route_matcher_core.hub_relay_ranker import MIN_HUB_TRANSFER_BUFFER_MIN
from freight_lane_index.route_matcher_core.service import RouteMatcherService
from freight_lane_index.waybill_stream_buf.contracts import ShiftRecord


def _shift(
    shift_id: str,
    origin: str,
    dest: str,
    hub: str,
    depart: int,
    arrive: int,
    *,
    rem_tons: float = 12.0,
    rem_cbm: float = 40.0,
    cap_tons: float = 24.0,
    cap_cbm: float = 78.0,
    rate: float = 380.0,
    on_time: float = 0.95,
    tier: str = "hub_relay",
    cold: bool = False,
    hazmat: bool = False,
    status: str = "ACTIVE",
    bay: str | None = None,
) -> ShiftRecord:
    return ShiftRecord(
        shift_id=shift_id,
        revision_seq=1,
        origin_city=origin,
        dest_city=dest,
        hub_city=hub,
        corridor_code=f"G-{origin}-{dest}",
        vehicle_bay=bay or f"BAY-{shift_id}",
        depart_epoch_min=depart,
        arrive_epoch_min=arrive,
        capacity_tons=cap_tons,
        remaining_tons=rem_tons,
        capacity_cbm=cap_cbm,
        remaining_cbm=rem_cbm,
        on_time_rate=on_time,
        rate_per_ton=rate,
        service_tier=tier,
        cold_chain=cold,
        hazmat_certified=hazmat,
        status=status,
        source_event_id=f"e-{shift_id}",
    )


class TestHubRelayFallback(unittest.TestCase):
    """Direct halt falls back to a same-hub two-segment continuation via the existing match entry."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = LaneWalRepository(Path(self._tmp.name) / "relay.db")
        self.policy = CorridorIndexPolicy()
        self.ring = LaneVersionRingService(self.repo)
        self.index = CorridorDualIndexService(self.repo, self.policy)
        self.pruner = OrphanRoutePrunerService(self.repo)
        self.matcher = RouteMatcherService(self.ring, self.index, self.pruner)

        self.direct_shift = _shift(
            "BJS-HRB-DIRECT", "BJS", "HRB", "SYX", 480, 900,
            tier="trunk_direct", rate=400.0,
        )
        # First legs: BJS -> transfer hub SYX
        self.leg_a1 = _shift("BJS-SYX-L1", "BJS", "SYX", "SYX", 500, 800, rate=300.0, on_time=0.96)
        self.leg_a2 = _shift("BJS-SYX-L2", "BJS", "SYX", "SYX", 560, 860, rate=310.0, on_time=0.90)
        # Second legs: SYX -> HRB (buffers against first-leg arrivals at 800 / 860)
        self.leg_b1 = _shift("SYX-HRB-M1", "SYX", "HRB", "SYX", 845, 1100, rate=340.0, on_time=0.97)
        self.leg_b2 = _shift("SYX-HRB-M2", "SYX", "HRB", "SYX", 920, 1180, rate=330.0, on_time=0.93)
        # Distractor hub chain that must never pair across different hubs
        self.leg_other = _shift("BJS-CGQ-X1", "BJS", "CGQ", "CGQ", 500, 780, rate=290.0)
        self.ring.publish_with_cas(
            0,
            [self.direct_shift, self.leg_a1, self.leg_a2, self.leg_b1, self.leg_b2, self.leg_other],
            self.policy.policy_digest(),
            "seed-relay",
        )
        self.query = RouteQuery(
            query_id="q-relay",
            origin_city="BJS",
            dest_city="HRB",
            cargo_tons=4.0,
            cargo_cbm=12.0,
            earliest_depart_min=400,
            latest_arrive_min=1400,
            top_k=10,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _halt_direct(self) -> None:
        self.pruner.register_tombstones(
            generation_id=1,
            shift_ids=["BJS-HRB-DIRECT"],
            corridor_code="G-BJS-HRB",
            reason="blizzard closure",
            alert_id="wx-blizzard",
        )

    def test_direct_hit_takes_precedence_and_no_relay_payload(self) -> None:
        res = self.matcher.match_single(self.query)
        self.assertEqual([h.shift_id for h in res.hits], ["BJS-HRB-DIRECT"])
        self.assertEqual(res.relay_hits, [])
        self.assertEqual(res.relay_candidate_count, 0)
        self.assertEqual(res.relay_empty_reason, "")

    def test_halted_direct_falls_back_to_two_segment_relay(self) -> None:
        self._halt_direct()
        res = self.matcher.match_single(self.query)
        self.assertEqual(res.hits, [])
        # The tombstoned direct shift is pruned from the OD posting entirely.
        self.assertEqual(res.empty_reason, "corridor_unserved_or_halted")
        self.assertGreater(res.relay_candidate_count, 0)
        self.assertEqual(res.relay_empty_reason, "")

        hubs = {hit.hub_city for hit in res.relay_hits}
        self.assertEqual(hubs, {"SYX"})
        for hit in res.relay_hits:
            self.assertEqual(hit.relay_type, "two_segment_hub_relay")
            self.assertEqual(hit.first_leg.origin_city, "BJS")
            self.assertEqual(hit.first_leg.dest_city, "SYX")
            self.assertEqual(hit.second_leg.origin_city, "SYX")
            self.assertEqual(hit.second_leg.dest_city, "HRB")
            self.assertGreaterEqual(hit.hub_connection_buffer_min, MIN_HUB_TRANSFER_BUFFER_MIN)
            self.assertEqual(
                hit.hub_connection_buffer_min,
                hit.second_leg.depart_epoch_min - hit.first_leg.arrive_epoch_min,
            )

    def test_relay_only_chains_legs_through_the_same_hub(self) -> None:
        self._halt_direct()
        res = self.matcher.match_single(self.query)
        paired_ids = {
            (hit.first_leg.shift_id, hit.second_leg.shift_id)
            for hit in res.relay_hits
        }
        # CGQ has an outbound leg but no inbound leg to HRB: no cross-hub pairing allowed.
        self.assertTrue(all(f_id.startswith("BJS-SYX") and s_id.startswith("SYX-HRB")
                            for f_id, s_id in paired_ids))
        self.assertFalse(any(f_id == "BJS-CGQ-X1" for f_id, _ in paired_ids))

    def test_connection_buffer_below_45_minutes_is_rejected(self) -> None:
        # Tight second leg departing only 30 minutes after L1 arrives (800 -> 830) must be rejected,
        # while the 60-minute pairing (800 -> 860) survives.
        tight = _shift("SYX-HRB-TIGHT", "SYX", "HRB", "SYX", 830, 1050, rate=305.0)
        relaxed = _shift("SYX-HRB-RELAXED", "SYX", "HRB", "SYX", 860, 1080, rate=305.0)
        self.ring.publish_with_cas(1, [self.direct_shift, self.leg_a1, tight, relaxed],
                                   self.policy.policy_digest(), "tight-buffer")
        self.pruner.register_tombstones(
            generation_id=2, shift_ids=["BJS-HRB-DIRECT"], corridor_code="G-BJS-HRB",
            reason="blizzard", alert_id="wx-2",
        )
        res = self.matcher.match_single(self.query)
        second_leg_ids = {hit.second_leg.shift_id for hit in res.relay_hits}
        self.assertIn("SYX-HRB-RELAXED", second_leg_ids)
        self.assertNotIn("SYX-HRB-TIGHT", second_leg_ids)

    def test_each_leg_must_hold_full_waybill_capacity(self) -> None:
        # Second leg lacks tons for the whole waybill: combination must be refused.
        weak_second = _shift("SYX-HRB-WEAK", "SYX", "HRB", "SYX", 900, 1150,
                             rem_tons=2.0, rem_cbm=30.0, rate=320.0)
        self.ring.publish_with_cas(1, [self.direct_shift, self.leg_a1, weak_second],
                                   self.policy.policy_digest(), "weak-cap")
        self.pruner.register_tombstones(
            generation_id=2, shift_ids=["BJS-HRB-DIRECT"], corridor_code="G-BJS-HRB",
            reason="blizzard", alert_id="wx-3",
        )
        heavy_query = RouteQuery(
            query_id="q-heavy-relay", origin_city="BJS", dest_city="HRB",
            cargo_tons=5.0, cargo_cbm=10.0, top_k=10,
        )
        res = self.matcher.match_single(heavy_query)
        self.assertEqual(res.relay_hits, [])
        self.assertEqual(res.relay_candidate_count, 0)
        self.assertEqual(
            res.relay_empty_reason,
            "no_relay_combination_meets_buffer_capacity_or_window",
        )

    def test_halted_leg_never_enters_relay_combination(self) -> None:
        # The only second leg is HALTED: it never enters the live catalog, so no hub chain forms.
        halted_second = _shift("SYX-HRB-HALTED", "SYX", "HRB", "SYX", 900, 1150,
                               rate=320.0, status="HALTED")
        self.ring.publish_with_cas(
            1, [self.direct_shift, self.leg_a1, halted_second],
            self.policy.policy_digest(), "halted-leg",
        )
        self.pruner.register_tombstones(
            generation_id=2, shift_ids=["BJS-HRB-DIRECT"], corridor_code="G-BJS-HRB",
            reason="blizzard", alert_id="wx-4",
        )
        res = self.matcher.match_single(self.query)
        self.assertEqual(res.relay_hits, [])
        self.assertEqual(res.relay_empty_reason, "relay_unserved_no_hub_chain")

        # With a live but capacity-insufficient second leg, both chain vertices exist yet every
        # combination is rejected: a distinct reason code must surface instead of an empty order.
        weak_second = _shift("SYX-HRB-WEAK2", "SYX", "HRB", "SYX", 900, 1150,
                             rem_tons=1.0, rem_cbm=5.0, rate=320.0, status="ACTIVE")
        self.ring.publish_with_cas(
            2, [self.direct_shift, self.leg_a1, weak_second],
            self.policy.policy_digest(), "weak-second",
        )
        self.pruner.register_tombstones(
            generation_id=3, shift_ids=["BJS-HRB-DIRECT"], corridor_code="G-BJS-HRB",
            reason="blizzard", alert_id="wx-4b",
        )
        res_rejected = self.matcher.match_single(self.query)
        self.assertEqual(res_rejected.relay_hits, [])
        self.assertEqual(
            res_rejected.relay_empty_reason,
            "no_relay_combination_meets_buffer_capacity_or_window",
        )

    def test_ranking_not_distorted_by_remaining_capacity_slack(self) -> None:
        # Same schedule/rate/on-time; only remaining capacity differs. Ranking must be identical.
        roomy = _shift("BJS-SYX-ROOMY", "BJS", "SYX", "SYX", 500, 800,
                       rem_tons=22.0, rem_cbm=70.0, rate=300.0, on_time=0.96)
        tight_cap = _shift("BJS-SYX-TIGHTCAP", "BJS", "SYX", "SYX", 500, 800,
                           rem_tons=4.5, rem_cbm=13.0, rate=300.0, on_time=0.96)
        second = _shift("SYX-HRB-SHARED", "SYX", "HRB", "SYX", 900, 1150,
                        rem_tons=20.0, rem_cbm=60.0, rate=340.0, on_time=0.97)
        self.ring.publish_with_cas(
            1, [self.direct_shift, roomy, tight_cap, second],
            self.policy.policy_digest(), "cap-slack",
        )
        self.pruner.register_tombstones(
            generation_id=2, shift_ids=["BJS-HRB-DIRECT"], corridor_code="G-BJS-HRB",
            reason="blizzard", alert_id="wx-5",
        )
        res = self.matcher.match_single(self.query)
        # Both combos survive the hard capacity filter and score equally (capacity-free ranking);
        # the deterministic shift_id tie-break decides order.
        first_leg_ids = [hit.first_leg.shift_id for hit in res.relay_hits]
        self.assertEqual(sorted(first_leg_ids), ["BJS-SYX-ROOMY", "BJS-SYX-TIGHTCAP"])
        fused = {hit.first_leg.shift_id: hit.fused_score for hit in res.relay_hits}
        self.assertEqual(fused["BJS-SYX-ROOMY"], fused["BJS-SYX-TIGHTCAP"])
        probs = [hit.calibrated_prob for hit in res.relay_hits]
        self.assertAlmostEqual(sum(probs), 1.0, places=5)

    def test_single_and_batch_relay_results_are_invariant(self) -> None:
        self._halt_direct()
        other_query = RouteQuery(
            query_id="q-other", origin_city="URC", dest_city="HAK",
            cargo_tons=1.0, cargo_cbm=2.0,
        )
        single = self.matcher.match_single(self.query)
        batch = self.matcher.match_batch([other_query, self.query])
        self.assertEqual(single.to_dict(), batch.results[1].to_dict())

    def test_extreme_logit_bias_keeps_relay_probabilities_stable(self) -> None:
        # TRAP-31 must hold on the relay fallback path too: huge bias never overflows softmax.
        self._halt_direct()
        extreme_query = RouteQuery(
            query_id="q-relay-extreme",
            origin_city="BJS",
            dest_city="HRB",
            cargo_tons=4.0,
            cargo_cbm=12.0,
            earliest_depart_min=400,
            latest_arrive_min=1400,
            top_k=10,
            score_logit_bias=920.0,
        )
        res = self.matcher.match_single(extreme_query)
        self.assertGreaterEqual(len(res.relay_hits), 2)
        probs = [hit.calibrated_prob for hit in res.relay_hits]
        self.assertTrue(all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=5)
        self.assertTrue(all(math.isfinite(hit.fused_score) for hit in res.relay_hits))

    def test_unserved_pair_reports_relay_unserved_reason(self) -> None:
        res = self.matcher.match_single(
            RouteQuery(query_id="q-nowhere", origin_city="URC", dest_city="HAK",
                       cargo_tons=1.0, cargo_cbm=2.0)
        )
        self.assertEqual(res.hits, [])
        self.assertEqual(res.relay_hits, [])
        self.assertEqual(res.relay_empty_reason, "relay_unserved_no_hub_chain")

    def test_tombstoned_relay_leg_is_excluded_from_combinations(self) -> None:
        # Publish a second relay chain through CGQ, then tombstone its second leg;
        # zero-ghost guarantee must keep that leg out of every relay combination.
        cgq_first = _shift("BJS-CGQ-R1", "BJS", "CGQ", "CGQ", 480, 780, rate=295.0)
        cgq_second = _shift("CGQ-HRB-R2", "CGQ", "HRB", "CGQ", 840, 1100, rate=335.0)
        self.ring.publish_with_cas(
            1,
            [self.direct_shift, self.leg_a1, self.leg_b1, cgq_first, cgq_second],
            self.policy.policy_digest(),
            "dual-hub",
        )
        self.pruner.register_tombstones(
            generation_id=2,
            shift_ids=["BJS-HRB-DIRECT", "CGQ-HRB-R2"],
            corridor_code="G1-JINGHA",
            reason="blizzard closure",
            alert_id="wx-tomb-relay",
        )
        res = self.matcher.match_single(self.query)
        all_leg_ids = {
            leg.shift_id
            for combo in res.relay_hits
            for leg in (combo.first_leg, combo.second_leg)
        }
        self.assertNotIn("CGQ-HRB-R2", all_leg_ids)
        self.assertNotIn("BJS-HRB-DIRECT", all_leg_ids)
        # The SYX chain still serves the waybill.
        self.assertIn("BJS-SYX-L1", all_leg_ids)
        self.assertTrue(all(combo.hub_city != "CGQ" for combo in res.relay_hits))


if __name__ == "__main__":
    unittest.main()
