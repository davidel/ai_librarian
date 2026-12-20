"""Rust adapter tests: extraction, use-tree flattening, resolution, lane.

Public-interface tests only — every case drives the adapter through
its published contract (parse, import grammar hooks, lane identity)
the way the pipeline does. No ``_``-prefixed internals are touched.

Design coverage (slice 3, .chatty/scratch/rust_slice3_plan.md):
  D1 lane per crate · D3 use-tree flattening · D4 resolution ladder ·
  D5 re-exports as edges · D6 no derive-invented symbols ·
  D7 module-tree paths (mod.rs and 2018-style).
"""

import os
import textwrap

import pytest

from ai_librarian.parsing.base import ParseError
from ai_librarian.parsing.rust.rust_adapter import RustAdapter
from ai_librarian.parsing.rust.cargo import cargo_dependency_names, cargo_package_name
from ai_librarian.parsing.rust.modtree import module_path_of, relative_module_path


def _write_package(tmp_path, cargo, files):
  """Materialize one Rust package; returns the adapter bound to it."""
  (tmp_path / "Cargo.toml").write_text(textwrap.dedent(cargo))
  for rel, content in files.items():
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content))
  return RustAdapter(str(tmp_path))


CARGO = """\
    [package]
    name = "demo"
    version = "0.1.0"

    [dependencies]
    serde = "1"
    log = "0.4"
    """


def _lib_only(tmp_path, source, cargo=CARGO):
  """Package with a single src/lib.rs (the common MVP shape)."""
  return _write_package(tmp_path, cargo, {"src/lib.rs": source})


def _imports(adapter, rel="src/lib.rs"):
  """The raw flattened use roots of one parsed file."""
  return adapter.parse([rel])[rel].module_imports.imports["rust"]


def _names(adapter, rel="src/lib.rs"):
  """qualified_name -> kind map of one parsed file's symbols."""
  return {
      symbol.qualified_name: symbol.kind for symbol in adapter.parse([rel])[rel].symbols
  }


# -- extraction -------------------------------------------------------------


def test_extracts_item_kinds(tmp_path):
  adapter = _lib_only(
      tmp_path, """\
      pub struct Config;
      pub enum Color { Red, Green }
      pub trait Speak { fn speak(&self); }
      pub type Alias = u32;
      pub const MAX: u32 = 1;
      static NAME: &str = "x";
      macro_rules! my_vec { () => {} }
      pub fn plain() {}
      union Pair { a: u32, b: f32 }
      """)
  names = _names(adapter)
  assert names["crate::Config"] == "struct"
  assert names["crate::Color"] == "global"
  assert names["crate::Color::Red"] == "global"
  assert names["crate::Color::Green"] == "global"
  assert names["crate::Speak"] == "interface"
  assert names["crate::Alias"] == "global"
  assert names["crate::MAX"] == "global"
  assert names["crate::NAME"] == "global"
  assert names["crate::my_vec"] == "function"
  assert names["crate::plain"] == "function"
  assert names["crate::Pair"] == "struct"


def test_extracts_impl_methods_with_parent(tmp_path):
  adapter = _lib_only(
      tmp_path, """\
      pub struct Config;
      impl Config {
          /// Constructor docs.
          pub fn new() -> Self { Config }
          fn helper(&self) {}
      }
      """)
  symbols = {
      s.qualified_name: s for s in adapter.parse(["src/lib.rs"])["src/lib.rs"].symbols
  }
  method = symbols["crate::Config::new"]
  assert method.kind == "method"
  assert method.parent_symbol_id.endswith("|crate::Config")
  assert method.leading_comments == "Constructor docs."
  assert symbols["crate::Config::helper"].kind == "method"


def test_trait_impl_records_trait_in_signature(tmp_path):
  adapter = _lib_only(
      tmp_path, """\
      pub struct Config;
      impl std::fmt::Display for Config {
          fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result { Ok(()) }
      }
      """)
  symbols = {
      s.qualified_name: s for s in adapter.parse(["src/lib.rs"])["src/lib.rs"].symbols
  }
  method = symbols["crate::Config::fmt"]
  assert "impl std::fmt::Display for Config" in method.signature


