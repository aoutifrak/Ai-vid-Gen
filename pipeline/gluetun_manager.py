"""
Gluetun VPN Manager
====================
Manages a Gluetun Docker container to provide HTTP/SOCKS5 proxy for IP rotation.
Used to bypass Arena.ai rate limits by rotating the VPN exit IP between accounts.

Based on the pattern from DM_FOLDER/reddit-bot/register.py.

Usage:
    mgr = GluetunManager(config)
    proxy_url = mgr.start()       # "http://127.0.0.1:{port}"
    mgr.rotate_ip()               # restart container → new VPN IP
    mgr.stop()                    # cleanup
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
from typing import Optional

try:
    import docker
    DOCKER_AVAILABLE = True
except ImportError:
    DOCKER_AVAILABLE = False
    docker = None

try:
    import requests as _requests
except ImportError:
    _requests = None

logger = logging.getLogger("pipeline.gluetun_manager")


def _find_available_port(start: int) -> Optional[int]:
    for port in range(start, start + 100):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
                return port
        except OSError:
            continue
    return None


class GluetunManager:
    """Manages a Gluetun VPN Docker container for HTTP/SOCKS5 proxying.

    Config keys (from config.json "gluetun" section):
        enabled: bool           — whether to use Gluetun (default: false)
        vpn_service_provider: str  — e.g. "nordvpn" (default: "nordvpn")
        openvpn_user: str       — OpenVPN username
        openvpn_password: str   — OpenVPN password
        server_countries: str   — e.g. "United States" (optional)
        server_city: str        — e.g. "New York" (optional)
        container_name: str     — Docker container name (default: "gluetun_arena")
        rotate_per_account: bool — rotate IP for each new account (default: true)
    """

    def __init__(self, config: dict):
        self.config = config
        self.container_name = config.get("container_name", "gluetun_arena")
        self.vpn_provider = config.get("vpn_service_provider", "nordvpn")
        self.openvpn_user = config.get("openvpn_user", "")
        self.openvpn_password = config.get("openvpn_password", "")
        self.server_countries = config.get("server_countries", "")
        self.server_city = config.get("server_city", "")
        self.rotate_per_account = config.get("rotate_per_account", True)

        self._container = None
        self._http_port: Optional[int] = None
        self._socks5_port: Optional[int] = None
        self._client = None

    @property
    def http_proxy(self) -> Optional[str]:
        return f"http://127.0.0.1:{self._http_port}" if self._http_port else None

    @property
    def socks5_proxy(self) -> Optional[str]:
        return f"socks5://127.0.0.1:{self._socks5_port}" if self._socks5_port else None

    def start(self) -> Optional[str]:
        """Start Gluetun container and return HTTP proxy URL, or None on failure."""
        if not DOCKER_AVAILABLE:
            logger.error("Docker SDK not installed (pip install docker)")
            return None

        if not self.openvpn_user or not self.openvpn_password:
            logger.error("OpenVPN credentials not configured in gluetun config")
            return None

        try:
            self._client = docker.from_env()
        except Exception as e:
            logger.error("Failed to connect to Docker: %s", e)
            return None

        # Check for existing container
        existing = self._get_existing_container()
        if existing:
            proxy = self._try_reuse_container(existing)
            if proxy:
                return proxy
            # Remove unhealthy container
            self._remove_container(existing)

        # Create new container
        return self._create_container()

    def stop(self):
        """Stop and remove the Gluetun container."""
        if self._container:
            try:
                self._container.remove(force=True)
                logger.info("Gluetun container %s removed", self.container_name)
            except Exception as e:
                logger.warning("Failed to remove container: %s", e)
            self._container = None
        self._http_port = None
        self._socks5_port = None

    def rotate_ip(self) -> Optional[str]:
        """Get a new VPN IP by restarting the container.

        Returns the new proxy URL or None on failure.
        """
        if not self._container:
            logger.warning("No container to rotate — starting fresh")
            return self.start()

        logger.info("Rotating VPN IP — restarting container %s ...", self.container_name)
        try:
            self._container.restart(timeout=30)
        except Exception as e:
            logger.error("Failed to restart container: %s", e)
            self._remove_container(self._container)
            self._container = None
            return self.start()

        proxy = self._wait_for_proxy(max_wait=90)
        if proxy:
            logger.info("VPN IP rotated — new proxy: %s", proxy)
        else:
            logger.warning("Proxy not ready after rotation")
        return proxy

    def get_current_ip(self) -> Optional[str]:
        """Get the current VPN exit IP."""
        if not self._http_port or not _requests:
            return None
        try:
            resp = _requests.get(
                "https://api.ipify.org?format=json",
                proxies={"http": self.http_proxy, "https": self.http_proxy},
                timeout=10,
            )
            return resp.json().get("ip")
        except Exception:
            return None

    # ── Internal helpers ──────────────────────────────────────────

    def _get_existing_container(self):
        try:
            return self._client.containers.get(self.container_name)
        except docker.errors.NotFound:
            return None
        except Exception as e:
            logger.warning("Error checking existing container: %s", e)
            return None

    def _try_reuse_container(self, container) -> Optional[str]:
        """Try to reuse an existing running container."""
        if container.status != "running":
            logger.info("Container %s exists but not running", self.container_name)
            return None

        container.reload()
        ports = container.attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
        http_port = self._extract_port(ports, "8888/tcp")
        socks5_port = self._extract_port(ports, "8388/tcp")

        if not http_port or not socks5_port:
            logger.warning("Container ports not mapped correctly")
            return None

        # Test proxy
        if self._test_proxy(http_port):
            self._container = container
            self._http_port = http_port
            self._socks5_port = socks5_port
            ip = self.get_current_ip()
            logger.info("Reusing Gluetun container %s (IP: %s)", self.container_name, ip)
            return self.http_proxy

        # Retry with restart
        for attempt in range(3):
            logger.info("Proxy test failed, restarting (%d/3)...", attempt + 1)
            try:
                container.restart(timeout=20)
            except Exception:
                break
            time.sleep(5)
            if self._test_proxy(http_port):
                self._container = container
                self._http_port = http_port
                self._socks5_port = socks5_port
                logger.info("Reused container after restart")
                return self.http_proxy

        return None

    def _remove_container(self, container):
        try:
            container.remove(force=True)
            logger.info("Removed container %s", self.container_name)
        except Exception as e:
            logger.warning("Failed to remove container: %s", e)

    def _create_container(self) -> Optional[str]:
        """Create and start a new Gluetun container."""
        http_port = _find_available_port(8888)
        socks5_port = _find_available_port(8388)
        if not http_port or not socks5_port:
            logger.error("Could not find available ports")
            return None

        env = {
            "VPN_SERVICE_PROVIDER": self.vpn_provider,
            "HTTPPROXY": "on",
            "SOCKS5PROXY": "on",
            "OPENVPN_USER": self.openvpn_user,
            "OPENVPN_PASSWORD": self.openvpn_password,
        }
        if self.server_countries:
            env["SERVER_COUNTRIES"] = self.server_countries
        if self.server_city:
            env["SERVER_CITY"] = self.server_city

        port_bindings = {
            "8888/tcp": ("0.0.0.0", http_port),
            "8388/tcp": ("0.0.0.0", socks5_port),
            "8388/udp": ("0.0.0.0", socks5_port),
        }

        logger.info("Starting Gluetun container %s (HTTP:%d, SOCKS5:%d)...",
                     self.container_name, http_port, socks5_port)
        try:
            self._container = self._client.containers.run(
                image="qmcgaw/gluetun:latest",
                name=self.container_name,
                cap_add=["NET_ADMIN"],
                devices=["/dev/net/tun:/dev/net/tun"],
                environment=env,
                ports=port_bindings,
                detach=True,
                restart_policy={"Name": "unless-stopped"},
            )
        except Exception as e:
            logger.error("Failed to create Gluetun container: %s", e)
            return None

        self._http_port = http_port
        self._socks5_port = socks5_port

        proxy = self._wait_for_proxy(max_wait=120)
        if proxy:
            ip = self.get_current_ip()
            logger.info("Gluetun proxy ready — VPN IP: %s", ip)
            return proxy

        logger.error("Gluetun proxy failed to start")
        self.stop()
        return None

    def _wait_for_proxy(self, max_wait: int = 120) -> Optional[str]:
        """Poll until the proxy is ready or timeout."""
        start = time.time()
        last_log = 0
        while time.time() - start < max_wait:
            if self._test_proxy(self._http_port):
                return self.http_proxy
            elapsed = int(time.time() - start)
            if elapsed - last_log >= 15:
                logger.info("Proxy not ready yet (%ds/%ds)...", elapsed, max_wait)
                last_log = elapsed
            time.sleep(3)
        return None

    def _test_proxy(self, port: int) -> bool:
        """Test if the HTTP proxy on the given port is working."""
        if not _requests:
            return False
        try:
            resp = _requests.get(
                "http://httpbin.org/ip",
                proxies={"http": f"http://127.0.0.1:{port}"},
                timeout=10,
            )
            return resp.status_code == 200
        except Exception:
            return False

    @staticmethod
    def _extract_port(ports: dict, key: str) -> Optional[int]:
        if key in ports and ports[key]:
            return int(ports[key][0].get("HostPort", 0)) or None
        return None
