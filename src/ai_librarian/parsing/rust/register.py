"""Rust's single registration point: adapter + language profile.

Imported by ``parsing.language_registry.ensure_registered``; importing
it runs both decorators and binds Rust's plugin state process-wide.

Rust gets its own lane and classification (design D1): the crate is
Rust's unit of name resolution, and Cargo dependency names — not a
shared ecosystem registry — decide what is external. The curated
known-module allowlist therefore covers toolchain-adjacent crates a
snapshot can still answer questions about without a crates.io fetch;
everything else classifies UNLISTED and reaches the websearch lane.

Adapter registration comes last so the profile (pure data, no parser
imports) binds first; the adapter import pulls in tree-sitter lazily
via its own module.
"""

from ai_librarian.parsing.language_registry import (
    ModuleClassification,
    register_adapter,
    register_profile,
)

#: Toolchain-adjacent crates curated as KNOWN without a websearch hop.
#: ``std``/``core``/``alloc``/``proc_macro``/``test`` are BUILTIN_ROOTS
#: (toolchain guarantees); this table adds the common no-default-feature
#: or rename-adjacent spellings reviewers hit in practice.
_RUST_KNOWN_CRATES = frozenset((
    "anyhow",
    "clap",
    "futures",
    "libc",
    "log",
    "serde",
    "serde_json",
    "thiserror",
    "tokio",
    "tracing",
))


@register_profile
class RustProfile:
  """Rust: Cargo-ecosystem classification under the ``rust`` tag."""

  language = "rust"
  #: Manifest kinds the auto-indexer recognizes for package discovery.
  MANIFEST_KINDS = ("cargo_toml",)

  @classmethod
  def classify_module(cls, module_root):
    """Gate verdict for one use root's first segment.

    ``crate::``/``super::``/``self::`` never reach here (they are
    lane-internal by construction); toolchain crates classify KNOWN
    through the adapter's BUILTIN_ROOTS before this hook runs.
    """
    del cls
    if module_root.startswith("rust:"):
      module_root = module_root[len("rust:"):]
    return (ModuleClassification.KNOWN
            if module_root in _RUST_KNOWN_CRATES else ModuleClassification.UNLISTED)

  @classmethod
  def known_modules(cls):
    return _RUST_KNOWN_CRATES


# Adapter registration comes last (see module docstring).
from ai_librarian.parsing.rust.rust_adapter import RustAdapter  # noqa: E402

register_adapter(RustAdapter)
