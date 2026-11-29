"""Concrete handlers. Import this package once to populate the registry."""

from superproxy.handlers import brave, openai_compat, serper, tavily

HANDLERS_LOADED = bool(brave and openai_compat and serper and tavily)
