import copy
import json
import logging
import socket
import threading
import time
from typing import Optional

import requests
from flask import Flask, request, jsonify, Response
from zeroconf import ServiceInfo, Zeroconf

# ================= CONFIGURATION =================
REAL_SHELLY_IP = "192.168.1.50"   # IP address of your real Shelly Pro 3EM
WRAPPER_IP = "192.168.1.100"      # IP address of the device running this script
LOG_INTERVAL = 5.0                # Run your custom logic/logging every 5 seconds
HTTP_PORT = 80                    # Solakon ONE strictly requires HTTP port 80
UDP_PORTS = [1010, 2220]          # Shelly RPC over UDP ports used by Solakon ONE
# =================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

app = Flask(__name__)

# Shared session for connection reuse across HTTP proxy and background worker
http_session = requests.Session()


class MeterSnapshot:
    """Thread-safe container for the latest unmodified Shelly readings."""

    def __init__(self):
        self._lock = threading.Lock()
        self.em: Optional[dict] = None
        self.status: Optional[dict] = None

    def capture(self, em: dict, status: Optional[dict] = None) -> None:
        with self._lock:
            self.em = em
            if status is not None:
                self.status = status

    def take(self) -> tuple[Optional[dict], Optional[dict]]:
        """Returns a deep copy of the current snapshot and resets both fields."""
        with self._lock:
            em_copy = copy.deepcopy(self.em)
            status_copy = copy.deepcopy(self.status)
            self.em = None
            self.status = None
        return em_copy, status_copy


snapshot = MeterSnapshot()


def on_every_5_seconds(em_data: dict, full_status: Optional[dict]) -> None:
    """
    Runs once every 5 seconds using the freshest unmodified data from your Shelly.
    Use this for console logging, MQTT publishing, database writes, etc.
    """
    real_total = em_data.get("total_act_power", 0.0)
    phase_a = em_data.get("a_act_power", 0.0)
    phase_b = em_data.get("b_act_power", 0.0)
    phase_c = em_data.get("c_act_power", 0.0)

    log.info(
        "[5s DATA] Real Total: %.1fW (A: %.1fW, B: %.1fW, C: %.1fW)",
        real_total, phase_a, phase_b, phase_c,
    )


def calculate_new_total_power(real_total: float) -> float:
    """
    Define your override logic for overall power consumption (in Watts).
    Positive = grid import (consumption), Negative = grid export (feed-in).
    """
    # EXAMPLE 1: Add a +50W offset (e.g., to keep a small grid import buffer)
    return real_total + 50.0

    # EXAMPLE 2: Force a fixed consumption value
    # return 250.0


def patch_em_dict(em_data: dict) -> None:
    """
    Updates total_act_power and distributes the delta proportionally across all
    phases so their sum continues to equal total_act_power.
    """
    if "total_act_power" not in em_data:
        return

    old_total = float(em_data["total_act_power"])
    new_total = float(calculate_new_total_power(old_total))
    diff = new_total - old_total

    em_data["total_act_power"] = round(new_total, 2)

    phase_keys = [k for k in ("a_act_power", "b_act_power", "c_act_power") if k in em_data]
    if phase_keys:
        if old_total != 0.0:
            for key in phase_keys:
                share = float(em_data[key]) / old_total
                em_data[key] = round(float(em_data[key]) + diff * share, 2)
        else:
            per_phase = diff / len(phase_keys)
            for key in phase_keys:
                em_data[key] = round(float(em_data[key]) + per_phase, 2)


def _flip_last_char(s: str) -> str:
    return s[:-1] + ("0" if s[-1] != "0" else "1")


def modify_shelly_payload(payload: dict | list) -> None:
    """Captures raw data for the 5s worker, then applies overrides in-place."""
    if isinstance(payload, list):
        for item in payload:
            modify_shelly_payload(item)
        return

    if not isinstance(payload, dict):
        return

    # Case 1: JSON-RPC envelope (POST /rpc or UDP RPC)
    if "result" in payload and isinstance(payload["result"], dict):
        modify_shelly_payload(payload["result"])

    # Case 2: Shelly.GetStatus response ("em:0" nested object)
    if "em:0" in payload and isinstance(payload["em:0"], dict):
        snapshot.capture(em=copy.deepcopy(payload["em:0"]), status=copy.deepcopy(payload))
        patch_em_dict(payload["em:0"])

    # Case 3: Direct EM.GetStatus response
    elif "total_act_power" in payload:
        snapshot.capture(em=copy.deepcopy(payload))
        patch_em_dict(payload)

    # Case 4: Distinct ID so the wrapper doesn't collide with the physical Shelly
    if "id" in payload and isinstance(payload["id"], str) and payload["id"].startswith("shellypro3em-"):
        payload["id"] = _flip_last_char(payload["id"])


