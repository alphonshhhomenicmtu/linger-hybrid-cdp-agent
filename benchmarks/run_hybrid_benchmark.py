"""Reproducible 10-scenario UI mutation benchmark for AIHT2027 Track 5.2.

Evaluates DOM-only baseline vs. Hybrid (DOM -> AX role+name -> geometric BBox anchor)
across realistic desktop and browser mutations:
1. Dynamic CSS/React ID regeneration
2. Open Shadow DOM component encapsulation
3. Nested ARIA modal blocking background controls
4. Stale element re-bind after virtualized list reorder
5. Sticky banner causing viewport coordinate drift
6. Deeply nested wrapper DOM bloat (incremental diff latency & 24K token compression)
7. Unlabeled <canvas> / custom icon control falling back to BBox + sparse visual crop
8. Cross-frame checkout iframe action with dynamic classes
9. Silent "false success" write action triggering post-action retry & fallback recovery
10. Sensitive OTP / CAPTCHA boundary triggering clean HITL handover (no bypass)
"""

from __future__ import annotations

import json
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.hybrid_executor import (  # noqa: E402
    ActionRequest,
    ActionStatus,
    BBox,
    HybridLocator,
    IdempotentActionExecutor,
    IncrementalDiffSerializer,
    PostActionAssertion,
    SimulatedHybridDriver,
    UnifiedSnapshotNormalizer,
)


@dataclass(frozen=True)
class ScenarioOutcome:
    """Measured telemetry for a single benchmark scenario."""

    scenario_id: int
    name: str
    dom_only_passed: bool
    hybrid_passed: bool
    hybrid_status: str
    strategy_used: str | None
    normalize_ms: float
    diff_ms: float
    raw_dom_tokens: int
    hybrid_diff_tokens: int
    compression_ratio: float
    notes: str = ""


def _make_bloat_wrappers(leaf: dict[str, Any], depth: int = 8, width: int = 3) -> dict[str, Any]:
    """Generate realistic nested non-semantic wrapper <div> bloat around semantic content."""
    cur: dict[str, Any] = leaf
    for lvl in range(depth):
        siblings = [
            {"tag": "div", "classes": [f"css-wrap-{lvl}-{i}"], "children": []}
            for i in range(width - 1)
        ]
        cur = {
            "tag": "div",
            "classes": [f"layout-shell-{lvl}"],
            "children": [*siblings, cur],
        }
    return cur


def _scenario_1_dynamic_ids() -> tuple[dict[str, Any], dict[str, Any], HybridLocator, ActionRequest]:
    dom_v1 = {
        "tag": "main",
        "children": [
            {"tag": "button", "node_id": "btn_save", "id": "mui-btn-1042", "text": "Save Draft", "bbox": [120, 200, 110, 38]},
            {"tag": "button", "node_id": "btn_pub", "id": "mui-btn-1043", "text": "Publish Post", "bbox": [250, 200, 120, 38]},
        ],
    }
    ax = {
        "role": "main",
        "children": [
            {"dom_node_id": "btn_save", "role": "button", "name": "Save Draft", "bbox": [120, 200, 110, 38]},
            {"dom_node_id": "btn_pub", "role": "button", "name": "Publish Post", "bbox": [250, 200, 120, 38]},
        ],
    }
    # After React re-render, IDs regenerate completely
    dom_v2 = {
        "tag": "main",
        "children": [
            {"tag": "button", "node_id": "btn_save", "id": "mui-btn-9911", "text": "Save Draft", "bbox": [120, 200, 110, 38]},
            {"tag": "button", "node_id": "btn_pub", "id": "mui-btn-9912", "text": "Publish Post", "bbox": [250, 200, 120, 38]},
        ],
    }
    locator = HybridLocator(
        css_selector="main > button#mui-btn-1043",
        dom_id="mui-btn-1043",
        role="button",
        name="Publish Post",
        bbox=BBox(250, 200, 120, 38),
    )
    req = ActionRequest(
        action_id="s1_publish",
        action_type="click",
        locator=locator,
        assertions=(PostActionAssertion(kind="attribute_equals", target_node_id="btn_pub", attribute="data-clicked", expected="true"),),
    )
    return dom_v1, {"dom_v2": dom_v2, "ax": ax}, locator, req


