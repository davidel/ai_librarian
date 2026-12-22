"""Go's single registration point: adapter + language profile.

Imported by ``parsing.language_registry.ensure_registered``; importing
it runs both decorators and binds Go's plugin state process-wide.

Go gets its own lane and classification: the module is Go's unit of
name resolution, and go.mod ``require`` paths — not a shared ecosystem
registry — decide what is external. The curated known-module allowlist
follows the profile rule ("a module a coding LLM has certainly seen in
training corpora"): the ubiquitous modules of the Go corpus are listed;
niche modules stay UNLISTED and resolve through the import gate like
Rust's unlisted crates.
"""

from ai_librarian.parsing.go.go_adapter import GoAdapter
from ai_librarian.parsing.language_registry import (
    ModuleClassification,
    register_adapter,
    register_profile,
)

#: Modules a coding LLM has almost certainly seen in training corpora:
#: the flagship third-party Go modules plus golang.org/x sub-repos.
#: The full stdlib needs no entry — it is KNOWN via
#: ``GoAdapter.BUILTIN_ROOTS`` before this hook runs.
_GO_KNOWN_MODULES = frozenset((
    "github.com/gin-gonic/gin",
    "github.com/go-chi/chi",
    "github.com/golang/protobuf",
    "github.com/golang/snappy",
    "github.com/gorilla/mux",
    "github.com/gorilla/websocket",
    "github.com/grpc-ecosystem/grpc-gateway",
    "github.com/jinzhu/gorm",
    "github.com/jhump/protoreflect",
    "github.com/lib/pq",
    "github.com/mattn/go-sqlite3",
    "github.com/pkg/errors",
    "github.com/prometheus/client_golang",
    "github.com/redis/go-redis",
    "github.com/sirupsen/logrus",
    "github.com/spf13/cobra",
    "github.com/spf13/viper",
    "github.com/stretchr/testify",
    "github.com/testcontainers/testcontainers-go",
    "github.com/urfave/cli",
    "go.opentelemetry.io/otel",
    "go.uber.org/zap",
    "golang.org/x/crypto",
    "golang.org/x/exp",
    "golang.org/x/mod",
    "golang.org/x/net",
    "golang.org/x/sync",
    "golang.org/x/sys",
    "golang.org/x/text",
    "golang.org/x/tools",
    "google.golang.org/genproto",
    "google.golang.org/grpc",
    "google.golang.org/protobuf",
    "gopkg.in/yaml.v2",
    "gopkg.in/yaml.v3",
    "gorm.io/gorm",
))


@register_profile
class GoProfile:
  """Curated ecosystem knowledge for Go (see module docstring)."""

  language = "go"

  @staticmethod
  def interpretation():
    """Import snippet shape for prompt surface (Go module import)."""
    return 'import "module/path"'

  @classmethod
  def classify_module(cls, module_root):
    """Classify one module path as KNOWN or UNLISTED.

    Args:
      module_root: The import path as normalized by the adapter
        (verbatim, case-sensitive; the full written path or a ladder
        prefix the gate resolved — both are matched against the
        allowlist and its ``github.com/<org>`` prefixes).

    Returns:
      ModuleClassification: KNOWN if the path or any prefix is in the
      curated set; stdlib is decided earlier via
      ``GoAdapter.BUILTIN_ROOTS`` and arrives here only when the gate
      could not anchor it (UNLISTED is then "no claim", which is
      exactly right there).
    """
    del cls
    candidate = (module_root or "").strip("/")
    if not candidate:
      return ModuleClassification.UNLISTED
    if candidate in _GO_KNOWN_MODULES:
      return ModuleClassification.KNOWN
    for known in _GO_KNOWN_MODULES:
      if candidate.startswith(known + "/"):
        return ModuleClassification.KNOWN
    return ModuleClassification.UNLISTED

  @classmethod
  def known_modules(cls):
    return _GO_KNOWN_MODULES


# Adapter registration comes last (see rust/register.py precedent).
register_adapter(GoAdapter)
