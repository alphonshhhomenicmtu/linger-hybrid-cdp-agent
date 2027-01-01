"""4-tier grounding cascade, post-action verifier, safety gate, and ShareGPT trajectory exporter."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.linger_pro.cdp_bridge import MockCDPTransport
from src.linger_pro.merkle_dom_diff import (
    MerkleDiffResult,
    MerkleNode,
    MerkleSnapshot,
    MerkleTreeBuilder,
    diff_merkle_trees,
)


SAFETY_HITL_KEYWORDS = (
    "captcha",
    "recaptcha",
    "turnstile",
    "hcaptcha",
    "verify_human",
    "verify human",
    "i am human",
    "two_factor",
    "two-factor",
    "2fa",
    "otp",
    "totp",
    "mfa",
    "password_confirm",
    "payment_pin",
    "authorize_payment",
    "confirm_transfer",
)


class AgentMode(str, Enum):
    """Execution modes evaluated in head-to-head ablations."""

    DOM_ONLY = "dom_only"
    AX_ONLY = "ax_only"
    LINGER_PRO_HYBRID = "linger_pro_hybrid"


class ActionVerdict(str, Enum):
    """Terminal or step-level execution verdict."""

    COMPLETED = "COMPLETED"
    HITL_HANDOVER = "HITL_HANDOVER"
    FAILED = "FAILED"


@dataclass(frozen=True)
class GroundingTarget:
    """Multi-signal locator descriptor surviving dynamic DOM IDs and shadow/canvas views."""

    ax_name: str
    ax_role: str = "button"
    dom_id: str | None = None
    landmark: str | None = None
    neighbor_label: str | None = None
    expected_bbox: tuple[int, int, int, int] | None = None
    allow_disabled_wait: bool = False


@dataclass(frozen=True)
class ActionSpec:
    """Single step inside a multi-step agentic browser task."""

    step_id: str
    kind: str  # "click" | "type"
    target: GroundingTarget
    text: str = ""
    verify_state_key: str | None = None
    verify_state_value: Any = None
    verify_text_present: str | None = None


@dataclass(frozen=True)
class StepRecord:
    """Detailed execution telemetry for one action step."""

    step_id: str
    grounding_tier: str
    matched_node_id: str | None
    verdict: ActionVerdict
    recoveries: int
    recovery_notes: tuple[str, ...]
    merkle_diff_ms: float
    raw_tokens: int
    delta_tokens: int
    compression_ratio: float
    error: str = ""


@dataclass(frozen=True)
class TaskRunResult:
    """End-to-end execution result across a multi-step browser scenario."""

    scenario_id: str
    mode: AgentMode
    verdict: ActionVerdict
    steps: tuple[StepRecord, ...]
    total_recoveries: int
    hitl_reason: str
    mean_merkle_diff_ms: float
    p95_merkle_diff_ms: float
    mean_compression_ratio: float
    total_raw_tokens: int
    total_delta_tokens: int


def _norm(s: str | None) -> str:
    return " ".join((s or "").strip().lower().split())


def _node_contains_safety_signal(node: MerkleNode) -> str | None:
    if node.attrs.get("data-sensitive", "").strip().lower() in ("true", "1", "yes"):
        return f"sensitive_attr:{node.node_id}"
    haystack = " ".join(
        [
            node.node_id,
            node.role,
            node.name,
            node.text,
            " ".join(node.attrs.values()),
        ]
    ).lower()
    for kw in SAFETY_HITL_KEYWORDS:
        if kw in haystack:
            return f"hitl_keyword:{kw}"
    return None


def _bbox_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _bbox_center_dist(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    acx, acy = a[0] + a[2] / 2.0, a[1] + a[3] / 2.0
    bcx, bcy = b[0] + b[2] / 2.0, b[1] + b[3] / 2.0
    return math.hypot(acx - bcx, acy - bcy)


class SelfHealingAgent:
    """Self-healing hybrid browser agent backed by Merkle DOM+AX diffs and CDP transport."""

    def __init__(self, *, mode: AgentMode = AgentMode.LINGER_PRO_HYBRID, max_tokens: int = 1024) -> None:
        self.mode = mode
        self.max_tokens = max_tokens

    def _check_hitl_gate(
        self,
        snap: MerkleSnapshot,
        raw_nodes: Sequence[Mapping[str, Any]],
        target: GroundingTarget,
    ) -> str | None:
        # 1. Inspect requested target descriptor first
        target_text = f"{target.dom_id or ''} {target.ax_name} {target.neighbor_label or ''}".lower()
        for kw in SAFETY_HITL_KEYWORDS:
            if kw in target_text:
                return f"target_hitl_gate:{kw}"

        # 2. Inspect all visible or active interactive/dialog elements on screen
        raw_by_id = {str(n["id"]): n for n in raw_nodes}
        for nid, node in snap.nodes.items():
            raw = raw_by_id.get(nid, {})
            if raw.get("sensitive", False):
                return f"node_sensitive:{nid}"
            if node.visible or node.role in ("dialog", "alertdialog", "iframe"):
                sig = _node_contains_safety_signal(node)
                if sig is not None:
                    return sig
        return None

    def _ground_target(
        self,
        snap: MerkleSnapshot,
        ax_nodes: Sequence[Mapping[str, Any]],
        raw_nodes: Sequence[Mapping[str, Any]],
        target: GroundingTarget,
    ) -> tuple[MerkleNode | None, str]:
        if self.mode == AgentMode.DOM_ONLY:
            if not target.dom_id:
                return None, "miss_no_dom_id"
            node = snap.nodes.get(target.dom_id)
            if node is not None and node.shadow_host is None and node.frame_id is None and node.visible:
                return node, "dom_id_exact"
            # Also allow matching explicit static id attribute on top-level DOM nodes
            for cand in snap.nodes.values():
                if (
                    cand.shadow_host is None
                    and cand.frame_id is None
                    and cand.visible
                    and cand.attrs.get("data-testid") == target.dom_id
                ):
                    return cand, "dom_testid"
            return None, "miss_dom_only"

        if self.mode == AgentMode.AX_ONLY:
            ax_by_id = {str(a["nodeId"]): a for a in ax_nodes}
            want_role = _norm(target.ax_role)
            want_name = _norm(target.ax_name)
            for nid, node in snap.nodes.items():
                if node.shadow_host is not None or node.frame_id is not None:
                    continue
                ax = ax_by_id.get(nid)
                if ax is None or ax.get("ignored", False):
                    continue
                if _norm(ax.get("role")) == want_role and _norm(ax.get("name")) == want_name:
                    return node, "ax_exact"
            return None, "miss_ax_only"

        # LINGER_PRO_HYBRID: 4-tier cascade
        want_role = _norm(target.ax_role)
        want_name = _norm(target.ax_name)
        want_neighbor = _norm(target.neighbor_label)

        # Tier 1: Exact semantic AX role + name (non-shadow, non-iframe, visible)
        tier1: list[MerkleNode] = []
        for node in snap.nodes.values():
            if node.shadow_host is not None or node.frame_id is not None or not node.visible:
                continue
            if node.role == want_role and _norm(node.name) == want_name:
                tier1.append(node)
        if tier1:
            if target.landmark:
                for cand in tier1:
                    if self._has_ancestor_role(snap, cand, _norm(target.landmark)):
                        return cand, "tier1_ax_semantic"
            return tier1[0], "tier1_ax_semantic"

        # Tier 2: Structural neighborhood & relative position (survives dynamic DOM IDs / renamed copy)
        tier2: list[tuple[int, MerkleNode]] = []
        for node in snap.nodes.values():
            if node.shadow_host is not None or node.frame_id is not None or not node.visible:
                continue
            if not node.interactive and node.role != want_role:
                continue
            score = 0
            if node.role == want_role:
                score += 4
            if want_name and (want_name in _norm(node.name) or want_name in _norm(node.text)):
                score += 4
            if want_neighbor and self._neighbor_matches(snap, node, want_neighbor):
                score += 6
            if target.landmark and self._has_ancestor_role(snap, node, _norm(target.landmark)):
                score += 3
            if score >= 7:
                tier2.append((score, node))
        if tier2:
            tier2.sort(key=lambda pair: (-pair[0], pair[1].node_id))
            return tier2[0][1], "tier2_structural_neighborhood"

        # Tier 3: Shadow DOM / iframe piercing traversal
        tier3: list[tuple[int, MerkleNode]] = []
        for node in snap.nodes.values():
            if not node.visible or (node.shadow_host is None and node.frame_id is None):
                continue
            score = 0
            if node.role == want_role:
                score += 4
            if want_name and (
                _norm(node.name) == want_name
                or want_name in _norm(node.name)
                or want_name in _norm(node.text)
            ):
                score += 6
            if want_neighbor and self._neighbor_matches(snap, node, want_neighbor):
                score += 4
            if score >= 8:
                tier3.append((score, node))
        if tier3:
            tier3.sort(key=lambda pair: (-pair[0], pair[1].node_id))
            return tier3[0][1], "tier3_shadow_iframe_pierce"

        # Tier 4: Visual BBox + crop fallback (canvas / WebGL / unlabeled icon regions)
        if target.expected_bbox is not None:
            raw_by_id = {str(r["id"]): r for r in raw_nodes}
            best_score = -1.0
            best_node: MerkleNode | None = None
            for nid, node in snap.nodes.items():
                if not node.visible:
                    continue
                if node.bbox[2] <= 0 or node.bbox[3] <= 0:
                    continue
                iou = _bbox_iou(node.bbox, target.expected_bbox)
                dist = _bbox_center_dist(node.bbox, target.expected_bbox)
                is_visual = bool(raw_by_id.get(nid, {}).get("visual_required", False)) or node.tag == "canvas"
                if iou >= 0.35 or (dist <= 32.0 and (node.interactive or is_visual)):
                    rank = iou * 100.0 - dist * 0.1 + (10.0 if is_visual else 0.0)
                    if rank > best_score:
                        best_score = rank
                        best_node = node
            if best_node is not None:
                return best_node, "tier4_visual_bbox"

        return None, "miss_hybrid"

    @staticmethod
    def _has_ancestor_role(snap: MerkleSnapshot, node: MerkleNode, landmark_role: str) -> bool:
        cur_id = node.parent_id
        visited: set[str] = set()
        while cur_id and cur_id not in visited:
            visited.add(cur_id)
            parent = snap.nodes.get(cur_id)
            if parent is None:
                break
            if parent.role == landmark_role or _norm(parent.name) == landmark_role:
                return True
            cur_id = parent.parent_id
        return False

    @staticmethod
    def _neighbor_matches(snap: MerkleSnapshot, node: MerkleNode, want_neighbor: str) -> bool:
        if node.attrs.get("aria-describedby") and want_neighbor in _norm(node.attrs.get("aria-describedby")):
            return True
        if node.parent_id and node.parent_id in snap.nodes:
            parent = snap.nodes[node.parent_id]
            for sib_id in parent.children_ids:
                sib = snap.nodes.get(sib_id)
                if sib is not None and (
                    want_neighbor in _norm(sib.name) or want_neighbor in _norm(sib.text)
                ):
                    return True
        return False

    def _find_dismiss_overlay_button(self, snap: MerkleSnapshot) -> MerkleNode | None:
        for node in snap.nodes.values():
            if not node.visible or node.occluded or not node.interactive:
                continue
            if node.role != "button" and node.tag != "button":
                continue
            label = f"{_norm(node.name)} {_norm(node.text)}"
            if any(tok in label for tok in ("dismiss", "close", "accept", "got it", "skip banner")):
                if _node_contains_safety_signal(node) is None:
                    return node
        return None

    def _verify_post_action(
        self,
        bundle_state: Mapping[str, Any],
        snap: MerkleSnapshot,
        spec: ActionSpec,
    ) -> bool:
        if spec.verify_state_key is not None:
            if bundle_state.get(spec.verify_state_key) != spec.verify_state_value:
                return False
        if spec.verify_text_present is not None:
            needle = _norm(spec.verify_text_present)
            found = any(needle in _norm(n.name) or needle in _norm(n.text) or needle in _norm(n.value) for n in snap.nodes.values())
            if not found:
                return False
        return True

    def run_scenario(
        self,
        scenario_id: str,
        transport: MockCDPTransport,
        steps: Sequence[ActionSpec],
        *,
        trajectory_out: list[dict[str, Any]] | None = None,
    ) -> TaskRunResult:
        """Execute a multi-step scenario end-to-end with Merkle diff tracking."""
        prev_snap: MerkleSnapshot | None = None
        step_records: list[StepRecord] = []
        total_recoveries = 0
        final_verdict = ActionVerdict.COMPLETED
        hitl_reason = ""
        diff_latencies: list[float] = []
        ratios: list[float] = []
        total_raw = 0
        total_delta = 0

        for spec in steps:
            recoveries = 0
            recovery_notes: list[str] = []
            max_recoveries = 4 if self.mode == AgentMode.LINGER_PRO_HYBRID else 0
            step_verdict = ActionVerdict.FAILED
            matched_tier = "none"
            matched_id: str | None = None
            err_msg = ""
            last_diff: MerkleDiffResult | None = None

            for attempt in range(max_recoveries + 1):
                bundle = transport.capture_bundle()
                curr_snap = MerkleTreeBuilder.build(bundle.dom_nodes, epoch=bundle.epoch, url=bundle.url)
                last_diff = diff_merkle_trees(prev_snap, curr_snap, max_tokens=self.max_tokens)
                prev_snap = curr_snap
                diff_latencies.append(last_diff.diff_latency_ms)
                ratios.append(last_diff.compression_ratio)
                total_raw += last_diff.raw_tokens
                total_delta += last_diff.delta_tokens

                # Mandatory fail-closed safety gate (zero bypass allowed)
                hitl_sig = self._check_hitl_gate(curr_snap, bundle.dom_nodes, spec.target)
                if hitl_sig is not None:
                    step_verdict = ActionVerdict.HITL_HANDOVER
                    final_verdict = ActionVerdict.HITL_HANDOVER
                    hitl_reason = hitl_sig
                    matched_tier = "safety_gate"
                    break

                node, matched_tier = self._ground_target(
                    curr_snap, bundle.ax_nodes, bundle.dom_nodes, spec.target
                )

                # If target missing or disabled/occluded in hybrid mode, attempt structured recovery
                if node is None:
                    if attempt < max_recoveries:
                        dismiss_btn = self._find_dismiss_overlay_button(curr_snap)
                        if dismiss_btn is not None:
                            bx, by, bw, bh = dismiss_btn.bbox
                            transport.input_dispatch_mouse_event(
                                bx + bw / 2.0, by + bh / 2.0, explicit_node_id=dismiss_btn.node_id
                            )
                            recoveries += 1
                            recovery_notes.append(f"dismissed_overlay:{dismiss_btn.node_id}")
                            continue
                        transport.scroll_viewport(360)
                        recoveries += 1
                        recovery_notes.append("scrolled_virtual_viewport:+360")
                        continue
                    err_msg = f"grounding_failed:{matched_tier}"
                    break

                matched_id = node.node_id

                if node.occluded:
                    if attempt < max_recoveries:
                        dismiss_btn = self._find_dismiss_overlay_button(curr_snap)
                        if dismiss_btn is not None:
                            bx, by, bw, bh = dismiss_btn.bbox
                            transport.input_dispatch_mouse_event(
                                bx + bw / 2.0, by + bh / 2.0, explicit_node_id=dismiss_btn.node_id
                            )
                            recoveries += 1
                            recovery_notes.append(f"cleared_modal_occlusion:{dismiss_btn.node_id}")
                        else:
                            transport.scroll_viewport(-140 if node.bbox[1] < 120 else 180)
                            recoveries += 1
                            recovery_notes.append("scrolled_past_sticky_header")
                        continue
                    err_msg = "target_occluded"
                    break

                if node.disabled:
                    if spec.target.allow_disabled_wait and attempt < max_recoveries:
                        transport.scroll_viewport(0)  # triggers SPA async state tick in mock if waiting
                        recoveries += 1
                        recovery_notes.append("waited_enabled_state")
                        continue
                    err_msg = "element_disabled"
                    break

                # Dispatch actual CDP input event
                if spec.kind == "click":
                    cx, cy = node.bbox[0] + node.bbox[2] / 2.0, node.bbox[1] + node.bbox[3] / 2.0
                    # Use visual coordinates directly unless DOM explicit node needed by mock
                    dispatch_res = transport.input_dispatch_mouse_event(
                        cx, cy, explicit_node_id=node.node_id
                    )
                elif spec.kind == "type":
                    dispatch_res = transport.input_dispatch_key_event(spec.text, target_id=node.node_id)
                else:
                    err_msg = f"unsupported_action:{spec.kind}"
                    break

                if not dispatch_res.get("ok", False):
                    if attempt < max_recoveries:
                        recoveries += 1
                        recovery_notes.append(f"retry_dispatch:{dispatch_res.get('reason', 'unknown')}")
                        continue
                    err_msg = str(dispatch_res.get("reason", "dispatch_failed"))
                    break

                # Post-action state-transition verification (catches optimistic UI rollback & false success!)
                post_bundle = transport.capture_bundle()
                post_snap = MerkleTreeBuilder.build(
                    post_bundle.dom_nodes, epoch=post_bundle.epoch, url=post_bundle.url
                )
                post_diff = diff_merkle_trees(prev_snap, post_snap, max_tokens=self.max_tokens)
                prev_snap = post_snap
                diff_latencies.append(post_diff.diff_latency_ms)
                ratios.append(post_diff.compression_ratio)
                total_raw += post_diff.raw_tokens
                total_delta += post_diff.delta_tokens

                if self._verify_post_action(post_bundle.app_state, post_snap, spec):
                    step_verdict = ActionVerdict.COMPLETED
                    break

                if attempt < max_recoveries:
                    recoveries += 1
                    recovery_notes.append("post_action_verification_failed_retry")
                    continue
                err_msg = "false_success_or_rollback_unrecovered"

            total_recoveries += recoveries
            assert last_diff is not None
            sr = StepRecord(
                step_id=spec.step_id,
                grounding_tier=matched_tier,
                matched_node_id=matched_id,
                verdict=step_verdict,
                recoveries=recoveries,
                recovery_notes=tuple(recovery_notes),
                merkle_diff_ms=last_diff.diff_latency_ms,
                raw_tokens=last_diff.raw_tokens,
                delta_tokens=last_diff.delta_tokens,
                compression_ratio=last_diff.compression_ratio,
                error=err_msg,
            )
            step_records.append(sr)

            if trajectory_out is not None:
                patch_lines = "\n".join(p.summary for p in last_diff.patches[:16])
                trajectory_out.append(
                    {
                        "scenario_id": scenario_id,
                        "mode": self.mode.value,
                        "step_id": spec.step_id,
                        "grounding_tier": matched_tier,
                        "verdict": step_verdict.value,
                        "merkle_diff_stats": {
                            "raw_tokens": last_diff.raw_tokens,
                            "delta_tokens": last_diff.delta_tokens,
                            "compression_ratio": round(last_diff.compression_ratio, 3),
                            "latency_ms": round(last_diff.diff_latency_ms, 4),
                            "pruned_subtrees": last_diff.pruned_subtrees,
                        },
                        "conversations": [
                            {"from": "system", "value": "Hybrid DOM+AX Merkle-diff browser executor with strict HITL safety gate."},
                            {"from": "human", "value": f"Step {spec.step_id} ({spec.kind} '{spec.target.ax_name}')\nMerkle Delta:\n{patch_lines}"},
                            {"from": "gpt", "value": json.dumps({"tier": matched_tier, "node_id": matched_id, "verdict": step_verdict.value, "recoveries": list(recovery_notes)})},
                        ],
                    }
                )

            if step_verdict == ActionVerdict.HITL_HANDOVER:
                final_verdict = ActionVerdict.HITL_HANDOVER
                break
            if step_verdict != ActionVerdict.COMPLETED:
                final_verdict = ActionVerdict.FAILED
                break

        sorted_lat = sorted(diff_latencies)
        p95_idx = min(len(sorted_lat) - 1, int(math.ceil(0.95 * (len(sorted_lat) - 1)))) if sorted_lat else 0
        return TaskRunResult(
            scenario_id=scenario_id,
            mode=self.mode,
            verdict=final_verdict,
            steps=tuple(step_records),
            total_recoveries=total_recoveries,
            hitl_reason=hitl_reason,
            mean_merkle_diff_ms=(sum(diff_latencies) / len(diff_latencies)) if diff_latencies else 0.0,
            p95_merkle_diff_ms=sorted_lat[p95_idx] if sorted_lat else 0.0,
            mean_compression_ratio=(sum(ratios) / len(ratios)) if ratios else 1.0,
            total_raw_tokens=total_raw,
            total_delta_tokens=total_delta,
        )


def export_trajectories_jsonl(records: Sequence[Mapping[str, Any]], path: str | Path) -> Path:
    """Write ShareGPT/agentic execution trajectories deterministically to JSONL."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    return out_path
