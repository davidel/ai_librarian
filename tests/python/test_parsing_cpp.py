"""Tests for the C++ tree-sitter adapter and header/impl merge."""

from ai_librarian.parsing.cpp.cpp_adapter import CppAdapter, merge_header_and_impl
from ai_librarian.parsing.language_registry import get_adapter

from .conftest import parse_one, rootless_adapter


def _extract(source, path="pkg/mod.cpp"):
  return parse_one(CppAdapter, path, source)


def test_get_adapter_routes_cpp_files():
  assert get_adapter("a/b/mod.cpp") is CppAdapter
  assert get_adapter("a/b/mod.hpp") is CppAdapter
  assert get_adapter("a/b/mod.py") is not CppAdapter


def test_extract_cpp_header_context_and_globals():
  source = '''
#include <vector>
#include "geometry/shape.hpp"
#define MAX_LEVEL 8
#define LOG(x) do { } while (0)
using namespace std;
namespace npkt {
constexpr double kPi = 3.14159;
const int kTimeoutMs = 250;
enum class Mode { kFast = 2, kSlow };
enum Color { RED, GREEN = 5 };
int total = 5;
void run(int x);
}
'''
  result = _extract(source)
  header = result.module_header
  assert header.import_lines == ['#include <vector>', '#include "geometry/shape.hpp"']
  assert header.using_directives == ["using namespace std"]
  by_name = {s.qualified_name: s for s in result.symbols if s.kind == "global"}
  # Value defines, namespace-scope const/constexpr.
  assert "MAX_LEVEL" in by_name
  assert "npkt::kPi" in by_name
  assert "npkt::kTimeoutMs" in by_name
  # Enumerators with C++ sequential semantics.
  assert by_name["npkt::Mode::kFast"].signature == "kFast = 2"
  assert by_name["npkt::Mode::kSlow"].signature == "kSlow"
  assert by_name["npkt::Color::RED"].signature == "RED"
  assert by_name["npkt::Color::GREEN"].signature == "GREEN = 5"
  # Header pairs carry the values for the prompt context.
  pairs = dict(header.constants)
  assert pairs["kPi"] == "3.14159"
  assert pairs["MAX_LEVEL"] == "8"
  assert pairs["kFast"] == "kFast = 2"
  # Namespace-scope bindings ARE symbols under clang (initializers and
  # all); `total` carries kind "global" like the const/constexpr rows.
  assert by_name["npkt::total"].kind == "global"
  run = next(s for s in result.symbols if s.qualified_name == "npkt::run")
  assert run.kind == "function"
  assert run.has_body is False
  # C++ constants keep kind "global" -- scope, not constness.
  # Enumerators are qualified by namespace (the enum type name shows
  # up in the signature label, e.g. `const Mode::kFast = 2`).
  assert by_name["npkt::kPi"].kind == "global"
  assert by_name["MAX_LEVEL"].kind == "global"
  assert by_name["npkt::Mode::kFast"].kind == "global"
  assert by_name["npkt::Color::RED"].kind == "global"
  assert by_name["npkt::Color::GREEN"].kind == "global"
  assert by_name["npkt::Mode::kFast"].signature == "kFast = 2"
  assert by_name["npkt::Color::GREEN"].signature == "GREEN = 5"


def test_extract_free_function_struct_and_namespaced_class():
  result = _extract("""
namespace geometry {
int free_fn(int x) { return x + 1; }

struct Point {
  int x;
  int y;
};

class Shape {
 public:
  virtual double area() const = 0;
  double helper() { return area(); }
  static int count();
};
}
""")
  by_name = {s.qualified_name: s for s in result.symbols}
  assert set(by_name) == {
      "geometry::free_fn",
      "geometry::Point",
      "geometry::Shape",
      "geometry::Shape::area",
      "geometry::Shape::helper",
      "geometry::Shape::count",
  }
  assert by_name["geometry::Point"].kind == "struct"
  assert by_name["geometry::Shape"].kind == "class"
  # Namespace and members both join with ``::`` (clang's semantic
  # parent chain); the dotted-member scheme left with the tree-sitter
  # path.
  assert by_name["geometry::Shape::area"].kind == "method"
  assert (by_name["geometry::Shape::area"].parent_symbol_id == "|geometry::Shape")
  # Body-less declarations flagged for the header/impl merge.
  assert by_name["geometry::Shape::area"].has_body is False
  assert by_name["geometry::Shape::helper"].has_body is True


def test_template_primary_extracted_once():
  result = _extract("""
template <typename T>
T clamp_val(T v) { return v; }
""")
  assert [s.qualified_name for s in result.symbols] == ["clamp_val"]
  assert result.symbols[0].signature == "template < typename T >"


def test_include_split_system_vs_local():
  result = _extract(
      """
#include <vector>
#include <boost/optional.hpp>
#include "geometry/point.hpp"
#include "util.hpp"
""",
      path="pkg/mod.hpp",
  )
  imports = result.module_imports.to_dict()
  assert imports["imports"]["cpp_system"] == ["<boost/optional.hpp>", "<vector>"]
  assert imports["imports"]["cpp_local"] == ["geometry/point.hpp", "util.hpp"]
  assert imports["bindings"] == []


