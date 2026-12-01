"""Value validation helpers with a typed error."""


class ValidationError(ValueError):
  """Raised when a value fails one of the checks below."""

  def __init__(self, field, reason):
    super().__init__(f"{field}: {reason}")
    self.field = field


def require(condition, field, message="must not be empty"):
  """Raise ValidationError unless `condition` is truthy."""
  if not condition:
    raise ValidationError(field, message)


def check_email(value):
  """Very small RFC-5322-ish sanity check for an email string."""
  require(isinstance(value, str), "email", "must be a string")
  require("@" in value, "email", "must contain @")
  local, _, domain = value.partition("@")
  require(bool(local), "email", "local part missing")
  require("." in domain, "email", "domain needs a dot")
  return value.lower()
