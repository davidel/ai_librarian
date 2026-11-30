"""SSRF guard for LLM-invented URLs.

Chatty's fetch tool assumed a trusted single-user CLI. Here URLs come
from an LLM (via the tool loop), so every fetch passes this guard:
scheme allowlist, hostname/IP checks (loopback, link-local, private
ranges), redirect re-validation, content-type filter, size cap. A
guarded fetch either succeeds with trusted content or raises
`FetchGuardError`; callers degrade gracefully.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

__all__ = ["FetchGuardError", "guard_url"]


class FetchGuardError(ValueError):
  """URL rejected by the SSRF guard (never fetch, never retry)."""


_ALLOWED_SCHEMES = ("http", "https")
_FORBIDDEN_NAMES = ("localhost",)
_FORBIDDEN_RANGES = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::ffff:0:0/96"),
    # IPv6 counterparts of the private/link-local IPv4 space above:
    # unique-local (fc00::/7, e.g. container nets fd00::/8), link-local
    # (fe80::/10 — every interface has one) and the deprecated
    # site-local fec0::/10 (still honored by some stacks).
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fec0::/10"),
)


def _reject(reason):
  raise FetchGuardError(reason)


def _addr_forbidden(addr):
  return any(addr in network for network in _FORBIDDEN_RANGES)


def guard_url(url, resolve=True):
  """Validate a URL for safe outbound fetching.

  `resolve=True` additionally pins every resolved address to the
  public ranges; callers pass `resolve=False` only for offline
  validation (tests).
  """
  if not isinstance(url, str) or not url.strip():
    _reject("URL must be a non-empty string")
  parts = urlsplit(url.strip())
  if parts.scheme not in _ALLOWED_SCHEMES:
    _reject(f"scheme {parts.scheme!r} not allowed (http/https only)")
  if not parts.hostname:
    _reject("URL has no hostname")
  # Trailing dots are the FQDN form of the same host (`localhost.`
  # resolves to loopback too), so they must not bypass name checks.
  name = parts.hostname.lower().rstrip(".")
  if name in _FORBIDDEN_NAMES:
    _reject(f"host {name!r} is forbidden")
  if not name:
    _reject("URL has an empty hostname")
  try:
    literal = ipaddress.ip_address(name)
  except ValueError:
    literal = None
  if literal is not None:
    if _addr_forbidden(literal):
      _reject(f"address {name!r} is in a forbidden range")
    return parts
  if not resolve:
    return parts
  try:
    infos = socket.getaddrinfo(name, None)
  except socket.gaierror as exc:
    _reject(f"cannot resolve {name!r}: {exc}")
  if not infos:
    _reject(f"no addresses resolved for {name!r}")
  for info in infos:
    addr = ipaddress.ip_address(info[4][0])
    if _addr_forbidden(addr):
      _reject(f"resolved address {addr} is in a forbidden range")
  return parts