def test_call_classification_attribute_namespace_plain():
  result = _extract("""
namespace geom {
int helper(int x) { return x; }
struct Box {
  int vol() { return volume(); }
  static int tag() { return 7; }
};
int use() {
  Box b;
  return b.vol() + Box::tag() + helper(1) + geom::helper(2);
}
}
""")
  use = next(s for s in result.symbols if s.qualified_name == "geom::use")
  kinds = {(c.call_kind, c.callee_name, c.receiver) for c in use.calls}
  assert ("attribute", "vol", "b") in kinds
  assert ("plain", "helper", "") in kinds
  # clang resolves every call's referenced declaration, so the
  # namespace/qualified forms stay ``plain`` and carry the resolved
  # ``declared_path`` the graph stage consumes directly.
  by_callee = {}
  for c in use.calls:
    by_callee.setdefault((c.call_kind, c.callee_name, c.receiver), c.declared_path)
  assert by_callee[("plain", "tag", "")] == "geom::Box::tag"
  assert by_callee[("plain", "helper", "")] == "geom::helper"
  # ``geom::helper(2)`` re-resolves to the same declaration.
  assert by_callee[("plain", "helper", "")].count("geom::helper") >= 1
  assert ("namespace", "geom::helper", "") not in kinds


def test_out_of_line_definition_maps_to_member_name():
  result = _extract("""
class W {
  int m();
};
int W::m() { return 1; }
""")
  by_name = {s.qualified_name: s for s in result.symbols}
  assert "W::m" in by_name
  merged = by_name["W::m"]
  assert merged.kind == "method"
  assert merged.parent_symbol_id == "|W"
  assert merged.has_body is True


def test_merge_pairs_header_decl_with_impl_def():
  header_src = """
#pragma once
namespace geometry {
class Shape {
 public:
  double helper() { return area(); }
  static int count();
  double area();
};
}
"""
  impl_src = """
#include "geometry/shape.hpp"
int geometry::Shape::count() { return 0; }
double geometry::Shape::area() { return 1.0; }
"""
  header = parse_one(CppAdapter,
                     "geometry/shape.hpp",
                     header_src,
                     extra={"geometry/shape.cpp": impl_src})
  impl = parse_one(CppAdapter,
                   "geometry/shape.cpp",
                   impl_src,
                   extra={"geometry/shape.hpp": header_src})
  merged = {s.qualified_name: s for s in merge_header_and_impl([header, impl])}
  assert set(merged) == {
      "geometry::Shape",
      "geometry::Shape::helper",
      "geometry::Shape::count",
      "geometry::Shape::area",
  }
  count = merged["geometry::Shape::count"]
  assert count.has_body is True
  # coordinates = definition, decl_coordinates = header decl.
  assert count.decl_coordinates == ("geometry/shape.hpp", 7, 7)
  assert count.relative_path == "geometry/shape.cpp"
  area = merged["geometry::Shape::area"]
  assert area.decl_coordinates == ("geometry/shape.hpp", 8, 8)


def test_merge_keeps_unpaired_declaration():
  header = parse_one(
      CppAdapter,
      "a.hpp",
      "class A {\n  int never_defined();\n};\n",
  )
  merged = merge_header_and_impl([header])
  assert len(merged) == 2  # class + dangling decl (kept, not dropped)
  dangling = next(s for s in merged if s.qualified_name == "A::never_defined")
  assert dangling.has_body is False
  assert dangling.decl_coordinates is None


def test_merge_is_order_independent():
  header = parse_one(CppAdapter,
                     "a.hpp",
                     "class A {\n  int m();\n};\n",
                     extra={"a.cpp": "int A::m() { return 1; }\n"})
  impl = parse_one(CppAdapter,
                   "a.cpp",
                   '#include "a.hpp"\nint A::m() { return 1; }\n',
                   extra={"a.hpp": "class A {\n  int m();\n};\n"})
  forward = merge_header_and_impl([header, impl])
  backward = merge_header_and_impl([impl, header])
  assert {
      s.qualified_name: s.decl_coordinates for s in forward
  } == {
      s.qualified_name: s.decl_coordinates for s in backward
  }


def test_structural_leading_comments_attach_only_when_adjacent():
  result = _extract("""
namespace npkt {

// Detached docs (blank line below).


/// Computes the tax.
/// Second line.
double tax(double net);

/** Block docs. */
double block(double y);

// Plain lead.
int plain(int x);

/// Shape docs.
class Shape {
 public:
  /// Area docs.
  virtual double area() const = 0;
  // Equals docs.
  bool equals(const Shape& other) const;
};

// Const docs.
constexpr int kMax = 42;

enum Color {
  // Red docs.
  kRed = 1,
  kBlue = 2,
};

// Macro docs.
#define ANSWER 42

/// Template docs.
template <typename T>
T twice(T v) { return v * 2; }

}
""")
  by_name = {s.qualified_name: s for s in result.symbols}
  tax = by_name["npkt::tax"]
  assert tax.kind == "function"
  assert tax.has_body is False
  assert tax.leading_comments == "Computes the tax.\nSecond line."
  assert by_name["npkt::block"].leading_comments == "Block docs."
  assert by_name["npkt::plain"].leading_comments == "Plain lead."
  assert by_name["npkt::Shape"].leading_comments == "Shape docs."
  assert by_name["npkt::Shape::area"].leading_comments == "Area docs."
  assert by_name["npkt::Shape::equals"].leading_comments == "Equals docs."
  assert by_name["npkt::kMax"].leading_comments == "Const docs."
  assert by_name["npkt::Color::kRed"].leading_comments == "Red docs."
  assert by_name["npkt::Color::kBlue"].leading_comments == ""
  assert by_name["ANSWER"].leading_comments == "Macro docs."
  assert by_name["npkt::twice"].leading_comments == "Template docs."


