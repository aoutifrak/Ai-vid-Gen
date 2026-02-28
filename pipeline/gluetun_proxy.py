"""
gluetun_proxy.py — Manage a Gluetun Docker container as HTTP/SOCKS5 proxy.

Gluetun runs a VPN tunnel (NordVPN, etc.) inside a Docker container and
exposes an HTTP proxy on port 8888 and SOCKS5 on port 8388.  This lets
us route Reddit API requests through a residential/VPN IP instead of the
datacenter IP, which Reddit blocks.

Usage:
    from pipeline.gluetun_proxy import get_proxy_session

    session = get_proxy_session()          # auto-starts Gluetun if needed
    resp = session.get("https://www.reddit.com/r/funny/top.json", ...)
"""

from __future__ import annotations

import json
import logging
import os
import random
import socket
import time
from pathlib import Path
from typing import Dict

import requests

logger = logging.getLogger(__name__)

# ── Random user-agents (subset — effective enough) ──────────────────────
_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (iPad; CPU OS 17_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
]


def _random_ua() -> str:
    return random.choice(_USER_AGENTS)


# ── Port helpers ─────────────────────────────────────────────────────────
def _find_available_port(start: int) -> int:
    for port in range(start, start + 100):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"No available port starting from {start}")


def _test_proxy(http_proxy: str, timeout: int = 10) -> bool:
    try:
        resp = requests.get(
            "http://httpbin.org/ip",
            proxies={"http": http_proxy, "https": http_proxy},
            timeout=timeout,
        )
        return resp.status_code == 200
    except requests.RequestException:
        return False


# ── Gluetun Docker container manager ────────────────────────────────────

_CONTAINER_NAME = "gluetun_sortsmaker"


def _load_vpn_env() -> Dict[str, str]:
    """Build Gluetun environment variables from .env / os.environ."""
    env: Dict[str, str] = {
        "VPN_SERVICE_PROVIDER": os.getenv("VPN_SERVICE_PROVIDER", "nordvpn"),
        "HTTPPROXY": "on",
        "SOCKS5PROXY": "on",
    }
    user = os.getenv("OPENVPN_USER", "")
    pwd = os.getenv("OPENVPN_PASSWORD", "")
    if user:
        env["OPENVPN_USER"] = user
    if pwd:
        env["OPENVPN_PASSWORD"] = pwd

    city = os.getenv("VPN_SERVER_CITY", "")
    country = os.getenv("VPN_SERVER_COUNTRIES", "")
    if city:
        env["SERVER_CITY"] = city
    elif country:
        env["SERVER_COUNTRIES"] = country

    return env


