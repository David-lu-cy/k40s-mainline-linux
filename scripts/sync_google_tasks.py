#!/usr/bin/env python3
"""Sync the K40S task queue using a host's Google OAuth desktop client.

Set MUNCH_DASH_TOKEN, then run with --credentials /path/to/desktop-client.json
on first login. Subsequent runs reuse ~/.config/k40s-gtasks/token.json.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import tempfile
import threading
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay/usr/local/lib/munch"))
import munch_gtasks as gtasks

TOKEN_PATH = Path.home() / ".config/k40s-gtasks/token.json"
DASHBOARD = "http://172.16.42.1:8090"


def login(client: gtasks.GoogleTasksClient) -> None:
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    result = {}
    done = threading.Event()

    class Callback(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path)
            params = parse_qs(path.query)
            if path.path != "/callback" or params.get("state") != [state]:
                self.send_error(400)
                return
            result.setdefault("code", params.get("code", [""])[0])
            done.set()
            self.send_response(200 if result["code"] else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b"Return to the terminal. You can close this window.")

    # A browser may open idle speculative sockets before sending the actual callback.
    with ThreadingHTTPServer(("127.0.0.1", 0), Callback) as server:
        client.auth["redirect_uri"] = f"http://127.0.0.1:{server.server_port}/callback"
        url = gtasks.authorization_url(client.auth, state=state, code_challenge=challenge, code_challenge_method="S256")
        print("Open this Google consent page if your browser does not start:", url, sep="\n")
        worker = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        worker.start()
        try:
            webbrowser.open(url)
            done.wait(180)
        finally:
            server.shutdown()
            worker.join()
    if not result.get("code"):
        raise OSError("authorization cancelled or timed out")
    client.exchange(result["code"], verifier)


class Dashboard:
    def __init__(self, url: str, token: str):
        target = urlsplit(url)
        if (target.scheme not in ("http", "https") or not target.hostname or target.username is not None
                or target.query or target.fragment or not token):
            raise ValueError("invalid dashboard configuration")
        self.url = url.rstrip("/")
        if not self.url.endswith("/api/gtasks"):
            self.url += "/api/gtasks"
        self.token = token
        # Keep USB traffic and the dashboard bearer token away from system/Google proxies.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), gtasks.NoRedirect())

    def bridge(self, **body) -> dict:
        request = urllib.request.Request(
            self.url, data=json.dumps({"action": "bridge_sync", **body}, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.token},
        )
        result = gtasks.request_json(self.opener, request)
        if result.get("ok") is not True:
            raise OSError("bridge request failed")
        return result


def sync(dashboard: Dashboard, client: gtasks.GoogleTasksClient) -> dict:
    # A USB interruption after an insert must not create a second copy on retry.
    receipt_path = client.auth_path.with_name("ack.json")
    receipt = gtasks.read_private(receipt_path)
    pending = dashboard.bridge(pull_only=True)["pending_ops"]
    id_map = {}
    for op in pending:
        if op.get("id") in id_map:
            op["id"] = id_map[op["id"]]
        if receipt.get("op_ids") != [op["op_id"]]:
            remote_id = client.apply(op)
            receipt = {"ack_ops": 1, "op_ids": [op["op_id"]],
                       "id_map": {op["id"]: remote_id} if remote_id else {}}
            gtasks.write_private(receipt_path, receipt)
        id_map.update(receipt["id_map"])
        dashboard.bridge(**receipt)
        receipt_path.unlink(missing_ok=True)
        receipt = {}
    return dashboard.bridge(snapshot=client.snapshot(), ack_ops=0)["status"]


def self_test() -> None:
    from unittest import mock

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        engine = gtasks.GTasksEngine(root / "device")
        task = engine.handle_action({"action": "add_task", "title": "offline"})["tasks"][0]
        engine.handle_action({"action": "toggle_task", "id": task["id"]})

        class Device(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if self.path != "/api/gtasks" or self.headers.get("Authorization") != "Bearer local-test":
                    self.send_error(401)
                    return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                data = json.dumps(engine.handle_action(body)).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(data)

        client = gtasks.GoogleTasksClient({"client_id": "test"}, root / "host/token.json")
        remote = dict(task, id="remote", completed=True)
        with HTTPServer(("127.0.0.1", 0), Device) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            try:
                dashboard = Dashboard(f"http://127.0.0.1:{server.server_port}", "local-test")
                with (mock.patch.object(client, "apply", side_effect=["remote", ""]) as apply,
                      mock.patch.object(client, "snapshot", return_value={
                          "lists": [gtasks.DEFAULT_LIST], "tasks": [remote], "account_hint": "test",
                      })):
                    status = sync(dashboard, client)
                    assert apply.call_args_list[1].args[0]["id"] == "remote"
                    assert status["connected"] and status["mode"] == "bridge" and not status["pending_ops"]
                    assert engine.get_state()["tasks"] == [remote]
            finally:
                server.shutdown()
                thread.join()
    print("sync_google_tasks self-test: PASS")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--url", default=DASHBOARD, help="Dashboard base URL or full Tasks endpoint")
    parser.add_argument("--token", default=os.getenv("MUNCH_DASH_TOKEN"), help="Prefer MUNCH_DASH_TOKEN")
    parser.add_argument("--proxy", default="", help="HTTP(S) proxy for Google only, default uses system settings")
    parser.add_argument("--credentials", type=Path, help="Google desktop OAuth client JSON")
    parser.add_argument("--client-id", default=os.getenv("GOOGLE_CLIENT_ID"))
    parser.add_argument("--client-secret", default=os.getenv("GOOGLE_CLIENT_SECRET"))
    parser.add_argument("--account-hint", help="Public account label")
    parser.add_argument("--login", action="store_true", help="Repeat browser authorization")
    args = parser.parse_args(argv)
    if args.self_test:
        self_test()
        return 0
    if not args.token:
        parser.error("set MUNCH_DASH_TOKEN or use --token")
    try:
        dashboard = Dashboard(args.url, args.token)
        auth = gtasks.read_private(TOKEN_PATH)
        options = gtasks.read_private(args.credentials)["installed"] if args.credentials else {}
        client_id = args.client_id or options.get("client_id") or auth.get("client_id")
        if not client_id:
            parser.error("provide --credentials or --client-id for first login")
        if client_id != auth.get("client_id"):
            auth = {"client_id": client_id}
        secret = args.client_secret or options.get("client_secret")
        if secret:
            auth["client_secret"] = secret
        if args.account_hint is not None:
            auth["account_hint"] = args.account_hint
        client = gtasks.GoogleTasksClient(auth, TOKEN_PATH, args.proxy)
        if args.login or not auth.get("refresh_token"):
            login(client)
        else:
            gtasks.write_private(TOKEN_PATH, auth)
        status = sync(dashboard, client)
        print(f"Google Tasks synced. Pending operations: {status['pending_ops']}")
        return 0
    except gtasks.SYNC_ERRORS + (KeyError, AttributeError):
        print("Sync failed. Check dashboard authentication, Google login and proxy settings.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
