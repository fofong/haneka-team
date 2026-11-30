"""Haneka Team independent macOS client using AppKit and WKWebView."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import queue
import threading
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

import objc
from AppKit import (
    NSAppearance,
    NSAppearanceNameDarkAqua,
    NSApplication,
    NSApplicationActivationPolicyRegular,
    NSColor,
    NSMakeRect,
    NSMakeSize,
    NSWindow,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskMiniaturizable,
    NSWindowStyleMaskResizable,
    NSWindowStyleMaskTitled,
    NSWindowStyleMaskFullSizeContentView,
    NSWindowTitleHidden,
)
from Foundation import NSObject, NSTimer

objc.loadBundle("WebKit", bundle_path="/System/Library/Frameworks/WebKit.framework", module_globals=globals())
objc.registerMetaDataForSelector(b"WKWebView", b"evaluateJavaScript:completionHandler:", {
    "arguments": {3: {"callable": {"retval": {"type": b"v"}, "arguments": {
        0: {"type": b"^v"}, 1: {"type": b"@"}, 2: {"type": b"@"},
    }}}},
})

ROOT = Path(__file__).resolve().parent
UI = ROOT / "team_client"
DEFAULT_API_URL = "http://127.0.0.1:18877"
MAX_REQUEST_BYTES = 1_000_000


class TeamAPI:
    """Allow-listed Team /v1 adapter; session tokens remain in process memory."""

    def __init__(self) -> None:
        self._api_url = DEFAULT_API_URL
        self._token: str | None = None
        self._user: str | None = None
        self._lock = threading.RLock()

    def call(self, operation: str, payload: dict[str, Any] | None = None) -> Any:
        payload = payload if isinstance(payload, dict) else {}
        if operation == "preview_config":
            user = os.environ.get("HANEKA_TEAM_PREVIEW_USER", "").strip()
            return {"api_url": DEFAULT_API_URL, "user": user} if user else {}
        if operation == "login":
            return self._login(payload)
        if operation == "logout":
            with self._lock:
                self._token = None
                self._user = None
            return {"ok": True}
        with self._lock:
            api_url, token = self._api_url, self._token
        if not token:
            return {"error": "AUTH_REQUIRED", "status": 401}

        routes: dict[str, tuple[str, str, dict[str, Any] | None]] = {
            "bootstrap": ("GET", "/v1/bootstrap", None),
            "tasks": ("GET", "/v1/tasks", None),
            "approvals": ("GET", "/v1/approvals", None),
            "agent_roles": ("GET", "/v1/agent-roles", None),
            "shared_model_status": ("GET", "/local/model-settings/server/status", None),
        }
        if operation in routes:
            method, path, body = routes[operation]
            return self._http(api_url, method, path, body, token)

        if operation == "create_agent_role":
            return self._http(api_url, "POST", "/v1/agent-roles", {
                "name": payload.get("name"),
                "persona": payload.get("persona", ""),
                "duty": payload.get("duty", ""),
                "capabilities": payload.get("capabilities", []),
                "skills": self._safe_skills(payload.get("skills", [])),
            }, token)

        if operation == "users":
            q = payload.get("q")
            query = f"?q={quote(str(q), safe='')}" if isinstance(q, str) and q.strip() else ""
            return self._http(api_url, "GET", f"/v1/users{query}", None, token)
        if operation == "friend_requests":
            return self._http(api_url, "GET", "/v1/friend-requests", None, token)
        if operation == "friend_request":
            to = payload.get("to")
            if not isinstance(to, str) or not to.strip() or len(to) > 80:
                return {"error": "INVALID_NAME"}
            return self._http(api_url, "POST", "/v1/friend-requests", {"to": to.strip()}, token)
        if operation == "friend_request_decide":
            frm, action = payload.get("from"), payload.get("action")
            if not isinstance(frm, str) or not frm or len(frm) > 80 or action not in ("approve", "decline"):
                return {"error": "INVALID_REQUEST"}
            return self._http(api_url, "POST",
                              f"/v1/friend-requests/{quote(frm, safe='')}/{action}", {}, token)
        if operation == "open_friend_conversation":
            name = payload.get("name")
            if not isinstance(name, str) or not name or len(name) > 80:
                return {"error": "INVALID_NAME"}
            return self._http(api_url, "POST",
                              f"/v1/friends/{quote(name, safe='')}/conversation", {}, token)
        if operation == "friend_set_remark":
            name, remark = payload.get("name"), payload.get("remark")
            if (not isinstance(name, str) or not name or len(name) > 80
                    or not isinstance(remark, str) or len(remark) > 40):
                return {"error": "INVALID_REQUEST"}
            return self._http(api_url, "PUT",
                              f"/v1/friends/{quote(name, safe='')}/remark", {"remark": remark}, token)
        if operation == "friend_remove":
            name = payload.get("name")
            if not isinstance(name, str) or not name or len(name) > 80:
                return {"error": "INVALID_NAME"}
            return self._http(api_url, "DELETE", f"/v1/friends/{quote(name, safe='')}", None, token)

        role_id = payload.get("role_id")
        if operation in {"update_agent_role", "delete_agent_role", "agent_memories",
                         "add_agent_memory", "forget_agent_memory", "open_agent_conversation"}:
            if not isinstance(role_id, str) or not role_id or len(role_id) > 80:
                return {"error": "INVALID_ROLE_ID"}
            encoded_role = quote(role_id, safe="")
            if operation == "update_agent_role":
                return self._http(api_url, "PUT", f"/v1/agent-roles/{encoded_role}", {
                    key: payload[key] for key in ("name", "persona", "duty", "capabilities") if key in payload
                } | ({"skills": self._safe_skills(payload["skills"])} if "skills" in payload else {}), token)
            if operation == "delete_agent_role":
                return self._http(api_url, "DELETE", f"/v1/agent-roles/{encoded_role}", None, token)
            if operation == "agent_memories":
                return self._http(api_url, "GET", f"/v1/agent-roles/{encoded_role}/memories", None, token)
            if operation == "add_agent_memory":
                text = payload.get("text")
                if not isinstance(text, str):
                    return {"error": "INVALID_MEMORY"}
                return self._http(api_url, "POST", f"/v1/agent-roles/{encoded_role}/memories",
                                  {"text": text[:4000]}, token)
            if operation == "forget_agent_memory":
                memory_id = payload.get("memory_id")
                if not isinstance(memory_id, str) or not memory_id or len(memory_id) > 128:
                    return {"error": "INVALID_MEMORY_ID"}
                encoded_memory = quote(memory_id, safe="")
                return self._http(api_url, "DELETE",
                                  f"/v1/agent-roles/{encoded_role}/memories/{encoded_memory}", None, token)
            return self._http(api_url, "POST", f"/v1/agent-roles/{encoded_role}/conversation", None, token)

        if operation == "create_group":
            role_ids = payload.get("role_ids", [])
            if not isinstance(role_ids, list) or not all(isinstance(item, str) and item for item in role_ids):
                return {"error": "INVALID_ROLE_IDS"}
            return self._http(api_url, "POST", "/v1/conversations", {
                "name": payload.get("name"), "mode": payload.get("mode", "free_discussion"),
                "role_ids": role_ids[:20],
            }, token)

        group_id = payload.get("group_id")
        if not isinstance(group_id, str) or not group_id or len(group_id) > 128:
            return {"error": "INVALID_GROUP_ID"}
        encoded_group = quote(group_id, safe="")
        if operation == "add_group_member":
            role_id = payload.get("role_id")
            if not isinstance(role_id, str) or not role_id or len(role_id) > 80:
                return {"error": "INVALID_ROLE_ID"}
            return self._http(api_url, "POST", f"/v1/conversations/{encoded_group}/members",
                              {"role_id": role_id}, token)
        if operation == "remove_group_member":
            member_id = payload.get("member_id")
            if not isinstance(member_id, str) or not member_id or len(member_id) > 128:
                return {"error": "INVALID_MEMBER_ID"}
            encoded_member = quote(member_id, safe="")
            return self._http(api_url, "DELETE",
                              f"/v1/conversations/{encoded_group}/members/{encoded_member}", None, token)
        if operation == "recall_message":
            message_id = payload.get("message_id")
            if not isinstance(message_id, str) or not message_id or len(message_id) > 128:
                return {"error": "INVALID_MESSAGE_ID"}
            encoded_message = quote(message_id, safe="")
            return self._http(api_url, "POST",
                              f"/v1/conversations/{encoded_group}/messages/{encoded_message}/recall", None, token)
        if operation == "mark_read":
            body: dict[str, Any] = {}
            seq = payload.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0:
                body["seq"] = seq
            return self._http(api_url, "POST", f"/v1/conversations/{encoded_group}/read", body, token)
        if operation == "set_conversation_prefs":
            prefs: dict[str, Any] = {}
            for key in ("pinned", "muted"):
                if isinstance(payload.get(key), bool):
                    prefs[key] = payload[key]
            return self._http(api_url, "PATCH", f"/v1/conversations/{encoded_group}/member-prefs", prefs, token)
        if operation == "members":
            return self._http(api_url, "GET", f"/v1/conversations/{encoded_group}/members", None, token)
        if operation == "messages":
            cursor = self._safe_int(payload.get("cursor", 0), 0, 2**63 - 1)
            limit = self._safe_int(payload.get("limit", 100), 1, 200)
            params: dict[str, Any] = {"cursor": cursor, "limit": limit}
            q = payload.get("q")
            if isinstance(q, str) and q.strip():
                params["q"] = q.strip()[:100]
            query = urlencode(params)
            return self._http(api_url, "GET", f"/v1/conversations/{encoded_group}/messages?{query}", None, token)
        if operation == "events":
            since = self._safe_int(payload.get("since", 0), 0, 2**63 - 1)
            limit = self._safe_int(payload.get("limit", 100), 1, 500)
            query = urlencode({"since": since, "limit": limit})
            return self._http(api_url, "GET", f"/v1/conversations/{encoded_group}/events?{query}", None, token)
        if operation == "post_message":
            text = payload.get("text")
            message_id = payload.get("client_message_id")
            if not isinstance(text, str) or not isinstance(message_id, str):
                return {"error": "INVALID_MESSAGE"}
            return self._http(api_url, "POST", f"/v1/conversations/{encoded_group}/messages", {
                "text": text[:8000], "client_message_id": message_id[:128],
            }, token)
        if operation == "create_task":
            task = {key: payload.get(key) for key in ("group_id", "assignee", "title", "brief", "client_task_id")}
            if not all(isinstance(value, str) and value for value in task.values()):
                return {"error": "INVALID_TASK"}
            task["title"] = task["title"][:160]
            task["brief"] = task["brief"][:10000]
            task["assignee"] = task["assignee"][:128]
            task["client_task_id"] = task["client_task_id"][:128]
            return self._http(api_url, "POST", "/v1/tasks", task, token)
        return {"error": "UNSUPPORTED_OPERATION"}

    @staticmethod
    def _safe_skills(value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            return []
        skills = []
        for item in value[:20]:
            if not isinstance(item, dict):
                continue
            skill = {key: item[key] for key in ("skill_id", "name", "instructions", "enabled") if key in item}
            skills.append(skill)
        return skills

    def _login(self, payload: dict[str, Any]) -> dict[str, Any]:
        base = self._validated_base(payload.get("api_url"))
        name = payload.get("name")
        secret = payload.get("secret", "")
        if not base:
            return {"error": "INVALID_SERVER_URL"}
        if not isinstance(name, str) or not name.strip() or len(name) > 128:
            return {"error": "INVALID_NAME"}
        if not isinstance(secret, str) or len(secret) > 4096:
            return {"error": "INVALID_SECRET"}
        response = self._http(base, "POST", "/v1/login", {"name": name.strip(), "secret": secret})
        if response.get("error"):
            return response
        token = response.get("token")
        if not isinstance(token, str) or not token:
            return {"error": "INVALID_LOGIN_RESPONSE"}
        with self._lock:
            self._api_url = base
            self._token = token
            self._user = name.strip()
        return {"name": name.strip(), "auth_mode": response.get("auth_mode", "unknown")}

    @staticmethod
    def _safe_int(value: Any, minimum: int, maximum: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            return minimum
        return max(minimum, min(maximum, parsed))

    @staticmethod
    def _validated_base(value: Any) -> str | None:
        if not isinstance(value, str) or len(value) > 2048:
            return None
        try:
            parsed = urlsplit(value.strip().rstrip("/"))
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                return None
            if parsed.username or parsed.password or parsed.query or parsed.fragment:
                return None
            if parsed.path not in {"", "/"}:
                return None
            return f"{parsed.scheme}://{parsed.netloc}"
        except ValueError:
            return None

    @staticmethod
    def _http(base: str, method: str, path: str, body: dict[str, Any] | None,
              token: str | None = None) -> Any:
        headers = {"Accept": "application/json", "User-Agent": "Haneka-Team-macOS/1.0"}
        data = None
        if body is not None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            if len(encoded) > MAX_REQUEST_BYTES:
                return {"error": "REQUEST_TOO_LARGE"}
            headers["Content-Type"] = "application/json"
            data = encoded
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(f"{base}{path}", data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=20) as response:
                raw = response.read(8_000_001)
                if len(raw) > 8_000_000:
                    return {"error": "RESPONSE_TOO_LARGE"}
                return json.loads(raw.decode("utf-8")) if raw else {}
        except HTTPError as error:
            try:
                payload = json.loads(error.read(65536).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = {}
            return {"error": payload.get("error", "HTTP_ERROR"), "status": error.code}
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
            return {"error": "NETWORK_ERROR", "detail": str(error)[:240]}


class TeamBridge(NSObject):
    def configure_(self, webview):
        self.webview = webview
        self.api = TeamAPI()
        self.responses: queue.Queue[tuple[str, Any]] = queue.Queue()

    def userContentController_didReceiveScriptMessage_(self, _controller, message):
        if not message.frameInfo().isMainFrame():
            return
        try:
            request = json.loads(str(message.body()))
        except (TypeError, ValueError):
            return
        if not isinstance(request, dict):
            return
        request_id = request.get("id")
        operation = request.get("op")
        payload = request.get("payload")
        if not isinstance(request_id, str) or len(request_id) > 80 or not isinstance(operation, str):
            return
        if not isinstance(payload, dict):
            payload = {}
        if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_REQUEST_BYTES:
            self.responses.put((request_id, {"error": "REQUEST_TOO_LARGE"}))
            return
        threading.Thread(target=self._handle, args=(request_id, operation, payload), daemon=True).start()

    @objc.python_method
    def _handle(self, request_id: str, operation: str, payload: dict[str, Any]) -> None:
        try:
            result = self.api.call(operation, payload)
        except Exception as error:  # keep one failed request from wedging the app
            result = {"error": "CLIENT_ERROR", "detail": str(error)[:240]}
        self.responses.put((request_id, result))

    def tick_(self, _timer):
        batch = []
        for _ in range(64):
            try:
                batch.append(self.responses.get_nowait())
            except queue.Empty:
                break
        if batch:
            script = "window.HanekaTeam.receiveBatch(%s)" % json.dumps(batch, ensure_ascii=False)
            self.webview.evaluateJavaScript_completionHandler_(script, self.delivered_error_)

    def delivered_error_(self, _value, error):
        if error:
            print("Haneka Team bridge: %s" % error.userInfo(), flush=True)


def load_html() -> str:
    html = (UI / "index.html").read_text(encoding="utf-8")
    styles = (UI / "styles.css").read_text(encoding="utf-8")
    desktop_port = (UI / "desktop_port" / "desktop.js").read_text(encoding="utf-8")
    app = (UI / "app.js").read_text(encoding="utf-8")
    logo = base64.b64encode((ROOT / "logo_src.png").read_bytes()).decode("ascii")
    return (html.replace("__TEAM_STYLES__", styles)
            .replace("__DESKTOP_PORT__", desktop_port)
            .replace("__TEAM_APP__", app)
            .replace("__TEAM_LOGO__", f"data:image/png;base64,{logo}"))


def main() -> None:
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
    rect = NSMakeRect(0, 0, 1280, 840)
    style = (NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
             NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable |
             NSWindowStyleMaskFullSizeContentView)
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(rect, style, 2, False)
    window.setTitle_("Haneka Team")
    window.setTitleVisibility_(NSWindowTitleHidden)
    window.setTitlebarAppearsTransparent_(True)
    window.setAppearance_(NSAppearance.appearanceNamed_(NSAppearanceNameDarkAqua))
    window.setBackgroundColor_(NSColor.colorWithRed_green_blue_alpha_(0.063, 0.098, 0.137, 1))
    window.setContentMinSize_(NSMakeSize(900, 600))

    config = WKWebViewConfiguration.new()
    bridge = TeamBridge.alloc().init()
    config.userContentController().addScriptMessageHandler_name_(bridge, "haneka")
    webview = WKWebView.alloc().initWithFrame_configuration_(rect, config)
    bridge.configure_(webview)
    webview.loadHTMLString_baseURL_(load_html(), None)

    window.setContentView_(webview)
    window.center()
    window.makeKeyAndOrderFront_(None)
    app.activateIgnoringOtherApps_(True)
    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.06, bridge, "tick:", None, True)
    app.run()


if __name__ == "__main__":
    main()
