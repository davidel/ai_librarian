"""Python's single registration point: adapter + language profile.

Imported by ``parsing.language_registry.ensure_registered``; importing
it runs both decorators and binds Python's plugin state process-wide.
The profile's curated known-module allowlist is moved verbatim from the
former ``parsing.registry`` — it now lives with the language it
describes, and extending it stays a review-gated code change.

Python stdlib is deliberately *not* listed: a stdlib import is UNLISTED
here, and the import gate resolves it with ``sys.stdlib_module_names``
(frozen since 3.10; floor is 3.11).
"""

from ai_librarian.parsing.language_registry import (
    LanguageProfile,
    ModuleClassification,
    register_adapter,
    register_profile,
)

_PYTHON_KNOWN_MODULES = frozenset({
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


@register_profile
class PythonProfile(LanguageProfile):
  """Curated Python knowledge: the known external-module allowlist."""

  language = "python"

  @classmethod
  def classify_module(cls, module_root):
    """KNOWN iff the dotted root is in the curated allowlist."""
    root = module_root.split(".")[0]
    return (ModuleClassification.KNOWN
            if root in _PYTHON_KNOWN_MODULES else ModuleClassification.UNLISTED)

  @classmethod
  def known_modules(cls):
    return _PYTHON_KNOWN_MODULES


# Adapter registration comes last so the profile (pure data, no parser
# imports) binds first; the adapter import pulls in tree-sitter lazily
# via its own module.
from ai_librarian.parsing.python.python_adapter import PythonAdapter  # noqa: E402

register_adapter(PythonAdapter)
