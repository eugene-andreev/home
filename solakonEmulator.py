import argparse
import json
import logging
import socket
import sys
import time
import threading
from typing import Optional

import requests
from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

POLL_INTERVAL = 5.0
UDP_TIMEOUT = 2.0
HTTP_TIMEOUT = 3.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


# --------------- mDNS DISCOVERY ---------------

class ShellyListener(ServiceListener):
    def __init__(self):
        self.devices: dict[str, str] = {}
        self._event = threading.Event()

    def add_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        info = zc.get_service_info(type_, name)
        if info and info.addresses:
            ip = socket.inet_ntoa(info.addresses[0])
            self.devices[name] = ip
            log.info("[mDNS] Found: %s at %s:%d", name, ip, info.port)
            self._event.set()

    def remove_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        pass

    def update_service(self, zc: Zeroconf, type_: str, name: str) -> None:
        pass


def discover_shelly_mdns(timeout: float = 10.0) -> Optional[str]:
    log.info("[mDNS] Scanning for _shelly._tcp.local. (%.0fs timeout)...", timeout)
    zc = Zeroconf()
    listener = ShellyListener()
    browser = ServiceBrowser(zc, "_shelly._tcp.local.", listener)
    found = listener._event.wait(timeout)
    browser.cancel()
    zc.close()
    if found and listener.devices:
        name, ip = next(iter(listener.devices.items()))
        log.info("[mDNS] Using: %s at %s", name, ip)
        return ip
    log.warning("[mDNS] No devices found within %.0fs", timeout)
    return None


# --------------- FORMATTING ---------------

def fmt_em(em: dict) -> str:
    def w(v):
        return f"{v:.1f}W" if isinstance(v, (int, float)) else str(v)
    return (
        f"Total={w(em.get('total_act_power', 'N/A'))}  "
        f"A={w(em.get('a_act_power', 'N/A'))}  "
        f"B={w(em.get('b_act_power', 'N/A'))}  "
        f"C={w(em.get('c_act_power', 'N/A'))}"
    )


# --------------- HTTP WORKER ---------------

def http_worker(ip: str, port: int, stop: threading.Event) -> None:
    base = f"http://{ip}:{port}"
    session = requests.Session()

    try:
        info = session.get(f"{base}/shelly", timeout=HTTP_TIMEOUT).json()
        log.info("[HTTP] Device info — id=%s  app=%s  ver=%s",
                 info.get("id"), info.get("app"), info.get("ver"))
    except Exception as e:
        log.error("[HTTP] GET /shelly failed: %s", e)

    while not stop.is_set():
        start = time.monotonic()
        try:
            resp = session.post(
                f"{base}/rpc",
                json={"id": 1, "method": "Shelly.GetStatus", "params": {}},
                timeout=HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            rpc_result = resp.json().get("result", {})
            em = rpc_result.get("em:0", rpc_result)
            log.info("[HTTP] Shelly.GetStatus → %s", fmt_em(em))
        except Exception as e:
            log.error("[HTTP] Shelly.GetStatus failed: %s", e)

        stop.wait(max(0.1, POLL_INTERVAL - (time.monotonic() - start)))


# --------------- UDP WORKER ---------------

def udp_rpc(ip: str, port: int, method: str, params: dict) -> Optional[dict]:
    payload = json.dumps(
        {"id": 1, "src": "solakon-emulator", "method": method, "params": params},
        separators=(",", ":"),
    ).encode()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(UDP_TIMEOUT)
            sock.sendto(payload, (ip, port))
            data, _ = sock.recvfrom(4096)
        return json.loads(data.decode("utf-8"))
    except socket.timeout:
        log.warning("[UDP %d] No response from %s within %.1fs", port, ip, UDP_TIMEOUT)
        return None
    except Exception as e:
        log.error("[UDP %d] %s failed: %s", port, method, e)
        return None


def udp_worker(ip: str, port: int, stop: threading.Event) -> None:
    log.info("[UDP %d] Starting -> %s:%d", port, ip, port)
    while not stop.is_set():
        start = time.monotonic()
        result = udp_rpc(ip, port, "EM.GetStatus", {"id": 0})
        if result:
            em = result.get("result", {})
            log.info("[UDP %d] EM.GetStatus → %s", port, fmt_em(em))
        stop.wait(max(0.1, POLL_INTERVAL - (time.monotonic() - start)))


# --------------- MAIN ---------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Solakon ONE emulator — queries a Shelly Pro 3EM wrapper")
    parser.add_argument("--ip", default=None,
                        help="Target IP (skips mDNS discovery)")
    parser.add_argument("--port", type=int, default=80,
                        help="HTTP port (default: 80)")
    parser.add_argument("--udp-ports", nargs="+", type=int, default=[1010, 2220],
                        help="UDP RPC ports (default: 1010 2220)")
    parser.add_argument("--discover-timeout", type=float, default=10.0,
                        help="mDNS discovery timeout in seconds (default: 10)")
    parser.add_argument("--interval", type=float, default=5.0,
                        help="Poll interval in seconds (default: 5)")
    args = parser.parse_args()

    global POLL_INTERVAL
    POLL_INTERVAL = args.interval

    target_ip = args.ip or discover_shelly_mdns(args.discover_timeout)
    if target_ip is None:
        log.error("No target — pass --ip or ensure a device is visible via mDNS.")
        sys.exit(1)

    log.info("Targeting %s  HTTP:%d  UDP:%s  interval:%.1fs",
             target_ip, args.port, args.udp_ports, POLL_INTERVAL)

    stop = threading.Event()
    threads = [
        threading.Thread(target=http_worker, args=(target_ip, args.port, stop), daemon=True),
        *(threading.Thread(target=udp_worker, args=(target_ip, p, stop), daemon=True)
          for p in args.udp_ports),
    ]
    for t in threads:
        t.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("Shutting down...")
        stop.set()
        for t in threads:
            t.join(timeout=3)


if __name__ == "__main__":
    main()
