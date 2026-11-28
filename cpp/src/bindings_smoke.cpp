// Phase 1 pybind11 smoke module (plan §2.2): proves the
// Python<->C++ binding toolchain end to end. Real acceleration
// modules (AST/graph hot paths) plug into the same build pattern.
#include <pybind11/pybind11.h>
#include <string>

namespace py = pybind11;

namespace {

int add(int a, int b) { return a + b; }

std::string version() { return "0.1.0"; }

}  // namespace

PYBIND11_MODULE(_phase1_smoke, m) {
  m.doc() = "ai_librarian Phase 1 pybind11 toolchain smoke module";
  m.def("add", &add, py::arg("a"), py::arg("b"),
        "Return the sum of two integers.");
  m.def("version", &version, "Return the ai_librarian version string.");
}
