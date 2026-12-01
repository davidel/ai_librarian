"""Descriptive statistics over numeric sequences."""

import math


def mean(values):
  """Arithmetic mean of a non-empty sequence."""
  if not values:
    raise ValueError("mean requires at least one value")
  return sum(values) / len(values)


def stddev(values, sample=True):
  """Standard deviation (sample by default, population otherwise)."""
  if len(values) < 2:
    raise ValueError("stddev requires at least two values")
  center = mean(values)
  squared = sum((v - center) ** 2 for v in values)
  divisor = len(values) - 1 if sample else len(values)
  return math.sqrt(squared / divisor)


def percentile(values, pct):
  """Linear-interpolated percentile, pct in [0, 100]."""
  if not 0 <= pct <= 100:
    raise ValueError("pct must be within [0, 100]")
  ordered = sorted(values)
  if not ordered:
    raise ValueError("percentile requires at least one value")
  rank = (len(ordered) - 1) * pct / 100
  lower = math.floor(rank)
  upper = math.ceil(rank)
  if lower == upper:
    return ordered[lower]
  return ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)
