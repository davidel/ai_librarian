"""Named color helpers shared by the reporting renderers."""

NAMED = {
    "red": "#ff0000",
    "green": "#00ff00",
    "blue": "#0000ff",
    "gray": "#808080",
}

DEFAULT = "gray"


def to_hex(name):
  """Map a color name to its hex form; unknown names fall back to DEFAULT."""
  return NAMED.get(str(name).lower(), NAMED[DEFAULT])


def palette():
  """Return the supported color names in definition order."""
  return tuple(NAMED)
