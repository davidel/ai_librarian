"""OpenAI-compatible LLM handlers: openai and openrouter.

Both expose the same narrow surface: chat completions and embeddings
in, nothing else. Long read timeout — generation can take minutes.
"""

from superproxy.handler import Handler
from superproxy.registry import register


class _OpenAICompat(Handler):
  ALLOWED = (
      ("chat/completions", ("POST",)),
      ("embeddings", ("POST",)),
      ("models", ("GET",)),
  )
  timeout = (10.0, 300.0)


@register
class OpenRouter(_OpenAICompat):
  name = "openrouter"
  upstream = "https://openrouter.ai/api/v1"
  auth_env = "OPENROUTER_API_KEY"


@register
class OpenAI(_OpenAICompat):
  name = "openai"
  upstream = "https://api.openai.com/v1"
  auth_env = "OPENAI_API_KEY"
