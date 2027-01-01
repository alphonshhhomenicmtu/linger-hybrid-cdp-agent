"""Comprehensive tests for hybrid AX-tree + DOM execution and snapshot engine."""

from __future__ import annotations

import copy
import time

from benchmarks.run_hybrid_benchmark import run_benchmark
from src.hybrid_executor import (
    ActionRequest,
    ActionStatus,
    BBox,
    HybridLocator,
    HybridLocatorEngine,
    IdempotentActionExecutor,
    IncrementalDiffSerializer,
    PostActionAssertion,
    SimulatedHybridDriver,
    UnifiedSnapshotNormalizer,
)


def _sample_dom_with_ax():
    dom = {
        "tag": "main",
        "children": [
            {
                "tag": "div",
                "classes": ["wrapper-noise"],
                "children": [
                    {
                        "tag": "div",
                        "classes": ["inner-noise"],
                        "children": [
                            {
                                "tag": "input",
                                "node_id": "email_in",
                                "id": "email-input",
                                "attributes": {"type": "email", "aria-label": "Work Email"},
                                "bbox": [40, 100, 260, 38],
                            },
                            {
                                "tag": "button",
                                "node_id": "submit_btn",
                                "id": "submit-v1",
                                "text": "Continue",
                                "bbox": [40, 160, 120, 40],
                            },
                        ],
                    }
                ],
            }
        ],
    }
    ax = {
        "role": "main",
        "children": [
            {"dom_node_id": "email_in", "role": "textbox", "name": "Work Email", "bbox": [40, 100, 260, 38]},
            {"dom_node_id": "submit_btn", "role": "button", "name": "Continue", "bbox": [40, 160, 120, 40]},
        ],
    }
    return dom, ax


def test_normalizer_prunes_inert_wrappers_and_is_deterministic() -> None:
    dom, ax = _sample_dom_with_ax()
    norm = UnifiedSnapshotNormalizer()
    g1 = norm.normalize(dom, ax, epoch=1, url="https://example.test/login")
    g2 = norm.normalize(copy.deepcopy(dom), copy.deepcopy(ax), epoch=1, url="https://example.test/login")

    assert list(g1.order) == list(g2.order)
    assert "email_in" in g1.nodes and "submit_btn" in g1.nodes
    # Pure decorative div wrappers without ID/text/interactive role are stripped
    assert len(g1.nodes) == 3  # main landmark + email_in + submit_btn
    assert g1.nodes["submit_btn"].content_hash == g2.nodes["submit_btn"].content_hash


def test_normalizer_fuses_ax_only_desktop_controls() -> None:
    norm = UnifiedSnapshotNormalizer()
    ax_desktop = {
        "role": "window",
        "name": "Finder",
        "children": [
            {"ax_id": "desk_btn", "role": "button", "name": "New Folder", "bbox": [240, 80, 96, 28]}
        ],
    }
    graph = norm.normalize(None, ax_desktop, epoch=1, title="macOS Finder")
    assert "desk_btn" in graph.nodes
    assert graph.nodes["desk_btn"].tag == "ax"
    assert graph.nodes["desk_btn"].ax_role == "button"
    assert graph.nodes["desk_btn"].ax_name == "New Folder"


def test_cascade_falls_back_from_stale_dom_id_to_ax_then_bbox() -> None:
    norm = UnifiedSnapshotNormalizer()
    engine = HybridLocatorEngine()

    dom = {
        "tag": "section",
        "children": [
            {"tag": "button", "node_id": "btn_target", "id": "dyn-999", "text": "Confirm", "bbox": [300, 400, 100, 36]}
        ],
    }
    graph = norm.normalize(dom, None, epoch=1)

    # Dynamic ID rotated: DOM-only misses, AX succeeds
    ax_loc = HybridLocator(css_selector="section > button#dyn-001", dom_id="dyn-001", role="button", name="Confirm")
    res_ax = engine.resolve(graph, ax_loc)
    assert res_ax.node is not None
    assert res_ax.strategy_used == "ax_role_name"
    assert res_ax.attempts == ("dom_selector", "ax_role_name")

    # Name also missing/changed to custom icon: falls back to geometric BBox anchor
    dom_icon = {
        "tag": "section",
        "children": [
            {"tag": "button", "node_id": "icon_target", "classes": ["icon-btn"], "text": "", "bbox": [305, 430, 100, 36]}
        ],
    }
    graph_icon = norm.normalize(dom_icon, None, epoch=2)
    bbox_loc = HybridLocator(
        css_selector="section > button#old",
        dom_id="old",
        role="button",
        name="Previous Label",
        bbox=BBox(300, 400, 100, 36),
        max_bbox_drift_px=80.0,
    )
    res_bbox = engine.resolve(graph_icon, bbox_loc)
    assert res_bbox.node is not None
    assert res_bbox.strategy_used == "bbox_anchor"
    assert res_bbox.attempts == ("dom_selector", "ax_role_name", "bbox_anchor")
    assert res_bbox.needs_sparse_visual is True


