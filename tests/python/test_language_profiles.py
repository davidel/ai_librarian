"""Per-language profile contracts.

The known-module allowlist is deliberately a curated allowlist only:
KNOWN = curated hit, UNLISTED = no claim (stdlib / internal / typo —
the import gate decides). These tests pin that contract per language,
plus the dispatcher's fallback behavior.
"""

from ai_librarian.parsing.language_registry import (
    ModuleClassification,
    ensure_registered,
    profile_for_language,
)


def test_python_roots_classify_known():
  profile = profile_for_language("python")
  assert profile.classify_module("numpy") is ModuleClassification.KNOWN
  assert profile.classify_module("numpy.linalg") is ModuleClassification.KNOWN
  assert profile.classify_module("torch") is ModuleClassification.KNOWN


def test_cpp_roots_classify_known():
  profile = profile_for_language("cpp")
  assert profile.classify_module("std::vector") is ModuleClassification.KNOWN
  assert profile.classify_module("boost") is ModuleClassification.KNOWN
  assert profile.classify_module("Eigen::Matrix3d") is ModuleClassification.KNOWN


def test_unlisted_is_no_claim_not_unknown():
  # stdlib is deliberately not in the allowlist (see the register
  # module docstring): the gate resolves it with sys.stdlib_module_names.
  profile = profile_for_language("python")
  assert profile.classify_module("os") is ModuleClassification.UNLISTED
  assert profile.classify_module("collections.abc") is ModuleClassification.UNLISTED
  # Package-internal names too.
  assert (profile_for_language("cpp").classify_module("geometry::Shape")
          is ModuleClassification.UNLISTED)


def test_empty_input_is_unlisted():
  assert (profile_for_language("python").classify_module("")
          is ModuleClassification.UNLISTED)
  assert (profile_for_language("cpp").classify_module("")
          is ModuleClassification.UNLISTED)


def test_known_modules_expose_curated_lists():
  ensure_registered()
  assert len(profile_for_language("python").known_modules()) > 10
  assert len(profile_for_language("cpp").known_modules()) > 10
  assert "numpy" in profile_for_language("python").known_modules()
  assert "boost" in profile_for_language("cpp").known_modules()
