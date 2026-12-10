"""Target-centered individuals and moving-range statistics."""
from collections import deque
from dataclasses import dataclass
from math import isfinite, sqrt
from statistics import mean, stdev

BASELINE_SIZE = 30
RULE_NAMES = (
    "Beyond 3σ", "Nine on one side", "Six rising or falling",
    "Fourteen alternating", "Two of three beyond 2σ",
    "Four of five beyond 1σ", "Fifteen within 1σ", "Eight beyond 1σ",
)


def nelson_rules(values, target, sigma):
    """Return the rules triggered by windows ending at the latest X point."""
    if not values or sigma <= 0:
        return ()
    values = list(values)
    zones = [(value - target) / sigma for value in values]
    differences = [b - a for a, b in zip(values, values[1:])]
    trend = differences[-5:]
    alternating = differences[-13:]
    checks = (
        abs(zones[-1]) > 3,
        len(zones) >= 9 and (
            all(z > 0 for z in zones[-9:]) or all(z < 0 for z in zones[-9:])
        ),
        len(trend) == 5 and (all(d > 0 for d in trend) or all(d < 0 for d in trend)),
        len(alternating) == 13 and all(a * b < 0 for a, b in zip(alternating, alternating[1:])),
        len(zones) >= 3 and any(sum(side * z > 2 for z in zones[-3:]) >= 2 for side in (-1, 1)),
        len(zones) >= 5 and any(sum(side * z > 1 for z in zones[-5:]) >= 4 for side in (-1, 1)),
        len(zones) >= 15 and all(abs(z) < 1 for z in zones[-15:]),
        len(zones) >= 8 and all(abs(z) > 1 for z in zones[-8:])
        and min(zones[-8:]) < 0 < max(zones[-8:]),
    )
    return tuple(number for number, triggered in enumerate(checks, 1) if triggered)


@dataclass(frozen=True)
class Limits:
    target: float
    mean_range: float
    sample_sd: float
    target_rms: float

    @property
    def sigma(self):
        return self.mean_range / 1.128

    @property
    def lower(self):
        return self.target - 3 * self.sigma

    @property
    def upper(self):
        return self.target + 3 * self.sigma

    @property
    def range_upper(self):
        return 3.267 * self.mean_range


class SPC:
    """Freeze the reference after 30 valid samples at one setpoint."""

    def __init__(self):
        self.reset()

    def reset(self, target=None):
        self.target = target
        self.baseline = []
        self.baseline_ranges = []
        self.limits = None
        self.previous = None
        self.monitoring = deque(maxlen=15)

    def record(self, value, target):
        if target != self.target:
            self.reset(target)
        if not isfinite(value):
            self.previous = None
            self.monitoring.clear()
            return None, (), False

        moving_range = None if self.previous is None else abs(value - self.previous)
        self.previous = value
        if self.limits is None:
            self.baseline.append(value)
            if moving_range is not None:
                self.baseline_ranges.append(moving_range)
            if len(self.baseline) == BASELINE_SIZE:
                self.limits = Limits(
                    target,
                    mean(self.baseline_ranges) if self.baseline_ranges else 0,
                    stdev(self.baseline),
                    sqrt(mean((point - target) ** 2 for point in self.baseline)),
                )
            return moving_range, (), False

        self.monitoring.append(value)
        rules = nelson_rules(self.monitoring, target, self.limits.sigma)
        high_range = (
            self.limits.sigma > 0 and moving_range is not None
            and moving_range > self.limits.range_upper
        )
        return moving_range, rules, high_range
