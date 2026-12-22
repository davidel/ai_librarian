"""Go adapter tests: extraction, import flattening, resolution, lane.

Public-interface tests only — every case drives the adapter through
its published contract (parse, import grammar hooks, lane identity)
the way the pipeline does. No ``_``-prefixed internals are touched.

Design coverage: lane per module · import flattening (block, alias,
dot, blank) · widening-prefix resolution ladder · stdlib builtin
detection · module-path prefix (go.mod manifest evidence, directory
fallback) · receiver-qualified methods · const/var/type extraction.
"""

import os
import textwrap

import pytest

from ai_librarian.parsing.base import ParseContext
from ai_librarian.parsing.go.go_adapter import GoAdapter
from ai_librarian.parsing.go.gomod import go_dependency_names, go_module_path


def _write(root, rel, text):
  path = os.path.join(root, rel)
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(path, "w") as handle:
    handle.write(textwrap.dedent(text))


def _make(tmp_path, files, go_mod="module example.com/demo\ngo 1.22\n"):
  _write(tmp_path, "go.mod", go_mod)
  for rel, text in files.items():
    _write(tmp_path, rel, text)
  return GoAdapter(str(tmp_path))


def _names(adapter):
  results = adapter.parse(["main.go"])
  return [symbol.qualified_name for symbol in results["main.go"].symbols]


MAIN = """\
      package main

      import (
        "fmt"
        m "math/rand"
        . "strings"
        _ "embed"
        "example.com/demo/util"
      )

      // Config is the top-level record.
      type Config struct {
        Name string
      }

      // Runner exercises interface extraction.
      type Runner interface {
        Run() bool
      }

      // Announce builds the greeting line.
      func Announce(c Config) string {
        return fmt.Sprint(util.Greeting(c.Name))
      }

      // Run reports runnability.
      func (c Config) Run() bool {
        if m.Int() > 0 {
          return true
        }
        return false
      }

      const MaxRetries = 10

      var (
        Version = "1.0"
        Build   string
      )
      """


def test_lane_key_uses_module_path(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN})
  assert adapter.lane_key() == "go:demo"


def test_lane_key_falls_back_to_directory(tmp_path):
  _write(tmp_path, "main.go", "package main\n")
  adapter = GoAdapter(str(tmp_path))
  assert adapter.lane_key() == f"go:{os.path.basename(tmp_path)}"


def test_detect_import_roots_manifest_provenance(tmp_path):
  adapter = _make(tmp_path, {"main.go": "package main\n"})
  roots, origin = adapter.detect_import_roots(str(tmp_path))
  assert roots == ("example.com/demo",)
  assert origin == "manifest"


def test_detect_import_roots_derived_without_manifest(tmp_path):
  _write(tmp_path, "main.go", "package main\n")
  adapter = GoAdapter(str(tmp_path))
  roots, origin = adapter.detect_import_roots(str(tmp_path))
  assert roots == (os.path.basename(tmp_path),)
  assert origin == "derived"


def test_module_prefix_carries_module_and_directory(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN, "util/greeting.go": "package util\n"})
  assert adapter.module_prefix("main.go") == "example.com/demo"
  assert adapter.module_prefix("util/greeting.go") == "example.com/demo/util"


def test_parse_extracts_kinds_and_qualified_names(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN})
  names = _names(adapter)
  assert "example.com/demo::Config" in names
  assert "example.com/demo::Runner" in names
  assert "example.com/demo::Announce" in names
  assert "example.com/demo::Config.Run" in names
  assert "example.com/demo::MaxRetries" in names
  assert "example.com/demo::Version" in names
  assert "example.com/demo::Build" in names


def test_parse_kind_vocabulary(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN})
  by_name = {
      symbol.qualified_name.rsplit("::", 1)[-1]: symbol.kind
      for symbol in adapter.parse(["main.go"])["main.go"].symbols
  }
  assert by_name["Config"] == "struct"
  assert by_name["Runner"] == "struct"  # tree-sitter type spec row
  assert by_name["Announce"] == "function"
  assert by_name["Config.Run"] == "function"
  assert by_name["MaxRetries"] == "global"


def test_parse_records_call_edges(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN})
  by_name = {
      symbol.qualified_name.rsplit("::", 1)[-1]: symbol
      for symbol in adapter.parse(["main.go"])["main.go"].symbols
  }
  announce_calls = [edge.callee_name for edge in by_name["Announce"].calls]
  # Package-qualified calls mint the callee in qualified-name syntax:
  # the alias (or last path segment) resolves through the file's own
  # import specs, so the graph's as-written rung matches directly.
  assert "fmt::Sprint" in announce_calls
  assert "example.com/demo/util::Greeting" in announce_calls
  assert "fmt.Sprint" not in announce_calls
  assert "util.Greeting" not in announce_calls
  # Aliased imports rebind the local name (``m`` → ``math/rand``).
  run_calls = [edge.callee_name for edge in by_name["Config.Run"].calls]
  assert "math/rand::Int" in run_calls
  assert "m.Int" not in run_calls


