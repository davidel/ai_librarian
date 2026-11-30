"""Concrete handlers. Import this package once to populate the registry."""

from superproxy.handlers import brave, brightdata, openai_compat, serper, tavily

HANDLERS_LOADED = bool(brave and brightdata and openai_compat and serper and tavily)
