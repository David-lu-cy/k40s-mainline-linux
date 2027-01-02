"""Offline-first Google Tasks cache and shared REST client for the dashboard and host."""
from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

DEFAULT_LIST = {"id": "@default", "title": "我的任务"}
DEFAULT_REDIRECT = "http://127.0.0.1:8765/callback"
SCOPE = "https://www.googleapis.com/auth/tasks"
TASKS_API = "https://tasks.googleapis.com/tasks/v1"
TOKEN_URL = "https://oauth2.googleapis.com/token"
PRIVATE_KEYS = ("client_secret", "refresh_token", "access_token")
SYNC_ERRORS = (OSError, http.client.HTTPException, ValueError, TypeError, OverflowError, RecursionError)
ACTION_FIELDS = {
    "add_task": {"title", "notes", "due", "list_id"},
    "update_task": {"id", "title", "notes", "due", "list_id"},
    "toggle_task": {"id", "completed", "list_id"},
    "delete_task": {"id", "list_id"},
    "clear_completed": {"list_id"},
    "select_list": {"list_id"},
    "build_auth_url": {"client_id", "client_secret", "proxy_url", "redirect_uri"},
    "configure_oauth": {"client_id", "client_secret", "code", "refresh_token", "proxy_url",
                        "redirect_uri", "account_hint"},
    "bridge_sync": {"pull_only", "snapshot", "ack_ops", "op_ids", "id_map"},
    "sync": set(),
    "disconnect": set(),
}


def write_private(path: Path, obj: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            os.chmod(tmp.name, 0o600)
            tmp.write(json.dumps(obj, ensure_ascii=False, allow_nan=False).encode() + b"\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        if tmp is not None:
            Path(tmp.name).unlink(missing_ok=True)


def read_private(path: Path) -> dict:
    try:
        obj = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        raise OSError("invalid saved state") from None
    if not isinstance(obj, dict):
        raise OSError("invalid saved state")
    return obj


def _text(value, *, required=False, limit=8192) -> str:
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError("invalid text")
    try:
        value.encode()
    except UnicodeError:
        raise ValueError("invalid text") from None
    return value


def _identifier(value) -> str:
    value = _text(value, required=True, limit=1024)
    if value in (".", ".."):
        raise ValueError("invalid identifier")
    return value


def _date(value) -> str:
    if value:
        try:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                raise ValueError
            dt.date.fromisoformat(value)
        except (TypeError, ValueError):
            raise ValueError("invalid due date") from None
    return _text(value)


def _url(value: str, *, proxy=False):
    try:
        parts = urlsplit(_text(value, required=True))
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0:
            raise ValueError
        if parts.fragment or (proxy and (parts.query or parts.path not in ("", "/"))):
            raise ValueError
        if not proxy and parts.username is not None:
            raise ValueError
        return parts
    except ValueError:
        raise ValueError("invalid URL") from None


def authorization_url(auth: dict, **extra) -> str:
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": auth["client_id"], "redirect_uri": auth["redirect_uri"],
        "response_type": "code", "scope": SCOPE, "access_type": "offline",
        "prompt": "consent", **extra,
    })


