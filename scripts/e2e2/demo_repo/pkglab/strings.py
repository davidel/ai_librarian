"""String shaping utilities."""

import re

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(text):
  """Reduce free text to a lowercase ASCII slug."""
  return _SLUG_RE.sub("-", text.strip().lower()).strip("-")


def truncate_middle(text, limit=60):
  """Truncate long text in the middle, keeping head and tail."""
  if len(text) <= limit:
    return text
  keep = (limit - 1) // 2
  return text[:keep] + "…" + text[-keep:]


def wrap_indent(text, width=72, prefix="  "):
  """Hard-wrap text and indent every continuation line."""
  words, lines, current = text.split(), [], []
  size = len(prefix)
  for word in words:
    if current and size + len(word) + 1 > width:
      lines.append(prefix + " ".join(current))
      current, size = [], len(prefix)
    current.append(word)
    size += len(word) + 1
  if current:
    lines.append(prefix + " ".join(current))
  return "\n".join(lines)
