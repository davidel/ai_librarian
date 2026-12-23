"""JavaScript's single registration point: adapter + language profile.

Imported by ``parsing.language_registry.ensure_registered``; importing
it runs both decorators and binds JS's plugin state process-wide.
The profile's curated known-module allowlist lives with the language
it describes, and extending it stays a review-gated code change.

Node builtins are deliberately *not* listed: a builtin import is
UNLISTED here, and the import gate resolves it through the adapter's
``BUILTIN_ROOTS`` (the KNOWN authority) before the profile is ever
consulted — mirroring how the Python profile omits stdlib modules.
"""

from ai_librarian.parsing.language_registry import (
    ModuleClassification,
    register_adapter,
    register_profile,
)

#: Curated npm allowlist: hit = strong evidence of external known
#: metadata (version, docs, API surface); miss = NO claim. npm has
#: ~2M packages; the list is small by design. Grouped by ecosystem
#: centrality. Scope entries stored WITH the scope (``@babel/core``),
#: single names without.
_JS_KNOWN_MODULES = frozenset((
    # frameworks
    "react",
    "vue",
    "svelte",
    "next",
    "nuxt",
    "solid-js",
    "angular",
    "preact",
    # styling
    "tailwindcss",
    "sass",
    "postcss",
    "styled-components",
    "less",
    # data / networking
    "axios",
    "swr",
    "d3",
    "chart.js",
    "@tanstack/react-query",
    "apollo-client",
    "@apollo/client",
    "socket.io",
    "ws",
    # state
    "redux",
    "@reduxjs/toolkit",
    "zustand",
    "mobx",
    "jotai",
    "recoil",
    "pinia",
    # backend
    "express",
    "fastify",
    "koa",
    "hapi",
    "nestjs",
    "@nestjs/core",
    "sequelize",
    "typeorm",
    "prisma",
    "mongoose",
    "knex",
    "redis",
    "pg",
    "mysql2",
    "mongodb",
    "amqplib",
    "kafkajs",
    # build / tooling
    "typescript",
    "webpack",
    "vite",
    "rollup",
    "esbuild",
    "@babel/core",
    "ts-node",
    "tsx",
    "nodemon",
    "concurrently",
    # utils
    "lodash",
    "ramda",
    "date-fns",
    "dayjs",
    "luxon",
    "zod",
    "yup",
    "ajv",
    "uuid",
    "rxjs",
    "immer",
    "clsx",
    "classnames",
    # testing
    "jest",
    "vitest",
    "mocha",
    "chai",
    "supertest",
    "puppeteer",
    "playwright",
    "cypress",
    # validation / forms
    "@hookform/resolvers",
    "react-hook-form",
    "formik",
    # misc
    "commander",
    "yargs",
    "inquirer",
    "chalk",
    "debug",
    "dotenv",
    "pino",
    "winston",
    "moment",
    "jquery",
))


@register_profile
class JsProfile:
  """JS's import classification profile: curated npm allowlist.

  Module classification is the websearch/KNOWN prompt decision for one
  unresolvable external root. The optional ``"js:"`` prefix (lane-key
  shape) is stripped defensively: classify_module is called with bare
  roots on the dominant path (usage.py ``api.split(".")[0]``-style
  attribution) but CAN receive lane-key-shaped roots from the
  declared-file path (see the C++ ``cpp:boost`` gap this mirrors).
  """

  LANGUAGE = "js"

  @classmethod
  def classify_module(cls, module_root):
    """Curated allowlist hit → KNOWN; anything else → UNLISTED."""
    root = module_root
    if root.startswith("js:"):
      root = root[len("js:"):]
    return (ModuleClassification.KNOWN
            if root in _JS_KNOWN_MODULES else ModuleClassification.UNLISTED)

  @classmethod
  def known_modules(cls):
    return _JS_KNOWN_MODULES


# Adapter registration comes last so the profile (pure data, no parser
# imports) binds first; the adapter import pulls in tree-sitter lazily
# via its own module.
from ai_librarian.parsing.js.js_adapter import JsAdapter  # noqa: E402

register_adapter(JsAdapter)
