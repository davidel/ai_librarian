"""Unit tests pinning the e2e-driven library fixes at public seams.

Each test covers one library fix landed from e2e rig findings, so a
regression fails loudly without running the e2e harness. Public
surface only: the pipeline through
`IndexPipeline.run()`, the C++ adapter through `extract_file()`,
never private members.
"""

import json
import os

import pytest

from ai_librarian.indexer.pipeline import IndexPipeline
from ai_librarian.llm.transport import FakeLLM
from ai_librarian.models import PackageRecord
from ai_librarian.parsing.cpp.cpp_adapter import CppAdapter

from .conftest import parse_one

# C++ files must contribute directory and file-name anchors to the
# gate's local-modules set, so quoted sibling includes ("core.h",
# "detail/base.h") resolve INTERNAL instead of EXTERNAL (which would
# wrongly trigger the websearch lane).

_SUMMARY = {
    "summary": "s",
    "parameters_desc": {
        "x": "a value"
    },
    "returns_desc": "r",
    "keywords": ["kw"],
}


def _write(root, relpath, content):
  full = os.path.join(root, *relpath.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)


def _gateway(transport, model="m1"):
  from ai_librarian.config.loader import load_config
  from ai_librarian.llm.gateway import LLMGateway

  config = load_config(
      environ={},
      overrides={
          "llm": {
              "indexer_llm": {
                  "model": model
              },
              "query_llm": {
                  "model": model
              },
          }
      },
  )
  profile = config.llm_profile("indexer_llm")
  profile.embedding["dimension"] = FakeLLM.FAKE_DIM
  return LLMGateway(profile,
                    transports=[transport],
                    retry_min_wait_s=0.1,
                    retry_max_wait_s=1.0)


def _package(package_id="local:pkg", name="pkg", language="python", version="v1"):
  return PackageRecord(
      package_id=package_id,
      name=name,
      version=version,
      language=language,
      origin_type="local",
      root_folder_name=name,
  )


@pytest.fixture
def store(tmp_path):
  from ai_librarian.llm.transport import FakeLLM
  from ai_librarian.storage.sqlite_store import SQLiteIndexStore

  s = SQLiteIndexStore(uri=str(tmp_path / "index.db"),
                       embedding_dimension=FakeLLM.FAKE_DIM)
  yield s
  s.close()


def _queue_summaries(transport, count, model="m1"):
  for _ in range(count):
    transport.queue(model, json.dumps(dict(_SUMMARY)))


def test_cpp_quoted_sibling_include_is_internal(store, clang, tmp_path):
  """Fix 1 (public seam): quoted sibling include resolves INTERNAL."""
  transport = FakeLLM(model="m1")
  _write(
      str(tmp_path),
      "core.h",
      ('#include "base.h"\n'
       "#ifndef CORE_H\n"
       "#define CORE_H\n"
       "namespace fmt {\n"
       "class string_view {\n"
       " public:\n"
       "  size_t size() const { return 0; }\n"
       "};\n"
       "}  // namespace fmt\n"
       "#endif\n"),
  )
  _write(str(tmp_path), "base.h", "#include <utility>\n")
  gateway = _gateway(transport)
  _queue_summaries(transport, 8)
  package = _package(package_id="local:fmtmini", name="fmtmini", language="cpp")
  IndexPipeline(store, gateway, package, str(tmp_path), clang_session=clang).run()
  verdicts = store.get("symbol", "pkg:local:fmtmini:imports")
  assert verdicts is not None, "imports verdict map must be persisted"
  assert verdicts["cpp:base.h"] == ["INTERNAL", None]


