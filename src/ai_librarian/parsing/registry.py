"""Known-ecosystem registry.

Classifies import strings as KNOWN vs UNLISTED against curated lists of
ecosystem packages. This is deliberately an **allowlist only**: a hit is
strong evidence of "external dependency, known metadata", while a miss
(UNLISTED) is *not* evidence of anything — it could be a stdlib module,
an internal module, or a typo. Resolving UNLISTED imports into
INTERNAL (package-internal module) vs EXTERNAL is the Phase 3
import-resolution gate's job; the registry never decides INTERNAL vs
EXTERNAL — it only says "this root is a known external package."

Registry structure:

  _PYTHON_ECOSYSTEM: frozenset of PyPI package names (numpy, pandas,
    torch, requests, ...). Curated allowlist — not comprehensive.
  _CPP_ECOSYSTEM: frozenset of C++ library names (boost, eigen, ...).
  _LANGUAGE_HEADERS: frozenset of C++ standard library headers
    (vector, string, iostream, ...) — always KNOWN by definition.

Classification verdicts:

  KNOWN   -> root is in the registry; record edge, no indexing,
             no websearch. The LLM knows it.
  UNLISTED -> root not in registry; the Phase 3 gate decides
             INTERNAL (same package / already indexed) vs EXTERNAL
             (needs discovery or websearch).

Why stdlib is NOT listed: Python stdlib imports are UNLISTED here, and
the Phase 3 gate resolves them with `sys.stdlib_module_names` (frozen
since Python 3.10, matching `requires-python >= 3.10`). Listing them
here would be redundant and could diverge from the interpreter's
actual stdlib.

C++ standard headers (`<vector>`, `<string>`, etc.) ARE listed because
libclang can't distinguish them from third-party system headers without
a probed toolchain — the registry provides the definitive signal.

Why curated lists and not a live PyPI/npm index query? Indexing
runs offline against a local repo snapshot; a live query would make
classification non-deterministic and untestable in CI. The lists below
are frozen; extending them is a review-gated code change, which doubles
as a curation checkpoint.
"""

import enum

__all__ = ["EcosystemClassification", "KnownEcosystemRegistry"]


class EcosystemClassification(enum.Enum):
  """Verdict of a registry lookup.

  Attributes:
    KNOWN: The import root matches a curated ecosystem entry.
    UNLISTED: No match — stdlib, internal, typo, or genuinely unknown;
      the registry makes no claim, the Phase 3 gate resolves it.
  """

  KNOWN = enum.auto()
  UNLISTED = enum.auto()


# Curated ecosystem lists. Frozen: extensions are review-gated code
# changes (see module docstring). Keys are the *import roots* the
# registry matches (``numpy.linalg`` matches "numpy").
#
# Python stdlib is deliberately *not* listed: a stdlib import is
# UNLISTED here, and the Phase 3 gate resolves it with
# sys.stdlib_module_names (frozen since 3.10 — fits requires-python).
_PYTHON_ECOSYSTEM = frozenset({
    # scientific / data
    "numpy",
    "scipy",
    "pandas",
    "torch",
    "tensorflow",
    "jax",
    "sklearn",
    "skimage",
    "statsmodels",
    "sympy",
    "networkx",
    # web / serialization
    "requests",
    "httpx",
    "httpcore",
    "h11",
    "anyio",
    "aiohttp",
    "flask",
    "fastapi",
    "django",
    "starlette",
    "pydantic",
    "jsonschema",
    "yaml",
    "toml",
    "tomlkit",
    # typing / compat shims imported at module level by ecosystem
    # libraries (pydantic v1 pins the dataclass_transform/Annotated
    # API there): KNOWN keeps the gate from demanding a provider.
    "typing_extensions",
    # infra / tooling
    "click",
    "typer",
    "rich",
    "tqdm",
    "pytest",
    "hypothesis",
    "mypy",
    "sqlalchemy",
    "alembic",
    "celery",
    "redis",
    "pymongo",
    "psycopg2",
    "boto3",
    # build / packaging
    "setuptools",
    "wheel",
    "cffi",
    "cython",
})

_CPP_ECOSYSTEM = frozenset({
    # ``std`` is included because ``std::`` qualification is unambiguous
    # evidence of ecosystem code (unlike a bare ``os`` in Python, which
    # could be an internal module of the same name); the Phase 3 gate
    # can still treat std headers separately (they need no install spec).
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

_PYTHON_ROOTS = _PYTHON_ECOSYSTEM
_CPP_ROOTS = _CPP_ECOSYSTEM


class KnownEcosystemRegistry:
  """Curated allowlist of ecosystem import roots.

  All methods are static: the registry is stateless configuration, not a
  service — instantiating it would suggest per-instance curation, which
  we do not support (see module docstring).
  """

  @staticmethod
  def classify(import_string):
    """Classify one import string against both curated lists.

    Args:
      import_string: Dotted Python root (``numpy.linalg``) or a C++
        namespace root already reduced to its leftmost segment
        (``std``, ``boost``). Only the root segment is matched, so
        passing a longer string is tolerated but never changes the
        verdict — callers should pass what the adapters normalized.

    Returns:
      EcosystemClassification: KNOWN or UNLISTED (never raises; empty
      input is UNLISTED).
    """
    if not import_string:
      return EcosystemClassification.UNLISTED
    root = import_string.split(".")[0].split("::")[0]
    if root in _PYTHON_ROOTS or root in _CPP_ROOTS:
      return EcosystemClassification.KNOWN
    return EcosystemClassification.UNLISTED

  @staticmethod
  def classify_cpp(qualified_name):
    """Classify a C++ qualified name by its leftmost ``::`` segment.

    Args:
      qualified_name: e.g. ``std::vector``, ``geometry::Shape``.

    Returns:
      EcosystemClassification: KNOWN if the leftmost segment is a
      registered C++ root (``std`` included — see list comment), else
      UNLISTED.
    """
    if not qualified_name:
      return EcosystemClassification.UNLISTED
    root = qualified_name.split("::")[0]
    if root in _CPP_ROOTS:
      return EcosystemClassification.KNOWN
    return EcosystemClassification.UNLISTED

  @staticmethod
  def stats():
    """Sizes of the curated lists (exposed for tests and curation checks).

    Returns:
      dict: ``{"python_roots": int, "cpp_roots": int}``.
    """
    return {
        "python_roots": len(_PYTHON_ROOTS),
        "cpp_roots": len(_CPP_ROOTS),
    }
