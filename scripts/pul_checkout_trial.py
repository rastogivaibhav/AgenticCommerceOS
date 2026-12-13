"""Run from the ACOS root with Python 3.11+. Pass a PUL checkout and a compiled PUL executable, or --contract-only."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("source", type=Path)
mode = parser.add_mutually_exclusive_group(required=True)
mode.add_argument("--binary", type=Path)
mode.add_argument("--contract-only", action="store_true")
args = parser.parse_args()
sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(args.source.resolve()/"sdk/python")]
from acosplatform.plugins.checkout import run
from pul_client import Client


def proposal(discount):
    cart = run({"products":[{"price":10,"currency":"USD"}],
                "tenant_config":{"tax_rate":0.2},
                "loyalty":{"total_loyalty_discount":discount}})
    print("Synthetic checkout total", cart["total"])
    if cart["total"] >= 0:
        return None
    return {"owner":"rastogivaibhav","repo":"AgenticCommerceOS",
            "title":"Review negative checkout total in synthetic basket",
            "body":"Synthetic 10 USD basket with 15 USD discount and 20% tax resulted in a negative total."}


def exercise(client, data, key="acos-negative-cart-v1"):
    return client.execute("repo.github.create_issue","",data,key)


def contract(data):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    captured = []
    class Capture(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass
        def do_POST(self):
            captured.append((self.path,self.headers.get("X-PUL-App"),
                             json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b"{}")
    with HTTPServer(("127.0.0.1",0),Capture) as server:
        server.timeout = 5
        worker = Thread(target=server.handle_request)
        worker.start()
        result = exercise(Client(f"http://127.0.0.1:{server.server_port}","app_acos","pul_"+"0"*64),data)
        worker.join()
        assert result.http_status == 503 and not result.confirmed
        path,app,body = captured[0]
        assert path == "/v1/execute" and app == "app_acos"
        assert body["input"] == data and body["operation"] == "repo.github.create_issue"
        assert body["idempotencyKey"] == "acos-negative-cart-v1"
        print("SDK request captured on loopback. Deliberate HTTP 503. No PUL runtime tested.")


def runtime(binary, data, work):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        addr = "127.0.0.1:"+str(sock.getsockname()[1])
    env = {k:v for k,v in os.environ.items() if not k.startswith("PUL_")}
    env.update(PUL_URL="http://"+addr,PUL_DB_DSN=str(work/"trial.sqlite"),
               PUL_STATE=str(work/"state.json"),PUL_SECRETS=str(work/"secrets.json"))
    operator, app = work/"operator.token",work/"app.token"
    def cli(*params):
        return subprocess.run([binary,*params],cwd=work,env=env,timeout=15,capture_output=True,check=True)
    cli("init","--operator-token-file",operator)
    env["PUL_ADMIN_TOKEN_FILE"] = str(operator)
    server = subprocess.Popen([binary,"start",addr],cwd=work,env=env,stdout=subprocess.DEVNULL)
    try:
        for _ in range(60):
            if server.poll() is not None:
                raise RuntimeError("PUL exited")
            try:
                cli("status")
                break
            except subprocess.CalledProcessError:
                time.sleep(.2)
        else:
            raise RuntimeError("PUL unavailable")
        cli("app","register","acos","--token-file",app)
        client = Client(env["PUL_URL"],"app_acos",app.read_text().strip())
        result = exercise(client,data)
        assert result.http_status == 403 and result.provider_effect == "not_attempted"
        assert result.receipt_id and not result.confirmed
        assert client.execution(result.receipt_id).provider_effect == "not_attempted"
        assert exercise(client,data).receipt_id == result.receipt_id
        print("PUL denied the proposal, retained an app-scoped receipt and reused it on retry.")
        cli("app","allow","app_acos","repo.github.create_issue")
        cli("app","approval-required","app_acos","repo.github.create_issue")
        pending = exercise(client,data,"acos-negative-cart-approval-v1")
        assert pending.http_status == 403 and pending.status == "failed"
        assert pending.provider_effect == "not_attempted" and not pending.approval_id
        assert client.execution(pending.receipt_id).provider_effect == "not_attempted"
        assert exercise(client,data,"acos-negative-cart-approval-v1").receipt_id == pending.receipt_id
        print("PUL refused to queue approval without a verified named GitHub connection and made no provider attempt.")
        cli("stop")
        server.wait(timeout=10)
    finally:
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=10)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions must be enabled")
    binary = args.binary.resolve() if args.binary else None
    with tempfile.TemporaryDirectory() as directory:
        os.chdir(directory)
        assert proposal(0) is None
        issue = proposal(15)
        assert issue
        if args.contract_only:
            contract(issue)
        else:
            runtime(binary,issue,Path(directory))
