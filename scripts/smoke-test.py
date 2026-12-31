"""Exercise a compiled gateway over HTTP and Stratum without a Bitcoin node."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(api, route, status=200, method="GET"):
    req = urllib.request.Request(f"http://127.0.0.1:{api}{route}", method=method)
    try:
        response = DIRECT.open(req, timeout=3)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        body = response.read().decode("utf8")
        assert response.status == status, (route, response.status, body)
        assert response.headers.get("Access-Control-Allow-Origin") == "https://dashboard.example.com"
        return json.loads(body) if body and "json" in response.headers.get("Content-Type", "") else body


def run(args):
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    gateway = Path(args.gateway).resolve(strict=True)
    api, stratum = port(), port()
    env = {key: value for key, value in os.environ.items() if not key.startswith(
        ("BITCOIN_", "DIFFICULTY_", "P2P_", "p2p_", "BLOCK_SUBMIT_", "STRATUM_", "EXTRANONCE", "NONCETAKE_", "SOLO_POOL_"))}
    env.update(NETWORK="regtest", API_HOST="127.0.0.1", API_PORT=str(api),
               STRATUM_HOST="127.0.0.1", STRATUM_PORT=str(stratum),
               BITCOIN_RPC_URL="http://127.0.0.1", BITCOIN_RPC_PORT=str(port()), BITCOIN_RPC_TIMEOUT="1000",
               DATABASE_PATH=str(output / "gateway.sqlite"), BLOCK_SUBMIT_DATA_DIR=str(output),
               DOTENV_CONFIG_PATH=str(output / "absent.env"),
               CORS_ORIGIN="https://dashboard.example.com", LOG_LEVEL="error")
    report = {"gatewaySha256": hashlib.sha256(gateway.read_bytes()).hexdigest(), "checks": [], "status": "running"}
    child = None
    try:
        with (output / "stdout.log").open("wb") as out, (output / "stderr.log").open("wb") as err:
            child = subprocess.Popen([str(gateway)], cwd=args.cwd or ROOT, env=env, stdout=out, stderr=err, creationflags=NO_WINDOW)
            deadline = time.monotonic() + 20
            while True:
                assert child.poll() is None, "Gateway exited during startup"
                try:
                    request(api, "/api/health/live")
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
            report["checks"].append("live")
            assert request(api, "/api/config")["name"] == "NonceTake"
            assert request(api, "/api/pool")["totalMiners"] == 0
            assert request(api, "/api/info/chart") == []
            assert request(api, "/api/health/ready", 503)["ready"] is False
            assert request(api, "/api/network", 503)["ready"] is False
            assert request(api, "/api/config", 204, "OPTIONS") == ""
            request(api, "/api/config", 405, "POST")
            request(api, "/api/client/%ZZ", 400)
            request(api, "/api/client/a/%00", 400)
            request(api, "/assets/../package.blood", 404)
            assert "NonceTake" in request(api, "/")
            assert "ResourceBatch" in request(api, "/assets/dashboard.mjs")
            report["checks"].append("dashboard-routes-and-cors")
            address = "mipcBbFg9gMiCh81Kj8tqqdgoZub1ZJRfn"
            name = "rack/one?#"
            with socket.create_connection(("127.0.0.1", stratum), timeout=3) as sock:
                stream = sock.makefile("rb")
                def send(identifier, method, params):
                    sock.sendall(json.dumps({"id": identifier, "method": method, "params": params}).encode() + bytes([10]))
                    response = json.loads(stream.readline())
                    assert response["id"] == identifier and response["error"] is None, response
                    return response["result"]
                send(1, "mining.subscribe", ["smoke-agent"])
                assert send(2, "mining.authorize", [0, "x"]) is False
                assert send(3, "mining.authorize", [address + "." + name, "x"]) is True
                assert request(api, "/api/pool")["totalMiners"] == 1
                client = request(api, "/api/client/" + address)
                assert client["workersCount"] == 1 and client["workers"][0]["name"] == name
                session = client["workers"][0]["sessionId"]
                group_path = "/api/client/" + address + "/" + urllib.parse.quote(name, safe="")
                assert request(api, group_path)["name"] == name
                assert request(api, group_path + "/" + session)["sessionId"] == session
                request(api, group_path + "/missing", 404)
                info = request(api, "/api/info")
                assert info["userAgents"][0]["userAgent"] == "smoke-agent"
                assert info["blockData"] == [] and info["statisticsScope"] == "process-lifetime"
                report["checks"].append("real-stratum-session-dashboard")
                stream.close()
            duplicate_env = {**env, "API_PORT": str(port()), "STRATUM_PORT": str(port())}
            duplicate = subprocess.run([str(gateway)], cwd=args.cwd or ROOT, env=duplicate_env,
                                       capture_output=True, timeout=10, creationflags=NO_WINDOW)
            assert duplicate.returncode != 0, "Second gateway acquired the same database"
            assert child.poll() is None
            report["checks"].append("single-database-owner")
            started = time.monotonic()
            if os.name == "nt":
                (output / "STOP").touch()
                report["stopMethod"] = "STOP"
            else:
                child.send_signal(signal.SIGTERM)
                report["stopMethod"] = "SIGTERM"
            assert child.wait(timeout=8) == 0
            report["stopSeconds"] = round(time.monotonic() - started, 3)
            report["checks"].append("graceful-stop")
            report["status"] = "passed"
    except BaseException as error:
        report.update(status="failed", error=str(error))
        raise
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        report["cleanupCompleted"] = child is None or child.poll() is not None
        (output / "smoke-summary.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--cwd")
    run(parser.parse_args())
