import math
import unittest
from core.petal_policy import PetalPolicy, PetalReading, PetalRule


class PetalPolicyTests(unittest.TestCase):
    def test_sudden_twelve_to_two_does_not_switch_after_two_reads(self):
        policy=PetalPolicy('target_device',[PetalRule('white'),PetalRule('yellow')],threshold=5)
        def sample(n,at):
            return policy.observe(self.reading(remaining=n,when=at),
                                  [self.reading('yellow',88,at)],at)
        self.assertIsNone(sample(12,100))
        self.assertIsNone(sample(2,101))
        self.assertIsNone(sample(2,102))
        self.assertEqual(policy.reason,'low_stock_transition_unverified')
        self.assertIsNone(sample(2,103))
        self.assertEqual(sample(2,104).target,'yellow')

    def test_normal_approach_to_threshold_keeps_two_frame_latency(self):
        policy=PetalPolicy('target_device',[PetalRule('white'),PetalRule('yellow')],threshold=5)
        for n,at in ((12,100),(7,110),(5,120)):
            self.assertIsNone(policy.observe(self.reading(remaining=n,when=at),
                                            [self.reading('yellow',88,at)],at))
        self.assertEqual(policy.observe(self.reading(remaining=5,when=121),
                                       [self.reading('yellow',88,121)],121).target,'yellow')

    def setUp(self):
        self.policy = PetalPolicy("target_device", [PetalRule("white", 10), PetalRule("yellow", 20)])

    def reading(self, flower="white", remaining=15, when=100, **kwargs):
        values = dict(device="target_device", observed_at=when, flower=flower,
                      remaining=remaining, planting=True, confidence=1)
        values.update(kwargs)
        return PetalReading(**values)

    def observe(self, when=100, **kwargs):
        current = self.reading(when=when, **kwargs)
        inventory = [self.reading("yellow", 89, when)]
        return self.policy.observe(current, inventory, when)

    def propose(self):
        self.assertIsNone(self.observe(100))
        return self.observe(102)

    def test_two_fresh_observations_required(self):
        self.assertEqual(self.propose().target, "yellow")
        self.assertIsNone(self.observe(104))  # one switch at a time

    def test_source_and_target_counts_must_be_stable(self):
        self.assertIsNone(self.observe(100, remaining=15))
        self.assertIsNone(self.observe(102, remaining=14))
        self.assertEqual(self.observe(104, remaining=14).target, "yellow")

        self.setUp()
        self.assertIsNone(self.observe(100))
        inventory = [self.reading("yellow", 88, 102)]
        self.assertIsNone(self.policy.observe(self.reading(when=102), inventory, 102))
        inventory = [self.reading("yellow", 88, 104)]
        self.assertEqual(self.policy.observe(self.reading(when=104), inventory, 104).target,
                         "yellow")

    def test_duplicate_frame_cannot_supply_stability(self):
        self.assertIsNone(self.observe())
        self.assertIsNone(self.observe())
        self.assertEqual(self.policy.reason, "duplicate_or_old_frame")

    def test_wrong_device_stale_low_confidence_or_hidden_cannot_trigger(self):
        for changes in (dict(device="sab"), dict(confidence=.5),
                        dict(confidence=math.nan), dict(screen_valid=False),
                        dict(planting=False), dict(remaining=True), dict(remaining=-1)):
            self.setUp()
            self.observe(100)
            self.assertIsNone(self.observe(102, **changes))
        self.assertIsNone(self.policy.observe(self.reading(when=90), [], 102))

    def test_inventory_reserve_and_rare_flowers_protected(self):
        for when in (100, 102):
            result = self.policy.observe(self.reading(when=when),
                [self.reading("yellow", 26, when), self.reading("rare", 999, when)], when)
            self.assertIsNone(result)
        self.assertEqual(self.policy.reason, "no_allowed_stock")

    def test_abundant_current_petals_do_not_switch(self):
        self.observe(100, remaining=84)
        self.assertIsNone(self.observe(102, remaining=84))
        self.assertEqual(self.policy.reason, "planting")

    def test_inconsistent_reading_resets_stability(self):
        self.observe(100)
        self.observe(102, remaining=84)
        self.assertIsNone(self.observe(104))

    def test_duplicate_inventory_rejected(self):
        self.assertIsNone(self.policy.observe(self.reading(),
            [self.reading("yellow", 89), self.reading("yellow", 8)], 100))
        self.assertEqual(self.policy.reason, "ambiguous_inventory")

    def test_inventory_requires_global_planting_evidence(self):
        for planting in (False, None, "unknown"):
            self.setUp()
            inventory = [self.reading("yellow", 89, planting=planting)]
            self.assertIsNone(self.policy.observe(self.reading(when=100), inventory, 100))
            self.assertIsNone(self.policy.observe(self.reading(when=102), inventory, 102))
            self.assertEqual(self.policy.reason, "no_allowed_stock")

    def test_tap_is_not_success_without_fresh_target_and_planting(self):
        self.propose()
        self.assertFalse(self.policy.verify(self.reading("yellow", 80, 104), 104))
        self.assertTrue(self.policy.mark_dispatched(103))
        self.assertFalse(self.policy.verify(self.reading("yellow", 80, 102), 103))
        self.assertFalse(self.policy.verify(self.reading("white", 10, 104), 104))
        self.assertFalse(self.policy.verify(self.reading("yellow", 80, 104, planting=False), 104))
        self.assertTrue(self.policy.verify(self.reading("yellow", 80, 104), 104))
        self.assertEqual(self.policy.reason, "switch_verified")

    def test_mark_dispatched_requires_pending_once_and_after_samples(self):
        for ack_time in (-math.inf, math.nan, 101):
            self.assertFalse(self.policy.mark_dispatched(ack_time))
        self.propose()
        self.assertFalse(self.policy.mark_dispatched(101))
        self.assertTrue(self.policy.mark_dispatched(103))
        self.assertFalse(self.policy.mark_dispatched(104))

    def test_uncertain_switch_needs_attention_no_automatic_replay(self):
        self.propose()
        self.assertTrue(self.policy.mark_dispatched(103))
        self.policy.switch_failed()
        self.assertIsNone(self.observe(110))
        self.assertFalse(self.policy.enabled)
        self.policy.switch_failed()
        self.assertEqual(self.policy.failures, 1)

    def test_only_proven_pre_dispatch_rejection_can_clear_a_proposal(self):
        self.propose()
        self.assertTrue(self.policy.reject_before_dispatch())
        self.assertIsNone(self.policy.pending)
        self.assertTrue(self.policy.enabled)
        self.assertIsNone(self.observe(104))
        self.assertIsNotNone(self.observe(106))
        self.assertTrue(self.policy.mark_dispatched(107))
        self.assertFalse(self.policy.reject_before_dispatch())
        self.assertIsNotNone(self.policy.pending)
        self.assertTrue(self.policy.verify(self.reading('yellow', 80, 108), 108))

    def test_stop_discards_pending_verification(self):
        self.propose()
        self.policy.stop()
        self.assertFalse(self.policy.verify(self.reading("yellow", 80, 104), 104))
        self.assertIsNone(self.observe(106))

    def test_unverified_truthy_values_cannot_trigger_or_verify(self):
        for changes in (dict(planting="unknown"), dict(planting=1),
                        dict(screen_valid="false")):
            self.setUp()
            self.observe(100)
            self.assertIsNone(self.observe(102, **changes))
            self.setUp()
            self.propose()
            self.assertFalse(self.policy.verify(
                self.reading("yellow", 80, 104, **changes), 104))

    def test_invalid_timing_and_limits_fail_closed(self):
        for changes in (dict(max_age=math.nan), dict(max_age=math.inf),
                        dict(cooldown=math.nan), dict(cooldown=math.inf),
                        dict(max_age="invalid"), dict(stable_samples=2.5)):
            with self.assertRaises(ValueError):
                PetalPolicy("target_device", [PetalRule("white")], **changes)
        self.propose()
        for ack_time in (-math.inf, math.nan, 99, 102):
            self.assertFalse(self.policy.mark_dispatched(ack_time))
        self.assertTrue(self.policy.mark_dispatched(103))
        self.assertFalse(self.policy.verify(self.reading("yellow", 80, 104), 102))


if __name__ == "__main__":
    unittest.main()
