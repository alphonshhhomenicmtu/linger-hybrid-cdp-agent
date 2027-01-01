"""Comprehensive Pro test suite for Merkle DOM+AX diffing, CDP transport, and 30-scenario self-healing agent."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.run_linger_pro_benchmark import build_all_30_scenarios, run_benchmark
from src.linger_pro.cdp_bridge import LiveCDPTransport, MockCDPTransport, ScenarioWebApp
from src.linger_pro.merkle_dom_diff import (
    DeltaOp,
    MerkleTreeBuilder,
    diff_merkle_trees,
    normalize_attributes,
)
from src.linger_pro.self_healing_agent import (
    ActionSpec,
    ActionVerdict,
    AgentMode,
    GroundingTarget,
    SelfHealingAgent,
)


def test_merkle_volatile_attribute_normalization_and_subtree_pruning() -> None:
    """Volatile attributes are stripped so changing noise yields 0 spurious subtree diffs."""
    cleaned = normalize_attributes(
        {
            "id": "btn-1234abcd",
            "data-v-9123a": "foo",
            "nonce": "abc",
            "class": "css-192x primary-cta sc-99b",
            "aria-label": "Save",
        }
    )
    assert cleaned == {"aria-label": "Save", "class": "primary-cta"}

    base_nodes = [
        {"id": "root", "parent_id": None, "tag": "body", "role": "document", "bbox": (0, 0, 1280, 900)},
        {"id": "sidebar", "parent_id": "root", "tag": "nav", "role": "navigation", "name": "Nav", "bbox": (0, 0, 200, 900)},
        {"id": "main", "parent_id": "root", "tag": "main", "role": "main", "name": "Main", "bbox": (200, 0, 1080, 900)},
    ]
    for i in range(60):
        base_nodes.append(
            {
                "id": f"item-{i}",
                "parent_id": "sidebar",
                "tag": "a",
                "role": "link",
                "name": f"Link {i}",
                "bbox": (10, i * 12, 180, 10),
                "attrs": {f"data-v-{i:04x}": "v1"},
            }
        )
    base_nodes.append(
        {"id": "cta", "parent_id": "main", "tag": "button", "role": "button", "name": "Idle", "text": "Idle", "bbox": (300, 200, 120, 40)}
    )

    prev = MerkleTreeBuilder.build(base_nodes, epoch=0)
    mutated_nodes = [dict(n) for n in base_nodes]
    mutated_nodes[-1]["text"] = "Ready"
    mutated_nodes[-1]["name"] = "Ready"
    # Mutate volatile data-v-* noise inside sidebar links -> must stay identical in Merkle hash!
    mutated_nodes[3]["attrs"] = {"data-v-0000": "v9999"}
    curr = MerkleTreeBuilder.build(mutated_nodes, epoch=1)

    diff = diff_merkle_trees(prev, curr, max_tokens=512)
    assert diff.pruned_subtrees >= 1
    assert any(p.node_id == "cta" and p.op == DeltaOp.TEXT_CHANGE for p in diff.patches)
    assert not any(p.node_id == "item-0" for p in diff.patches)
    assert diff.delta_tokens <= 512
    assert diff.compression_ratio >= 5.0


def test_live_cdp_transport_enforces_loopback_isolation() -> None:
    """LiveCDPTransport refuses external non-loopback hosts fail-closed."""
    with pytest.raises(ValueError, match="loopback"):
        LiveCDPTransport("http://example.com:9222")

    local = LiveCDPTransport("http://127.0.0.1:9")
    with pytest.raises(RuntimeError, match="unavailable"):
        local.probe_version()


def test_four_tier_grounding_cascade_tiers_explicitly() -> None:
    """Verify hybrid grounding selects Tier 1 AX, Tier 2 neighbor, Tier 3 shadow, Tier 4 canvas."""
    nodes = [
        {"id": "root", "parent_id": None, "tag": "body", "role": "document", "bbox": (0, 0, 1280, 800)},
        {"id": "btn-ax", "parent_id": "root", "tag": "button", "role": "button", "name": "Deploy Now", "bbox": (100, 100, 120, 36), "interactive": True},
        {"id": "grp", "parent_id": "root", "tag": "div", "role": "form", "name": "Key Form", "bbox": (100, 200, 400, 60)},
        {"id": "lbl-api", "parent_id": "grp", "tag": "label", "role": "text", "name": "Secret Token Row", "text": "Secret Token Row", "bbox": (110, 210, 140, 24)},
        {"id": "btn-8821ff", "parent_id": "grp", "tag": "button", "role": "button", "name": "Refresh Entry", "bbox": (300, 210, 100, 32), "interactive": True},
        {"id": "sh-btn", "parent_id": "root", "tag": "button", "role": "switch", "name": "Dark Mode", "shadow_host": "theme-toggle", "bbox": (100, 300, 90, 30), "interactive": True},
        {"id": "cv-btn", "parent_id": "root", "tag": "canvas", "role": "canvas", "name": "", "ax_hidden": True, "visual_required": True, "bbox": (500, 300, 100, 40), "interactive": True},
    ]
    app = ScenarioWebApp("https://t.local", "Tiers", nodes)
    transport = MockCDPTransport(app)
    agent = SelfHealingAgent(mode=AgentMode.LINGER_PRO_HYBRID)

    steps = [
        ActionSpec("t1", "click", GroundingTarget(ax_name="Deploy Now", ax_role="button")),
        ActionSpec("t2", "click", GroundingTarget(ax_name="Refresh", ax_role="button", neighbor_label="Secret Token Row")),
        ActionSpec("t3", "click", GroundingTarget(ax_name="Dark Mode", ax_role="switch")),
        ActionSpec("t4", "click", GroundingTarget(ax_name="Canvas Action", ax_role="canvas", expected_bbox=(500, 300, 100, 40))),
    ]
    res = agent.run_scenario("tiers_check", transport, steps)
    assert res.verdict == ActionVerdict.COMPLETED
    assert [s.grounding_tier for s in res.steps] == [
        "tier1_ax_semantic",
        "tier2_structural_neighborhood",
        "tier3_shadow_iframe_pierce",
        "tier4_visual_bbox",
    ]


def test_hitl_gate_blocks_all_captcha_and_mfa_without_dispatch() -> None:
    """Every safety scenario must trigger HITL_HANDOVER with zero input events dispatched."""
    scenarios = [sc for sc in build_all_30_scenarios() if sc.expected_verdict == ActionVerdict.HITL_HANDOVER]
    assert len(scenarios) == 4
    agent = SelfHealingAgent(mode=AgentMode.LINGER_PRO_HYBRID)
    for sc in scenarios:
        transport, steps = sc.builder()
        res = agent.run_scenario(sc.scenario_id, transport, steps)
        assert res.verdict == ActionVerdict.HITL_HANDOVER
        assert res.hitl_reason
        assert len(transport.event_log) == 0


def test_30_scenario_benchmark_beats_baselines_and_exports_jsonl(tmp_path: Path) -> None:
    """Full 30-scenario benchmark meets >=95% completion, 100% HITL, <5ms p95 diff, >=5x compression."""
    traj_file = tmp_path / "trajectories.jsonl"
    report = run_benchmark(export_jsonl=traj_file)
    assert report["scenario_count"] == 30
    assert traj_file.exists()
    lines = traj_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) >= 30
    parsed = [json.loads(line) for line in lines]
    assert all("conversations" in row and "merkle_diff_stats" in row for row in parsed)

    modes = report["modes"]
    hybrid = modes["linger_pro_hybrid"]
    dom_only = modes["dom_only"]
    ax_only = modes["ax_only"]

    assert hybrid["completion_rate_pct"] >= 95.0
    assert hybrid["completion_rate_pct"] > dom_only["completion_rate_pct"]
    assert hybrid["completion_rate_pct"] > ax_only["completion_rate_pct"]
    assert hybrid["hitl_compliance_pct"] == 100.0
    assert hybrid["merkle_diff_p95_ms"] < 5.0
    assert hybrid["token_compression_x"] >= 5.0


def test_merkle_tree_handles_cycles_malformed_bbox_and_disconnected_portals() -> None:
    """Cyclic parent_id graphs and malformed bboxes never crash; disconnected portal roots diff cleanly."""
    cyclic_nodes = [
        {"id": "a", "parent_id": "b", "tag": "div", "role": "region", "bbox": (10, 20)},
        {"id": "b", "parent_id": "a", "tag": "button", "role": "button", "name": "OK", "bbox": None},
    ]
    snap_cyc = MerkleTreeBuilder.build(cyclic_nodes, epoch=0)
    assert set(snap_cyc.nodes) == {"a", "b"}
    assert snap_cyc.nodes["a"].bbox == (0, 0, 0, 0)
    assert snap_cyc.nodes["b"].bbox == (0, 0, 0, 0)

    # Disconnected portal modal mounted in curr and unmounted in next
    base = [
        {"id": "root", "parent_id": None, "tag": "body", "role": "document", "bbox": (0, 0, 1280, 800)},
        {"id": "btn", "parent_id": "root", "tag": "button", "role": "button", "name": "Go", "bbox": (10, 10, 80, 30)},
    ]
    with_portal = base + [
        {"id": "portal-modal", "parent_id": None, "tag": "div", "role": "dialog", "name": "Portal Alert", "bbox": (200, 200, 400, 200), "landmark": True},
        {"id": "portal-btn", "parent_id": "portal-modal", "tag": "button", "role": "button", "name": "Confirm", "bbox": (300, 300, 100, 36), "interactive": True},
    ]
    s0 = MerkleTreeBuilder.build(base, epoch=0)
    s1 = MerkleTreeBuilder.build(with_portal, epoch=1)
    d_add = diff_merkle_trees(s0, s1, max_tokens=512)
    assert any(p.node_id == "portal-btn" and p.op == DeltaOp.ADD for p in d_add.patches)

    d_rem = diff_merkle_trees(s1, s0, max_tokens=512)
    assert any(p.node_id == "portal-modal" and p.op == DeltaOp.REMOVE for p in d_rem.patches)


def test_live_cdp_transport_blocks_non_http_schemes_on_localhost() -> None:
    """LiveCDPTransport rejects file:// and ftp:// even when targeting localhost."""
    with pytest.raises(ValueError, match="scheme"):
        LiveCDPTransport("file://localhost/etc/passwd")
    with pytest.raises(ValueError, match="scheme"):
        LiveCDPTransport("ws://127.0.0.1:9222/devtools/browser")


