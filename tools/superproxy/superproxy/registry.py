"""Handler registry: name -> handler class, discovered at import."""

_REGISTRY = {}


def register(handler_cls):
  """Class decorator. Duplicate names are a programming error."""
  name = handler_cls.NAME
  if not name:
    raise ValueError(f"Handler class {handler_cls!r} has no name")
  if name in _REGISTRY:
    raise ValueError(f"Duplicate handler name: {name}")
  _REGISTRY[name] = handler_cls
  return handler_cls


def unregister(name):
  """Remove a handler registration (test isolation helper)."""
  _REGISTRY.pop(name, None)


def build_registry(env):
  """Instantiate every registered handler against `env`.

  Returns (enabled, disabled): a dict of usable handlers keyed by
  name, and a list of (name, reason) for the disabled ones so the
  caller can warn loudly without dying.
  """
  enabled, disabled = {}, []
  for name, handler_cls in sorted(_REGISTRY.items()):
    instance = handler_cls(env)
    if instance.enabled():
      enabled[name] = instance
    else:
      disabled.append((name, instance.disabled_reason()))
  return enabled, disabled