def test_doc_comment_attached(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN})
  by_name = {
      symbol.qualified_name.rsplit("::", 1)[-1]: symbol
      for symbol in adapter.parse(["main.go"])["main.go"].symbols
  }
  assert by_name["Announce"].docstring == "Announce builds the greeting line."


def test_import_flattening_keeps_written_paths(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN})
  imports = adapter.parse(["main.go"])["main.go"].module_imports.imports
  # Written module paths, verbatim and case-sensitive; order follows
  # the declaration walk, so the comparison is order-insensitive.
  assert sorted(imports["go"]) == sorted(
      ["fmt", "math/rand", "strings", "embed", "example.com/demo/util"])


def test_import_roots_widen_longest_first():
  assert GoAdapter.import_roots("net/http/httputil") == ("net/http/httputil",
                                                         "net/http", "net")


def test_normalize_root_is_verbatim():
  assert GoAdapter.normalize_root("GitHub.COM/Repo") == "GitHub.COM/Repo"


def test_is_builtin_import_keys_on_first_segment():
  assert GoAdapter.is_builtin_import("fmt", ("example.com/demo",))
  assert GoAdapter.is_builtin_import("net/http", ("example.com/demo",))
  assert not GoAdapter.is_builtin_import("github.com/gorilla/mux", ())
  assert not GoAdapter.is_builtin_import("./relative", ())


def test_session_import_groups_single_go_group(tmp_path):
  adapter = _make(tmp_path, {"main.go": "package main\n"})
  groups = adapter.session_import_groups(["fmt", "math/rand"])
  assert groups == {"go": ["fmt", "math/rand"]}


def test_owns_lane_key_prefix():
  assert GoAdapter.owns_lane_key("go:demo")
  assert not GoAdapter.owns_lane_key("rust:demo")
  assert not GoAdapter.owns_lane_key("demo")


def test_search_query_shapes():
  assert GoAdapter.search_query(
      "go:mux",
      ("NewRouter",
       "Route")) == ("go:mux go module NewRouter Route reference documentation")
  assert GoAdapter.search_api_query(
      "go:mux", "NewRouter") == ("go:mux go NewRouter reference documentation")


def test_interpretation_from_qualified_name(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN})
  symbol = adapter.parse(["main.go"])["main.go"].symbols[0]
  fragment = GoAdapter.interpretation({"qualified_name": symbol.qualified_name}, {})
  assert fragment["snippet"] == 'import "example.com/demo"'
  assert fragment["symbol_ref"] == "example.com/demo.Config"
  assert fragment["kind"] == "go"


def test_parse_ctx_texts_passthrough(tmp_path):
  adapter = _make(tmp_path, {})
  context = ParseContext(texts={"main.go": "package main\n"})
  context.texts["main.go"] = "package main\n\nvar FromText = 1\n"
  adapter.parse_ctx = context
  names = _names(adapter)
  assert "example.com/demo::FromText" in names


def test_package_root_layout_is_intact(tmp_path):
  adapter = _make(tmp_path, {"main.go": "package main\n"})
  adapter.parse(["main.go"])
  assert sorted(os.listdir(tmp_path)) == ["go.mod", "main.go"]


def test_gomod_module_path_and_deps(tmp_path):
  _write(
      tmp_path, "go.mod",
      textwrap.dedent("""\
      module github.com/org/repo

      go 1.22

      require github.com/pkg/errors v0.9.1

      require (
          github.com/gorilla/mux v1.8.1 // indirect
          gopkg.in/yaml.v3 v3.0.1
      )
      """))
  assert go_module_path(str(tmp_path)) == "github.com/org/repo"
  assert go_dependency_names(str(tmp_path)) == frozenset(
      ("github.com/pkg/errors", "github.com/gorilla/mux", "gopkg.in/yaml.v3"))


def test_gomod_missing_file_is_tolerated(tmp_path):
  assert go_module_path(str(tmp_path)) is None
  assert go_dependency_names(str(tmp_path)) == frozenset()


def test_gomod_malformed_is_tolerated(tmp_path):
  _write(tmp_path, "go.mod", "this is not a go.mod\n\x00\nmodule\n")
  assert go_module_path(str(tmp_path)) is None
  assert go_dependency_names(str(tmp_path)) == frozenset()


@pytest.mark.parametrize("extension", [".go"])
def test_extensions_route_to_go(extension):
  assert extension in GoAdapter.EXTENSIONS
  assert GoAdapter.LANGUAGE_NAME == "go"
  assert GoAdapter.WORKER_KIND is None
  assert GoAdapter.MANIFEST_KINDS == ("go_mod",)