# ---------------- 5-SECOND BACKGROUND WORKER ----------------
def five_second_worker():
    """
    Processes real meter data every 5 seconds by piggybacking on Solakon's live polls.
    Falls back to an active HTTP request only when Solakon is idle/asleep.
    """
    status_url = f"http://{REAL_SHELLY_IP}/rpc/Shelly.GetStatus"

    while True:
        start_time = time.monotonic()

        em_copy, status_copy = snapshot.take()  # resets both em and status

        # Fallback: actively poll Shelly if no live traffic occurred in the last 5s
        if em_copy is None:
            try:
                resp = http_session.get(status_url, timeout=2)
                resp.raise_for_status()
                status_copy = resp.json()
                em_copy = status_copy.get("em:0", {})
            except Exception as e:
                log.error("[5s POLL ERROR] Failed to query Shelly: %s", e)

        if em_copy is not None:
            on_every_5_seconds(em_copy, status_copy)

        elapsed = time.monotonic() - start_time
        time.sleep(max(0.1, LOG_INTERVAL - elapsed))


# ---------------- HTTP PROXY (PORT 80) ----------------
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host",
})


@app.route("/", defaults={"path": ""}, methods=["GET", "POST"])
@app.route("/<path:path>", methods=["GET", "POST"])
def http_proxy(path):
    target_url = f"http://{REAL_SHELLY_IP}/{path}"
    forward_headers = {k: v for k, v in request.headers if k.lower() not in _HOP_BY_HOP}

    try:
        if request.method == "GET":
            resp = http_session.get(
                target_url, params=request.args, headers=forward_headers, timeout=2
            )
        else:
            resp = http_session.post(
                target_url,
                params=request.args,
                headers=forward_headers,
                json=request.get_json(silent=True),
                data=None if request.is_json else request.data,
                timeout=2,
            )

        content_type = resp.headers.get("Content-Type", "")
        if "application/json" in content_type or path.startswith("rpc") or path == "shelly":
            try:
                payload = resp.json()
                modify_shelly_payload(payload)
                return jsonify(payload), resp.status_code
            except ValueError:
                pass

        return Response(resp.content, resp.status_code, content_type=content_type)
    except requests.RequestException as e:
        log.error("[HTTP PROXY ERROR] %s", e)
        return jsonify({"error": str(e)}), 502


# ---------------- UDP RPC PROXY (PORTS 1010 & 2220) ----------------
def udp_proxy_worker(port: int):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", port))
    log.info("[UDP] Listening on port %d -> %s:%d", port, REAL_SHELLY_IP, port)

    while True:
        try:
            data, client_addr = sock.recvfrom(4096)

            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as forward_sock:
                    forward_sock.settimeout(1.5)
                    forward_sock.sendto(data, (REAL_SHELLY_IP, port))
                    resp_data, _ = forward_sock.recvfrom(4096)
            except socket.timeout:
                log.warning(
                    "[UDP %d] Shelly did not respond within timeout; no reply sent to %s",
                    port, client_addr,
                )
                continue

            try:
                json_resp = json.loads(resp_data.decode("utf-8"))
                modify_shelly_payload(json_resp)
                resp_data = json.dumps(json_resp, separators=(",", ":")).encode("utf-8")
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass

            sock.sendto(resp_data, client_addr)
        except Exception as e:
            log.error("[UDP %d] Forward error: %s", port, e)


# ---------------- mDNS ADVERTISEMENT ----------------
def start_mdns() -> tuple[Zeroconf, ServiceInfo]:
    """Advertises the wrapper on the local network so the Solakon app discovers it."""
    try:
        info = http_session.get(f"http://{REAL_SHELLY_IP}/shelly", timeout=3).json()
        real_id = info.get("id", "shellypro3em-wrapper")
        fake_id = _flip_last_char(real_id)
    except Exception:
        fake_id = "shellypro3em-wrapper1"

    zc = Zeroconf()
    service_info = ServiceInfo(
        "_shelly._tcp.local.",
        f"{fake_id}._shelly._tcp.local.",
        addresses=[socket.inet_aton(WRAPPER_IP)],
        port=HTTP_PORT,
        properties={"gen": "2", "app": "Pro3EM", "ver": "1.0.0"},
        server=f"{fake_id}.local.",
    )
    zc.register_service(service_info)
    log.info("[mDNS] Registered %s at %s:%d", fake_id, WRAPPER_IP, HTTP_PORT)
    return zc, service_info


if __name__ == "__main__":
    # 1. Start the 5-second background worker
    threading.Thread(target=five_second_worker, daemon=True).start()

    # 2. Start UDP RPC listeners
    for p in UDP_PORTS:
        threading.Thread(target=udp_proxy_worker, args=(p,), daemon=True).start()

    # 3. Advertise via mDNS
    zeroconf_instance, zeroconf_service = start_mdns()

    try:
        log.info("[HTTP] Starting wrapper on %s:%d", WRAPPER_IP, HTTP_PORT)
        app.run(host="0.0.0.0", port=HTTP_PORT)
    finally:
        zeroconf_instance.unregister_service(zeroconf_service)
        zeroconf_instance.close()
--- done ---