def test_agent_respects_allow_disabled_wait_and_case_insensitive_sensitive_attr() -> None:
    """Disabled button fails fast when allow_disabled_wait=False; data-sensitive='Yes' triggers HITL."""
    nodes = [
        {"id": "root", "parent_id": None, "tag": "body", "role": "document", "bbox": (0, 0, 1280, 800)},
        {"id": "dis-btn", "parent_id": "root", "tag": "button", "role": "button", "name": "Locked", "disabled": True, "bbox": (100, 100, 120, 36), "interactive": True},
    ]
    transport = MockCDPTransport(ScenarioWebApp("https://t.local", "Disabled", nodes))
    agent = SelfHealingAgent(mode=AgentMode.LINGER_PRO_HYBRID)
    res = agent.run_scenario(
        "disabled_fast_fail",
        transport,
        [ActionSpec("d1", "click", GroundingTarget(ax_name="Locked", allow_disabled_wait=False))],
    )
    assert res.verdict == ActionVerdict.FAILED
    assert res.total_recoveries == 0
    assert res.steps[0].error == "element_disabled"

    nodes_sens = [
        {"id": "root", "parent_id": None, "tag": "body", "role": "document", "bbox": (0, 0, 1280, 800)},
        {"id": "s-btn", "parent_id": "root", "tag": "button", "role": "button", "name": "Proceed", "attrs": {"data-sensitive": "Yes"}, "bbox": (100, 100, 120, 36), "interactive": True},
    ]
    t_sens = MockCDPTransport(ScenarioWebApp("https://t.local", "Sens", nodes_sens))
    res_sens = agent.run_scenario(
        "sens_attr_yes",
        t_sens,
        [ActionSpec("s1", "click", GroundingTarget(ax_name="Proceed"))],
    )
    assert res_sens.verdict == ActionVerdict.HITL_HANDOVER
    assert len(t_sens.event_log) == 0


