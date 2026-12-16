"""Import the nested reporting package so it ships with pkglab."""

from pkglab.reporting.table import format_table
from pkglab.reporting.units import format_bytes, format_duration

__all__ = ["format_table", "format_bytes", "format_duration"]
