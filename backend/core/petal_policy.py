"""Conservative, device-local decisions for the experimental petal assistant.

This module has no GPS, network, or device side effects. A decision is only a
proposal: callers must obtain a fresh screen and verify a completed switch.
"""

from dataclasses import dataclass
import math


def _finite(value):
    try:
        return math.isfinite(value)
    except (TypeError, ValueError):
        return False


@dataclass(frozen=True)
class PetalReading:
    device: str
    observed_at: float
    flower: str
    remaining: int
    planting: bool
    confidence: float
    screen_valid: bool = True


@dataclass(frozen=True)
class PetalRule:
    flower: str
    reserve: int = 0


@dataclass(frozen=True)
class SwitchProposal:
    source: str
    target: str
    reason: str


class PetalPolicy:
    """Fresh evidence, explicit whitelist, bounded failure, and no blind retries."""

    def __init__(self, device: str, rules: list[PetalRule], *, threshold=6,
                 max_age=10.0, min_confidence=0.9, stable_samples=2,
                 cooldown=30.0):
        if not device or not rules or len({r.flower for r in rules}) != len(rules):
            raise ValueError("A device and unique flower whitelist are required")
        if any(not r.flower or type(r.reserve) is not int or r.reserve < 0 for r in rules):
            raise ValueError("Reserves must be nonnegative integers")
        if (type(threshold) is not int or threshold < 0
                or not _finite(max_age) or max_age <= 0
                or not 0 < min_confidence <= 1
                or type(stable_samples) is not int or stable_samples < 2
                or not _finite(cooldown) or cooldown < 0):
            raise ValueError("Invalid policy limits")
        self.device = device.casefold()
        self.rules = tuple(rules)
        self.threshold = threshold
        self.max_age = max_age
        self.min_confidence = min_confidence
        self.stable_samples = stable_samples
        self.cooldown = cooldown
        self.failures = 0
        self.enabled = True
        self.pending: SwitchProposal | None = None
        self._dispatched_at: float | None = None
        self.last_switch = -math.inf
        self.last_sample = -math.inf
        self.reason = "waiting_for_screen"
        self._candidate = None
        self._samples = 0
        self._last_stock = None
        self._jump_value = None
        self._jump_samples = 0

    def stop(self):
        self.enabled = False
        self.pending = None
        self._dispatched_at = None
        self._reset("stopped")

    def _reset(self, reason):
        self.reason = reason
        self._candidate = None
        self._samples = 0
        if reason in ("screen_unverified", "planting_not_confirmed", "stopped", "current_flower_not_allowed"):
            self._last_stock = None
            self._jump_value = None
            self._jump_samples = 0

    def _valid(self, reading: PetalReading, now: float):
        return (isinstance(reading.device, str)
                and reading.device.casefold() == self.device
                and _finite(reading.observed_at)
                and 0 <= now - reading.observed_at <= self.max_age
                and reading.screen_valid is True
                and _finite(reading.confidence)
                and self.min_confidence <= reading.confidence <= 1
                and type(reading.remaining) is int and reading.remaining >= 0)

    def observe(self, current: PetalReading, inventory: list[PetalReading],
                now: float) -> SwitchProposal | None:
        if not self.enabled or self.pending is not None:
            return None
        if not _finite(now) or not self._valid(current, now):
            self._reset("screen_unverified")
            return None
        if current.observed_at <= self.last_sample:
            self._reset("duplicate_or_old_frame")
            return None
        self.last_sample = current.observed_at
        if current.planting is not True:
            self._reset("planting_not_confirmed")
            return None
        rule = next((r for r in self.rules if r.flower == current.flower), None)
        if rule is None:
            self._reset("current_flower_not_allowed")
            return None
        previous = self._last_stock
        # Ordinary full-squad usage is slow compared with a one-frame 12->2
        # OCR truncation. Allow generous elapsed-time consumption, but require
        # three consistent fresh low reads after an implausible sudden drop,
        # followed by the usual stable proposal (never a single-frame bypass).
        if previous is not None and previous.flower == current.flower:
            elapsed = max(0, current.observed_at - previous.observed_at)
            plausible_drop = max(2, math.ceil(elapsed * .25) + 1)
            suspicious = (current.remaining <= rule.reserve + self.threshold
                          and previous.remaining - current.remaining > plausible_drop)
        else:
            suspicious = False
        if suspicious:
            value = (current.flower, current.remaining)
            self._jump_samples = self._jump_samples + 1 if self._jump_value == value else 1
            self._jump_value = value
            if self._jump_samples < 3:
                self._reset("low_stock_transition_unverified")
                return None
        self._last_stock = current
        self._jump_value = None
        self._jump_samples = 0
        if current.remaining > rule.reserve + self.threshold:
            self._reset("planting")
            return None
        if now - self.last_switch < self.cooldown:
            self._reset("switch_cooldown")
            return None
        # Duplicate labels can be an OCR/selection ambiguity; never pick one.
        available = {}
        for item in inventory:
            if item.flower in available:
                self._reset("ambiguous_inventory")
                return None
            available[item.flower] = item
        # Continue after the current flower, then wrap once. Starting at index
        # zero on every switch would alternate white/yellow and starve red/blue.
        index = self.rules.index(rule)
        ordered = self.rules[index + 1:] + self.rules[:index]
        target = next((r for r in ordered
                       if r.flower != current.flower and r.flower in available
                       and self._valid(available[r.flower], now)
                       and available[r.flower].planting is True
                       and available[r.flower].remaining > r.reserve + self.threshold), None)
        if target is None:
            self._reset("no_allowed_stock")
            return None
        target_reading = available[target.flower]
        candidate = (current.flower, current.remaining,
                     target.flower, target_reading.remaining)
        self._samples = self._samples + 1 if self._candidate == candidate else 1
        self._candidate = candidate
        self.reason = "confirming_low_petals"
        if self._samples < self.stable_samples:
            return None
        self.pending = SwitchProposal(current.flower, target.flower, "low_petals")
        self.reason = "awaiting_switch_verification"
        return self.pending

    def mark_dispatched(self, ack_time: float) -> bool:
        """Record the one successful dispatch acknowledgement for the proposal."""
        if (not self.enabled or self.pending is None
                or self._dispatched_at is not None
                or not _finite(ack_time)
                or ack_time <= self.last_sample):
            return False
        self._dispatched_at = ack_time
        self.reason = "awaiting_switch_verification"
        return True

    def reject_before_dispatch(self) -> bool:
        """Cancel a positively rejected intent, never an acknowledged action."""
        if self.pending is None or self._dispatched_at is not None:
            return False
        self.pending = None
        self._reset("screen_unverified")
        return True

    def verify(self, reading: PetalReading, now: float) -> bool:
        if not self.enabled or self.pending is None or self._dispatched_at is None:
            return False
        dispatched_at = self._dispatched_at
        target_rule = next(r for r in self.rules if r.flower == self.pending.target)
        if (_finite(now) and _finite(dispatched_at)
                and self.last_sample < dispatched_at <= now
                and self._valid(reading, now) and reading.observed_at > dispatched_at
                and reading.flower == self.pending.target and reading.planting is True
                and reading.remaining > target_rule.reserve):
            self.pending = None
            self._dispatched_at = None
            self.failures = 0
            self.last_switch = now
            self._reset("switch_verified")
            return True
        return False

    def switch_failed(self):
        """Call once after a bounded verification window, never for every frame."""
        if self.pending is None:
            return
        self.pending = None
        self._dispatched_at = None
        self.failures += 1
        # An uncertain tap must not be replayed. Manual re-arm requires a new
        # policy instance and freshly verified screen, even on the first miss.
        self.enabled = False
        self._reset("needs_attention")