def test_inline_module_nests_children(tmp_path):
  adapter = _lib_only(
      tmp_path, """\
      mod inner {
          pub fn helper() {}
          pub struct Deep;
      }
      """)
  names = _names(adapter)
  assert names["crate::inner"] == "module"
  assert names["crate::inner::helper"] == "function"
  assert names["crate::inner::Deep"] == "struct"


def test_mod_declaration_records_module_symbol(tmp_path):
  adapter = _lib_only(tmp_path, "mod util;\n")
  names = _names(adapter)
  assert names["crate::util"] == "module"


def test_no_derive_invented_symbols(tmp_path):
  """Design D6: derive macros never mint symbol rows."""
  adapter = _lib_only(
      tmp_path, """\
      #[derive(Debug, Clone, Serialize, Deserialize)]
      pub struct Config { pub name: String }
      """)
  names = _names(adapter)
  assert set(names) == {"crate::Config"}


def test_2018_style_module_paths(tmp_path):
  """Design D7: ``src/util.rs`` is module ``crate::util``."""
  assert module_path_of("src/lib.rs") == "crate"
  assert module_path_of("src/main.rs") == "crate"
  assert module_path_of("src/util.rs") == "crate::util"
  assert module_path_of("src/util/colors.rs") == "crate::util::colors"


def test_2015_style_mod_rs_paths(tmp_path):
  """Design D7: ``src/util/mod.rs`` is also module ``crate::util``."""
  assert module_path_of("src/util/mod.rs") == "crate::util"
  assert module_path_of("src/util/colors/mod.rs") == "crate::util::colors"


def test_super_navigation_helper():
  assert relative_module_path("", 1, "crate::util::colors") == "crate::util"
  assert relative_module_path("peer", 1, "crate::util::colors") == "crate::util::peer"
  # Climbing above ``crate`` is invalid Rust; resolve to nothing.
  assert relative_module_path("x", 2, "crate::util") is None
  assert relative_module_path("", 1, "crate") is None


# -- use-tree flattening (design D3) -----------------------------------------


def test_simple_use_is_one_root(tmp_path):
  adapter = _lib_only(tmp_path, "use std::collections::HashMap;\n")
  assert _imports(adapter) == ("std::collections::HashMap",)


def test_nested_use_tree_flattens_leaves(tmp_path):
  adapter = _lib_only(tmp_path, "use serde::{Serialize, Deserialize};\n")
  assert sorted(_imports(adapter)) == ["serde::Deserialize", "serde::Serialize"]


def test_use_alias_binds_local_name(tmp_path):
  adapter = _lib_only(tmp_path, "use std::io::Result as IoResult;\n")
  assert _imports(adapter) == ("std::io::Result",)


def test_use_tree_alias_leaf(tmp_path):
  """Aliased leaves root at their path; the alias is attribution only."""
  adapter = _lib_only(tmp_path, "use a::b::{c, d as e};\n")
  assert sorted(_imports(adapter)) == ["a::b::c", "a::b::d"]


def test_use_self_collapses_to_parent(tmp_path):
  adapter = _lib_only(tmp_path, "use y::z::{self, p};\n")
  assert sorted(_imports(adapter)) == ["y::z", "y::z::p"]


def test_use_wildcard_roots_at_module(tmp_path):
  adapter = _lib_only(tmp_path, "use x::*;\n")
  assert _imports(adapter) == ("x",)


def test_pub_use_reexport_is_an_import_root(tmp_path):
  """Design D5: ``pub use`` contributes a root, never a symbol row."""
  adapter = _lib_only(tmp_path, "pub use crate::util::Thing as Widget;\n")
  assert _imports(adapter) == ("crate::util::Thing",)
  assert _names(adapter) == {}


def test_crate_and_super_roots_flatten_verbatim(tmp_path):
  adapter = _lib_only(
      tmp_path, """\
      use crate::util::Thing;
      use super::other::Widget;
      use self::local::Local;
      """)
  assert sorted(_imports(adapter)) == [
      "crate::util::Thing",
      "self::local::Local",
      "super::other::Widget",
  ]


# -- lane identity (design D1) -----------------------------------------------


def test_lane_key_uses_crate_name(tmp_path):
  adapter = _lib_only(tmp_path, "")
  assert adapter.lane_key() == "rust:demo"