def _extract_code(value: str) -> str:
    value = _text(value, required=True).strip()
    if "://" in value:
        value = parse_qs(_url(value).query).get("code", [""])[0]
    return _text(value, required=True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward authorization headers or request bodies to another endpoint."""

    def redirect_request(self, *args):
        return None


def request_json(opener, request) -> dict:
    with opener.open(request, timeout=10) as response:
        raw = response.read()
    if not raw and request.get_method() == "GET":
        raise OSError("empty remote page")
    result = json.loads(raw) if raw else {}
    if not isinstance(result, dict) or "error" in result:
        raise OSError("remote request failed")
    return result


class GoogleTasksClient:
    """A single sync session. Never use its opener for dashboard traffic."""

    def __init__(self, auth: dict, auth_path: Path, proxy: str = ""):
        self.auth = auth
        self.auth_path = auth_path
        proxy = proxy or auth.get("proxy_url", "")
        if proxy:
            _url(proxy, proxy=True)
        handlers = [urllib.request.ProxyHandler({"https": proxy})] if proxy else []
        self.opener = urllib.request.build_opener(*handlers, NoRedirect())

    def exchange(self, code: str = "", verifier: str = "") -> None:
        data = {"client_id": self.auth["client_id"]}
        if self.auth.get("client_secret"):
            data["client_secret"] = self.auth["client_secret"]
        if code:
            data.update(grant_type="authorization_code", code=code, redirect_uri=self.auth["redirect_uri"])
            if verifier:
                data["code_verifier"] = verifier
        else:
            data.update(grant_type="refresh_token", refresh_token=self.auth["refresh_token"])
        result = request_json(self.opener, urllib.request.Request(TOKEN_URL, data=urlencode(data).encode()))
        refresh = result.get("refresh_token") or self.auth.get("refresh_token")
        self.auth.update(
            access_token=_text(result.get("access_token"), required=True),
            refresh_token=_text(refresh, required=True),
            expires_at=int(time.time()) + int(result.get("expires_in", 3600)),
        )
        write_private(self.auth_path, self.auth)

    def _api(self, path: str, method="GET", payload=None) -> dict:
        if not self.auth.get("access_token") or self.auth.get("expires_at", 0) <= time.time() + 60:
            self.exchange()
        for attempt in range(2):
            request = urllib.request.Request(
                TASKS_API + path, method=method,
                data=json.dumps(payload).encode() if payload is not None else None,
                headers={"Authorization": "Bearer " + self.auth["access_token"],
                         "Content-Type": "application/json"},
            )
            try:
                return request_json(self.opener, request)
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and not attempt:
                    self.exchange()
                elif method == "DELETE" and exc.code in (404, 410):
                    return {}
                else:
                    raise

    def _items(self, path: str, **params):
        seen = set()
        while True:
            result = self._api(path + ("?" + urlencode(params) if params else ""))
            items = result.get("items", [])
            if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                raise ValueError("invalid page")
            yield from items
            token = result.get("nextPageToken")
            if not token:
                return
            if token in seen:
                raise ValueError("repeated page")
            seen.add(token)
            params["pageToken"] = token

    def snapshot(self) -> dict:
        lists = [{"id": _identifier(i.get("id")), "title": i.get("title", "")}
                 for i in self._items("/users/@me/lists")]
        tasks = []
        for item in lists:
            path = "/lists/" + quote(item["id"], safe="@") + "/tasks"
            for row in self._items(path, maxResults=100, showCompleted="true", showHidden="true"):
                if row.get("deleted") or row.get("hidden"):
                    continue
                updated = _text(row.get("updated", ""))
                tasks.append({
                    "id": _identifier(row.get("id")), "list_id": item["id"],
                    "title": row.get("title", ""), "notes": row.get("notes", ""),
                    "completed": row.get("status") == "completed", "due": _text(row.get("due") or "")[:10],
                    "updated_ts": int(dt.datetime.fromisoformat(updated.replace("Z", "+00:00")).timestamp())
                    if updated else 0,
                })
        return _scrub({"lists": lists, "tasks": tasks, "account_hint": self.auth.get("account_hint", "")}, self.auth)

    def apply(self, op: dict) -> str:
        """Return the server-assigned ID only for inserts."""
        path = "/lists/" + quote(_identifier(op.get("list_id")), safe="@")
        action = op["action"]
        if action == "clear_completed":
            self._api(path + "/clear", "POST")
            return ""
        path += "/tasks"
        payload = {k: op[k] for k in ("title", "notes") if k in op}
        if "due" in op:
            payload["due"] = op["due"] + "T00:00:00.000Z" if op["due"] else None
        if action == "add_task":
            return _identifier(self._api(path, "POST", payload).get("id"))
        path += "/" + quote(_identifier(op.get("id")), safe="")
        if action == "delete_task":
            self._api(path, "DELETE")
        elif action in ("toggle_task", "update_task"):
            if action == "toggle_task":
                payload["status"] = "completed" if op["completed"] else "needsAction"
                if not op["completed"]:
                    payload["completed"] = None
            self._api(path, "PATCH", payload)
        else:
            raise ValueError("unknown operation")
        return ""


def _scrub(value, auth: dict, *, storing=False):
    # Even remote text and user-provided hints must not echo a stored credential.
    sensitive = [*PRIVATE_KEYS, *(auth[k] for k in PRIVATE_KEYS if auth.get(k))]

    def clean(item, key=""):
        if isinstance(item, dict):
            return {k: clean(v, k) for k, v in item.items() if k not in PRIVATE_KEYS}
        if isinstance(item, list):
            return [clean(v) for v in item]
        if isinstance(item, str):
            # Never rewrite queue keys or protocol constants on disk.
            if key in ("op_id", "action", "mode") or (storing and key not in ("notes", "title", "account_hint")):
                return item
            for secret in sensitive:
                item = item.replace(secret, "[redacted]")
        return item

    return clean(value)


def _new_cache() -> dict:
    return {"lists": [DEFAULT_LIST.copy()], "tasks": [], "active_list_id": "@default",
            "pending_ops": [], "mode": "offline", "last_sync_ts": 0, "sync_error": "", "account_hint": ""}


def _operation(body: dict, cache: dict, list_id: str) -> dict:
    action = body["action"]
    op = {"action": action, "list_id": list_id, "op_id": secrets.token_hex(16),
          "updated_ts": int(time.time())}
    if action == "clear_completed":
        return op
    if action == "add_task":
        op["id"] = "local-" + secrets.token_hex(16)
    else:
        op["id"] = _identifier(body.get("id"))
        task = next((t for t in cache["tasks"] if t["list_id"] == list_id and t["id"] == op["id"]), None)
        if not task:
            raise ValueError("task not found")
        if action == "toggle_task":
            completed = body.get("completed", not task["completed"])
            if type(completed) is not bool:
                raise ValueError("invalid completion")
            op["completed"] = completed
    if action in ("add_task", "update_task"):
        if action == "update_task" and not body.keys() & {"title", "notes", "due"}:
            raise ValueError("missing changes")
        if action == "add_task" or "title" in body:
            op["title"] = _text(body.get("title"), required=True, limit=200).strip()
        if "notes" in body:
            op["notes"] = _text(body["notes"], limit=8192)
        if "due" in body:
            op["due"] = _date(body["due"])
    return op


def _apply_local(tasks: dict, op: dict) -> None:
    lid = op["list_id"]
    if op["action"] == "clear_completed":
        for key in [k for k, t in tasks.items() if k[0] == lid and t["completed"]]:
            del tasks[key]
        return
    key = lid, op["id"]
    if op["action"] == "delete_task":
        tasks.pop(key, None)
        return
    if op["action"] == "add_task":
        tasks[key] = {"id": op["id"], "list_id": lid, "notes": "", "due": "", "completed": False}
    if key in tasks:
        tasks[key].update({k: op[k] for k in ("title", "notes", "due", "completed", "updated_ts") if k in op})


def _ack(cache: dict, count: int, op_ids=None, id_map=None) -> None:
    """Only drop confirmed operations. Later edits must follow the inserted task's new ID."""
    pending = cache["pending_ops"]
    if type(count) is not int or not 0 <= count <= len(pending):
        raise ValueError("invalid acknowledgement")
    if op_ids is not None and op_ids != [op["op_id"] for op in pending[:count]]:
        raise ValueError("stale acknowledgement")
    if id_map is not None:
        inserted = {op["id"] for op in pending[:count] if op["action"] == "add_task"}
        if not isinstance(id_map, dict) or id_map.keys() - inserted:
            raise ValueError("invalid ID mapping")
        for collection in (pending[count:], cache["tasks"]):
            for entry in collection:
                if entry.get("id") in id_map:
                    entry["id"] = _identifier(id_map[entry["id"]])
    del pending[:count]


def _merge(cache: dict, snapshot: dict, mode: str) -> None:
    """Replace a complete snapshot, then overlay edits made since the bridge pulled."""
    if (not isinstance(snapshot, dict) or not isinstance(snapshot.get("lists"), list)
            or not isinstance(snapshot.get("tasks"), list)):
        raise ValueError("invalid snapshot")
    lists, tasks = {}, {}
    for row in snapshot["lists"] or [DEFAULT_LIST]:
        if not isinstance(row, dict):
            raise ValueError("invalid list")
        lid = _identifier(row.get("id"))
        lists[lid] = {"id": lid, "title": _text(row.get("title", ""))}
    for row in snapshot["tasks"]:
        if not isinstance(row, dict):
            raise ValueError("invalid task")
        lid = _identifier(row.get("list_id", next(iter(lists))))
        tid = _identifier(row.get("id"))
        completed, updated = row.get("completed", False), row.get("updated_ts", 0)
        if lid not in lists or type(completed) is not bool or type(updated) is not int or (lid, tid) in tasks:
            raise ValueError("invalid task")
        tasks[lid, tid] = {
            "id": tid, "list_id": lid, "title": _text(row.get("title", "")),
            "notes": _text(row.get("notes", "")), "due": _date(row.get("due", "")),
            "completed": completed, "updated_ts": updated,
        }
    if cache["pending_ops"]:
        old_tasks = {(t["list_id"], t["id"]): t for t in cache["tasks"]}
        old_lists = {i["id"]: i for i in cache["lists"]}
        for op in cache["pending_ops"]:
            lid = op["list_id"]
            lists.setdefault(lid, old_lists.get(lid, {"id": lid, "title": lid}))
            key = lid, op.get("id")
            if key in old_tasks and key not in tasks:
                tasks[key] = old_tasks[key]
            _apply_local(tasks, op)
    if cache["active_list_id"] not in lists:
        cache["active_list_id"] = next(iter(lists))
    cache.update(lists=list(lists.values()), tasks=list(tasks.values()), mode=mode,
                 account_hint=_text(snapshot.get("account_hint", "")), last_sync_ts=int(time.time()), sync_error="")


def _configured(auth: dict) -> bool:
    return bool(auth.get("client_id") and auth.get("refresh_token"))


def _oauth_options(body: dict, previous: dict) -> dict:
    client_id = _text(body.get("client_id", previous.get("client_id")), required=True).strip()
    auth = previous.copy() if client_id == previous.get("client_id") else {}
    auth["client_id"] = client_id
    for key in ("client_secret", "proxy_url", "account_hint", "redirect_uri"):
        if key in body:
            auth[key] = _text(body[key]).strip()
    if auth.get("proxy_url"):
        _url(auth["proxy_url"], proxy=True)
    auth["redirect_uri"] = auth.get("redirect_uri") or DEFAULT_REDIRECT
    _url(auth["redirect_uri"])
    return auth


class GTasksEngine:
    """Serialize writers. GET can read the last atomic commit even during a slow sync."""

    def __init__(self, state_dir: Path = Path("/var/lib/munch-dashboard")):
        self.auth_path = Path(state_dir) / "gtasks_auth.json"
        self.cache_path = Path(state_dir) / "gtasks_cache.json"
        self._writer = threading.Lock()

    def _save(self, cache: dict, auth: dict) -> None:
        write_private(self.cache_path, _scrub(cache, auth, storing=True))

    def _load(self) -> dict:
        cache = read_private(self.cache_path)
        if not cache:
            return _new_cache()
        if (_new_cache().keys() - cache.keys()
                or not all(isinstance(cache[key], list) for key in ("tasks", "lists", "pending_ops"))):
            raise OSError("invalid task cache")
        return cache

    def get_state(self) -> dict:
        auth = read_private(self.auth_path)
        cache = self._load()
        mode = cache["mode"]
        if mode == "google" and not _configured(auth):
            mode = "offline"
        proxy = auth.get("proxy_url", "")
        if proxy:
            parts = _url(proxy, proxy=True)
            proxy = parts.scheme + "://" + parts.netloc.split("@")[-1]
        status = {
            "configured": _configured(auth) or mode == "bridge",
            "connected": mode in ("google", "bridge") and not cache["sync_error"],
            "mode": mode, "account_hint": cache["account_hint"] or auth.get("account_hint", ""),
            "client_id_hint": auth["client_id"][:6] + "…" if auth.get("client_id") else "",
            "proxy_url": proxy, "active_list_id": cache["active_list_id"],
            "last_sync_ts": cache["last_sync_ts"], "sync_error": cache["sync_error"],
            "pending_ops": len(cache["pending_ops"]),
        }
        return _scrub({"ok": True, "status": status, "lists": cache["lists"], "tasks": cache["tasks"]}, auth)

    def _sync(self, cache: dict, auth: dict, code: str = "") -> None:
        try:
            client = GoogleTasksClient(auth, self.auth_path)
            if code:
                client.exchange(code)
            while cache["pending_ops"]:
                op = cache["pending_ops"][0]
                remote_id = client.apply(op)
                _ack(cache, 1, id_map={op["id"]: remote_id} if remote_id else None)
                # Persist each success before the next network request, even before the pull.
                self._save(cache, auth)
            _merge(cache, client.snapshot(), "google")
        except SYNC_ERRORS:
            cache.update(mode="offline", sync_error="Google Tasks sync failed")
        self._save(cache, auth)

    def handle_action(self, body: dict) -> dict:
        if not isinstance(body, dict) or not isinstance(body.get("action"), str):
            raise ValueError("invalid action")
        action = body["action"]
        if action not in ACTION_FIELDS or body.keys() - {"action"} - ACTION_FIELDS[action]:
            raise ValueError("invalid action fields")
        with self._writer:
            cache = self._load()
            auth = read_private(self.auth_path)
            extra = {}
            if action in ("add_task", "toggle_task", "update_task", "delete_task", "clear_completed", "select_list"):
                lid = _identifier(body.get("list_id", None if action == "select_list" else cache["active_list_id"]))
                if not any(i["id"] == lid for i in cache["lists"]):
                    cache["lists"].append({"id": lid, "title": lid})
                if action == "select_list":
                    cache["active_list_id"] = lid
                else:
                    op = _operation(body, cache, lid)
                    tasks = {(t["list_id"], t["id"]): t for t in cache["tasks"]}
                    _apply_local(tasks, op)
                    cache["tasks"] = list(tasks.values())
                    cache["pending_ops"].append(op)
                self._save(cache, auth)
                if action != "select_list" and _configured(auth):
                    self._sync(cache, auth)
            elif action in ("build_auth_url", "configure_oauth"):
                if action == "build_auth_url":
                    _text(body.get("client_id"), required=True)
                auth = _oauth_options(body, auth)
                if action == "build_auth_url":
                    write_private(self.auth_path, auth)
                    extra["auth_url"] = authorization_url(auth)
                else:
                    code = _text(body.get("code", "")).strip()
                    if code:
                        code = _extract_code(code)
                    refresh = _text(body.get("refresh_token", "")).strip()
                    if refresh:
                        auth["refresh_token"] = refresh
                        auth.pop("access_token", None)
                    if not code and not _configured(auth):
                        raise ValueError("missing credentials")
                    if not code:
                        write_private(self.auth_path, auth)
                    self._sync(cache, auth, code)
            elif action == "sync":
                if _configured(auth):
                    self._sync(cache, auth)
            elif action == "bridge_sync":
                if type(body.get("pull_only", False)) is not bool:
                    raise ValueError("invalid bridge request")
                if body.get("pull_only") or not (body.keys() & {"snapshot", "ack_ops"}):
                    extra["pending_ops"] = cache["pending_ops"]
                else:
                    _ack(cache, body.get("ack_ops", 0), body.get("op_ids"), body.get("id_map"))
                    if "snapshot" in body:
                        _merge(cache, body["snapshot"], "bridge")
                    self._save(cache, auth)
            elif action == "disconnect":
                self.auth_path.unlink(missing_ok=True)
                cache.update(mode="offline", account_hint="", sync_error="", last_sync_ts=0)
                self._save(cache, auth)
            return self.get_state() | _scrub(extra, auth)