def _ensure_gluetun_running() -> str:
    """
    Start (or reuse) a Gluetun container and return the HTTP proxy URL.
    """
    try:
        import docker
    except ImportError:
        logger.warning("docker Python package not installed — proxy unavailable")
        return ""

    client = docker.from_env()
    vpn_env = _load_vpn_env()

    if not vpn_env.get("OPENVPN_USER"):
        logger.warning(
            "No OPENVPN_USER set in .env — Gluetun proxy disabled. "
            "Reddit may block datacenter IPs."
        )
        return ""

    # Check if container already running
    try:
        container = client.containers.get(_CONTAINER_NAME)
        container.reload()
        ports = container.attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
        if container.status == "running" and ports.get("8888/tcp"):
            http_port = int(ports["8888/tcp"][0]["HostPort"])
            proxy_url = f"http://127.0.0.1:{http_port}"
            if _test_proxy(proxy_url):
                logger.info("Gluetun proxy already running on %s", proxy_url)
                return proxy_url
            # Container running but proxy not healthy — wait a bit
            logger.info("Gluetun container exists but proxy unhealthy, waiting...")
            for _ in range(20):
                time.sleep(3)
                if _test_proxy(proxy_url):
                    logger.info("Gluetun proxy came back on %s", proxy_url)
                    return proxy_url
            # Still unhealthy — remove and recreate
            logger.warning("Gluetun proxy unhealthy after waiting, recreating...")
            container.remove(force=True)
        elif container.status != "running":
            container.start()
            time.sleep(10)
            container.reload()
            ports = container.attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
            if ports.get("8888/tcp"):
                http_port = int(ports["8888/tcp"][0]["HostPort"])
                proxy_url = f"http://127.0.0.1:{http_port}"
                for _ in range(20):
                    time.sleep(3)
                    if _test_proxy(proxy_url):
                        logger.info("Gluetun proxy started on %s", proxy_url)
                        return proxy_url
            container.remove(force=True)
    except Exception:
        pass  # Container doesn't exist — create it

    # Create new container
    http_port = _find_available_port(8888)
    socks_port = _find_available_port(8388)

    logger.info(
        "Starting Gluetun container (%s) — http:%d, socks5:%d",
        _CONTAINER_NAME, http_port, socks_port,
    )

    # Ensure docker network exists
    network_name = "gluetun_net"
    try:
        client.networks.get(network_name)
    except Exception:
        client.networks.create(network_name, driver="bridge")

    container = client.containers.run(
        image="qmcgaw/gluetun:latest",
        name=_CONTAINER_NAME,
        cap_add=["NET_ADMIN"],
        devices=["/dev/net/tun:/dev/net/tun"],
        environment=vpn_env,
        ports={
            "8888/tcp": ("0.0.0.0", http_port),
            "8388/tcp": ("0.0.0.0", socks_port),
            "8388/udp": ("0.0.0.0", socks_port),
        },
        network=network_name,
        detach=True,
        restart_policy={"Name": "unless-stopped"},
    )

    proxy_url = f"http://127.0.0.1:{http_port}"

    # Wait up to 60s for proxy to become healthy
    for i in range(20):
        time.sleep(3)
        if _test_proxy(proxy_url):
            logger.info("Gluetun proxy ready on %s", proxy_url)
            return proxy_url

    logger.warning("Gluetun proxy not ready after 60s — continuing without proxy")
    return ""


def restart_gluetun() -> str:
    """Restart Gluetun to get a new VPN IP. Returns the new proxy URL."""
    try:
        import docker
        client = docker.from_env()
        container = client.containers.get(_CONTAINER_NAME)

        logger.info("Restarting Gluetun to rotate IP...")
        container.restart(timeout=10)
        time.sleep(15)

        container.reload()
        ports = container.attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
        if ports.get("8888/tcp"):
            http_port = int(ports["8888/tcp"][0]["HostPort"])
            proxy_url = f"http://127.0.0.1:{http_port}"
            for _ in range(15):
                time.sleep(3)
                if _test_proxy(proxy_url):
                    logger.info("Gluetun restarted, proxy ready on %s", proxy_url)
                    return proxy_url
    except Exception as e:
        logger.error("Failed to restart Gluetun: %s", e)

    # Fallback: full recreate
    return _ensure_gluetun_running()


# ── Public API: get a requests.Session routed through Gluetun ───────────

_proxy_url: str | None = None  # Cached


def get_proxy_session() -> requests.Session:
    """
    Return a requests.Session configured to:
      1. Route through Gluetun VPN proxy (if available)
      2. Use random user-agents per request
      3. Retry on 429/5xx errors
    """
    global _proxy_url
    from urllib3.util.retry import Retry
    from requests.adapters import HTTPAdapter

    session = requests.Session()

    # Retry config
    retries = Retry(total=5, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504])
    session.mount("https://", HTTPAdapter(max_retries=retries))
    session.mount("http://", HTTPAdapter(max_retries=retries))

    # Browser-like headers (critical for Reddit to not return 403)
    session.headers.update({
        "User-Agent": _random_ua(),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Encoding": "gzip, deflate, br",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    })

    # Proxy
    if _proxy_url is None:
        _proxy_url = _ensure_gluetun_running()

    if _proxy_url:
        session.proxies.update({"http": _proxy_url, "https": _proxy_url})
        logger.debug("Session using proxy %s", _proxy_url)

    return session


def rotate_ua(session: requests.Session) -> None:
    """Swap the user-agent on an existing session."""
    session.headers["User-Agent"] = _random_ua()