def test_cpp_dir_anchor_resolves_nested_quoted_include(store, clang, tmp_path):
  """Directory chains are anchors too: "detail/base.h" INTERNAL."""
  transport = FakeLLM(model="m1")
  _write(str(tmp_path), "detail/base.h", "#include <utility>\n")
  _write(
      str(tmp_path),
      "api.h",
      '#include "detail/base.h"\nint add(int a, int b) { return a + b; }\n',
  )
  gateway = _gateway(transport)
  _queue_summaries(transport, 8)
  package = _package(package_id="local:anchormini", name="anchormini", language="cpp")
  IndexPipeline(store, gateway, package, str(tmp_path), clang_session=clang).run()
  verdicts = store.get("symbol", "pkg:local:anchormini:imports")
  assert verdicts is not None
  assert verdicts["cpp:detail/base.h"] == ["INTERNAL", None]


# --- fix 2: function pointers/arrays must not crash extraction -------
# Function-pointer declarators have no simple name node; the walker
# used to return symbols without names, crashing disambiguate_overloads
# downstream.


def test_function_pointer_survives_extraction():
  """Fix 2 (public seam): function pointer decls don't crash."""
  source = "typedef int (*handler_t)(int);\nhandler_t table[2] = {0, 0};\n"
  result = parse_one(CppAdapter, "fp.h", source)
  names = [s.qualified_name for s in result.symbols]
  assert all(names), "no symbol may carry an empty qualified_name"


def test_function_pointer_mixed_with_real_function():
  """Real functions in the same file are still extracted."""
  source = ("typedef int (*handler_t)(int);\n"
            "handler_t table[2] = {0, 0};\n"
            "int real_function(int v) { return v; }\n")
  result = parse_one(CppAdapter, "fp.h", source)
  names = [s.qualified_name for s in result.symbols]
  assert "real_function" in names


# fmt/nlohmann-style headers are mostly template classes; before the
# fix, 13/16 fmt headers were silently empty.


def test_template_class_members_extracted():
  """Fix 3 (public seam): template classes yield their members."""
  source = ("template <typename T>\n"
            "class buffer {\n"
            " public:\n"
            "  void push_back(const T& value);\n"
            "  size_t size() const;\n"
            " private:\n"
            "  T items_[4];\n"
            "};\n")
  result = parse_one(CppAdapter, "buf.h", source)
  names = [s.qualified_name for s in result.symbols]
  assert "buffer" in names
  assert "buffer::push_back" in names
  assert "buffer::size" in names


def test_namespaced_template_class_members_extracted():
  """Namespace-wrapped template classes: fmt-shaped, members found."""
  source = ("namespace detail {\n"
            "template <typename T>\n"
            "class container_buffer {\n"
            " public:\n"
            "  void push_back(char c);\n"
            "};\n"
            "}  // namespace detail\n")
  result = parse_one(CppAdapter, "cb.h", source)
  names = [s.qualified_name for s in result.symbols]
  assert "detail::container_buffer" in names
  assert "detail::container_buffer::push_back" in names


# Include guards wrap the entire body of real-world headers; a walker
# that stopped at them extracted nothing.


def test_include_guard_does_not_hide_symbols():
  """Fix 4 (public seam): symbols inside include guards are found."""
  source = ("#ifndef MY_HEADER_H\n"
            "#define MY_HEADER_H\n"
            "namespace guarded {\n"
            "int answer(void) { return 42; }\n"
            "}  // namespace guarded\n"
            "#endif\n")
  result = parse_one(CppAdapter, "guard.h", source)
  names = [s.qualified_name for s in result.symbols]
  assert "guarded::answer" in names


def test_ifdef_branch_descent_finds_classes():
  """A class inside #ifdef is still extracted (with the macro defined)."""
  source = ("#define ENABLE_CODEC 1\n"
            "#ifdef ENABLE_CODEC\nclass sep_codec {\n public:\n"
            "  int parse(void);\n};\n#endif\n")
  result = parse_one(CppAdapter, "cond.h", source)
  names = [s.qualified_name for s in result.symbols]
  assert "sep_codec" in names
  assert "sep_codec::parse" in names


