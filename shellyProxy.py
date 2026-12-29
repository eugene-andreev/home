import logging

import requests
from flask import Flask, request, Response
from waitress import serve

REAL_SHELLY_IP = "192.168.0.57"
HTTP_PORT = 80

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

app = Flask(__name__)
http_session = requests.Session()

_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
})


@app.route("/", defaults={"path": ""}, methods=["GET", "POST"])
@app.route("/<path:path>", methods=["GET", "POST"])
def proxy(path):
    target_url = f"http://{REAL_SHELLY_IP}/{path}"
    forward_headers = {k: v for k, v in request.headers if k.lower() not in _HOP_BY_HOP}

    try:
        if request.method == "GET":
            resp = http_session.get(target_url, params=request.args, headers=forward_headers, timeout=2)
        else:
            resp = http_session.post(
                target_url,
                params=request.args,
                headers=forward_headers,
                json=request.get_json(silent=True),
                data=None if request.is_json else request.data,
                timeout=2,
            )

        response_headers = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP_BY_HOP}
        log.info("[%s] %s -> %d", request.method, path, resp.status_code)
        return Response(resp.content, resp.status_code, response_headers)

    except requests.RequestException as e:
        log.error("[PROXY ERROR] %s %s -> %s", request.method, path, e)
        return Response(str(e), 502)


if __name__ == "__main__":
    log.info("Starting proxy on port %d -> %s", HTTP_PORT, REAL_SHELLY_IP)
    serve(app, host="0.0.0.0", port=HTTP_PORT)