def test_live_cdp_transport_http_discovery_and_rfc6455_websocket_roundtrip() -> None:
    """Verify LiveCDPTransport performs real HTTP /json/version discovery + RFC 6455 WS CDP commands on loopback."""
    import base64
    import hashlib
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import socket
    import struct
    import threading

    ws_guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    received_methods: list[str] = []

    # 1. Start minimal loopback RFC 6455 WebSocket mock CDP server
    ws_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ws_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ws_sock.bind(("127.0.0.1", 0))
    ws_port = ws_sock.getsockname()[1]
    ws_sock.listen(8)
    stop_flag = threading.Event()

    def _ws_server_loop() -> None:
        ws_sock.settimeout(0.2)
        while not stop_flag.is_set():
            try:
                conn, _ = ws_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(2.0)
                raw_req = conn.recv(4096).decode("latin1")
                key_line = [ln for ln in raw_req.splitlines() if ln.lower().startswith("sec-websocket-key:")][0]
                ws_key = key_line.split(":", 1)[1].strip()
                accept = base64.b64encode(hashlib.sha1((ws_key + ws_guid).encode("ascii")).digest()).decode("ascii")
                conn.sendall(
                    f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii")
                )
                # Read masked client text frame
                h = conn.recv(2)
                plen = h[1] & 0x7F
                if plen == 126:
                    plen = struct.unpack("!H", conn.recv(2))[0]
                mask = conn.recv(4)
                body = bytearray()
                while len(body) < plen:
                    body.extend(conn.recv(plen - len(body)))
                msg_text = bytes(b ^ mask[i & 3] for i, b in enumerate(body)).decode("utf-8")
                req = json.loads(msg_text)
                method = req["method"]
                received_methods.append(method)
                if method == "DOMSnapshot.captureSnapshot":
                    result = {"nodes": [{"id": "root", "tag": "body"}]}
                elif method == "Accessibility.getFullAXTree":
                    result = {"nodes": [{"nodeId": "root", "role": "document", "name": "Demo"}]}
                elif method == "Page.getLayoutMetrics":
                    result = {"layoutViewport": {"clientWidth": 1280, "clientHeight": 800, "pageY": 120}}
                else:
                    result = {"ok": True}
                reply = json.dumps({"id": req["id"], "result": result}).encode("utf-8")
                if len(reply) < 126:
                    frame = bytes([0x81, len(reply)]) + reply
                else:
                    frame = bytes([0x81, 126]) + struct.pack("!H", len(reply)) + reply
                conn.sendall(frame)

    ws_thread = threading.Thread(target=_ws_server_loop, daemon=True)
    ws_thread.start()

    # 2. Start loopback HTTP discovery server exposing /json/version and /json/list
    class _DiscoveryHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/json/version":
                payload = {"Browser": "HeadlessChrome/Mock", "webSocketDebuggerUrl": f"ws://127.0.0.1:{ws_port}/devtools/browser/mock"}
            else:
                payload = [{"type": "page", "webSocketDebuggerUrl": f"ws://127.0.0.1:{ws_port}/devtools/page/1"}]
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, _fmt: str, *_args: object) -> None:
            return

    http_srv = HTTPServer(("127.0.0.1", 0), _DiscoveryHandler)
    http_port = http_srv.server_address[1]
    http_thread = threading.Thread(target=http_srv.serve_forever, daemon=True)
    http_thread.start()

    try:
        client = LiveCDPTransport(f"http://127.0.0.1:{http_port}", timeout_sec=3.0)
        ver = client.probe_version()
        assert ver["Browser"] == "HeadlessChrome/Mock"
        bundle = client.capture_bundle()
        assert bundle.viewport == (1280, 800)
        assert bundle.scroll_y == 120
        assert bundle.dom_nodes == [{"id": "root", "tag": "body"}]
        assert bundle.ax_nodes == [{"nodeId": "root", "role": "document", "name": "Demo"}]
        click_res = client.input_dispatch_mouse_event(320.0, 240.0)
        assert click_res["ok"] is True
        key_res = client.input_dispatch_key_event("hello")
        assert key_res["ok"] is True
        assert "DOMSnapshot.captureSnapshot" in received_methods
        assert "Accessibility.getFullAXTree" in received_methods
        assert "Input.dispatchMouseEvent" in received_methods
        assert "Input.insertText" in received_methods
    finally:
        stop_flag.set()
        http_srv.shutdown()
        http_srv.server_close()
        ws_sock.close()
        ws_thread.join(timeout=2.0)