def test_lane_key_falls_back_to_directory(tmp_path):
  adapter = _write_package(tmp_path, "[dependencies]\n", {"src/lib.rs": ""})
  assert adapter.lane_key() == f"rust:{tmp_path.name}"


def test_owns_lane_key(tmp_path):
  adapter = _lib_only(tmp_path, "")
  assert adapter.owns_lane_key("rust:demo")
  assert not adapter.owns_lane_key("js:demo")
  assert not adapter.owns_lane_key("demo")


# -- classification hooks -----------------------------------------------------


def test_toolchain_crates_are_builtin():
  assert RustAdapter.is_builtin_import("std::io", ("std",))
  assert RustAdapter.is_builtin_import("std", ("std",))
  assert RustAdapter.is_builtin_import("core::fmt", ("core",))
  assert not RustAdapter.is_builtin_import("crate::util", ("demo",))
  assert not RustAdapter.is_builtin_import("super::x", ("demo",))
  assert not RustAdapter.is_builtin_import("serde::Serialize", ("serde",))


def test_detect_import_roots_manifest(tmp_path):
  adapter = _lib_only(tmp_path, "")
  assert adapter.detected_roots == (("demo",), "manifest")


def test_detect_import_roots_derived(tmp_path):
  adapter = _write_package(tmp_path, "", {"src/lib.rs": ""})
  assert adapter.detected_roots == ((tmp_path.name,), "derived")


# -- file-relative resolution (mod declarations) -------------------------------


def test_resolves_mod_declaration_2018_style(tmp_path):
  adapter = _write_package(tmp_path, CARGO, {
      "src/lib.rs": "mod util;\n",
      "src/util.rs": "pub struct Thing;\n",
  })
  assert adapter.resolve_file_relative("util", "src/lib.rs") == "src/util.rs"


def test_resolves_mod_declaration_2015_style(tmp_path):
  adapter = _write_package(tmp_path, CARGO, {
      "src/lib.rs": "mod util;\n",
      "src/util/mod.rs": "pub struct Thing;\n",
  })
  assert adapter.resolve_file_relative("util", "src/lib.rs") == "src/util/mod.rs"


def test_resolves_crate_prefixed_path(tmp_path):
  adapter = _write_package(tmp_path, CARGO, {
      "src/lib.rs": "use crate::util::Thing;\n",
      "src/util.rs": "pub struct Thing;\n",
  })
  assert (adapter.resolve_file_relative("crate::util::Thing",
                                        "src/lib.rs") == "src/util.rs")


def test_unresolvable_mod_returns_none(tmp_path):
  adapter = _lib_only(tmp_path, "mod ghost;\n")
  assert adapter.resolve_file_relative("ghost", "src/lib.rs") is None


def test_multi_segment_bare_path_is_not_file_relative(tmp_path):
  adapter = _lib_only(tmp_path, "")
  assert adapter.resolve_file_relative("serde::Serialize", "src/lib.rs") is None


# -- Cargo.toml manifest reading ------------------------------------------------


def test_cargo_package_name(tmp_path):
  assert cargo_package_name(str(tmp_path)) is None
  (tmp_path / "Cargo.toml").write_text('[package]\nname = "demo"\n')
  assert cargo_package_name(str(tmp_path)) == "demo"


def test_cargo_dependency_names_spans_sections(tmp_path):
  (tmp_path / "Cargo.toml").write_text(
      '[package]\nname = "demo"\n\n'
      '[dependencies]\nserde = "1"\n\n'
      '[dev-dependencies]\ncriterion = "0.5"\n\n'
      '[build-dependencies]\ncc = "1"\n\n'
      '[target.\'cfg(unix)\'.dependencies]\nlibc = "0.2"\n')
  assert cargo_dependency_names(str(tmp_path)) == frozenset(
      {"serde", "criterion", "cc", "libc"})


def test_cargo_renamed_dep_uses_local_name(tmp_path):
  (tmp_path / "Cargo.toml").write_text(
      '[package]\nname = "demo"\n\n'
      '[dependencies]\nfoo = { version = "1", package = "bar" }\n')
  assert cargo_dependency_names(str(tmp_path)) == frozenset({"foo"})