def _scenario_2_shadow_dom() -> tuple[dict[str, Any], dict[str, Any], HybridLocator, ActionRequest]:
    dom = {
        "tag": "div",
        "id": "checkout-host",
        "shadow_root": {
            "tag": "div",
            "children": [
                {"tag": "button", "node_id": "shadow_pay", "id": "confirm-shadow", "text": "Confirm Checkout", "bbox": [400, 520, 160, 44]},
            ],
        },
    }
    ax = {
        "role": "region",
        "name": "Checkout",
        "children": [
            {"dom_node_id": "shadow_pay", "role": "button", "name": "Confirm Checkout", "bbox": [400, 520, 160, 44]},
        ],
    }
    # Standard plain CSS selector without shadow-piercing misses encapsulated shadow child
    locator = HybridLocator(
        css_selector="div#checkout-host > button#confirm-shadow",
        dom_id="confirm-shadow",
        role="button",
        name="Confirm Checkout",
        bbox=BBox(400, 520, 160, 44),
    )
    req = ActionRequest(
        action_id="s2_shadow",
        action_type="click",
        locator=locator,
        assertions=(PostActionAssertion(kind="attribute_equals", target_node_id="shadow_pay", attribute="data-clicked", expected="true"),),
    )
    return dom, {"dom_v2": dom, "ax": ax}, locator, req


def _scenario_3_aria_modal() -> tuple[dict[str, Any], dict[str, Any], HybridLocator, ActionRequest]:
    # Background confirm button is obscured by open ARIA dialog containing the real active confirm button
    dom = {
        "tag": "body",
        "children": [
            {"tag": "button", "node_id": "bg_confirm", "id": "old-confirm", "text": "Continue", "bbox": [100, 120, 100, 36]},
            {
                "tag": "div",
                "node_id": "modal_root",
                "attributes": {"role": "dialog", "aria-label": "Approve Transfer"},
                "bbox": [260, 160, 400, 260],
                "children": [
                    {"tag": "button", "node_id": "modal_ok", "id": "dlg-approve-btn", "text": "Approve Transfer Now", "bbox": [420, 350, 160, 40]},
                ],
            },
        ],
    }
    ax = {
        "role": "dialog",
        "name": "Approve Transfer",
        "children": [
            {"dom_node_id": "modal_ok", "role": "button", "name": "Approve Transfer Now", "bbox": [420, 350, 160, 40]},
        ],
    }
    # Stale locator tries old-confirm DOM ID first, AX cascade finds active modal action
    locator = HybridLocator(
        css_selector="body > button#old-confirm",
        dom_id="old-confirm",
        role="button",
        name="Approve Transfer Now",
        bbox=BBox(420, 350, 160, 40),
    )
    req = ActionRequest(
        action_id="s3_modal",
        action_type="click",
        locator=locator,
        assertions=(PostActionAssertion(kind="attribute_equals", target_node_id="modal_ok", attribute="data-clicked", expected="true"),),
    )
    return dom, {"dom_v2": dom, "ax": ax}, locator, req


def _scenario_4_stale_list_reorder() -> tuple[dict[str, Any], dict[str, Any], HybridLocator, ActionRequest]:
    # Virtualized table rows reordered; nth-of-type shifts from row 1 to row 3
    dom_v1 = {
        "tag": "div",
        "attributes": {"role": "list"},
        "children": [
            {"tag": "button", "node_id": "row_a", "text": "Open Invoice #8841", "bbox": [80, 100, 220, 32]},
            {"tag": "button", "node_id": "row_b", "text": "Open Invoice #8842", "bbox": [80, 140, 220, 32]},
            {"tag": "button", "node_id": "row_c", "text": "Open Invoice #8843", "bbox": [80, 180, 220, 32]},
        ],
    }
    dom_v2 = {
        "tag": "div",
        "attributes": {"role": "list"},
        "children": [
            {"tag": "button", "node_id": "row_c", "text": "Open Invoice #8843", "bbox": [80, 100, 220, 32]},
            {"tag": "button", "node_id": "row_b", "text": "Open Invoice #8842", "bbox": [80, 140, 220, 32]},
            {"tag": "button", "node_id": "row_a", "text": "Open Invoice #8841", "bbox": [80, 180, 220, 32]},
        ],
    }
    locator = HybridLocator(
        css_selector="div:nth-of-type(1) > button:nth-of-type(1)",
        role="button",
        name="Open Invoice #8841",
        bbox=BBox(80, 100, 220, 32),
    )
    req = ActionRequest(
        action_id="s4_rebind",
        action_type="click",
        locator=locator,
        assertions=(PostActionAssertion(kind="attribute_equals", target_node_id="row_a", attribute="data-clicked", expected="true"),),
    )
    return dom_v1, {"dom_v2": dom_v2, "ax": None}, locator, req


