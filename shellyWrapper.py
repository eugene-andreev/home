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
REAL_SHELLY_IP = "192.168.0.20"
WRAPPER_IP = "192.168.0.21"
LOG_INTERVAL = 5.0
HTTP_PORT = 80
UDP_PORTS = [1010, 2220]
# =================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

app = Flask(__name__)
http_session = requests.Session()

_POWER_KEYS = frozenset({"total_act_power", "a_act_power", "b_act_power", "c_act_power"})
_EM_RPC_METHODS = frozenset({"EM.GetStatus", "Shelly.GetStatus"})
EMA_ALPHA: float = 2.0 / (5 + 1)


class MeterSnapshot:
    """
    One-shot cache for a single poll cycle.

    update() stores fresh real-meter data, computes the EMA, and resets the
    consumed flag. consume() returns the cached EM data exactly once per cycle;
    every subsequent call returns (None, False) so the caller zeroes out the
    power fields. peek_* methods return data without consuming.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._em: Optional[dict] = None
        self._status: Optional[dict] = None
        self._consumed: bool = True
        self._ema: Optional[float] = None

    def update(self, em: dict, status: Optional[dict] = None) -> None:
        real_total = float(em.get("total_act_power", 0.0))
        with self._lock:
            if self._ema is None:
                self._ema = real_total
            else:
                self._ema = EMA_ALPHA * real_total + (1 - EMA_ALPHA) * self._ema
            self._em = copy.deepcopy(em)
            if status is not None:
                self._status = copy.deepcopy(status)
            self._consumed = False

    def consume(self) -> tuple[Optional[dict], bool]:
        """Return (em_copy, is_fresh). is_fresh=False → caller should zero out."""
        with self._lock:
            if self._em is None or self._consumed:
                return None, False
            self._consumed = True
            return copy.deepcopy(self._em), True

    def peek_em(self) -> Optional[dict]:
        """Return a copy of the cached EM data without consuming."""
        with self._lock:
            return copy.deepcopy(self._em)

    def peek_status(self) -> Optional[dict]:
        """Return a copy of the cached full Shelly status without consuming."""
        with self._lock:
            return copy.deepcopy(self._status)

    @property
    def ema(self) -> Optional[float]:
        with self._lock:
            return self._ema


snapshot = MeterSnapshot()


def on_every_5_seconds(em_data: dict, full_status: Optional[dict]) -> None:
    real_total = em_data.get("total_act_power", 0.0)
    phase_a = em_data.get("a_act_power", 0.0)
    phase_b = em_data.get("b_act_power", 0.0)
    phase_c = em_data.get("c_act_power", 0.0)
    log.info(
        "[5s DATA] Real Total: %.1fW (A: %.1fW, B: %.1fW, C: %.1fW)  EMA: %.1fW",
        real_total, phase_a, phase_b, phase_c, snapshot.ema or 0.0,
    )


def calculate_new_total_power(real_total: float) -> float:
    ema = snapshot.ema
    return ema if ema is not None else real_total


def patch_em_dict(em_data: dict) -> None:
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


def _zero_power_fields(em_data: dict) -> None:
    for key in _POWER_KEYS:
        if key in em_data:
            em_data[key] = 0.0


def _apply_snapshot_to_em(em_data: dict) -> None:
    cached_em, is_fresh = snapshot.consume()
    if not is_fresh:
        _zero_power_fields(em_data)
        log.debug("[CACHE] Already consumed this cycle — returning zero power")
    else:
        patch_em_dict(cached_em)
        for key in _POWER_KEYS:
            if key in cached_em:
                em_data[key] = cached_em[key]


def _flip_last_char(s: str) -> str:
    return s[:-1] + ("0" if s[-1] != "0" else "1")


def modify_shelly_payload(payload: dict | list) -> None:
    if isinstance(payload, list):
        for item in payload:
            modify_shelly_payload(item)
        return
    if not isinstance(payload, dict):
        return

    if "result" in payload and isinstance(payload["result"], dict):
        modify_shelly_payload(payload["result"])

    if "em:0" in payload and isinstance(payload["em:0"], dict):
        _apply_snapshot_to_em(payload["em:0"])
    elif "total_act_power" in payload:
        _apply_snapshot_to_em(payload)

    if "id" in payload and isinstance(payload["id"], str) and payload["id"].startswith("shellypro3em-"):
        payload["id"] = _flip_last_char(payload["id"])


def _get_rpc_method(path: str, body: Optional[dict]) -> Optional[str]:
    """Extract the RPC method name from either a GET path or a POST JSON-RPC body."""
    if path.startswith("rpc/"):
        return path[4:]
    if body:
        return body.get("method")
    return None


# ---------------- 5-SECOND BACKGROUND WORKER ----------------
def five_second_worker():
    status_url = f"http://{REAL_SHELLY_IP}/rpc/Shelly.GetStatus"

    while True:
        start_time = time.monotonic()
        try:
            resp = http_session.get(status_url, timeout=2)
            resp.raise_for_status()
            status = resp.json()
            em = status.get("em:0", {})
            snapshot.update(em, status)
            on_every_5_seconds(em, status)
        except Exception as e:
            log.error("[5s POLL ERROR] Failed to query Shelly: %s", e)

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
    body = request.get_json(silent=True)
    rpc_method = _get_rpc_method(path, body)

    # Serve EM-data RPCs from cache — avoids concurrent requests to the Shelly
    # which overload its small HTTP server and cause 502s.
    if rpc_method in _EM_RPC_METHODS:
        cached = snapshot.peek_status() if rpc_method == "Shelly.GetStatus" else snapshot.peek_em()
        if cached is not None:
            response = {"id": (body or {}).get("id", 1), "result": cached} if body else cached
            modify_shelly_payload(response)
            return jsonify(response), 200
        # Cache empty (startup race) — fall through to real proxy below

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
                json=body,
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
    threading.Thread(target=five_second_worker, daemon=True).start()

    for p in UDP_PORTS:
        threading.Thread(target=udp_proxy_worker, args=(p,), daemon=True).start()

    zeroconf_instance, zeroconf_service = start_mdns()

    try:
        log.info("[HTTP] Starting wrapper on %s:%d", WRAPPER_IP, HTTP_PORT)
        app.run(host="0.0.0.0", port=HTTP_PORT)
    finally:
        zeroconf_instance.unregister_service(zeroconf_service)
        zeroconf_instance.close()
