"""Format byte counts and durations for humans."""

UNITS_BYTES = ("B", "KiB", "MiB", "GiB", "TiB")


def format_bytes(count, precision=1):
  """Render a byte count with an appropriate binary unit."""
  size = float(count)
  for unit in UNITS_BYTES:
    if abs(size) < 1024.0 or unit == UNITS_BYTES[-1]:
      return f"{size:.{precision}f} {unit}"
    size /= 1024.0


def format_duration(seconds, precision=2):
  """Render seconds using the smallest sensible unit."""
  value = float(seconds)
  for unit, factor in (("ms", 1e3), ("s", 1.0)):
    if unit == "ms" and value < 1.0:
      return f"{value * factor:.{precision}f} {unit}"
  return f"{value:.{precision}f} s"


def clamp(value, low, high):
  """Constrain a number to the inclusive [low, high] range."""
  return max(low, min(high, value))