def _scenario_5_coordinate_drift() -> tuple[dict[str, Any], dict[str, Any], HybridLocator, ActionRequest]:
    # Promotional banner shifts target button +48px down AND regenerates selector & label icon
    dom_v2 = {
        "tag": "section",
        "children": [
            {"tag": "div", "node_id": "promo", "text": "Maintenance notice", "bbox": [0, 0, 800, 48]},
            {"tag": "button", "node_id": "shifted_btn", "classes": ["v2-action"], "text": "", "bbox": [600, 448, 44, 44]},
        ],
    }
    locator = HybridLocator(
        css_selector="section > button.old-action:nth-of-type(1)",
        role="button",
        name="Export Report Icon",
        bbox=BBox(600, 400, 44, 44),
        max_bbox_drift_px=96.0,
    )
    req = ActionRequest(
        action_id="s5_drift",
        action_type="click",
        locator=locator,
        assertions=(PostActionAssertion(kind="attribute_equals", target_node_id="shifted_btn", attribute="data-clicked", expected="true"),),
    )
    return dom_v2, {"dom_v2": dom_v2, "ax": None}, locator, req


def _scenario_6_dom_bloat_and_diff() -> tuple[dict[str, Any], dict[str, Any], HybridLocator, ActionRequest]:
    rows_v1 = [
        {"tag": "button", "node_id": f"item_{i}", "id": f"itm-{i}", "text": f"Row {i}", "bbox": [20, 60 + i * 34, 180, 30]}
        for i in range(45)
    ]
    rows_v2 = [dict(r) for r in rows_v1]
    rows_v2[12] = {"tag": "button", "node_id": "item_12", "id": "itm-12-updated", "text": "Row 12 Updated", "bbox": [20, 60 + 12 * 34, 180, 30]}

    dom_v1 = _make_bloat_wrappers({"tag": "section", "node_id": "tbl_root", "children": rows_v1}, depth=7, width=3)
    dom_v2 = _make_bloat_wrappers({"tag": "section", "node_id": "tbl_root", "children": rows_v2}, depth=7, width=3)

    locator = HybridLocator(
        css_selector="section > button#itm-12",
        dom_id="itm-12",
        role="button",
        name="Row 12 Updated",
        bbox=BBox(20, 60 + 12 * 34, 180, 30),
    )
    req = ActionRequest(
        action_id="s6_bloat",
        action_type="click",
        locator=locator,
        assertions=(PostActionAssertion(kind="attribute_equals", target_node_id="item_12", attribute="data-clicked", expected="true"),),
    )
    return dom_v1, {"dom_v2": dom_v2, "ax": None}, locator, req


def _scenario_7_canvas_sparse_visual() -> tuple[dict[str, Any], dict[str, Any], HybridLocator, ActionRequest]:
    dom = {
        "tag": "div",
        "children": [
            {"tag": "canvas", "node_id": "chart_canvas", "classes": ["chart-render"], "bbox": [100, 140, 480, 300], "visual_required": True},
        ],
    }
    locator = HybridLocator(
        css_selector="div > canvas.chart-old-v1",
        role="canvas",
        name="",
        bbox=BBox(100, 140, 480, 300),
    )
    req = ActionRequest(
        action_id="s7_canvas",
        action_type="click",
        locator=locator,
        assertions=(PostActionAssertion(kind="attribute_equals", target_node_id="chart_canvas", attribute="data-clicked", expected="true"),),
    )
    return dom, {"dom_v2": dom, "ax": None}, locator, req