# --- fix 6: zero-symbol parses surface in stats["parse_errors"] ------
# Before the fix, a file devolving into one tree-sitter ERROR node
# vanished with no signal: parse_errors was never populated.


def test_zero_symbol_cpp_file_flagged_in_parse_errors(store, clang, tmp_path):
  """Zero-symbol files surface as soft warnings, never silent."""
  _write(str(tmp_path), "mystery.h", "struct;\n")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 8)
  package = _package(package_id="local:zeromini", name="zeromini", language="cpp")
  stats = IndexPipeline(store, gateway, package, str(tmp_path),
                        clang_session=clang).run()
  assert stats["parse_errors"], "zero-symbol file must be flagged"
  assert sorted(stats["parse_errors"]) == ["mystery.h"]
  # A clang-empty file lands as a soft parse exception (no result).
  assert "no result" in stats["parse_errors"]["mystery.h"]


def test_clean_package_has_no_parse_errors(store, clang, tmp_path):
  """A well-formed file must NOT land in parse_errors."""
  _write(str(tmp_path), "clean.h", "int clean_function(int v) { return v; }\n")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 8)
  package = _package(package_id="local:cleanmini", name="cleanmini", language="cpp")
  stats = IndexPipeline(store, gateway, package, str(tmp_path),
                        clang_session=clang).run()
  assert stats["parse_errors"] == {}


# --- fix 7: friend declarations with long class-name return types -----
# tree-sitter parses ``friend json_pointer operator/(...)`` as a
# qualified_identifier whose text is ``json_pointer operator/`` (return
# type + name, NO ``::``). The out-of-line member split crashed with
# IndexError when the return type was long enough to trigger the
# ambiguity (nlohmann-json's json_pointer.hpp). Found onboarding that
# fixture; the symbol must stay a free function in the file's namespace.


def test_friend_operator_long_class_name_no_crash():
  """Fix 7 (public seam): friend decl with long return type extracts."""
  source = ("#define NS namespace nlohmann {\n"
            "NS\n"
            "template<typename T>\n"
            "class testxxxxxx12 {\n"
            " public:\n"
            "  testxxxxxx12& operator/=(const testxxxxxx12& p)"
            " { return *this; }\n"
            "  friend testxxxxxx12 operator/(const testxxxxxx12& l,"
            " const testxxxxxx12& r) { return l; }\n"
            "};\n")
  result = parse_one(CppAdapter, "t.hpp", source)
  names = [s.qualified_name for s in result.symbols]
  # clang qualifies the operators by their namespace; the class-level
  # friend operator resolves as the namespace-level free function.
  assert "nlohmann::operator/" in names
  assert "nlohmann::testxxxxxx12::operator/=" in names
  # Both operators are free functions of the file's namespace —
  # no IndexError, no bogus member nesting (the template class
  # itself extracts only under a real namespace, a pre-existing
  # structural limitation the macro-opened files already hit).
  assert not [n for n in names if n.startswith("NS.")]


def test_friend_operator_namespaced_return_type():
  """Namespaced return type in a friend decl: still no crash."""
  source = ("namespace n {\n"
            "template<typename T>\n"
            "class jp {\n"
            " public:\n"
            "  jp& operator/=(const jp& p) { return *this; }\n"
            "  friend jp operator+(const jp& l, const jp& r)"
            " { return l; }\n"
            "};\n"
            "}\n")
  result = parse_one(CppAdapter, "t.hpp", source)
  names = [s.qualified_name for s in result.symbols]
  assert "n::operator+" in names


def test_out_of_line_member_still_method():
  """True out-of-line definitions keep their member classification."""
  result = parse_one(
      CppAdapter,
      "shape.hpp",
      "class Shape {\n public:\n  void helper(void);\n};\nvoid Shape::helper(void) { }\n",
  )
  names = [s.qualified_name for s in result.symbols]
  assert "Shape::helper" in names
