"""Tests for the data contracts (models.py)."""

import pickle

import pytest

from ai_librarian.models import (
    LANGUAGE_TAGS,
    ExtractedSymbol,
    InstallSpec,
    PackageRecord,
    SourceCoordinate,
    SymbolMetadata,
    content_digest,
    disambiguate_overloads,
)


def _extracted(name, rel_path="pkg/mod.cpp", start=1, end=5, package_id="local:pkg"):
  return ExtractedSymbol(
      symbol_id=ExtractedSymbol.make_symbol_id(package_id, name),
      kind="function",
      qualified_name=name,
      signature=f"{name}()",
      relative_path=rel_path,
      start_line=start,
      end_line=end,
      ast_hash=f"ast-{name}-{start}",
  )


def test_install_spec_validations():
  with pytest.raises(ValueError):
    InstallSpec(method="npm", commands=["npm install"], import_snippet="import foo")
  spec = InstallSpec(method="pip",
                     commands=["pip install foo"],
                     import_snippet="import foo",
                     prerequisites=["gcc"],
                     verification="verified",
                     derived_from=["setup.py"])
  assert spec.commands == ["pip install foo"]
  assert spec.verification == "verified"


def test_install_spec_roundtrip():
  spec = InstallSpec(method="cmake_fetchcontent",
                     commands=["FetchContent_Declare(foo)"],
                     import_snippet="#include <foo/bar.hpp>")
  restored = InstallSpec.from_dict(spec.to_dict())
  assert restored == spec


def test_package_record_validations():
  with pytest.raises(ValueError):
    PackageRecord(package_id="demo",
                  name="demo",
                  version="1.0",
                  language="python",
                  origin_type="svn",
                  root_folder_name="demo")
  package = PackageRecord(package_id="demo",
                          name="demo",
                          version="1.0",
                          language="python",
                          origin_type="github",
                          root_folder_name="demo",
                          repo_subpath="libs/math")
  assert package.repo_subpath == "libs/math"
  assert package.languages == ("python",)
  assert PackageRecord.from_dict(package.to_dict()) == package


def test_package_record_languages_roundtrip_and_validation():
  package = PackageRecord(package_id="demo",
                          name="demo",
                          version="1.0",
                          language="python",
                          languages=("python", "cpp"),
                          origin_type="github",
                          root_folder_name="demo")
  assert package.language == "python"
  assert package.languages == ("python", "cpp")
  assert PackageRecord.from_dict(package.to_dict()) == package
  back = pickle.loads(pickle.dumps(package))
  assert back == package
  assert back.languages == ("python", "cpp")
  # Legacy dicts without `languages` load as the primary singleton.
  legacy = package.to_dict()
  del legacy["languages"]
  assert PackageRecord.from_dict(legacy).languages == ("python",)

  base = dict(package_id="demo",
              name="demo",
              version="1.0",
              origin_type="github",
              root_folder_name="demo")
  with pytest.raises(ValueError):
    PackageRecord(language="cpp", languages=("python", "cpp"), **base)
  with pytest.raises(ValueError):
    PackageRecord(language="python", languages=("python", "python"), **base)
  with pytest.raises(ValueError):
    PackageRecord(language="python", languages=(), **base)
  with pytest.raises(ValueError):
    PackageRecord(language="python", languages=("python", "klingon"), **base)
  with pytest.raises(TypeError):
    PackageRecord(language="python", languages=("python", 3), **base)


def test_package_record_replace_revalidates():
  package = PackageRecord(package_id="demo",
                          name="demo",
                          version="1.0",
                          language="python",
                          origin_type="github",
                          root_folder_name="demo")
  # Public validated copy: unknown fields are untouched, replaced fields
  # must pass __init__ validation again.
  replaced = package.replace(repo_subpath="libs/math")
  assert replaced != package
  assert replaced.repo_subpath == "libs/math"
  assert package.repo_subpath == ""
  assert PackageRecord.from_dict(replaced.to_dict()) == replaced
  # Invalid replacement values are rejected the same as construction.
  with pytest.raises(ValueError):
    package.replace(language="python", languages=("python", "klingon"))


def test_wire_models_survive_pickle_roundtrip():
  # The isolation contract ships these over a pipe: pickle reconstructs
  # namedtuple subclasses positionally through __getnewargs__ (field
  # order) into __new__ (whose parameter order may differ). CallEdge and
  # SymbolMetadata predate their field order, so each overrides
  # __getnewargs__ to emit __new__'s own parameter order — without it,
  # unpickling mis-routes values and validation explodes.
  from ai_librarian.models import CallEdge

  edge = CallEdge(callee_name="helper_fn",
                  call_kind="attribute",
                  receiver="self._client",
                  resolved_target="local:pkg|helper_fn")
  back = pickle.loads(pickle.dumps(edge))
  assert back == edge
  assert back.callee_name == "helper_fn"
  assert back.call_kind == "attribute"

  sym = SymbolMetadata(
      symbol_id="demo::Util.run",
      package_id="demo",
      language="python",
      kind="method",
      qualified_name="Util.run",
      signature="def run(self): ...",
      summary="Runs the thing."[:300],
      coordinates=SourceCoordinate(package_id="demo",
                                   version="1.0",
                                   relative_path="mod.py",
                                   start_line=1,
                                   end_line=5,
                                   ast_hash="h"),
      parent_symbol_id="demo::Util",
  )
  back_sym = pickle.loads(pickle.dumps(sym))
  assert back_sym == sym
  assert back_sym.parent_symbol_id == "demo::Util"


