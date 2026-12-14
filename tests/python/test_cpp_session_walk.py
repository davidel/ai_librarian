"""Walker-fix tests: enums, ctors/dtors, definition-preferring fold.

The clang walk previously dropped every cursor kind outside
``KIND_MAP``: named enums, out-of-line constructor/destructor
definitions, and using-declarations never emitted a symbol, and
same-USR declaration rows (friend/forward declarations) could win
attribution over the real definition by lexical file order — abseil's
``friend class absl::Mutex`` in per_thread_sem.h was carrying the
headline symbol while mutex.h's definition got a ``#3`` suffix. These
tests pin the fixed behavior through the public session/backend APIs.
"""

import pytest

from ai_librarian.parsing.cpp.clang_ng_backend import ClangBackend, ClangUnavailable
from ai_librarian.parsing.cpp.clang_session import ClangSession


@pytest.fixture(scope="module")
def clang():
  """One ClangSession per module; skips when libclang is unavailable."""
  session = ClangSession()
  try:
    session.toolchain_prefix()
  except ClangUnavailable as exc:
    pytest.skip(f"libclang unavailable: {exc}")
  return session


ENUM_USING_SRC = """\
namespace shop {
enum Color { kRed, kGreen };
using std::string;
using Priced = double;
typedef double Weight;
class Basket {
 public:
  using Base = Priced;
  Basket();
  ~Basket();
  double total();
};
inline Basket::Basket() {}
inline Basket::~Basket() {}
inline double Basket::total() { return 0.0; }
}
"""


def _write(tmp_path, name, text):
  path = tmp_path / name
  path.write_text(text, encoding="utf-8")
  return str(path)


def test_enum_and_aliases_emit_as_globals(tmp_path):
  """Named enums + type aliases land as kind 'global' rows."""
  root = str(tmp_path)
  backend = ClangBackend()
  path = _write(tmp_path, "shop.h", ENUM_USING_SRC)
  result = backend.parse_file(path, ENUM_USING_SRC, package_root=root)
  by_name = {s.qualified_name: s for s in result.symbols}
  assert "shop::Color" in by_name
  assert by_name["shop::Color"].kind == "global"
  assert "shop::Priced" in by_name
  assert "shop::Weight" in by_name


def test_out_of_line_ctors_dtors_emit(tmp_path):
  """Out-of-line CONSTRUCTOR/DESTRUCTOR cursors emit as methods."""
  root = str(tmp_path)
  backend = ClangBackend()
  source = ("class Widget {\n"
            " public:\n"
            "  Widget();\n"
            "  ~Widget();\n"
            "  void spin();\n"
            "};\n"
            "Widget::Widget() {}\n"
            "Widget::~Widget() {}\n"
            "void Widget::spin() {}\n")
  path = _write(tmp_path, "widget.h", source)
  result = backend.parse_file(path, source, package_root=root)
  names = {s.qualified_name for s in result.symbols}
  assert "Widget::Widget" in names
  assert "Widget::~Widget" in names
  assert "Widget::spin" in names


def test_friend_decl_yields_attribution_to_definition(clang, tmp_path):
  """A friend/forward row must not carry the id; the definition wins."""
  header = ("class Locked;\n"
            "class Mutex {\n"
            " public:\n"
            "  Mutex();\n"
            "  void Lock();\n"
            "};\n"
            "struct Friender {\n"
            "  friend class Mutex;\n"
            "};\n")
  impl = ("#include \"mutex.h\"\n"
          "Mutex::Mutex() {}\n"
          "void Mutex::Lock() {}\n")
  root = str(tmp_path)
  _write(tmp_path, "mutex.h", header)
  _write(tmp_path, "friender.h", "struct Friender {\n"
         "  friend class Mutex;\n"
         "};\n")
  _write(tmp_path, "mutex.cc", impl)
  session = ClangSession()
  outcome = session.parse_package(root, cache_dir=None)
  mutex = [s for s in outcome.symbols if s.qualified_name == "Mutex"]
  assert len(mutex) == 1
  assert mutex[0].relative_path == "mutex.h"


def test_definition_wins_over_header_decl(clang, tmp_path):
  """Out-of-line dtor definition re-attributes over the header decl."""
  header = "class Flag {\n public:\n  ~Flag();\n};\n"
  impl = ("#include \"flag.h\"\n"
          "Flag::~Flag() {}\n")
  root = str(tmp_path)
  _write(tmp_path, "flag.h", header)
  _write(tmp_path, "flag.cc", impl)
  session = ClangSession()
  outcome = session.parse_package(root, cache_dir=None)
  dtors = [s for s in outcome.symbols if s.qualified_name == "Flag::~Flag"]
  assert len(dtors) == 1
  assert dtors[0].relative_path == "flag.cc"


def test_overloads_keep_distinct_ids(clang, tmp_path):
  """Genuinely distinct USRs (overloads) survive the fold separately."""
  source = ("namespace util {\n"
            "int load(const char* key);\n"
            "int load(const char* key, int fallback);\n"
            "}  // namespace util\n")
  root = str(tmp_path)
  _write(tmp_path, "util.h", source)
  session = ClangSession()
  outcome = session.parse_package(root, cache_dir=None)
  loads = [
      s.qualified_name
      for s in outcome.symbols
      if s.qualified_name.startswith("util::load")
  ]
  assert len(loads) == 2, loads


def test_session_with_body_contract(clang, tmp_path):
  """Callables from the session keep the has_body callable contract."""
  root = str(tmp_path)
  _write(tmp_path, "one.h", "class A { public: void go(); };\n")
  _write(tmp_path, "two.cc", "#include \"one.h\"\nvoid A::go() {}\n")
  session = ClangSession()
  outcome = session.parse_package(root, cache_dir=None)
  for s in outcome.symbols:
    if s.kind in ("function", "method"):
      assert isinstance(s.has_body, bool)


def test_enum_constant_uses_stay_absent(clang, tmp_path):
  """Enumerators and using-*directives* stay unemitted by design."""
  source = ("enum Level { kLow, kHigh };\n"
            "using namespace std;\n")
  root = str(tmp_path)
  _write(tmp_path, "level.h", source)
  session = ClangSession()
  outcome = session.parse_package(root, cache_dir=None)
  names = {s.qualified_name for s in outcome.symbols}
  assert "kLow" not in names
  assert "std" not in names


def test_class_scope_using_declares_member(clang, tmp_path):
  """Class-scope using-declarations emit (USING_DECLARATION cursors)."""
  source = ("struct Base { void go(); };\n"
            "struct Host : Base {\n"
            "  using Base::go;\n"
            "};\n")
  root = str(tmp_path)
  _write(tmp_path, "host.h", source)
  session = ClangSession()
  outcome = session.parse_package(root, cache_dir=None)
  names = {s.qualified_name for s in outcome.symbols}
  assert "Host::go" in names