def test_merge_pairs_free_function_and_folds_header_comments():
  header = parse_one(
      CppAdapter,
      "geo/shape.hpp",
      """
#pragma once
/// Computes the area from a radius.
double area(double r);
""",
  )
  impl = parse_one(
      CppAdapter,
      "geo/shape.cpp",
      """
#include "geo/shape.hpp"
double area(double r) { return 3.14 * r * r; }
""",
  )
  merged = {s.qualified_name: s for s in merge_header_and_impl([header, impl])}
  assert set(merged) == {"area"}
  area = merged["area"]
  assert area.has_body is True
  assert area.leading_comments == "Computes the area from a radius."
  assert area.decl_coordinates == ("geo/shape.hpp", 4, 4)


def test_merge_definition_comments_beat_header_comments():
  header = parse_one(
      CppAdapter,
      "geo/shape.hpp",
      """
#pragma once
/// Header docs.
double area(double r);
""",
  )
  impl = parse_one(
      CppAdapter,
      "geo/shape.cpp",
      """
// Definition docs win.
double area(double r) { return 3.14 * r * r; }
""",
  )
  merged = {s.qualified_name: s for s in merge_header_and_impl([header, impl])}
  assert merged["area"].leading_comments == "Definition docs win."


def test_merge_never_pairs_ambiguous_overloads():
  header = parse_one(
      CppAdapter,
      "geo/shape.hpp",
      """
#pragma once
/// Int overload docs.
int convert(int x);
/// Double overload docs.
double convert(double x);
""",
  )
  impl = parse_one(
      CppAdapter,
      "geo/shape.cpp",
      """
#include "geo/shape.hpp"
int convert(int x) { return x; }
""",
  )
  merged = merge_header_and_impl([header, impl])
  converts = [s for s in merged if s.qualified_name == "convert"]
  # Two declarations + one definition: no pairing, nothing dropped,
  # and no decl span or foreign comment lands on the definition.
  assert len(converts) == 3
  definition = next(s for s in converts if s.has_body)
  assert definition.decl_coordinates is None
  assert definition.leading_comments == ""


def test_local_module_names_register_include_root_relative_chains():
  # The include root is the include-form evidence: files below an
  # ``include/`` segment are included as everything below that
  # segment, so those chains must be registered as case-1 anchors.
  anchors = rootless_adapter(CppAdapter).local_module_names(
      "fubar/include/foo/baz/bar.h", "fubar")
  assert "foo/baz/bar.h" in anchors
  assert "foo/baz" in anchors
  assert "foo" in anchors
  # The workspace-relative chains stay registered for flat layouts.
  assert "fubar" in anchors
  assert "fubar/include/foo" in anchors


def test_local_module_names_flat_layout_unchanged():
  # Workspace root IS the include root (fmt, pybind11 fixtures).
  anchors = rootless_adapter(CppAdapter).local_module_names("detail/common.h",
                                                            "pybind11")
  assert anchors == {"detail", "detail/common.h"}


def test_is_builtin_import_by_existence():
  # The probe result decides: whatever exists under a real system dir
  # is case 2; a fabricated set keeps the test hermetic.
  dirs = ("/tmp/fake-sysroot/usr/include", "/tmp/fake-sysroot/include")
  assert CppAdapter.is_builtin_import(
      "<sanitizer/asan_interface.h>",
      CppAdapter.import_roots("<sanitizer/asan_interface.h>"), dirs) is False
  assert CppAdapter.is_builtin_import("<linux/fs.h>",
                                      CppAdapter.import_roots("<linux/fs.h>"),
                                      dirs) is False
  # Quoted includes never classify as system regardless of existence.
  assert CppAdapter.is_builtin_import('"linux/fs.h"',
                                      CppAdapter.import_roots('"linux/fs.h"'),
                                      dirs) is False


def test_is_builtin_import_falls_back_to_compiler_internal_names():
  # No probed toolchain: the compiler-internal set keeps <bits/...>
  # and friends KNOWN (same contract as the old static list).
  assert CppAdapter.is_builtin_import("<bits/stdc++.h>",
                                      CppAdapter.import_roots("<bits/stdc++.h>"),
                                      None) is True
  assert CppAdapter.is_builtin_import(
      "<sanitizer/asan_interface.h>",
      CppAdapter.import_roots("<sanitizer/asan_interface.h>"), None) is False
