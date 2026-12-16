"""Resolve proxy settings at agent launch, without changing the daemon or Hub transport."""

import json
import os
import re
import sys
from pathlib import Path
from urllib import request

from .onboard import write

NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
PROXY_KEYS = (*NAMES, *(k.lower() for k in NAMES))


def system_proxies():
    # getproxies() skips system settings even when only NO_PROXY is present.
    if sys.platform == "darwin":
        return request.getproxies_macosx_sysconf()
    if sys.platform == "win32":
        return request.getproxies_registry()
    return {}


# Login jobs cannot see variables set only in the installing terminal.
LOCAL = re.compile(
    r"(?:https?|socks5h?)://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}/?",
    re.IGNORECASE,
)


def local_endpoints(settings):
    return {
        k: v
        for k, v in settings.items()
        if k in ("http", "https", "all") and isinstance(v, str) and LOCAL.fullmatch(v)
    }


def remember_local_proxy():
    path = Path.home() / ".mypeople/agent-proxy.json"
    local = (
        {} if system_proxies() else local_endpoints(request.getproxies_environment())
    )
    if local or path.exists():
        write(path, json.dumps(local).encode())


def proxy_env():
    settings = request.getproxies_environment()
    if not any(settings.get(k) for k in ("http", "https", "all")):
        system = system_proxies()
        if not system:
            path = Path.home() / ".mypeople/agent-proxy.json"
            if path.is_file():
                system = local_endpoints(json.loads(path.read_bytes()))
        settings = system | settings
        if (
            not settings.get("all")
            and system.get("socks")
            and not (settings.get("http") or settings.get("https"))
        ):
            settings["all"] = "socks5://" + system["socks"].split("://", 1)[-1]
    bypass = [v.strip() for v in settings.get("no", "").split(",") if v.strip()]
    settings["no"] = ",".join(dict.fromkeys([*bypass, "localhost", "127.0.0.1", "::1"]))
    return {
        name: value
        for name in PROXY_KEYS
        if (value := settings.get(name.lower().removesuffix("_proxy")))
    }


def agent_env():
    return {**os.environ, **proxy_env()}
