"""SystemVerilog's single registration point: adapter + language profile.

Imported by ``parsing.language_registry.ensure_registered``. The
``std``/``uvm_pkg`` builtin rungs stay on ``SvAdapter.BUILTIN_ROOTS`` —
parsing behavior, not curated ecosystem knowledge. The profile's
allowlist is deliberately thin: SystemVerilog's third-party ecosystem
is methodology libraries and a handful of open-source verification
frameworks, all of which a coding LLM has seen in training corpora.
Extending it stays a review-gated code change.
"""

from ai_librarian.parsing.language_registry import (
    ModuleClassification,
    register_adapter,
    register_profile,
)

#: Packages a coding LLM has almost certainly seen in training corpora.
#: Deliberately thin — SV has no npm-scale ecosystem. ``uvm_pkg``/
#: ``std`` are deliberately absent: they are KNOWN via
#: ``SvAdapter.BUILTIN_ROOTS`` before this hook runs, and listing them
#: here would double-claim a builtin-owned root. Package imports root
#: at the first ``::`` segment, so entries are bare package names.
_SV_KNOWN_PACKAGES = frozenset((
    # Open-source verification frameworks
    "svunit",
    "svunit_uvm_mock_pkg",
    "cl_knobs_pkg",
    "cv32e40p_pkg",
    "riscv_instr_pkg",
    # Common open-source VIP / utility packages
    "axi_pkg",
    "axi_test",
    "axi_lite_pkg",
    "axi_stream_pkg",
    "common_cells_pkg",
    "apb_pkg",
    "i2c_pkg",
    "spi_pkg",
    "gpio_pkg",
    "uart_pkg",
    "timer_pkg",
    "wdt_pkg",
    "plic_pkg",
    "cluster_pkg",
    "periph_bus_pkg",
    "assertions_pkg",
    "fsm_pkg",
    "mem_pkg",
    "csr_pkg",
    "chip_specific_pkg",
))


@register_profile
class SvProfile:
  """SystemVerilog's import classification profile: thin package allowlist.

  Package imports root at the first ``::`` segment (``uvm_pkg::run_test``
  → ``uvm_pkg``); classify_module is called with that bare root on the
  dominant path. The optional ``"sv:"`` prefix (lane-key shape) is
  stripped defensively, mirroring the JS ``"js:"`` handling.
  """

  LANGUAGE = "sv"

  @classmethod
  def classify_module(cls, module_root):
    """Curated allowlist hit → KNOWN; anything else → UNLISTED."""
    candidate = (module_root or "").strip()
    if candidate.startswith("sv:"):
      candidate = candidate[len("sv:"):].strip()
    return (ModuleClassification.KNOWN
            if candidate in _SV_KNOWN_PACKAGES else ModuleClassification.UNLISTED)

  @classmethod
  def known_modules(cls):
    return _SV_KNOWN_PACKAGES


# Adapter registration comes last (see python/register.py precedent);
# the adapter import pulls in pyslang bindings lazily via its own module.
from ai_librarian.parsing.sv.sv_adapter import SvAdapter  # noqa: E402

register_adapter(SvAdapter)
