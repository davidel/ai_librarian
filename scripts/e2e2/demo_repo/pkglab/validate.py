"""Value validation helpers with a typed error."""


class ValidationError(ValueError):
  """Raised when a value fails one of the checks below."""

  def __init__(self, field, reason):
    super().__init__(f"{field}: {reason}")
    self.field = field


def require(condition, field, message="Must not be empty"):
  """Raise ValidationError unless `condition` is truthy."""
  if not condition:
    raise ValidationError(field, message)


def check_email(value):
  """Very small RFC-5322-ish sanity check for an email string."""
  require(isinstance(value, str), "email", "Must be a string")
  require("@" in value, "email", "Must contain @")
  local, _, domain = value.partition("@")
  require(bool(local), "email", "Local part missing")
  require("." in domain, "email", "Domain needs a dot")
  return value.lower()