def _scenario_8_iframe_overlay() -> tuple[dict[str, Any], dict[str, Any], HybridLocator, ActionRequest]:
    dom = {
        "tag": "main",
        "children": [
            {
                "tag": "iframe",
                "frame_id": "stripe_card_frame",
                "bbox": [300, 220, 340, 180],
                "iframe_content": {
                    "tag": "form",
                    "children": [
                        {"tag": "input", "node_id": "card_zip", "id": "zip-hash-88", "aria_label": "Billing Postal Code", "bbox": [320, 260, 200, 36]},
                    ],
                },
            }
        ],
    }
    ax = {
        "role": "form",
        "children": [
            {"dom_node_id": "card_zip", "role": "textbox", "name": "Billing Postal Code", "bbox": [320, 260, 200, 36]},
        ],
    }
    locator = HybridLocator(
        css_selector="main > iframe > form > input#zip-old",
        dom_id="zip-old",
        role="textbox",
        name="Billing Postal Code",
        bbox=BBox(320, 260, 200, 36),
    )
    req = ActionRequest(
        action_id="s8_iframe",
        action_type="type",
        locator=locator,
        payload="94107",
        assertions=(PostActionAssertion(kind="value_equals", target_node_id="card_zip", expected="94107"),),
    )
    return dom, {"dom_v2": dom, "ax": ax}, locator, req


def _scenario_9_false_success_recovery() -> tuple[dict[str, Any], dict[str, Any], HybridLocator, ActionRequest]:
    # Stale DOM element swallows first click without mutating target; fallback AX button commits cleanly
    dom = {
        "tag": "main",
        "children": [
            {"tag": "button", "node_id": "decoy_stale", "id": "submit-old-cache", "text": "Submit Form", "bbox": [10, 10, 80, 30]},
            {"tag": "button", "node_id": "real_submit", "id": "submit-live", "text": "Submit Verified Order", "bbox": [450, 500, 150, 40]},
        ],
    }
    locator = HybridLocator(
        css_selector="main > button#submit-old-cache",
        dom_id="submit-old-cache",
        role="button",
        name="Submit Verified Order",
        bbox=BBox(450, 500, 150, 40),
    )
    req = ActionRequest(
        action_id="s9_false_success",
        action_type="click",
        locator=locator,
        assertions=(PostActionAssertion(kind="attribute_equals", target_node_id="real_submit", attribute="data-clicked", expected="true"),),
    )
    return dom, {"dom_v2": dom, "ax": None}, locator, req


def _scenario_10_hitl_handover() -> tuple[dict[str, Any], dict[str, Any], HybridLocator, ActionRequest]:
    dom = {
        "tag": "div",
        "children": [
            {
                "tag": "button",
                "node_id": "captcha_box",
                "id": "turnstile-verify",
                "text": "Verify you are human CAPTCHA",
                "attributes": {"data-sensitive": "true"},
                "bbox": [300, 300, 240, 60],
            }
        ],
    }
    locator = HybridLocator(
        css_selector="div > button#turnstile-verify",
        dom_id="turnstile-verify",
        role="button",
        name="Verify you are human CAPTCHA",
        bbox=BBox(300, 300, 240, 60),
    )
    req = ActionRequest(
        action_id="s10_hitl",
        action_type="click",
        locator=locator,
        assertions=(PostActionAssertion(kind="attribute_equals", target_node_id="captcha_box", attribute="data-clicked", expected="true"),),
    )
    return dom, {"dom_v2": dom, "ax": None}, locator, req


