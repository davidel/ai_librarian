"""Case and label conversions backed by the inflection package."""

import inflection


def to_snake(label):
  """Convert a human label ("Quarterly Report") to snake_case."""
  return inflection.underscore(label.strip())


def to_camel(label):
  """Convert a human label to camelCase suitable for JSON keys."""
  return inflection.camelize(inflection.underscore(label.strip()))


def pluralize_label(label):
  """Pluralize a singular label, e.g. "category" -> "categories"."""
  return inflection.pluralize(label.strip())