def test_modal_occlusion_blocks_background_dom_match() -> None:
    norm = UnifiedSnapshotNormalizer()
    engine = HybridLocatorEngine()
    dom = {
        "tag": "body",
        "children": [
            {"tag": "button", "node_id": "bg", "id": "pay-btn", "text": "Pay", "bbox": [10, 10, 80, 30]},
            {
                "tag": "div",
                "node_id": "dlg",
                "attributes": {"role": "dialog", "aria-label": "Confirm Payment"},
                "children": [
                    {"tag": "button", "node_id": "fg", "id": "modal-pay", "text": "Confirm Pay", "bbox": [200, 200, 110, 36]}
                ],
            },
        ],
    }
    graph = norm.normalize(dom)
    assert graph.active_modal == "Confirm Payment"

    loc = HybridLocator(dom_id="pay-btn", role="button", name="Confirm Pay")
    res = engine.resolve(graph, loc)
    assert res.node is not None
    assert res.node.node_id == "fg"
    assert res.strategy_used == "ax_role_name"


def test_incremental_diff_sub_100ms_and_token_compression() -> None:
    norm = UnifiedSnapshotNormalizer()
    ser = IncrementalDiffSerializer(max_context_tokens=24_000)

    def make_tree(changed_idx: int | None):
        items = []
        for i in range(150):
            txt = f"Row Item {i}" + (" [ACTIVE]" if changed_idx == i else "")
            items.append(
                {
                    "tag": "div",
                    "classes": ["row-outer-a", "row-outer-b"],
                    "children": [
                        {
                            "tag": "button",
                            "node_id": f"r_{i}",
                            "id": f"btn-{i}",
                            "text": txt,
                            "bbox": [10, i * 32, 200, 28],
                        }
                    ],
                }
            )
        return {"tag": "main", "node_id": "root", "children": items}

    dom1 = make_tree(None)
    dom2 = make_tree(42)
    g1 = norm.normalize(dom1, epoch=1, url="https://app.test/grid")
    g2 = norm.normalize(dom2, epoch=2, url="https://app.test/grid")

    t0 = time.perf_counter()
    diff = ser.serialize_diff(g1, g2)
    wall_ms = (time.perf_counter() - t0) * 1000.0

    assert diff.elapsed_ms < 100.0
    assert wall_ms < 100.0
    assert diff.unchanged_count == 150
    assert len(diff.updated) == 1
    assert diff.updated[0]["id"] == "r_42"
    assert diff.added == []
    assert diff.removed == []
    assert diff.token_estimate < 200
    assert ser.estimate_raw_dom_tokens(dom2) > diff.token_estimate * 10


def test_idempotency_rollback_and_false_success_recovery() -> None:
    dom = {
        "tag": "main",
        "children": [
            {"tag": "button", "node_id": "stale_decoy", "id": "old-btn", "text": "Submit", "bbox": [10, 10, 80, 30]},
            {"tag": "button", "node_id": "live_btn", "id": "live-btn", "text": "Submit Order", "bbox": [200, 200, 140, 40]},
        ],
    }

    # Case A: First attempt resolves stale_decoy (swallows click -> assertion fails -> rollback -> AX retry on live_btn succeeds!)
    driver = SimulatedHybridDriver(dom)
    executor = IdempotentActionExecutor()
    req = ActionRequest(
        action_id="submit_order",
        idempotency_key="order-idem-001",
        action_type="click",
        locator=HybridLocator(dom_id="old-btn", role="button", name="Submit Order"),
        assertions=(PostActionAssertion(kind="attribute_equals", target_dom_id="live-btn", attribute="data-clicked", expected="true"),),
    )
    res1 = executor.execute(driver, req)
    assert res1.status == ActionStatus.EXECUTED
    assert res1.strategy_used == "ax_role_name"
    assert res1.attempts == 2
    assert res1.assertion_passed is True

    # Case B: Re-submitting same idempotency_key skips safely without duplicating work
    res2 = executor.execute(driver, req)
    assert res2.status == ActionStatus.IDEMPOTENT_SKIP
    assert res2.attempts == 0

    # Case C: Impossible post-assertion rolls back cleanly to pre-action checkpoint
    dom_before = copy.deepcopy(driver.dom_tree)
    bad_req = ActionRequest(
        action_id="bad_write",
        idempotency_key="bad-key-002",
        action_type="click",
        locator=HybridLocator(dom_id="live-btn", role="button", name="Submit Order"),
        assertions=(PostActionAssertion(kind="url_changed", expected="/confirmed"),),
        max_retries=1,
    )
    res_bad = executor.execute(driver, bad_req)
    assert res_bad.status == ActionStatus.ROLLED_BACK
    assert res_bad.rolled_back is True
    assert driver.dom_tree == dom_before


