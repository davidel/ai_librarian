"""C++'s single registration point: adapter + language profile.

Imported by ``parsing.language_registry.ensure_registered``; importing
it runs both decorators and binds C++'s plugin state process-wide.
The profile's curated known-module allowlist is moved verbatim from the
former ``parsing.registry`` — it now lives with the language it
describes, and extending it stays a review-gated code change.

C++ standard headers (``<vector>``, ``<string>``, etc.) ARE listed
because libclang can't distinguish them from third-party system headers
without a probed toolchain — the profile provides the definitive
signal, and the gate can still treat std headers separately (they need
no install spec).
"""

from ai_librarian.parsing.language_registry import (
    LanguageProfile,
    ModuleClassification,
    register_adapter,
    register_profile,
)

_CPP_KNOWN_MODULES = frozenset({
    # ``std`` is included because ``std::`` qualification is unambiguous
    # evidence of ecosystem code (unlike a bare ``os`` in Python, which
    # could be an internal module of the same name); the gate can still
    # treat std headers separately (they need no install spec).
    "std",
    "boost",
    "Eigen",
    "fmt",
    "nlohmann",
    "spdlog",
    "gsl",
    "absl",
    "folly",
    "CTRE",
    "catch2",
    "gtest",
    "gmock",
    "protobuf",
    "grpc",
    "opencv2",
    "opencv4",
    "opencv",
    "vtk",
    "TBB",
    "concurrentqueue",
    "pybind11",
    "nanobind",
    "inja",
    "jsoncpp",
})


@register_profile
class CppProfile(LanguageProfile):
  """Curated C++ knowledge: the known external-module allowlist."""

  language = "cpp"

  @classmethod
  def classify_module(cls, module_root):
    """KNOWN iff the ``::``-split root is in the curated allowlist."""
    root = module_root.split("::")[0]
    return (ModuleClassification.KNOWN
            if root in _CPP_KNOWN_MODULES else ModuleClassification.UNLISTED)

  @classmethod
  def known_modules(cls):
    return _CPP_KNOWN_MODULES


# Adapter registration comes last so the profile (pure data, no parser
# imports) binds first; the adapter import pulls in libclang bindings
# lazily via its own module.
from ai_librarian.parsing.cpp.cpp_adapter import CppAdapter  # noqa: E402

register_adapter(CppAdapter)