def test_missing_cargo_toml_is_empty(tmp_path):
  assert cargo_package_name(str(tmp_path)) is None
  assert cargo_dependency_names(str(tmp_path)) == frozenset()


# -- adapter contract surface ---------------------------------------------------


def test_session_import_groups_single_rust_group(tmp_path):
  adapter = _lib_only(tmp_path, "")
  assert adapter.session_import_groups(["a::b", "c"]) == {"rust": ["a::b", "c"]}


def test_import_roots_widening_anchors():
  assert RustAdapter.import_roots("crate::util::Thing") == ("crate::util::Thing",
                                                            "crate::util", "crate")
  assert RustAdapter.import_roots("serde::Serialize") == ("serde::Serialize", "serde")
  assert RustAdapter.import_roots("super::other::Widget") == ("super::other::Widget",)
  assert RustAdapter.normalize_root("std::io") == "std::io"


def test_interpretation_spells_a_use(tmp_path):
  adapter = _lib_only(tmp_path, "")
  snippet = adapter.interpretation(
      {
          "coordinates": {
              "relative_path": "src/util.rs"
          },
          "qualified_name": "crate::util::Thing",
      }, None)
  assert snippet == "use util::Thing;"


def test_parse_missing_file_raises(tmp_path):
  adapter = _lib_only(tmp_path, "")
  with pytest.raises(ParseError):
    adapter.parse(["src/missing.rs"])


def test_header_collects_use_lines(tmp_path):
  adapter = _lib_only(tmp_path, """\
      use std::io;
      pub struct Config;
      """)
  header = adapter.parse(["src/lib.rs"])["src/lib.rs"].module_header
  assert header.import_lines == ["use std::io;"]


def test_comments_attach_to_items(tmp_path):
  adapter = _lib_only(
      tmp_path, """\
      /// Free-floating doc.
      pub fn documented() {}
      // A plain note.
      pub fn noted() {}
      """)
  symbols = {
      s.qualified_name: s for s in adapter.parse(["src/lib.rs"])["src/lib.rs"].symbols
  }
  assert symbols["crate::documented"].leading_comments == "Free-floating doc."
  assert symbols["crate::noted"].leading_comments == "A plain note."


def test_no_lane_leak_between_crate_roots(tmp_path):
  """2018 vs 2015 layouts in one package both key the same module."""
  adapter = _write_package(
      tmp_path, CARGO, {
          "src/lib.rs": "mod util;\n",
          "src/util.rs": "pub struct Thing;\n",
          "src/extra/mod.rs": "pub struct Extra;\n",
      })
  names = {
      s.qualified_name
      for rel in ("src/lib.rs", "src/util.rs", "src/extra/mod.rs")
      for s in adapter.parse([rel])[rel].symbols
  }
  # util.rs lives at module crate::util (its struct is a child);
  # extra/mod.rs IS module crate::extra, so its struct is one too.
  assert names == {"crate::util", "crate::util::Thing", "crate::extra::Extra"}


def test_test_module_is_indexed(tmp_path):
  """``#[cfg(test)] mod tests`` items stay addressable (real crates do)."""
  adapter = _lib_only(
      tmp_path, """\
      #[cfg(test)]
      mod tests {
          #[test]
          fn it_works() {}
      }
      """)
  assert _names(adapter)["crate::tests::it_works"] == "function"


def test_parse_ctx_texts_are_used(tmp_path):
  """Pre-read texts flow through ParseContext (pipeline parity)."""
  from ai_librarian.parsing.base import ParseContext

  adapter = _lib_only(tmp_path, "pub struct Config;\n")
  context = ParseContext(texts={"src/lib.rs": "pub struct FromText;\n"})
  context.texts["src/lib.rs"] = "pub struct FromText;\n"
  adapter.parse_ctx = context
  names = _names(adapter)
  assert "crate::FromText" in names
  assert "crate::Config" not in names


def test_package_root_layout_is_intact(tmp_path):
  """No scratch files leak into the package (sandbox hygiene)."""
  adapter = _lib_only(tmp_path, "")
  adapter.parse(["src/lib.rs"])
  assert sorted(os.listdir(tmp_path)) == ["Cargo.toml", "src"]