def test_sensitive_captcha_triggers_hitl_handover_without_execution() -> None:
    dom = {
        "tag": "div",
        "children": [
            {
                "tag": "button",
                "node_id": "human_check",
                "id": "cf-turnstile",
                "text": "Verify you are human CAPTCHA",
                "attributes": {"data-sensitive": "true"},
                "bbox": [100, 100, 220, 50],
            }
        ],
    }
    driver = SimulatedHybridDriver(dom)
    executor = IdempotentActionExecutor()
    req = ActionRequest(
        action_id="hitl_check",
        action_type="click",
        locator=HybridLocator(dom_id="cf-turnstile", role="button", name="Verify you are human CAPTCHA"),
    )
    res = executor.execute(driver, req)
    assert res.status == ActionStatus.HANDOVER_REQUIRED
    assert "CAPTCHA" in res.handover_reason or "Verify" in res.handover_reason
    # Ensure zero mutation happened
    assert "data-clicked" not in driver.dom_tree["children"][0].get("attributes", {})


def test_benchmark_meets_aiht2027_track52_targets() -> None:
    report = run_benchmark()
    summary = report["summary"]
    by_id = {s["scenario_id"]: s for s in report["scenarios"]}
    assert summary["scenarios"] == 10
    assert summary["hybrid_success_pct"] == 100.0
    assert summary["hybrid_success_pct"] > summary["dom_only_success_pct"]
    assert summary["max_diff_ms"] < 100.0
    assert summary["fits_24k_context"] is True
    assert summary["overall_compression_ratio"] >= 2.0
    assert by_id[5]["strategy_used"] == "bbox_anchor"
    assert by_id[7]["strategy_used"] == "bbox_anchor"
    assert by_id[10]["hybrid_status"] == "handover_required"


def test_diff_serializer_tracks_added_removed_and_sparse_visual_regions() -> None:
    norm = UnifiedSnapshotNormalizer()
    ser = IncrementalDiffSerializer()
    g1 = norm.normalize(
        {
            "tag": "main",
            "children": [
                {"tag": "button", "node_id": "keep", "id": "k", "text": "Keep", "bbox": [0, 0, 80, 30]},
                {"tag": "button", "node_id": "gone", "id": "g", "text": "Remove", "bbox": [0, 40, 80, 30]},
            ],
        },
        epoch=1,
    )
    g2 = norm.normalize(
        {
            "tag": "main",
            "children": [
                {"tag": "button", "node_id": "keep", "id": "k", "text": "Keep", "bbox": [0, 0, 80, 30]},
                {"tag": "canvas", "node_id": "cvs", "bbox": [10, 50, 200, 120]},
            ],
        },
        epoch=2,
    )
    diff = ser.serialize_diff(g1, g2)
    assert diff.unchanged_count == 2
    assert [a["id"] for a in diff.added] == ["cvs"]
    assert diff.removed == ["gone"]
    assert len(diff.sparse_visual_regions) == 1
    assert diff.sparse_visual_regions[0]["node_id"] == "cvs"


def test_unnamed_modal_occludes_background_and_unknown_assertion_fails_closed() -> None:
    norm = UnifiedSnapshotNormalizer()
    engine = HybridLocatorEngine()
    dom = {
        "tag": "body",
        "children": [
            {"tag": "button", "node_id": "bg", "id": "bg-btn", "text": "Behind", "bbox": [10, 10, 80, 30]},
            {
                "tag": "div",
                "node_id": "unnamed_dlg",
                "attributes": {"role": "dialog"},
                "children": [
                    {"tag": "button", "node_id": "fg", "id": "fg-btn", "text": "Front", "bbox": [200, 200, 80, 30]}
                ],
            },
        ],
    }
    graph = norm.normalize(dom)
    assert graph.active_modal is not None
    # Background button must be blocked by the unnamed dialog!
    res_bg = engine.resolve(graph, HybridLocator(dom_id="bg-btn", role="button", name="Behind"))
    assert res_bg.node is None

    # Unknown assertion kind must fail closed and roll back, never silently pass
    driver = SimulatedHybridDriver(dom)
    executor = IdempotentActionExecutor()
    bad_assert_req = ActionRequest(
        action_id="typo_assert",
        action_type="click",
        locator=HybridLocator(dom_id="fg-btn", role="button", name="Front"),
        assertions=(PostActionAssertion(kind="value_equal_typo", expected="x"),),
        max_retries=0,
    )
    res_bad = executor.execute(driver, bad_assert_req)
    assert res_bad.status == ActionStatus.ROLLED_BACK
    assert "unknown assertion kind" in res_bad.failure_reason


def test_sensitive_dialog_triggers_handover_even_for_other_target() -> None:
    dom = {
        "tag": "body",
        "children": [
            {"tag": "button", "node_id": "go", "id": "go-btn", "text": "Continue", "bbox": [10, 10, 80, 30]},
            {
                "tag": "div",
                "node_id": "mfa_dlg",
                "attributes": {"role": "dialog", "aria-label": "Enter OTP two_factor code"},
                "children": [
                    {"tag": "button", "node_id": "ok", "id": "ok-btn", "text": "Submit", "bbox": [200, 200, 80, 30]}
                ],
            },
        ],
    }
    driver = SimulatedHybridDriver(dom)
    executor = IdempotentActionExecutor()
    res = executor.execute(
        driver,
        ActionRequest(action_id="blocked_by_mfa", action_type="click", locator=HybridLocator(dom_id="ok-btn", role="button", name="Submit")),
    )
    assert res.status == ActionStatus.HANDOVER_REQUIRED
    assert "Sensitive modal" in res.handover_reason
