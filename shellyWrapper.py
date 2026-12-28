import copy
import logging
import threading
import time
from typing import Optional

import requests
from flask import Flask, request, jsonify, Response

# ================= CONFIGURATION =================
REAL_SHELLY_IP = "192.168.0.55"

LOG_INTERVAL = 5.0
HTTP_PORT = 80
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
EMA_ALPHA: float = 2.0 / (5 + 1)


class MeterSnapshot:
    """
    One-shot cache for a single poll cycle.

    update() stores fresh real-meter data, computes the EMA, and resets the
    consumed flag. consume() returns the cached EM data exactly once per cycle;
    every subsequent call returns (None, False) so the caller zeroes out the
    power fields. peek_em() returns data without consuming.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._em: Optional[dict] = None
        self._consumed: bool = True
        self._ema: Optional[float] = None

    def update(self, em: dict) -> None:
        real_total = float(em.get("total_act_power", 0.0))
        with self._lock:
            self._ema = real_total if self._ema is None else EMA_ALPHA * real_total + (1 - EMA_ALPHA) * self._ema
            self._em = copy.deepcopy(em)
            self._consumed = False

    def consume(self) -> tuple[Optional[dict], bool]:
        with self._lock:
            if self._em is None or self._consumed:
                return None, False
            self._consumed = True
            return copy.deepcopy(self._em), True

    def peek_em(self) -> Optional[dict]:
        with self._lock:
            return copy.deepcopy(self._em)

    @property
    def ema(self) -> Optional[float]:
        with self._lock:
            return self._ema


snapshot = MeterSnapshot()


def on_every_5_seconds(em_data: dict) -> None:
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
        cached = snapshot.peek_em()
        if cached is not None:
            _apply_snapshot_to_em(cached)
            return jsonify(cached), 200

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