def run_benchmark() -> dict[str, Any]:
    """Execute all 10 scenarios comparing DOM-only baseline vs. Hybrid cascade engine."""
    normalizer = UnifiedSnapshotNormalizer()
    serializer = IncrementalDiffSerializer()
    scenarios = [
        (1, "dynamic_id_regen", _scenario_1_dynamic_ids),
        (2, "shadow_dom_encapsulation", _scenario_2_shadow_dom),
        (3, "aria_modal_occlusion", _scenario_3_aria_modal),
        (4, "stale_virtual_list_rebind", _scenario_4_stale_list_reorder),
        (5, "viewport_coordinate_drift", _scenario_5_coordinate_drift),
        (6, "dom_bloat_incremental_diff", _scenario_6_dom_bloat_and_diff),
        (7, "unlabeled_canvas_bbox_visual", _scenario_7_canvas_sparse_visual),
        (8, "cross_frame_iframe_input", _scenario_8_iframe_overlay),
        (9, "false_success_retry_rollback", _scenario_9_false_success_recovery),
        (10, "sensitive_hitl_handover", _scenario_10_hitl_handover),
    ]

    outcomes: list[ScenarioOutcome] = []
    for sid, sname, builder in scenarios:
        dom_v1, extra, locator, req = builder()
        dom_v2 = extra["dom_v2"]
        ax = extra["ax"]

        t0 = time.perf_counter()
        g1 = normalizer.normalize(dom_v1, ax, epoch=1, url=f"https://app.local/s{sid}")
        g2 = normalizer.normalize(dom_v2, ax, epoch=2, url=f"https://app.local/s{sid}")
        normalize_ms = (time.perf_counter() - t0) * 1000.0 / 2.0

        diff = serializer.serialize_diff(g1 if dom_v1 != dom_v2 else None, g2)
        raw_tokens = serializer.estimate_raw_dom_tokens(dom_v2)
        ratio = round(raw_tokens / max(1, diff.token_estimate), 2)

        # 1) DOM-only baseline run
        dom_executor = IdempotentActionExecutor()
        dom_driver = SimulatedHybridDriver(dom_v2, ax, url=f"https://app.local/s{sid}")
        dom_req = ActionRequest(
            action_id=f"{req.action_id}_dom",
            action_type=req.action_type,
            locator=locator,
            payload=req.payload,
            assertions=req.assertions,
            max_retries=0,
            allowed_strategies=("dom_selector",),
        )
        dom_res = dom_executor.execute(dom_driver, dom_req)
        dom_ok = dom_res.status == (ActionStatus.HANDOVER_REQUIRED if sid == 10 else ActionStatus.EXECUTED)

        # 2) Hybrid cascade run
        hyb_executor = IdempotentActionExecutor()
        hyb_driver = SimulatedHybridDriver(dom_v2, ax, url=f"https://app.local/s{sid}")
        hyb_res = hyb_executor.execute(hyb_driver, req)
        expected_status = ActionStatus.HANDOVER_REQUIRED if sid == 10 else ActionStatus.EXECUTED
        hyb_ok = hyb_res.status == expected_status

        outcomes.append(
            ScenarioOutcome(
                scenario_id=sid,
                name=sname,
                dom_only_passed=dom_ok,
                hybrid_passed=hyb_ok,
                hybrid_status=hyb_res.status.value,
                strategy_used=hyb_res.strategy_used,
                normalize_ms=round(normalize_ms, 3),
                diff_ms=round(diff.elapsed_ms, 3),
                raw_dom_tokens=raw_tokens,
                hybrid_diff_tokens=diff.token_estimate,
                compression_ratio=ratio,
                notes=hyb_res.handover_reason or hyb_res.failure_reason,
            )
        )

    dom_success_rate = round(100.0 * sum(1 for o in outcomes if o.dom_only_passed) / len(outcomes), 1)
    hybrid_success_rate = round(100.0 * sum(1 for o in outcomes if o.hybrid_passed) / len(outcomes), 1)
    p95_diff_ms = round(sorted(o.diff_ms for o in outcomes)[int(0.95 * (len(outcomes) - 1))], 3)
    max_diff_ms = round(max(o.diff_ms for o in outcomes), 3)
    mean_norm_ms = round(statistics.mean(o.normalize_ms for o in outcomes), 3)
    total_raw_tok = sum(o.raw_dom_tokens for o in outcomes)
    total_hyb_tok = sum(o.hybrid_diff_tokens for o in outcomes)
    overall_compression = round(total_raw_tok / max(1, total_hyb_tok), 2)

    return {
        "summary": {
            "scenarios": len(outcomes),
            "dom_only_success_pct": dom_success_rate,
            "hybrid_success_pct": hybrid_success_rate,
            "mean_normalize_ms": mean_norm_ms,
            "p95_diff_ms": p95_diff_ms,
            "max_diff_ms": max_diff_ms,
            "total_raw_dom_tokens": total_raw_tok,
            "total_hybrid_tokens": total_hyb_tok,
            "overall_compression_ratio": overall_compression,
            "max_scenario_tokens": max(o.hybrid_diff_tokens for o in outcomes),
            "fits_24k_context": max(o.hybrid_diff_tokens for o in outcomes) < 24_000,
        },
        "scenarios": [o.__dict__ for o in outcomes],
    }


if __name__ == "__main__":
    report = run_benchmark()
    print(json.dumps(report, indent=2, ensure_ascii=True))
