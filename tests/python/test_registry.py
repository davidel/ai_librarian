"""Tests for the KnownEcosystemRegistry (plan §5.4.2).

The registry is an allowlist only: KNOWN = curated hit, UNLISTED = no
claim (stdlib / internal / typo — Phase 3's gate decides). These tests
pin that contract.
"""

from ai_librarian.parsing.registry import (
    EcosystemClassification,
    KnownEcosystemRegistry,
)


def test_python_roots_classify_known():
  assert KnownEcosystemRegistry.classify("numpy") is EcosystemClassification.KNOWN
  assert (KnownEcosystemRegistry.classify("numpy.linalg")
          is EcosystemClassification.KNOWN)
  assert KnownEcosystemRegistry.classify("torch") is EcosystemClassification.KNOWN


def test_cpp_roots_classify_known():
  assert (KnownEcosystemRegistry.classify_cpp("std::vector")
          is EcosystemClassification.KNOWN)
  assert KnownEcosystemRegistry.classify_cpp("boost") is EcosystemClassification.KNOWN
  assert (KnownEcosystemRegistry.classify_cpp("Eigen::Matrix3d")
          is EcosystemClassification.KNOWN)


def test_unlisted_is_no_claim_not_unknown():
  # stdlib is deliberately not in the registry (see module docstring):
  # the Phase 3 gate resolves it with sys.stdlib_module_names.
  assert KnownEcosystemRegistry.classify("os") is EcosystemClassification.UNLISTED
  assert (KnownEcosystemRegistry.classify("collections.abc")
          is EcosystemClassification.UNLISTED)
  # Package-internal names too.
  assert (KnownEcosystemRegistry.classify_cpp("geometry::Shape")
          is EcosystemClassification.UNLISTED)


def test_empty_input_is_unlisted():
  assert KnownEcosystemRegistry.classify("") is EcosystemClassification.UNLISTED
  assert (KnownEcosystemRegistry.classify_cpp("") is EcosystemClassification.UNLISTED)


def test_registry_stats_shape():
  stats = KnownEcosystemRegistry.stats()
  assert set(stats) == {"python_roots", "cpp_roots"}
  assert stats["python_roots"] > 10
  assert stats["cpp_roots"] > 10