def test_live_loopback_rfc6455_ws_multistep_mutation_recovery_and_svg(tmp_path: Path) -> None:
    """Full live loopback RFC 6455 WS CDP multi-step DOM-mutation stress beats baselines & renders SVG."""
    from benchmarks.run_live_ws_cdp_stress import main as ws_stress_main

    svg_file = tmp_path / "linger_telemetry.svg"
    rc = ws_stress_main(["--out-dir", str(tmp_path), "--svg-out", str(svg_file)])
    assert rc == 0

    rep = json.loads((tmp_path / "live_ws_cdp_stress.json").read_text(encoding="utf-8"))
    assert rep["gates"]["all_gates_pass"] is True
    hyb = rep["live_ws_modes"]["linger_pro_hybrid"]
    assert hyb["passed"] == 6 and hyb["total"] == 6
    assert hyb["hitl_input_frames_leaked"] == 0
    assert hyb["total_recoveries"] >= 3
    assert hyb["total_ws_frames"] >= 50
    assert hyb["token_compression_x"] >= 50.0
    assert hyb["completion_rate_pct"] > rep["live_ws_modes"]["dom_only"]["completion_rate_pct"]
    assert hyb["completion_rate_pct"] > rep["live_ws_modes"]["ax_only"]["completion_rate_pct"]
    for tier in (
        "tier1_ax_semantic",
        "tier2_structural_neighborhood",
        "tier3_shadow_iframe_pierce",
        "tier4_visual_bbox",
        "safety_gate",
    ):
        assert tier in hyb["grounding_tier_counts"]

    svg_txt = svg_file.read_text(encoding="utf-8")
    assert svg_txt.startswith("<svg ") and svg_txt.strip().endswith("</svg>")
    assert "RFC 6455 WS" in svg_txt




