"""Language registration: one bootstrap populates adapters + profiles.

Public-interface tests only (the ``parsing.language_registry``
bootstrap and its registry facades); no adapter or profile internals
are poked. Guards the single-registration-point contract: one bootstrap
import/call populates both tables, in canonical order, and further
calls are no-ops.
"""

from ai_librarian.parsing.language_registry import (
    PROFILES,
    REGISTRY,
    LanguageProfile,
    ModuleClassification,
    adapter_classes,
    adapter_for_language,
    canonical_languages,
    ensure_registered,
    get_adapter,
    languages,
    profile_for_language,
)


def test_bootstrap_populates_registry_in_canonical_order():
  registry, profiles = ensure_registered()
  assert registry is REGISTRY
  assert profiles is PROFILES
  # Canonical order = registration order (see ensure_registered's
  # import sequence); languages() and adapter_classes() must agree
  # with canonical_languages() on both content and order.
  assert set(languages()) == {"python", "js", "ts", "cpp", "rust", "go", "sv", "java"}
  assert [cls.LANGUAGE_NAME for cls in adapter_classes()
         ] == ["python", "js", "ts", "cpp", "rust", "go", "sv", "java"]
  assert canonical_languages() == ("python", "js", "ts", "cpp", "rust", "go", "sv",
                                   "java")
  assert languages() == canonical_languages()
  # Every language ships a profile: curated ecosystem knowledge per
  # the profile rule (an LLM-trained corpus allowlist), including the
  # deliberately thin SV list.
  assert (set(PROFILES.language_names()) == {
      "python", "cpp", "js", "ts", "rust", "go", "sv", "java"
  })
  for name in PROFILES.language_names():
    profile_cls = profile_for_language(name)
    assert profile_cls.LANGUAGE == name


def test_bootstrap_is_idempotent():
  ensure_registered()
  before = languages()
  ensure_registered()
  assert languages() == before


def test_extension_and_language_dispatch_after_bootstrap():
  ensure_registered()
  assert get_adapter("module.py") is not None
  assert get_adapter("module.cpp") is not None
  assert get_adapter("header.hpp") is not None
  assert get_adapter("rtl/top.sv") is not None
  assert get_adapter("rtl/defs.svh") is not None
  assert get_adapter("src/main.rs") is not None
  assert get_adapter("cmd/app/main.go") is not None
  assert get_adapter("src/Payment.java") is not None
  assert adapter_for_language("python") is not None
  assert adapter_for_language("cpp") is not None
  assert adapter_for_language("rust") is not None
  assert adapter_for_language("sv") is not None
  assert adapter_for_language("java") is not None
  assert get_adapter("notes.txt") is None


def test_dispatch_agrees_on_adapter_identity():
  ensure_registered()
  for adapter_cls in adapter_classes():
    assert adapter_for_language(adapter_cls.LANGUAGE_NAME) is adapter_cls
    for extension in adapter_cls.EXTENSIONS:
      assert get_adapter(f"file{extension}") is adapter_cls


def test_unknown_tag_profile_falls_back_to_base_language_profile():
  ensure_registered()
  profile = profile_for_language("made_up")
  assert profile is LanguageProfile
  assert (profile.classify_module("whatever") is ModuleClassification.UNLISTED)


def test_unknown_tag_profile_is_unlisted_never_raises():
  assert (profile_for_language("nope").classify_module("numpy")
          is ModuleClassification.UNLISTED)
