"""Go adapter tests, Go-toolchain-gated.

Exercises the public batch ``parse`` surface via the shared
``parse_one`` harness (worker-backed dispatch through
``worker.serve`` in-process — hermetic, no spawned pool), plus the
adapter's naming/scope hooks. Skipped entirely when no Go toolchain
is present: the whole backend is the go/types extractor, and nothing
honest can be asserted without it.

Design coverage: lane per module · verbatim import flattening ·
widening-prefix resolution ladder · stdlib builtin detection ·
module-path prefix (go.mod manifest evidence, directory fallback) ·
receiver-qualified methods · resolved call edges (cross-package,
same-package, aliased, builtin-filtered) · type/func/method symbol
granularity.
"""

import os
import shutil
import textwrap

import pytest

from ai_librarian.parsing.base import ParseContext
from ai_librarian.parsing.go.go_adapter import GoAdapter
from ai_librarian.parsing.go.gomod import go_dependency_names, go_module_path
from ai_librarian.parsing.language_registry import (
    adapter_for_language,
    canonical_languages,
    get_adapter,
)

pytestmark = pytest.mark.skipif(shutil.which("go") is None,
                                reason="Go toolchain not available")


def _write(root, rel, text):
  path = os.path.join(root, rel)
  os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
  with open(path, "w") as handle:
    handle.write(textwrap.dedent(text))


def _make(tmp_path, files, go_mod="module example.com/demo\ngo 1.22\n"):
  _write(tmp_path, "go.mod", go_mod)
  for rel, text in files.items():
    _write(tmp_path, rel, text)
  return GoAdapter(str(tmp_path))


def _parsed(adapter, files):
  """Batch parse through the in-process worker dispatch (hermetic)."""
  from ai_librarian.parsing.worker import serve

  def run_parse(request):
    return serve(request)

  adapter.parse_ctx = ParseContext(run_parse=run_parse)
  return adapter.parse(files)


def _by_leaf(adapter, files):
  results = _parsed(adapter, files)
  mapping = {}
  for _rel, result in results.items():
    if result is None:
      continue
    for symbol in result.symbols:
      mapping[symbol.qualified_name.rsplit("::", 1)[-1]] = symbol
  return mapping


MAIN = """\
      package main

      import (
        "fmt"
        m "math/rand"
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

      func samePackage() { helper() }

      func helper() {}

      const MaxRetries = 10

      var Version = "1.0"
      """

UTIL = """\
      // Package util greets.
      package util

      import "strings"

      // Greeting upper-cases the name.
      func Greeting(name string) string { return strings.ToUpper(name) }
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
  adapter = _make(tmp_path, {"main.go": MAIN, "util/greeting.go": UTIL})
  assert adapter.module_prefix("main.go") == "example.com/demo"
  assert adapter.module_prefix("util/greeting.go") == "example.com/demo/util"


def test_parse_extracts_kinds_and_qualified_names(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN})
  names = [s.qualified_name for s in _parsed(adapter, ["main.go"])["main.go"].symbols]
  assert "example.com/demo::Config" in names
  assert "example.com/demo::Runner" in names
  assert "example.com/demo::Announce" in names
  assert "example.com/demo::Config.Run" in names
  assert "example.com/demo::helper" in names


def test_parse_kind_vocabulary(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN})
  by_name = _by_leaf(adapter, ["main.go"])
  assert by_name["Config"].kind == "struct"
  assert by_name["Runner"].kind == "interface"
  assert by_name["Runner.Run"].kind == "function"  # interface method row
  assert by_name["Announce"].kind == "function"
  assert by_name["Config.Run"].kind == "function"
  # Java granularity: no vars/consts as symbols.
  assert "MaxRetries" not in by_name
  assert "Version" not in by_name


def test_parse_records_resolved_call_edges(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN, "util/greeting.go": UTIL})
  by_name = _by_leaf(adapter, ["main.go", "util/greeting.go"])
  announce_calls = [edge.callee_name for edge in by_name["Announce"].calls]
  # Definitive resolution: the type-checker names the declaring
  # package, not the written alias.
  assert "fmt::Sprint" in announce_calls
  assert "example.com/demo/util::Greeting" in announce_calls
  # Same-package call carries the package prefix too.
  same_calls = [edge.callee_name for edge in by_name["samePackage"].calls]
  assert "example.com/demo::helper" in same_calls
  # Aliased imports rebind the local name (``m`` → ``math/rand``).
  run_calls = [edge.callee_name for edge in by_name["Config.Run"].calls]
  assert "math/rand::Int" in run_calls
  assert "m.Int" not in run_calls
  # Builtins and type conversions never mint edges (none in MAIN
  # body text: ``len``/``append``/``string(..)`` absent by design).
  assert not any("append" in c for c in run_calls)


def test_cross_package_edge_resolves_in_dependency_direction(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN, "util/greeting.go": UTIL})
  util_result = _parsed(adapter, ["main.go", "util/greeting.go"])["util/greeting.go"]
  shout = next(s for s in util_result.symbols
               if s.qualified_name == "example.com/demo/util::Greeting")
  callees = [edge.callee_name for edge in shout.calls]
  assert "strings::ToUpper" in callees


def test_doc_comment_attached(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN})
  by_name = _by_leaf(adapter, ["main.go"])
  assert by_name["Announce"].docstring == "Announce builds the greeting line."


def test_import_flattening_keeps_written_paths(tmp_path):
  adapter = _make(tmp_path, {"main.go": MAIN})
  result = _parsed(adapter, ["main.go"])["main.go"]
  # Written module paths, verbatim and case-sensitive.
  assert sorted(result.module_imports.imports["go"]) == sorted(
      ["fmt", "math/rand", "embed", "example.com/demo/util"])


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
  symbol = _parsed(adapter, ["main.go"])["main.go"].symbols[0]
  fragment = GoAdapter.interpretation({"qualified_name": symbol.qualified_name}, {})
  assert fragment["snippet"] == 'import "example.com/demo"'
  assert fragment["symbol_ref"] == "example.com/demo.Config"
  assert fragment["kind"] == "go"


def test_package_root_layout_is_intact(tmp_path):
  adapter = _make(tmp_path, {"main.go": "package main\n"})
  _parsed(adapter, ["main.go"])
  assert sorted(os.listdir(tmp_path)) == ["go.mod", "main.go"]


def test_local_module_names_chain_from_file_prefix(tmp_path):
  adapter = _make(tmp_path, {"util/greeting.go": UTIL})
  assert adapter.local_module_names("util/greeting.go",
                                    str(tmp_path)) == ("example.com/demo/util",
                                                       "example.com/demo",
                                                       "example.com")


def test_registry_routes_go_extensions():
  assert get_adapter("pkg/main.go") is GoAdapter
  assert adapter_for_language("go") is GoAdapter
  assert "go" in canonical_languages()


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
  assert GoAdapter.WORKER_KIND == "go"
  assert GoAdapter.MANIFEST_KINDS == ("go_mod",)