def test_symbol_metadata_method_requires_parent():
  with pytest.raises(ValueError):
    SymbolMetadata(symbol_id="demo::Util.run",
                   package_id="demo",
                   language="python",
                   kind="method",
                   qualified_name="Util.run",
                   signature="def run(self): ...",
                   summary="Runs.",
                   coordinates=None)


def test_language_tags_are_the_canonical_set():
  assert LANGUAGE_TAGS == ("cpp", "go", "java", "js", "python", "rust", "sv", "ts")


@pytest.mark.parametrize("bad", ["c++", "C++", "Java", "py", "javascript", ""])
def test_noncanonical_language_rejected(bad):
  with pytest.raises(ValueError):
    PackageRecord(package_id="demo",
                  name="demo",
                  version="1.0",
                  language=bad,
                  origin_type="local",
                  root_folder_name="demo")
  with pytest.raises(ValueError):
    SymbolMetadata(symbol_id="demo::f",
                   package_id="demo",
                   language=bad,
                   kind="function",
                   qualified_name="f",
                   signature="def f(): ...",
                   summary="Does f.",
                   coordinates=None)


@pytest.mark.parametrize("good", LANGUAGE_TAGS)
def test_canonical_languages_accepted(good):
  package = PackageRecord(package_id="demo",
                          name="demo",
                          version="1.0",
                          language=good,
                          origin_type="local",
                          root_folder_name="demo")
  assert package.language == good
  symbol = SymbolMetadata(symbol_id="demo::f",
                          package_id="demo",
                          language=good,
                          kind="function",
                          qualified_name="f",
                          signature="f",
                          summary="Does f.",
                          coordinates=None)
  assert symbol.language == good


def test_symbol_metadata_global_kind_accepted():
  symbol = SymbolMetadata(symbol_id="demo::MAX",
                          package_id="demo",
                          language="python",
                          kind="global",
                          qualified_name="MAX",
                          signature="MAX = 8",
                          summary="Upper bound used across pkg.",
                          coordinates=None)
  assert symbol.kind == "global"
  # The kind encodes module scope, not constness: a writeable global
  # is equally welcome.
  symbol = SymbolMetadata(symbol_id="demo::logger",
                          package_id="demo",
                          language="python",
                          kind="global",
                          qualified_name="logger",
                          signature="logger = logging.getLogger(__name__)",
                          summary="Module logger.",
                          coordinates=None)
  assert symbol.kind == "global"


def test_symbol_metadata_rejects_unknown_kind():
  with pytest.raises(ValueError):
    SymbolMetadata(symbol_id="demo::f",
                   package_id="demo",
                   language="python",
                   kind="macro",
                   qualified_name="f",
                   signature="f",
                   summary="s",
                   coordinates=None)


def test_symbol_metadata_summary_budget():
  with pytest.raises(ValueError):
    SymbolMetadata(symbol_id="demo::f",
                   package_id="demo",
                   language="python",
                   kind="function",
                   qualified_name="f",
                   signature="def f(): ...",
                   summary="x" * 301,
                   coordinates=None)


def test_symbol_metadata_summary_budget_is_configurable():
  kwargs = dict(symbol_id="demo::f",
                package_id="demo",
                language="python",
                kind="function",
                qualified_name="f",
                signature="def f(): ...",
                coordinates=None)
  # A raised cap accepts blurbs the default would reject.
  SymbolMetadata(summary="x" * 301, max_summary_chars=400, **kwargs)
  SymbolMetadata(summary="x" * 400, max_summary_chars=400, **kwargs)
  with pytest.raises(ValueError, match="<= 100"):
    SymbolMetadata(summary="x" * 101, max_summary_chars=100, **kwargs)
  with pytest.raises(ValueError):
    SymbolMetadata(summary="x" * 301, **kwargs)


def test_symbol_metadata_roundtrip_with_nested_records():
  spec = InstallSpec(method="pip",
                     commands=["pip install demo"],
                     import_snippet="from demo import f")
  coordinates = SourceCoordinate(package_id="demo",
                                 version="1.0",
                                 relative_path="demo/mod.py",
                                 start_line=3,
                                 end_line=9,
                                 ast_hash="deadbeef")
  symbol = SymbolMetadata(symbol_id=SymbolMetadata.make_symbol_id("demo", "f"),
                          package_id="demo",
                          language="python",
                          kind="function",
                          qualified_name="f",
                          signature="def f(x): ...",
                          summary="Doubles x.",
                          parameters_desc={"x": "numeric input"},
                          install_spec=spec,
                          coordinates=coordinates,
                          decl_coordinates=None,
                          source_snapshot="def f(x):\n  return x + x")
  raw = symbol.to_dict()
  assert isinstance(raw["coordinates"], dict)
  assert isinstance(raw["install_spec"], dict)
  restored = SymbolMetadata.from_dict(raw)
  assert restored == symbol
  assert restored.install_spec == spec


