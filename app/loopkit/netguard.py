"""netguard: the shared "external targets only" rule for every tool server.

loop is an external scanner. Its tool servers (fetchd, scand, reconsd) run as normal pods inside
the cluster loop is deployed in, so without a guard an agent -- or a scanned page that
prompt-injects it -- could point them at loop's own infrastructure: pod and service CIDRs, nodes,
localhost, cloud metadata (169.254.169.254).

Two layers:
  1. This module (application level). Every target a tool receives is parsed and, if it is a
     hostname, resolved. Anything that is not a public address is refused with an error that tells
     the agent why. Same rule for every tool server.
  2. deploy/28-tool-egress.yaml (network level). A NetworkPolicy denies the tool pods egress to
     private ranges. It catches what a pre-flight check can't: DNS rebinding between check and
     connect, redirects followed inside nuclei/katana, links a crawler discovers, NSE scripts.

There is no allowlist for internal targets: loop only assesses external, authorized services.
LOOP_ALLOW_PRIVATE=1 turns the check off entirely, for the offline tests only (FETCHD_ALLOW_PRIVATE=1
is accepted as a legacy alias).
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

IP = ipaddress.IPv4Address | ipaddress.IPv6Address
NET = ipaddress.IPv4Network | ipaddress.IPv6Network

# Ranges a CIDR target may not overlap (single IPs use ipaddress' is_global, which is stricter).
_BLOCKED = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.0.2.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "::/128", "::1/128", "::ffff:0:0/96", "64:ff9b::/96", "100::/64", "2001:db8::/32",
    "fc00::/7", "fe80::/10", "ff00::/8")]
# A hostname has at least one letter: that rules out nmap-style ranges ('10.0.0.1-50') and
# integer/dotless IP spellings, which would otherwise slip past as "unresolvable names".
_HOST_RE = re.compile(r"^(?=.{1,253}$)(?=.*[A-Za-z])[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?\.?$")
_INTERNAL_SUFFIXES = (".local", ".localhost", ".internal", ".intranet", ".lan", ".home.arpa", ".svc",
                      ".cluster.local", ".in-addr.arpa", ".ip6.arpa")
_HINT = "loop only reaches public, external targets; do not try to reach it another way."


def allow_private() -> bool:
    return os.environ.get("LOOP_ALLOW_PRIVATE") == "1" or os.environ.get("FETCHD_ALLOW_PRIVATE") == "1"


def _public(ip: IP) -> bool:
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _net_ok(net: NET) -> bool:
    return not any(net.version == b.version and net.overlaps(b) for b in _BLOCKED)


def parse(target: str) -> tuple[str, object]:
    """Classify one target: ('net', network) | ('ip', address) | ('host', name).
    Accepts a URL, host, host:port, [v6]:port, IP or CIDR. Raises ValueError on anything else."""
    t = (target or "").strip()
    if not t:
        raise ValueError("empty target")
    if "://" in t:
        try:
            host = urlsplit(t).hostname
        except ValueError as e:
            raise ValueError(f"invalid url {t!r}: {e}") from e
        if not host:
            raise ValueError(f"url has no host: {t!r}")
        t = host
    elif t.startswith("[") and "]" in t:
        t = t[1:t.index("]")]
    try:
        if "/" in t:
            return "net", ipaddress.ip_network(t, strict=False)
        return "ip", ipaddress.ip_address(t)
    except ValueError:
        pass
    if "/" in t:
        raise ValueError(f"invalid target {target!r}: a range must be an IP CIDR (e.g. 203.0.113.0/28)")
    if t.count(":") == 1:
        t, port = t.rsplit(":", 1)
        if not port.isdigit():
            raise ValueError(f"invalid port in target {target!r}")
    if not _HOST_RE.match(t):
        raise ValueError(f"invalid target {target!r}: expected a hostname, IP, CIDR or URL "
                         "(IP ranges like 10.0.0.1-50 are not supported; use a CIDR)")
    return "host", t.rstrip(".")


def check_target(target: str, require_resolution: bool = False) -> None:
    """Raise unless `target` is a public, external address.
    A hostname is resolved and every address it maps to must pass. If it does not resolve, it is
    allowed unless `require_resolution` (the tool could not reach it either; the NetworkPolicy
    still backs this up if it starts resolving to something internal later)."""
    kind, v = parse(target)
    if allow_private():
        return
    if kind == "net":
        if not _net_ok(v):
            raise PermissionError(f"refusing {target}: range overlaps non-public address space. {_HINT}")
        return
    if kind == "ip":
        if not _public(v):
            raise PermissionError(f"refusing {target}: {v} is not a public address. {_HINT}")
        return
    h = v.lower()
    if "." not in h or h.endswith(_INTERNAL_SUFFIXES):
        # single-label names resolve through the pod's search domains (graphd, kubernetes, ...);
        # internal suffixes may resolve differently in each tool, so refuse by name, not by luck
        raise PermissionError(f"refusing {target}: {v} is an internal name. {_HINT}")
    try:
        infos = socket.getaddrinfo(v, None)
    except (socket.gaierror, UnicodeError) as e:
        if require_resolution:
            raise ValueError(f"dns resolution failed for {v}: {e}") from e
        return
    for *_, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0].split("%")[0])
        if not _public(ip):
            raise PermissionError(f"refusing {target}: {v} resolves to {ip}, which is not public. {_HINT}")


def check_targets(targets: list[str], require_resolution: bool = False) -> None:
    """check_target over many targets, resolving in parallel (subdomain lists can be long)."""
    if not targets:
        return
    with ThreadPoolExecutor(max_workers=min(32, len(targets))) as ex:
        list(ex.map(lambda t: check_target(t, require_resolution), targets))


def check_domain(domain: str) -> None:
    """Syntax-only check for passive lookups (subfinder): no traffic goes to the domain itself."""
    kind, _ = parse(domain)
    if kind != "host":
        raise ValueError(f"expected a domain name, got {domain!r}")
