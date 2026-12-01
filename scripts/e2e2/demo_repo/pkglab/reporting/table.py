"""Render sequences of rows as aligned plain-text tables."""


def format_table(rows, headers=None):
  """Render rows (dicts or tuples) as an aligned text table."""
  if not rows:
    return "(no rows)"
  first = rows[0]
  if isinstance(first, dict):
    headers = headers or list(first)
    cells = [[str(row.get(h, "")) for h in headers] for row in rows]
  else:
    headers = headers or [f"col{i}" for i in range(len(first))]
    cells = [[str(cell) for cell in row] for row in rows]
  widths = [
      max(len(headers[i]), *(len(row[i]) for row in cells))
      for i in range(len(headers))
  ]
  head = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
  rule = "-" * len(head)
  body = [
      "  ".join(row[i].ljust(widths[i]) for i in range(len(row)))
      for row in cells
  ]
  return "\n".join([head, rule, *body])


def csv_escape(value):
  """Quote a single CSV field when it contains comma or quote."""
  text = str(value)
  if any(ch in text for ch in ',"\n'):
    return '"' + text.replace('"', '""') + '"'
  return text