def test_source_coordinate_validations():
  with pytest.raises(ValueError):
    SourceCoordinate(package_id="demo",
                     version="1.0",
                     relative_path="/abs/path.py",
                     start_line=1,
                     end_line=2,
                     ast_hash="h")
  with pytest.raises(ValueError):
    SourceCoordinate(package_id="demo",
                     version="1.0",
                     relative_path="a/../../b.py",
                     start_line=1,
                     end_line=2,
                     ast_hash="h")
  with pytest.raises(ValueError):
    SourceCoordinate(package_id="demo",
                     version="1.0",
                     relative_path="b.py",
                     start_line=5,
                     end_line=2,
                     ast_hash="h")


def test_disambiguate_overloads_suffixes_secondary_names():
  first = _extracted("util::load", start=10, end=20)
  second = _extracted("util::load", start=30, end=40)
  other = _extracted("util::save", start=50, end=60)
  result = disambiguate_overloads([second, first, other])
  by_id = {s.symbol_id: s for s in result}
  assert by_id["local:pkg|util::load"].qualified_name == "util::load"
  assert by_id["local:pkg|util::load#2"].qualified_name == "util::load#2"
  assert by_id["local:pkg|util::load#2"].start_line == 30
  # Unique names pass through untouched, input order preserved.
  assert by_id["local:pkg|util::save"].qualified_name == "util::save"
  assert [s.symbol_id for s in result] == [
      "local:pkg|util::load#2", "local:pkg|util::load", "local:pkg|util::save"
  ]


def test_disambiguate_overloads_order_is_positional_not_list_order():
  listed_second = _extracted("ns::run", rel_path="pkg/a.cpp", start=40, end=50)
  listed_first = _extracted("ns::run", rel_path="pkg/b.cpp", start=1, end=9)
  # (relative_path, start_line) puts pkg/a.cpp first regardless of the
  # order the symbols arrive in.
  result = disambiguate_overloads([listed_second, listed_first])
  assert result[0].symbol_id == "local:pkg|ns::run"
  assert result[1].symbol_id == "local:pkg|ns::run#2"
  # Reversing the input list keeps the same line -> id mapping.
  result = disambiguate_overloads([listed_first, listed_second])
  mapping = {(s.relative_path, s.start_line): s.symbol_id for s in result}
  assert mapping[("pkg/a.cpp", 40)] == "local:pkg|ns::run"
  assert mapping[("pkg/b.cpp", 1)] == "local:pkg|ns::run#2"


def test_disambiguate_overloads_three_way_and_singletons():
  symbols = [
      _extracted("dup", start=1, end=2),
      _extracted("dup", start=5, end=6),
      _extracted("dup", start=9, end=10),
      _extracted("solo", start=1, end=2),
  ]
  ids = {s.symbol_id for s in disambiguate_overloads(symbols)}
  assert ids == {
      "local:pkg|dup", "local:pkg|dup#2", "local:pkg|dup#3", "local:pkg|solo"
  }


def test_with_package_id_fills_adapter_prefilled_prefix():
  """Adapters prefill an empty package; the rebind fills the real one."""
  method = ExtractedSymbol(
      symbol_id=ExtractedSymbol.make_symbol_id("", "pkg.mod.Greeter.greet"),
      kind="method",
      qualified_name="pkg.mod.Greeter.greet",
      signature="greet(self)",
      relative_path="pkg/mod.py",
      start_line=3,
      end_line=5,
      ast_hash="ast-greet",
      parent_symbol_id=ExtractedSymbol.make_symbol_id("", "pkg.mod.Greeter"),
  )
  rebound = method.with_package_id("local:pkg")
  assert rebound.symbol_id == "local:pkg|pkg.mod.Greeter.greet"
  assert rebound.parent_symbol_id == "local:pkg|pkg.mod.Greeter"
  # The adapter-prefilled original is untouched (copy-on-rebind).
  assert method.symbol_id == "|pkg.mod.Greeter.greet"
  assert method.parent_symbol_id == "|pkg.mod.Greeter"


def test_with_package_id_cpp_names_keep_namespace_separator():
  """C++ "::" inside the name survives; only the boundary uses "|"."""
  fn = _extracted("acme::engine::run", package_id="")
  rebound = fn.with_package_id("local:acmelib")
  assert rebound.symbol_id == "local:acmelib|acme::engine::run"
  assert rebound.parent_symbol_id is None


def test_disambiguate_overloads_noop_without_collisions():
  symbols = [_extracted("a"), _extracted("b", rel_path="pkg/other.cpp")]
  result = disambiguate_overloads(symbols)
  assert result == symbols


def test_content_digest_deterministic_and_order_sensitive():
  parts_a = ["alpha", {"k": [1, 2]}]
  parts_b = ["alpha", {"k": [1, 2]}]
  parts_c = [{"k": [1, 2]}, "alpha"]
  assert content_digest(parts_a) == content_digest(parts_b)
  assert content_digest(parts_a) != content_digest(parts_c)
