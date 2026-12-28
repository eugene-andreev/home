import copy
import logging
import threading
import time
from typing import Optional

import requests
from flask import Flask, request, jsonify, Response

# ================= CONFIGURATION =================
REAL_SHELLY_IP = "192.168.0.57"

LOG_INTERVAL = 5.0
HTTP_PORT = 80
UNREACHABLE_POWER = -10.0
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
_ZERO_EM = {"total_act_power": 0.0, "a_act_power": 0.0, "b_act_power": 0.0, "c_act_power": 0.0}
_UNREACHABLE_EM = {
    "total_act_power": UNREACHABLE_POWER,
    "a_act_power": round(UNREACHABLE_POWER / 3, 2),
    "b_act_power": round(UNREACHABLE_POWER / 3, 2),
    "c_act_power": round(UNREACHABLE_POWER / 3, 2),
}


class MeterSnapshot:
    """
    One-shot cache for a single poll cycle with three distinct states:
      fresh       — real data available, not yet consumed this cycle
      consumed    — real data was already served this cycle → caller returns 0W
      unreachable — last poll failed → caller returns UNREACHABLE_POWER
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._em: Optional[dict] = None
        self._consumed: bool = True
        self._unreachable: bool = True  # stays True until first successful poll

    def update(self, em: dict) -> None:
        with self._lock:
            self._em = copy.deepcopy(em)
            self._consumed = False
            self._unreachable = False

    def mark_unreachable(self) -> None:
        with self._lock:
            self._unreachable = True

    def consume(self) -> tuple[Optional[dict], str]:
        """Returns (em_copy, state) where state is 'fresh', 'consumed', or 'unreachable'."""
        with self._lock:
            if self._unreachable:
                return None, "unreachable"
            if self._em is None or self._consumed:
                return None, "consumed"
            self._consumed = True
            return copy.deepcopy(self._em), "fresh"

    def peek_em(self) -> Optional[dict]:
        with self._lock:
            return copy.deepcopy(self._em)


snapshot = MeterSnapshot()


def on_every_5_seconds(em_data: dict) -> None:
    log.info(
        "[5s DATA] Real Total: %.1fW (A: %.1fW, B: %.1fW, C: %.1fW)",
        em_data.get("total_act_power", 0.0),
        em_data.get("a_act_power", 0.0),
        em_data.get("b_act_power", 0.0),
        em_data.get("c_act_power", 0.0),
    )


def _apply_snapshot_to_em(em_data: dict) -> None:
    cached_em, state = snapshot.consume()
    if state == "unreachable":
        em_data.update(_UNREACHABLE_EM)
    elif state == "consumed":
        em_data.update(_ZERO_EM)
    else:  # fresh
        for key in _POWER_KEYS:
            if key in cached_em:
                em_data[key] = cached_em[key]


def modify_shelly_payload(payload: dict | list) -> None:
    if isinstance(payload, list):
        for item in payload:
            modify_shelly_payload(item)
        return
    if not isinstance(payload, dict):
        return

    if "result" in payload and isinstance(payload["result"], dict):
        modify_shelly_payload(payload["result"])
    elif "total_act_power" in payload:
        _apply_snapshot_to_em(payload)


# ---------------- 5-SECOND BACKGROUND WORKER ----------------
def five_second_worker():
    em_url = f"http://{REAL_SHELLY_IP}/rpc/EM.GetStatus?id=0"

    while True:
        start_time = time.monotonic()
        try:
            resp = http_session.get(em_url, timeout=2)
            resp.raise_for_status()
            em = resp.json()
            snapshot.update(em)
            on_every_5_seconds(em)
        except Exception as e:
            log.error("[5s POLL ERROR] Failed to query Shelly: %s", e)
            snapshot.mark_unreachable()
            on_every_5_seconds(_UNREACHABLE_EM)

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
    if path == "rpc/EM.GetStatus":
        em = snapshot.peek_em() or copy.deepcopy(_UNREACHABLE_EM)
        _apply_snapshot_to_em(em)
        return jsonify(em), 200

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


if __name__ == "__main__":
    threading.Thread(target=five_second_worker, daemon=True).start()

    app.run(host="0.0.0.0", port=HTTP_PORT)
