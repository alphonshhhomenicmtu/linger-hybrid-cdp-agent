"""Typed CDP protocol adapter with deterministic stateful MockCDPTransport.

Provides clean Chrome DevTools Protocol abstractions:
- DOMSnapshot.captureSnapshot
- Accessibility.getFullAXTree
- Page.getLayoutMetrics
- Input.dispatchMouseEvent / Input.dispatchKeyEvent

Supports both offline stateful MockCDPTransport (SPA routes, Shadow DOM, nested
iframes, virtualized infinite lists, sticky-header occlusion, modal overlays,
optimistic UI rollback, canvas hotspots, and strict safety gates) and an
explicit loopback-only LiveCDPTransport connector for local browser debugging.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import json
import os
import socket
import struct
from typing import Any, Callable, Mapping, Protocol
import urllib.error
import urllib.parse
import urllib.request


@dataclass
class CDPCaptureBundle:
    """Combined multi-domain snapshot aligned with CDP calls."""

    epoch: int
    url: str
    title: str
    viewport: tuple[int, int]
    scroll_y: int
    dom_nodes: list[dict[str, Any]]
    ax_nodes: list[dict[str, Any]]
    app_state: dict[str, Any] = field(default_factory=dict)


class CDPTransport(Protocol):
    """Protocol implemented by both deterministic MockCDPTransport and LiveCDPTransport."""

    def dom_snapshot_capture(self) -> list[dict[str, Any]]: ...
    def accessibility_get_full_ax_tree(self) -> list[dict[str, Any]]: ...
    def page_get_layout_metrics(self) -> dict[str, Any]: ...
    def input_dispatch_mouse_event(self, x: float, y: float, *, button: str = "left") -> dict[str, Any]: ...
    def input_dispatch_key_event(self, text: str, *, target_id: str | None = None) -> dict[str, Any]: ...
    def capture_bundle(self) -> CDPCaptureBundle: ...


StateTransitionFn = Callable[["ScenarioWebApp", str, Mapping[str, Any]], dict[str, Any]]


@dataclass
class ScenarioWebApp:
    """Mutable stateful web-app simulation model driven by MockCDPTransport."""

    url: str
    title: str
    nodes: list[dict[str, Any]]
    viewport: tuple[int, int] = (1280, 800)
    scroll_y: int = 0
    epoch: int = 0
    app_state: dict[str, Any] = field(default_factory=dict)
    transition_hook: StateTransitionFn | None = None

    def find_node(self, node_id: str) -> dict[str, Any] | None:
        for node in self.nodes:
            if str(node["id"]) == node_id:
                return node
        return None

    def find_hit_by_bbox(self, x: float, y: float) -> dict[str, Any] | None:
        """Return topmost interactive/visible node covering (x, y) viewport coordinates."""
        hits: list[dict[str, Any]] = []
        for node in self.nodes:
            if not node.get("visible", True):
                continue
            bx, by, bw, bh = node.get("bbox", (0, 0, 0, 0))
            if bw <= 0 or bh <= 0:
                continue
            if bx <= x <= bx + bw and by <= y <= by + bh:
                if node.get("interactive", False) or node.get("role") in ("dialog", "canvas"):
                    hits.append(node)
        if not hits:
            return None
        # Prefer active modal/overlay or deepest non-root element matching coordinates
        non_root = [h for h in hits if h["id"] != "root"]
        return non_root[-1] if non_root else hits[-1]


class MockCDPTransport:
    """Deterministic offline CDP transport executing actions against a ScenarioWebApp."""

    def __init__(self, app: ScenarioWebApp) -> None:
        self.app = app
        self.event_log: list[dict[str, Any]] = []

    def dom_snapshot_capture(self) -> list[dict[str, Any]]:
        return [dict(n) for n in self.app.nodes]

    def accessibility_get_full_ax_tree(self) -> list[dict[str, Any]]:
        ax_list: list[dict[str, Any]] = []
        for n in self.app.nodes:
            # Realistic gap: canvas controls and unexposed custom shadow nodes omit rich AX names
            if n.get("ax_hidden", False):
                continue
            ax_list.append(
                {
                    "nodeId": n["id"],
                    "parentId": n.get("parent_id"),
                    "role": n.get("role", n.get("tag", "generic")),
                    "name": n.get("name", ""),
                    "disabled": bool(n.get("disabled", False)),
                    "focused": bool(n.get("focused", False)),
                    "ignored": bool(not n.get("visible", True)),
                }
            )
        return ax_list

    def page_get_layout_metrics(self) -> dict[str, Any]:
        return {
            "layoutViewport": {
                "pageX": 0,
                "pageY": self.app.scroll_y,
                "clientWidth": self.app.viewport[0],
                "clientHeight": self.app.viewport[1],
            }
        }

    def capture_bundle(self) -> CDPCaptureBundle:
        return CDPCaptureBundle(
            epoch=self.app.epoch,
            url=self.app.url,
            title=self.app.title,
            viewport=self.app.viewport,
            scroll_y=self.app.scroll_y,
            dom_nodes=self.dom_snapshot_capture(),
            ax_nodes=self.accessibility_get_full_ax_tree(),
            app_state=dict(self.app.app_state),
        )

    def scroll_viewport(self, delta_y: int) -> dict[str, Any]:
        self.app.scroll_y = max(0, self.app.scroll_y + int(delta_y))
        self.app.epoch += 1
        res = {"status": "scrolled", "scroll_y": self.app.scroll_y}
        if self.app.transition_hook is not None:
            res = self.app.transition_hook(self.app, "scroll", {"delta_y": delta_y})
        self.event_log.append({"method": "Input.dispatchMouseEvent(mouseWheel)", "delta_y": delta_y, "result": res})
        return res

    def input_dispatch_mouse_event(
        self,
        x: float,
        y: float,
        *,
        button: str = "left",
        explicit_node_id: str | None = None,
    ) -> dict[str, Any]:
        self.app.epoch += 1
        hit = self.app.find_node(explicit_node_id) if explicit_node_id else self.app.find_hit_by_bbox(x, y)
        if hit is None:
            res = {"ok": False, "reason": "no_target_at_coords", "x": x, "y": y}
            self.event_log.append({"method": "Input.dispatchMouseEvent", "x": x, "y": y, "result": res})
            return res

        if hit.get("occluded", False):
            # Realistic browser failure: click lands on sticky header/backdrop instead of underlying widget
            res = {"ok": False, "reason": "occluded_by_overlay", "node_id": hit["id"], "x": x, "y": y}
            self.event_log.append({"method": "Input.dispatchMouseEvent", "x": x, "y": y, "result": res})
            return res

        if hit.get("disabled", False):
            res = {"ok": False, "reason": "element_disabled", "node_id": hit["id"]}
            self.event_log.append({"method": "Input.dispatchMouseEvent", "x": x, "y": y, "result": res})
            return res

        res = {"ok": True, "node_id": hit["id"], "x": x, "y": y, "button": button}
        if self.app.transition_hook is not None:
            res = self.app.transition_hook(self.app, "click", {"node_id": hit["id"], "x": x, "y": y})
        self.event_log.append({"method": "Input.dispatchMouseEvent", "x": x, "y": y, "result": res})
        return res

    def input_dispatch_key_event(self, text: str, *, target_id: str | None = None) -> dict[str, Any]:
        self.app.epoch += 1
        if target_id is not None:
            node = self.app.find_node(target_id)
            if node is None:
                return {"ok": False, "reason": "target_missing", "target_id": target_id}
            if node.get("occluded", False):
                return {"ok": False, "reason": "occluded_by_overlay", "target_id": target_id}
            if node.get("disabled", False):
                return {"ok": False, "reason": "element_disabled", "target_id": target_id}
            node["value"] = text
            node["focused"] = True

        res = {"ok": True, "typed": text, "target_id": target_id}
        if self.app.transition_hook is not None:
            res = self.app.transition_hook(self.app, "type", {"target_id": target_id, "text": text})
        self.event_log.append({"method": "Input.dispatchKeyEvent", "target_id": target_id, "text_len": len(text), "result": res})
        return res


_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_WS_HEADER_BYTES = 16 * 1024
_MAX_WS_FRAME_BYTES = 16 * 1024 * 1024
_MAX_WS_CONTROL_PAYLOAD = 125


def _recv_exact(sock: socket.socket, n: int, prebuf: bytearray | None = None) -> bytes:
    buf = bytearray()
    if prebuf:
        take = min(n, len(prebuf))
        buf.extend(prebuf[:take])
        del prebuf[:take]
    while len(buf) < n:
        chunk = sock.recv(min(65536, n - len(buf)))
        if not chunk:
            raise RuntimeError("WebSocket connection closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _ws_send_text(sock: socket.socket, text: str) -> None:
    """Send one RFC 6455 client-masked text frame."""
    payload = text.encode("utf-8")
    length = len(payload)
    header = bytearray([0x81])  # FIN=1, opcode=0x1 (text)
    if length < 126:
        header.append(0x80 | length)
    elif length < (1 << 16):
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_recv_text(sock: socket.socket, prebuf: bytearray | None = None) -> str:
    """Receive one RFC 6455 server text frame (handles ping/pong and fragmented frames safely)."""
    fragments = bytearray()
    in_fragmented_text = False
    while True:
        hdr = _recv_exact(sock, 2, prebuf)
        fin = bool(hdr[0] & 0x80)
        opcode = hdr[0] & 0x0F
        masked = bool(hdr[1] & 0x80)
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", _recv_exact(sock, 2, prebuf))[0]
        elif length == 127:
            length = struct.unpack("!Q", _recv_exact(sock, 8, prebuf))[0]

        if opcode >= 0x8:
            if not fin or length > _MAX_WS_CONTROL_PAYLOAD:
                raise RuntimeError(
                    f"RFC 6455 protocol violation: control frame opcode=0x{opcode:x} "
                    f"fin={fin} length={length} exceeds {_MAX_WS_CONTROL_PAYLOAD} bytes"
                )
        elif length > _MAX_WS_FRAME_BYTES:
            raise RuntimeError(
                f"WebSocket frame payload length {length} exceeds cap {_MAX_WS_FRAME_BYTES}"
            )

        mask_key = _recv_exact(sock, 4, prebuf) if masked else b""
        data = _recv_exact(sock, length, prebuf)
        if masked:
            data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
        if opcode == 0x8:  # close
            raise RuntimeError("WebSocket server closed CDP channel")
        if opcode == 0x9:  # ping -> reply RFC 6455 masked pong (len <= 125 guaranteed above)
            pong_mask = os.urandom(4)
            pong_hdr = bytes([0x8A, 0x80 | len(data)]) + pong_mask
            sock.sendall(pong_hdr + bytes(b ^ pong_mask[i & 3] for i, b in enumerate(data)))
            continue
        if opcode == 0xA:  # unsolicited pong -> ignore
            continue
        if opcode == 0x1:
            if in_fragmented_text:
                raise RuntimeError("RFC 6455 protocol violation: new text frame mid-fragmentation")
            if len(fragments) + len(data) > _MAX_WS_FRAME_BYTES:
                raise RuntimeError("WebSocket text message exceeds maximum allowed size")
            fragments.extend(data)
            if fin:
                try:
                    return fragments.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise RuntimeError(f"Invalid UTF-8 in WebSocket text frame: {exc}") from exc
            in_fragmented_text = True
        elif opcode == 0x0:
            if not in_fragmented_text:
                raise RuntimeError("RFC 6455 protocol violation: unexpected continuation frame")
            if len(fragments) + len(data) > _MAX_WS_FRAME_BYTES:
                raise RuntimeError("WebSocket fragmented message exceeds maximum allowed size")
            fragments.extend(data)
            if fin:
                try:
                    return fragments.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise RuntimeError(f"Invalid UTF-8 in WebSocket text frame: {exc}") from exc
        else:
            raise RuntimeError(f"Unsupported WebSocket opcode 0x{opcode:x}")


class LiveCDPTransport:
    """Loopback-only HTTP discovery + RFC 6455 WebSocket CDP JSON-RPC transport.

    Enforces strict loopback host isolation (`127.0.0.1`, `localhost`, `::1`) on BOTH
    the HTTP `/json/version` & `/json/list` discovery URL and the discovered `ws://`
    WebSocket debugger URL. Implements the `CDPTransport` protocol over pure stdlib
    TCP sockets so local Chromium sessions (`--remote-debugging-port=9222`) work with
    zero external dependencies.
    """

    def __init__(self, debug_url: str = "http://127.0.0.1:9222", timeout_sec: float = 5.0) -> None:
        parsed = urllib.parse.urlparse(debug_url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(
                f"LiveCDPTransport refuses non-HTTP(S) scheme '{parsed.scheme}' for strict isolation"
            )
        if parsed.hostname not in _LOOPBACK_HOSTS:
            raise ValueError(
                f"LiveCDPTransport refuses non-loopback host '{parsed.hostname}' for strict isolation"
            )
        self.debug_url = debug_url.rstrip("/")
        self.timeout_sec = float(timeout_sec)
        self._cmd_id: int = 0
        self._epoch: int = 0
        self._cached_ws_url: str | None = None
        self.rpc_latencies_ms: list[float] = []
        self.rpc_method_counts: dict[str, int] = {}

    def _http_get_json(self, path: str) -> Any:
        url = f"{self.debug_url}{path}"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"Local CDP endpoint unavailable at {url}: {exc}") from exc

    def probe_version(self) -> dict[str, Any]:
        """Query Chromium HTTP discovery endpoint `GET /json/version`."""
        data = self._http_get_json("/json/version")
        return dict(data) if isinstance(data, dict) else {"raw": data}

    def list_targets(self) -> list[dict[str, Any]]:
        """Query Chromium debuggable page targets via `GET /json/list`."""
        data = self._http_get_json("/json/list")
        return list(data) if isinstance(data, list) else []

    def resolve_websocket_url(self) -> str:
        """Resolve and loopback-validate the CDP WebSocket URL from `/json/list` or `/json/version`."""
        if self._cached_ws_url is not None:
            return self._cached_ws_url
        ws_url: str | None = None
        try:
            targets = self.list_targets()
            for tgt in targets:
                if tgt.get("type") == "page" and tgt.get("webSocketDebuggerUrl"):
                    ws_url = str(tgt["webSocketDebuggerUrl"])
                    break
        except RuntimeError:
            pass
        if not ws_url:
            ver = self.probe_version()
            ws_url = ver.get("webSocketDebuggerUrl")
        if not ws_url:
            raise RuntimeError(f"No webSocketDebuggerUrl exposed by {self.debug_url}")
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws" or parsed.hostname not in _LOOPBACK_HOSTS:
            raise ValueError(
                f"LiveCDPTransport refuses non-loopback WebSocket URL '{ws_url}' for strict isolation"
            )
        self._cached_ws_url = ws_url
        return ws_url

    def send_cdp_command(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Send one CDP JSON-RPC command over loopback RFC 6455 WebSocket and return `result`."""
        ws_url = self.resolve_websocket_url()
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._cmd_id += 1
        req_id = self._cmd_id
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")

        import time as _time

        t0_rpc = _time.perf_counter()
        try:
            with socket.create_connection((host, port), timeout=self.timeout_sec) as sock:
                sock.settimeout(self.timeout_sec)
                handshake = (
                    f"GET {path} HTTP/1.1\r\n"
                    f"Host: {host}:{port}\r\n"
                    f"Upgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {ws_key}\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
                sock.sendall(handshake)

                resp_buf = bytearray()
                while b"\r\n\r\n" not in resp_buf:
                    chunk = sock.recv(4096)
                    if not chunk:
                        raise RuntimeError("CDP WebSocket handshake closed early")
                    resp_buf.extend(chunk)
                    if len(resp_buf) > _MAX_WS_HEADER_BYTES and b"\r\n\r\n" not in resp_buf:
                        raise RuntimeError(
                            f"CDP WebSocket handshake header exceeds cap ({_MAX_WS_HEADER_BYTES} bytes)"
                        )
                header_bytes, leftover = resp_buf.split(b"\r\n\r\n", 1)
                header_text = header_bytes.decode("latin1")
                if "101" not in header_text.splitlines()[0]:
                    raise RuntimeError(f"CDP WebSocket upgrade failed: {header_text.splitlines()[0]}")
                if expected_accept not in header_text:
                    raise RuntimeError("CDP WebSocket Sec-WebSocket-Accept validation failed")

                prebuf = bytearray(leftover)
                msg = json.dumps({"id": req_id, "method": method, "params": dict(params or {})})
                _ws_send_text(sock, msg)

                while True:
                    reply_raw = _ws_recv_text(sock, prebuf=prebuf)
                    reply = json.loads(reply_raw)
                    if reply.get("id") == req_id:
                        if "error" in reply:
                            raise RuntimeError(f"CDP error for {method}: {reply['error']}")
                        dt_ms = (_time.perf_counter() - t0_rpc) * 1000.0
                        self.rpc_latencies_ms.append(dt_ms)
                        self.rpc_method_counts[method] = self.rpc_method_counts.get(method, 0) + 1
                        return dict(reply.get("result", {}))
        except (OSError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"CDP WebSocket command '{method}' failed on {ws_url}: {exc}") from exc

    def dom_snapshot_capture(self) -> list[dict[str, Any]]:
        res = self.send_cdp_command("DOMSnapshot.captureSnapshot", {"computedStyles": []})
        nodes = res.get("nodes") or res.get("documents") or []
        return list(nodes) if isinstance(nodes, list) else []

    def accessibility_get_full_ax_tree(self) -> list[dict[str, Any]]:
        res = self.send_cdp_command("Accessibility.getFullAXTree", {})
        nodes = res.get("nodes", [])
        return list(nodes) if isinstance(nodes, list) else []

    def page_get_layout_metrics(self) -> dict[str, Any]:
        return self.send_cdp_command("Page.getLayoutMetrics", {})

    def input_dispatch_mouse_event(
        self,
        x: float,
        y: float,
        *,
        button: str = "left",
        explicit_node_id: str | None = None,
    ) -> dict[str, Any]:
        self._epoch += 1
        params_down: dict[str, Any] = {
            "type": "mousePressed",
            "x": x,
            "y": y,
            "button": button,
            "clickCount": 1,
        }
        params_up: dict[str, Any] = {
            "type": "mouseReleased",
            "x": x,
            "y": y,
            "button": button,
            "clickCount": 1,
        }
        if explicit_node_id is not None:
            params_down["targetNodeId"] = explicit_node_id
            params_up["targetNodeId"] = explicit_node_id
        self.send_cdp_command("Input.dispatchMouseEvent", params_down)
        res = self.send_cdp_command("Input.dispatchMouseEvent", params_up)
        ok = bool(res.get("ok", True))
        out: dict[str, Any] = {"ok": ok, "x": x, "y": y, "button": button, "cdp": res}
        if "reason" in res:
            out["reason"] = res["reason"]
        return out

    def scroll_viewport(self, delta_y: int) -> dict[str, Any]:
        self._epoch += 1
        res = self.send_cdp_command(
            "Input.dispatchMouseEvent",
            {"type": "mouseWheel", "x": 640, "y": 400, "deltaX": 0, "deltaY": int(delta_y)},
        )
        return {"ok": bool(res.get("ok", True)), "delta_y": int(delta_y), "cdp": res}

    def input_dispatch_key_event(self, text: str, *, target_id: str | None = None) -> dict[str, Any]:
        self._epoch += 1
        params: dict[str, Any] = {"text": text}
        if target_id is not None:
            params["targetId"] = target_id
        res = self.send_cdp_command("Input.insertText", params)
        ok = bool(res.get("ok", True))
        out: dict[str, Any] = {"ok": ok, "typed": text, "target_id": target_id, "cdp": res}
        if "reason" in res:
            out["reason"] = res["reason"]
        return out

    def capture_bundle(self) -> CDPCaptureBundle:
        metrics = self.page_get_layout_metrics()
        vp = metrics.get("layoutViewport", {})
        app_state = metrics.get("appState", {})
        return CDPCaptureBundle(
            epoch=int(metrics.get("epoch", self._epoch)),
            url=str(metrics.get("url", self.debug_url)),
            title=str(metrics.get("title", "LiveCDP")),
            viewport=(int(vp.get("clientWidth", 1280)), int(vp.get("clientHeight", 800))),
            scroll_y=int(vp.get("pageY", 0)),
            dom_nodes=self.dom_snapshot_capture(),
            ax_nodes=self.accessibility_get_full_ax_tree(),
            app_state=dict(app_state) if isinstance(app_state, dict) else {},
        )