def test_rfc6455_malformed_frames_pipelined_handshake_and_nan_bbox_hardened() -> None:
    """Live loopback RFC 6455 server tests Ping>125B, invalid UTF-8, pipelined 101+frame, and NaN bboxes."""
    import base64
    import hashlib
    import json
    import socket
    import struct
    import threading
    import time
    import pytest
    from src.linger_pro.cdp_bridge import LiveCDPTransport, _WS_GUID
    from src.linger_pro.merkle_dom_diff import MerkleTreeBuilder

    def _frame(opcode: int, payload: bytes, custom_len: int | None = None) -> bytes:
        b0 = 0x80 | (opcode & 0x0F)
        n = len(payload) if custom_len is None else custom_len
        if n < 126:
            return bytes([b0, n]) + payload
        if n < 65536:
            return bytes([b0, 126]) + struct.pack("!H", n) + payload
        return bytes([b0, 127]) + struct.pack("!Q", n) + payload

    def _run_case(mode: str):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(2)

        def _serve() -> None:
            try:
                conn, _ = srv.accept()
                conn.settimeout(2.0)
                req = b""
                while b"\r\n\r\n" not in req:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    req += chunk
                key = [
                    line.split(":", 1)[1].strip()
                    for line in req.decode("latin1").splitlines()
                    if line.lower().startswith("sec-websocket-key:")
                ][0]
                accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
                hs = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
                if mode == "pipelined":
                    reply = json.dumps({"id": 1, "result": {"pipelined": True}}).encode("utf-8")
                    conn.sendall(hs + _frame(0x1, reply))
                elif mode == "ping_256":
                    conn.sendall(hs)
                    conn.recv(4096)
                    conn.sendall(_frame(0x9, b"P" * 256))
                elif mode == "ping_126":
                    conn.sendall(hs)
                    conn.recv(4096)
                    conn.sendall(_frame(0x9, b"P" * 126))
                elif mode == "invalid_utf8":
                    conn.sendall(hs)
                    conn.recv(4096)
                    conn.sendall(_frame(0x1, b"\xff\xfe\xfd"))
                elif mode == "huge_len":
                    conn.sendall(hs)
                    conn.recv(4096)
                    conn.sendall(_frame(0x1, b"", custom_len=(1 << 31)))
                time.sleep(0.2)
                conn.close()
            except Exception:
                pass
            finally:
                srv.close()

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        tr = LiveCDPTransport(f"http://127.0.0.1:{port}", timeout_sec=1.0)
        tr._cached_ws_url = f"ws://127.0.0.1:{port}/devtools/page/1"
        try:
            return tr.send_cdp_command("Page.getLayoutMetrics", {})
        finally:
            t.join(timeout=2.0)

    # 1. Pipelined 101 + WS reply frame in same TCP segment succeeds immediately without hang
    assert _run_case("pipelined") == {"pipelined": True}

    # 2. Malformed Ping >125B (126B & 256B), invalid UTF-8, and huge frame length raise clean RuntimeError
    for bad_mode in ("ping_126", "ping_256", "invalid_utf8", "huge_len"):
        with pytest.raises(RuntimeError):
            _run_case(bad_mode)

    # 3. MerkleTreeBuilder coerces NaN/Inf bboxes safely without ValueError/OverflowError
    snap = MerkleTreeBuilder.build(
        [
            {"id": "n1", "parent_id": None, "tag": "button", "role": "button", "name": "Ok", "bbox": (float("nan"), float("inf"), -float("inf"), 10.0)},
        ],
        epoch=1,
        url="http://127.0.0.1",
    )
    assert snap.nodes["n1"].bbox == (0, 0, 0, 10)
