"""Java's single registration point: adapter + language profile.

Imported by ``parsing.language_registry.ensure_registered``; importing
it runs both registrations and binds Java's plugin state process-wide.

JDK runtime roots (``java.*``/``javax.*``/``jdk.*``/``com.sun.*``)
stay builtin via ``JavaAdapter.BUILTIN_ROOTS`` — parsing behavior, not
curated ecosystem knowledge. The profile's allowlist covers the
third-party ecosystem instead, and extending it stays a review-gated
code change.
"""

from ai_librarian.parsing.language_registry import (
    ModuleClassification,
    register_adapter,
    register_profile,
)

#: Modules a coding LLM has almost certainly seen in training corpora:
#: the flagship third-party Java libraries, by their root package.
#: JDK runtime packages need no entry — they are KNOWN via
#: ``JavaAdapter.BUILTIN_ROOTS`` before this hook runs. Prefix entries
#: deliberately cover sub-artifacts (``org.springframework`` matches
#: ``org.springframework.boot`` and ``org.springframework.web``; the
#: import ladder anchors at the root either way).
_JAVA_KNOWN_MODULES = frozenset((
    # Spring ecosystem
    "org.springframework",
    "org.springframework.boot",
    "org.springframework.security",
    "org.springframework.data",
    "org.springframework.cloud",
    "org.springframework.amqp",
    "org.springframework.integration",
    "org.springframework.batch",
    # Google
    "com.google.common",
    "com.google.gson",
    "com.google.inject",
    "com.google.protobuf",
    "com.google.dagger",
    "com.google.errorprone",
    # Jackson / JSON / YAML
    "com.fasterxml.jackson",
    "com.fasterxml.jackson.core",
    "com.fasterxml.jackson.databind",
    "com.fasterxml.jackson.dataformat",
    "com.fasterxml.jackson.annotation",
    "org.yaml.snakeyaml",
    "com.jayway.jsonpath",
    # Apache Commons / HTTP / logging
    "org.apache.commons",
    "org.apache.http",
    "org.apache.httpcomponents",
    "org.apache.logging.log4j",
    "org.apache.kafka",
    "org.slf4j",
    "ch.qos.logback",
    "log4j",
    # Persistence
    "org.hibernate",
    "org.jooq",
    "com.zaxxer.hikari",
    "org.flywaydb",
    "org.liquibase",
    "jakarta.persistence",
    "org.mybatis",
    # Testing
    "org.junit",
    "org.junit.jupiter",
    "org.junit.platform",
    "org.mockito",
    "org.assertj",
    "org.hamcrest",
    "org.testng",
    "org.junit.vintage",
    "junit.framework",
    "org.assertj.core",
    "org.testcontainers",
    "org.springframework.test",
    # Networking / RPC / async
    "io.netty",
    "io.grpc",
    "io.reactivex",
    "io.reactivex.rxjava2",
    "io.projectreactor",
    "org.reactivestreams",
    "com.squareup.okhttp",
    "com.squareup.okhttp3",
    "com.squareup.retrofit",
    "com.squareup.retrofit2",
    "com.squareup.moshi",
    "org.eclipse.jetty",
    "com.sparkjava",
    "io.javalin",
    # Misc staples
    "org.projectlombok",
    "org.mapstruct",
    "org.modelmapper",
    "com.github.benmanes.caffeine",
    "org.ehcache",
    "com.github.ben-manes.caffeine",
    "org.joda.time",
    "com.ibm.icu",
    "org.apache.poi",
    "com.opencsv",
    "com.univocity",
    "org.apache.tika",
    "com.github.tomakehurst.wiremock",
    "org.mock-server",
    "io.swagger",
    "io.swagger.v3",
    "org.openapi4j",
    "com.auth0",
    "io.jsonwebtoken",
    "org.bouncycastle",
    "org.apache.shiro",
    "com.amazonaws",
    "software.amazon.awssdk",
    "com.google.cloud",
    "org.apache.hadoop",
    "org.apache.spark",
    "org.scala-lang",
))


@register_profile
class JavaProfile:
  """Java's import classification profile: curated root-package allowlist.

  Java's unit of name resolution is the dotted package root: every
  import anchors at the first segment of its package hierarchy, so the
  allowlist is keyed the same way. Ladder anchors arrive fully
  qualified (``com.google.common.collect`` → matched by the
  ``com.google.common`` prefix entry); bare-root anchors
  (``com.google.common`` from usage.py-style attribution) match
  directly.
  """

  language = "java"

  @classmethod
  def classify_module(cls, module_root):
    """Curated allowlist hit → KNOWN; anything else → UNLISTED."""
    candidate = (module_root or "").strip()
    if candidate.startswith("static "):
      candidate = candidate[len("static "):]
    candidate = candidate.strip()
    if not candidate:
      return ModuleClassification.UNLISTED
    if candidate in _JAVA_KNOWN_MODULES:
      return ModuleClassification.KNOWN
    for known in _JAVA_KNOWN_MODULES:
      if candidate.startswith(known + "."):
        return ModuleClassification.KNOWN
    return ModuleClassification.UNLISTED

  @classmethod
  def known_modules(cls):
    return _JAVA_KNOWN_MODULES


# Adapter registration comes last (see python/register.py precedent).
from ai_librarian.parsing.java.java_adapter import JavaAdapter  # noqa: E402

register_adapter(JavaAdapter)
