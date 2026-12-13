"""Leading-comment extraction and normalization.

A symbol's documentation often lives in the comment block *above* its
definition — Python ``#`` blocks, C++ ``//``/Doxygen blocks — which raw
source slicing never shows the summarizing LLM (the slice starts at the
definition). Each language adapter extracts that preceding block and
normalizes it here into prompt-ready plain text: comment markers
stripped, lines joined with ``"\\n"``, ``""`` when there is no adjacent
comment block.

Adjacency rule (shared by every backend): a comment block attaches only
when its last line sits immediately above the definition's first line,
and consecutive comment nodes must themselves be line-adjacent. A blank
line or any code line breaks the block — a file-header license banner
above the first symbol therefore attaches only if it runs directly into
the definition with no gap, which is the correct reading of "preceding
documentation".

This module is pure text handling: no tree-sitter or libclang types
cross its boundary (adapters pass raw comment strings plus line spans),
so both C++ backends share one normalization and one contiguity rule.
"""

# C++ block-comment openers, longest first so ``/**`` wins over ``/*``.
_BLOCK_OPENERS = ("/**", "/*!", "/*")
_BLOCK_CLOSER = "*/"


def normalize_python_comment(text):
  """One Python ``#`` comment node's text -> content lines.

  ``text`` is the verbatim comment node text (starting with ``#``).
  Returns the lines after stripping the leading ``#`` (and one optional
  following space), trailing whitespace removed. Interior text is kept
  verbatim — the summarizer reads it as prose.
  """
  lines = []
  for line in text.splitlines():
    stripped = line.lstrip()
    if stripped.startswith("#"):
      stripped = stripped[1:]
      if stripped.startswith(" "):
        stripped = stripped[1:]
    lines.append(stripped.rstrip())
  return lines


def normalize_cpp_comment(text):
  """One C++ comment node's text -> content lines.

  Handles ``//`` and ``///`` line comments and ``/* … */`` block
  comments (including ``/**``/``/*!`` Doxygen openers and ``*``
  continuation prefixes). Returns content lines with markers stripped;
  interior text (including indentation-relative structure) is preserved
  with trailing whitespace removed.
  """
  stripped_text = text.strip()
  if stripped_text.startswith("//"):
    body = stripped_text[2:]
    if body.startswith("/"):
      body = body[1:]
    return [body[1:] if body.startswith(" ") else body.lstrip()
           ] if body.strip() else [""]
  # Block comment: strip the opener (longest match first) and closer.
  body = stripped_text
  for opener in _BLOCK_OPENERS:
    if body.startswith(opener):
      body = body[len(opener):]
      break
  if body.endswith(_BLOCK_CLOSER):
    body = body[:-len(_BLOCK_CLOSER)]
  lines = []
  for line in body.splitlines():
    content = line.strip()
    if content.startswith("*"):
      content = content[1:]
      if content.startswith(" "):
        content = content[1:]
    lines.append(content.rstrip())
  # Drop framing blank lines introduced by the delimiters themselves
  # (``/*\n * text\n */`` yields empty first/last lines); interior
  # blanks are meaningful paragraph breaks and stay.
  while lines and not lines[0].strip():
    lines.pop(0)
  while lines and not lines[-1].strip():
    lines.pop()
  return lines


def join_leading_comments(comment_texts):
  """Join normalized comment-node line lists into one block string.

  ``comment_texts`` is a list of line lists (one per comment node, in
  source order). Lines join with ``"\\n"``; an all-empty result is
  ``""``.
  """
  lines = []
  for node_lines in comment_texts:
    lines.extend(node_lines)
  return "\n".join(lines).strip("\n")


def preceding_block(comments, definition_start_line):
  """Normalized text of the comment block preceding a definition.

  Args:
    comments: List of ``(start_line, end_line, lines)`` tuples (0-based,
      ``lines`` already normalized), in source order.
    definition_start_line: 0-based first line of the definition (or of
      its decorator/template wrapper when one exists).

  Returns:
    The joined block text, or ``""`` when the comment ending the block
    is not line-adjacent to the definition, or when consecutive
    comments have a gap. The whole run must be contiguous: walking up
    from the definition, each comment's end must be exactly one line
    above the next line down.
  """
  if not comments:
    return ""
  # Scan upwards from the definition. Comments at or below the
  # definition start (inside its body, or belonging to later symbols)
  # are skipped; the list is in source order, so the first comment
  # strictly above the definition is where adjacency checking begins:
  # its end must be exactly one line above the definition start, and
  # each comment above it exactly one line above the next.
  block = []
  expected_end = definition_start_line - 1
  for start_line, end_line, lines in reversed(comments):
    if end_line >= definition_start_line:
      continue
    if end_line != expected_end:
      break
    block.append(lines)
    if start_line == 0:
      break
    expected_end = start_line - 1
  if not block:
    return ""
  block.reverse()
  return join_leading_comments(block)
