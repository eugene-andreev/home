import argparse
import logging
import sys
import time
import threading
from typing import Optional

import requests

POLL_INTERVAL = 5.0
HTTP_TIMEOUT = 3.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


def fmt_em(em: dict) -> str:
    def w(v):
        return f"{v:.1f}W" if isinstance(v, (int, float)) else str(v)
    return (
        f"Total={w(em.get('total_act_power', 'N/A'))}  "
        f"A={w(em.get('a_act_power', 'N/A'))}  "
        f"B={w(em.get('b_act_power', 'N/A'))}  "
        f"C={w(em.get('c_act_power', 'N/A'))}"
    )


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
            resp = session.get(
                f"{base}/rpc/EM.GetStatus",
                params={"id": 0},
                timeout=HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            em = resp.json()
            log.info("[HTTP] EM.GetStatus → %s", fmt_em(em))
        except Exception as e:
            log.error("[HTTP] EM.GetStatus failed: %s", e)

        stop.wait(max(0.1, POLL_INTERVAL - (time.monotonic() - start)))


def main() -> None:
    parser = argparse.ArgumentParser(description="Solakon ONE emulator — queries a Shelly Pro 3EM wrapper")
    parser.add_argument("--ip", required=True,
                        help="Wrapper IP address")
    parser.add_argument("--port", type=int, default=80,
                        help="HTTP port (default: 80)")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="Poll interval in seconds (default: 1)")
    args = parser.parse_args()

    global POLL_INTERVAL
    POLL_INTERVAL = args.interval

    log.info("Targeting %s:%d  interval:%.1fs", args.ip, args.port, POLL_INTERVAL)

    stop = threading.Event()
    t = threading.Thread(target=http_worker, args=(args.ip, args.port, stop), daemon=True)
    t.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("Shutting down...")
        stop.set()
        t.join(timeout=3)


if __name__ == "__main__":
    main()
