"""Configuration and LAN discovery utilities for JobQueue Master."""

from __future__ import annotations

import ipaddress
import os
import socket
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("JOBQUEUE_DATA_DIR", str(BASE_DIR / "data"))).resolve()
STAGING_DIR = DATA_DIR / "staging"
DEMO_ROOT = Path(os.environ.get("JOBQUEUE_DEMO_ROOT", str(BASE_DIR / "demo_projects"))).resolve()
DB_PATH = Path(os.environ.get("JOBQUEUE_DB_PATH", str(DATA_DIR / "jobqueue.db"))).resolve()
STATIC_DIR = BASE_DIR / "static"
WORKER_SCRIPT_PATH = BASE_DIR / "worker" / "worker.py"
CLI_SCRIPT_PATH = BASE_DIR / "cli" / "bsub.py"

HOST = os.environ.get("JOBQUEUE_HOST", "127.0.0.1")
PORT = int(os.environ.get("JOBQUEUE_PORT", "8000"))

HEARTBEAT_TIMEOUT_SEC = float(os.environ.get("JOBQUEUE_HEARTBEAT_TIMEOUT", "18"))
DEAD_WORKER_REQUEUE_SEC = float(os.environ.get("JOBQUEUE_DEAD_REQUEUE", "30"))
SCHEDULER_TICK_SEC = 2.0

SUPPORTED_SOLVERS = ("ansys", "sigrity", "ads", "hspice", "custom")
QUEUES = ("high", "normal", "batch")
QUEUE_PRIORITY = {"high": 100, "normal": 50, "batch": 10}


def ensure_directories() -> None:
    """Ensure runtime data, staging, and demo directories exist."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    DEMO_ROOT.mkdir(parents=True, exist_ok=True)


def _ip_sort_key(ip_str: str) -> tuple[int, str]:
    """Rank LAN IPv4 addresses ahead of virtual/overlay adapters."""
    try:
        ip = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return (99, ip_str)
    if ip.is_loopback or ip.is_link_local:
        return (90, ip_str)
    octets = [int(x) for x in ip_str.split(".")]
    # Common WSL/Hyper-V/Docker virtual ranges often sit in 172.17-31 or 192.168.128+/240+
    if octets[0] == 192 and octets[1] == 168:
        if octets[2] in (128, 240, 56, 137):
            return (40, ip_str)
        return (0, ip_str)
    if octets[0] == 10:
        return (1, ip_str)
    if octets[0] == 172 and 16 <= octets[1] <= 31:
        return (15, ip_str)
    if octets[0] == 100 and 64 <= octets[1] <= 127:
        # CGNAT / Tailscale
        return (30, ip_str)
    return (20, ip_str)


def get_lan_ips() -> list[str]:
    """Return non-loopback IPv4 addresses sorted with physical LAN IPs first."""
    found: set[str] = set()
    # Active UDP connect probe reveals the primary default-route LAN IP reliably
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.2)
            s.connect(("192.0.2.1", 80))
            primary = s.getsockname()[0]
            if primary and not primary.startswith("127.") and not primary.startswith("169.254."):
                found.add(primary)
    except OSError:
        pass

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            addr = info[4][0]
            if addr and not addr.startswith("127.") and not addr.startswith("169.254."):
                found.add(addr)
    except OSError:
        pass

    return sorted(found, key=_ip_sort_key)
