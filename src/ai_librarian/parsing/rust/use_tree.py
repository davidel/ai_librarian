"""Use-tree flattening: `use` declarations → import roots (design D3).

A Rust ``use`` declaration is a tree: ``use a::b::{c, d as e};`` binds
two names from one spelling. The import gate reasons in flat roots,
so every leaf of the tree becomes its own root and aliases are
recorded under their local (post-``as``) name — that is the name call
sites actually reference (design D3). Pure tree-sitter node walking
over one ``use_declaration``; the adapter supplies node/text access.
"""

#: Node types that contribute one path segment (or a leaf binding).
#: The bare ``self`` node (``use y::z::{self}``) is a leaf that binds
#: the parent path — handled in the leaf branch below.
_LEAF_TYPES = ("identifier", "self")
_ALIAS_TYPES = ("use_as_clause",)


def flatten_use_tree(node, source, prefix=()):
  """Yield ``(root, alias)`` pairs for one use-tree ``argument`` node.

  ``prefix`` carries segments accumulated from enclosing scoped lists.
  Each yielded ``root`` is the full ``::``-joined path of one leaf;
  ``alias`` is the local binding name when the leaf is renamed
  (``d as e`` → alias ``e``), else ``None``. ``self`` leaves collapse
  to their parent path (``use y::z::{self}`` → ``y::z``); a nested
  ``self::`` prefix folds into the accumulated segments.
  Wildcards (``use x::*``) yield the single root ``x`` — the wildcard
  binds unknown names, so the most specific indexable root is the
  wildcarded module itself.
  """
  kind = node.type
  text = _text(node, source).strip()
  if kind == "use_wildcard":
    base = text[:-2].strip() if text.endswith("*") else text
    base = base.rstrip(":").strip()
    if base:
      yield ("::".join((*prefix, base)).strip(":"), None)
    return
  if kind in _LEAF_TYPES:
    if not text:
      return
    if text == "self":
      # ``use y::z::{self}`` binds the parent path itself (design D3).
      parent = "::".join(prefix).strip(":")
      if parent:
        yield (parent, None)
      return
    yield ("::".join((*prefix, text)).strip(":"), None)
    return
  if kind in _ALIAS_TYPES:
    # The 0.24 grammar gives use_as_clause no named fields; position 0
    # is the original name (or bound path at top level) and position 1
    # the rename after ``as``.
    children = node.named_children
    original_text = _text(children[0], source).strip() if children else ""
    rename = children[1] if len(children) > 1 else None
    if original_text == "self":
      # ``use y::z::{self as zed}`` binds the parent module itself.
      if rename is not None:
        yield ("::".join(prefix).strip(":"), _text(rename, source).strip())
      return
    alias = _text(rename, source).strip() if rename else None
    if original_text:
      yield ("::".join((*prefix, original_text)).strip(":"), alias)
    return
  if kind == "scoped_use_list":
    # ``<path>::{ ... }``: the scope extends the prefix, the use list
    # carries the leaves.
    scope = node.child_by_field_name("path")
    local_prefix = _extend_prefix(prefix, scope, source)
    listed = node.child_by_field_name("list")
    if listed is not None:
      for child in listed.named_children:
        yield from flatten_use_tree(child, source, local_prefix)
    return
  if kind in ("scoped_identifier", "scoped_type_identifier"):
    # ``<path>::<name>``: the whole spelling is one leaf. Recursing
    # into children would double-count the scope (it is part of the
    # leaf's path, not a parent segment).
    yield (_text(node, source).strip(), None)
    return
  if kind == "use_list":
    for child in node.named_children:
      yield from flatten_use_tree(child, source, prefix)
    return
  # Unknown shape: fall back to the verbatim path text so nothing is
  # silently dropped from the import set.
  cleaned = text.strip().rstrip(";")
  if cleaned and cleaned not in ("self",):
    yield (cleaned.strip(":"), None)


def split_crate_relative(path):
  """Split one flattened root into ``(kind, body)``.

  ``kind`` is ``"crate"`` (root spelled ``crate::...``), ``"super"``
  (``super::...`` — body keeps the whole original path for the caller
  to resolve against its own module), ``"self"`` (``self::...``), or
  ``"bare"`` (a plain path: external crate or crate-root-local item).
  """
  segments = _split_path(path)
  if not segments:
    return ("bare", path)
  head = segments[0]
  if head == "crate":
    return ("crate", "::".join(segments[1:]))
  if head == "super":
    return ("super", "::".join(segments[1:]))
  if head == "self":
    return ("self", "::".join(segments[1:]))
  return ("bare", "::".join(segments))


def _extend_prefix(prefix, scope_node, source):
  """Prefix extended by a scope node's path segments (``self`` folds)."""
  if scope_node is None:
    return prefix
  scope_text = _text(scope_node, source).strip()
  if scope_text == "self":
    return prefix
  segments = []
  for segment in _split_path(scope_text):
    segments.append(segment)
  return (*prefix, *segments)


def _split_path(text):
  """Split a ``::``-joined path into non-empty segments."""
  return [segment for segment in text.split("::") if segment]


def _text(node, source):
  """Node text as decoded str (empty for ``None`` nodes)."""
  if node is None:
    return ""
  return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")
