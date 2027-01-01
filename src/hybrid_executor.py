"""Pure-Python stdlib hybrid AX-tree + DOM/CDP execution & snapshot engine.

Designed for ModelScope AIHT2027 Track 5.2 (Simplex AI / Linger):
- Fuses DOM (including open Shadow DOM and nested iframes) with OS/Browser AX trees.
- Resolves targets deterministically via DOM selector -> AX role+name -> geometric BBox anchor.
- Produces sub-100ms incremental diff snapshots tuned for 24K-context small models.
- Enforces post-action assertions, idempotency, rollback recovery, and HITL safety pauses.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Protocol

INTERACTIVE_TAGS = frozenset(
    {
        "a",
        "button",
        "input",
        "select",
        "textarea",
        "option",
        "details",
        "summary",
        "canvas",
        "form",
    }
)
INTERACTIVE_ROLES = frozenset(
    {
        "button",
        "link",
        "textbox",
        "searchbox",
        "combobox",
        "checkbox",
        "radio",
        "switch",
        "menuitem",
        "tab",
        "slider",
        "spinbutton",
        "option",
        "dialog",
        "alertdialog",
        "canvas",
        "imgbutton",
    }
)
LANDMARK_ROLES = frozenset(
    {"dialog", "alertdialog", "main", "navigation", "form", "region", "table", "list"}
)
SENSITIVE_KEYWORDS = ("captcha", "verify_human", "otp", "two_factor", "password_confirm", "payment_pin")
DEFAULT_CASCADE: tuple[str, ...] = ("dom_selector", "ax_role_name", "bbox_anchor")


def normalize_text(value: str | None) -> str:
    """Collapse internal whitespace and lowercase text for deterministic matching."""
    if not value:
        return ""
    return " ".join(value.strip().lower().split())


def estimate_tokens(text: str) -> int:
    """Estimate LLM token count conservatively using standard ~4 chars/token heuristic."""
    if not text:
        return 0
    return math.ceil(len(text) / 4)


@dataclass(frozen=True)
class BBox:
    """Axis-aligned UI element bounding box in viewport logical pixels."""

    x: float
    y: float
    width: float
    height: float

    @classmethod
    def from_raw(cls, raw: Any) -> BBox:
        """Construct a BBox from a dict, list/tuple [x, y, w, h], or BBox instance."""
        if isinstance(raw, BBox):
            return raw
        if isinstance(raw, dict):
            return cls(
                x=float(raw.get("x", 0.0)),
                y=float(raw.get("y", 0.0)),
                width=float(raw.get("width", raw.get("w", 0.0))),
                height=float(raw.get("height", raw.get("h", 0.0))),
            )
        if isinstance(raw, (list, tuple)) and len(raw) == 4:
            return cls(float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
        return cls(0.0, 0.0, 0.0, 0.0)

    def is_valid(self) -> bool:
        """Return True if bounding box has positive area."""
        return self.width > 0.0 and self.height > 0.0

    def area(self) -> float:
        """Return non-negative area in square logical pixels."""
        if not self.is_valid():
            return 0.0
        return self.width * self.height

    def center(self) -> tuple[float, float]:
        """Return (cx, cy) midpoint of the bounding box."""
        return (self.x + self.width / 2.0, self.y + self.height / 2.0)

    def center_distance(self, other: BBox) -> float:
        """Return Euclidean distance between bounding box centers."""
        cx1, cy1 = self.center()
        cx2, cy2 = other.center()
        return math.hypot(cx1 - cx2, cy1 - cy2)

    def iou(self, other: BBox) -> float:
        """Compute intersection-over-union against another BBox."""
        if not self.is_valid() or not other.is_valid():
            return 0.0
        ix1 = max(self.x, other.x)
        iy1 = max(self.y, other.y)
        ix2 = min(self.x + self.width, other.x + other.width)
        iy2 = min(self.y + self.height, other.y + other.height)
        if ix2 <= ix1 or iy2 <= iy1:
            return 0.0
        inter = (ix2 - ix1) * (iy2 - iy1)
        union = self.area() + other.area() - inter
        return inter / union if union > 0.0 else 0.0

    def compact_list(self) -> list[int]:
        """Return rounded integer [x, y, width, height] for compact serialization."""
        return [round(self.x), round(self.y), round(self.width), round(self.height)]


@dataclass(frozen=True)
class CanonicalNode:
    """Normalized representation uniting DOM and Accessibility Tree properties."""

    node_id: str
    parent_id: str | None
    tag: str
    dom_id: str | None
    classes: tuple[str, ...]
    attributes: dict[str, str]
    css_selector: str
    shadow_host: str | None
    frame_id: str | None
    ax_role: str
    ax_name: str
    ax_description: str
    role_path: str
    bbox: BBox
    visible: bool
    disabled: bool
    interactive: bool
    sensitive: bool
    visual_required: bool
    in_active_modal: bool
    value: str
    text: str
    checked: bool | None
    content_hash: str


@dataclass
class SnapshotGraph:
    """Deterministic flattened snapshot graph with fast multi-index lookups."""

    epoch: int
    url: str
    title: str
    active_modal: str | None
    nodes: dict[str, CanonicalNode]
    order: tuple[str, ...]
    by_dom_id: dict[str, str] = field(default_factory=dict)
    by_css: dict[str, str] = field(default_factory=dict)
    by_role_path: dict[str, str] = field(default_factory=dict)
    by_role_name: dict[tuple[str, str], list[str]] = field(default_factory=dict)

    def build_indexes(self) -> None:
        """Populate secondary lookup indices after normalization."""
        self.by_dom_id.clear()
        self.by_css.clear()
        self.by_role_path.clear()
        self.by_role_name.clear()
        for nid in self.order:
            node = self.nodes[nid]
            if node.dom_id and node.dom_id not in self.by_dom_id:
                self.by_dom_id[node.dom_id] = nid
            if node.css_selector and node.css_selector not in self.by_css:
                self.by_css[node.css_selector] = nid
            if node.role_path and node.role_path not in self.by_role_path:
                self.by_role_path[node.role_path] = nid
            rkey = (node.ax_role.lower(), normalize_text(node.ax_name or node.text))
            if rkey[0] or rkey[1]:
                self.by_role_name.setdefault(rkey, []).append(nid)


def _compute_node_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _flatten_ax_nodes(ax_tree: dict[str, Any] | list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not ax_tree:
        return []
    out: list[dict[str, Any]] = []
    roots = ax_tree if isinstance(ax_tree, list) else [ax_tree]

    def walk(node: dict[str, Any], path_parts: list[str]) -> None:
        role = str(node.get("role", "")).strip()
        name = str(node.get("name", "")).strip()
        label = f"{role}[{name}]" if name else role
        cur_parts = [*path_parts, label] if label else path_parts
        entry = dict(node)
        entry["_role_path"] = "/".join(cur_parts)
        out.append(entry)
        for child in node.get("children", []) or []:
            walk(child, cur_parts)

    for root in roots:
        walk(root, [])
    return out


def _detect_sensitive(
    tag: str,
    dom_id: str | None,
    attrs: dict[str, str],
    ax_role: str,
    ax_name: str,
    text: str,
) -> bool:
    if attrs.get("data-sensitive", "").lower() in ("true", "1", "yes"):
        return True
    if attrs.get("type", "").lower() == "password" and "confirm" in normalize_text(ax_name + " " + text):
        return True
    blob = " ".join(
        [
            tag.lower(),
            (dom_id or "").lower(),
            ax_role.lower(),
            normalize_text(ax_name),
            normalize_text(text),
            " ".join(f"{k}={v}" for k, v in attrs.items()).lower(),
        ]
    )
    return any(kw in blob for kw in SENSITIVE_KEYWORDS)


class UnifiedSnapshotNormalizer:
    """Normalizes DOM trees (with Shadow DOM & iframes) and AX trees into one graph."""

    def normalize(
        self,
        dom_tree: dict[str, Any] | None,
        ax_tree: dict[str, Any] | list[dict[str, Any]] | None = None,
        *,
        epoch: int = 1,
        url: str = "",
        title: str = "",
        prune_non_semantic: bool = True,
    ) -> SnapshotGraph:
        """Fuse DOM and AX snapshots into a deterministic, pruned SnapshotGraph."""
        ax_entries = _flatten_ax_nodes(ax_tree)
        ax_by_id: dict[str, dict[str, Any]] = {}
        ax_by_dom_id: dict[str, dict[str, Any]] = {}
        ax_unmatched: list[dict[str, Any]] = []

        for ax in ax_entries:
            aid = ax.get("ax_id") or ax.get("id")
            did = ax.get("dom_node_id") or ax.get("dom_id")
            if aid:
                ax_by_id[str(aid)] = ax
            if did:
                ax_by_dom_id[str(did)] = ax
            ax_unmatched.append(ax)

        matched_ax_ids: set[int] = set()
        nodes: dict[str, CanonicalNode] = {}
        order: list[str] = []
        active_modal: list[str | None] = [None]
        counter = [0]

        def match_ax(dom_node: dict[str, Any], bbox: BBox) -> dict[str, Any] | None:
            aid = dom_node.get("ax_id")
            if aid and str(aid) in ax_by_id:
                ax = ax_by_id[str(aid)]
                matched_ax_ids.add(id(ax))
                return ax
            nid = dom_node.get("node_id") or dom_node.get("id")
            if nid and str(nid) in ax_by_dom_id:
                ax = ax_by_dom_id[str(nid)]
                matched_ax_ids.add(id(ax))
                return ax
            if not bbox.is_valid():
                return None
            best: dict[str, Any] | None = None
            best_iou = 0.70
            for ax in ax_unmatched:
                if id(ax) in matched_ax_ids:
                    continue
                ab = BBox.from_raw(ax.get("bbox"))
                score = bbox.iou(ab)
                if score >= best_iou:
                    best_iou = score
                    best = ax
            if best is not None:
                matched_ax_ids.add(id(best))
            return best

        def build_css_segment(tag: str, dom_id: str | None, classes: tuple[str, ...], nth: int) -> str:
            if dom_id:
                return f"{tag}#{dom_id}"
            if classes:
                cls_part = ".".join(classes[:2])
                return f"{tag}.{cls_part}:nth-of-type({nth})"
            return f"{tag}:nth-of-type({nth})"

        def walk_dom(
            dom_node: dict[str, Any],
            kept_parent_id: str | None,
            css_prefix: str,
            role_prefix: list[str],
            shadow_host: str | None,
            frame_id: str | None,
            inside_modal: bool,
            nth: int,
        ) -> None:
            tag = str(dom_node.get("tag", "div")).strip().lower()
            dom_id_raw = dom_node.get("id")
            dom_id = str(dom_id_raw).strip() if dom_id_raw else None
            raw_classes = dom_node.get("classes") or ()
            if isinstance(raw_classes, str):
                raw_classes = raw_classes.split()
            classes = tuple(dict.fromkeys(str(c).strip() for c in raw_classes if str(c).strip()))
            attrs_raw = dom_node.get("attributes") or {}
            attrs = {str(k): str(v) for k, v in sorted(attrs_raw.items()) if v is not None}

            bbox = BBox.from_raw(dom_node.get("bbox"))
            ax = match_ax(dom_node, bbox)
            ax_role = str(
                (ax or {}).get("role")
                or attrs.get("role")
                or dom_node.get("role")
                or _default_role_for_tag(tag, attrs)
            ).strip()
            ax_name = str(
                (ax or {}).get("name")
                or attrs.get("aria-label")
                or dom_node.get("aria_label")
                or dom_node.get("text")
                or attrs.get("placeholder")
                or ""
            ).strip()
            ax_desc = str((ax or {}).get("description") or attrs.get("title") or "").strip()

            visible = bool(dom_node.get("visible", True))
            disabled = bool(dom_node.get("disabled", False) or "disabled" in ((ax or {}).get("states") or []))
            text = str(dom_node.get("text") or "").strip()
            value = str(dom_node.get("value") if dom_node.get("value") is not None else (ax or {}).get("value", ""))
            checked = dom_node.get("checked")
            if checked is not None:
                checked = bool(checked)

            interactive = bool(
                dom_node.get("interactive")
                or tag in INTERACTIVE_TAGS
                or ax_role.lower() in INTERACTIVE_ROLES
                or attrs.get("tabindex") not in (None, "-1")
                or dom_node.get("onclick")
            )
            is_modal = ax_role.lower() in ("dialog", "alertdialog") and visible
            now_inside_modal = inside_modal or is_modal
            if is_modal:
                active_modal[0] = ax_name or dom_id or tag

            seg = build_css_segment(tag, dom_id, classes, nth)
            cur_css = f"{css_prefix} > {seg}" if css_prefix else seg
            role_label = f"{ax_role}[{ax_name}]" if ax_name else ax_role
            cur_role_parts = [*role_prefix, role_label] if role_label else role_prefix
            role_path = (ax or {}).get("_role_path") or "/".join(cur_role_parts)

            has_semantic_signal = bool(
                interactive or ax_role.lower() in LANDMARK_ROLES or dom_id or text or ax_name
            )
            keep = (not prune_non_semantic) or has_semantic_signal

            next_parent = kept_parent_id
            if keep:
                counter[0] += 1
                node_id = str(dom_node.get("node_id") or f"n{counter[0]}")
                visual_required = bool(
                    dom_node.get("visual_required")
                    or tag == "canvas"
                    or (interactive and not ax_name and not text and not attrs.get("aria-label"))
                )
                sensitive = _detect_sensitive(tag, dom_id, attrs, ax_role, ax_name, text)
                hash_payload = {
                    "tag": tag,
                    "dom_id": dom_id,
                    "classes": list(classes),
                    "attrs": attrs,
                    "ax_role": ax_role,
                    "ax_name": ax_name,
                    "bbox": bbox.compact_list(),
                    "visible": visible,
                    "disabled": disabled,
                    "value": value,
                    "text": text,
                    "checked": checked,
                    "in_active_modal": now_inside_modal,
                }
                cnode = CanonicalNode(
                    node_id=node_id,
                    parent_id=kept_parent_id,
                    tag=tag,
                    dom_id=dom_id,
                    classes=classes,
                    attributes=attrs,
                    css_selector=cur_css,
                    shadow_host=shadow_host,
                    frame_id=frame_id,
                    ax_role=ax_role,
                    ax_name=ax_name,
                    ax_description=ax_desc,
                    role_path=role_path,
                    bbox=bbox,
                    visible=visible,
                    disabled=disabled,
                    interactive=interactive,
                    sensitive=sensitive,
                    visual_required=visual_required,
                    in_active_modal=now_inside_modal,
                    value=value,
                    text=text,
                    checked=checked,
                    content_hash=_compute_node_hash(hash_payload),
                )
                nodes[node_id] = cnode
                order.append(node_id)
                next_parent = node_id

            tag_counts: dict[str, int] = {}
            for child in dom_node.get("children", []) or []:
                ctag = str(child.get("tag", "div")).strip().lower()
                tag_counts[ctag] = tag_counts.get(ctag, 0) + 1
                walk_dom(
                    child,
                    next_parent,
                    cur_css,
                    cur_role_parts,
                    shadow_host,
                    frame_id,
                    now_inside_modal,
                    tag_counts[ctag],
                )

            shadow_root = dom_node.get("shadow_root")
            if isinstance(shadow_root, dict):
                host_label = dom_id or seg
                shadow_children = shadow_root.get("children") or [shadow_root]
                s_counts: dict[str, int] = {}
                for schild in shadow_children:
                    stag = str(schild.get("tag", "div")).strip().lower()
                    s_counts[stag] = s_counts.get(stag, 0) + 1
                    walk_dom(
                        schild,
                        next_parent,
                        f"{cur_css} >>shadow>>",
                        cur_role_parts,
                        host_label,
                        frame_id,
                        now_inside_modal,
                        s_counts[stag],
                    )

            iframe_content = dom_node.get("iframe_content")
            if isinstance(iframe_content, dict):
                fid = str(dom_node.get("frame_id") or dom_id or f"frame_{counter[0]}")
                walk_dom(
                    iframe_content,
                    next_parent,
                    f"{cur_css} >>iframe({fid})>>",
                    cur_role_parts,
                    shadow_host,
                    fid,
                    now_inside_modal,
                    1,
                )

        if dom_tree:
            walk_dom(dom_tree, None, "", [], None, None, False, 1)

        # Include AX-only nodes (e.g., native macOS AX / UIA desktop controls without DOM backing)
        covered_role_paths = {n.role_path for n in nodes.values() if n.role_path}
        for ax in ax_unmatched:
            if id(ax) in matched_ax_ids:
                continue
            ax_role = str(ax.get("role", "")).strip()
            ax_name = str(ax.get("name", "")).strip()
            if not ax_role and not ax_name:
                continue
            rpath = str(ax.get("_role_path") or f"{ax_role}[{ax_name}]")
            if rpath in covered_role_paths:
                continue
            states = set(ax.get("states") or [])
            bbox = BBox.from_raw(ax.get("bbox"))
            visible = "hidden" not in states and "invisible" not in states
            disabled = "disabled" in states
            interactive = ax_role.lower() in INTERACTIVE_ROLES or bool(ax.get("interactive"))
            if prune_non_semantic and not interactive and (dom_tree is not None or (ax_role.lower() not in LANDMARK_ROLES and not ax_name)):
                continue
            counter[0] += 1
            nid = str(ax.get("ax_id") or ax.get("id") or f"ax_{counter[0]}")
            value = str(ax.get("value") or "")
            desc = str(ax.get("description") or "")
            sens = _detect_sensitive("ax", None, {}, ax_role, ax_name, desc)
            in_modal = "dialog" in rpath.lower() or active_modal[0] is None
            cnode = CanonicalNode(
                node_id=nid,
                parent_id=None,
                tag="ax",
                dom_id=None,
                classes=(),
                attributes={},
                css_selector="",
                shadow_host=None,
                frame_id=None,
                ax_role=ax_role,
                ax_name=ax_name,
                ax_description=desc,
                role_path=rpath,
                bbox=bbox,
                visible=visible,
                disabled=disabled,
                interactive=interactive,
                sensitive=sens,
                visual_required=bool(ax.get("visual_required", False)),
                in_active_modal=in_modal,
                value=value,
                text=ax_name,
                checked=None,
                content_hash=_compute_node_hash(
                    {
                        "ax_role": ax_role,
                        "ax_name": ax_name,
                        "bbox": bbox.compact_list(),
                        "visible": visible,
                        "disabled": disabled,
                        "value": value,
                    }
                ),
            )
            nodes[nid] = cnode
            order.append(nid)

        if active_modal[0] is None:
            # No active modal open: all visible nodes are unobstructed.
            for nid in order:
                cnode = nodes[nid]
                if not cnode.in_active_modal:
                    nodes[nid] = CanonicalNode(**{**cnode.__dict__, "in_active_modal": True})

        graph = SnapshotGraph(
            epoch=epoch,
            url=url,
            title=title,
            active_modal=active_modal[0],
            nodes=nodes,
            order=tuple(order),
        )
        graph.build_indexes()
        return graph


def _default_role_for_tag(tag: str, attrs: dict[str, str]) -> str:
    if tag == "button" or (tag == "input" and attrs.get("type") in ("submit", "button", "reset")):
        return "button"
    if tag == "a":
        return "link"
    if tag in ("input", "textarea"):
        t = attrs.get("type", "text").lower()
        if t == "checkbox":
            return "checkbox"
        if t == "radio":
            return "radio"
        return "textbox"
    if tag == "select":
        return "combobox"
    if tag == "canvas":
        return "canvas"
    return tag


@dataclass(frozen=True)
class HybridLocator:
    """Multi-modal deterministic target locator supporting DOM, AX, and BBox cascades."""

    css_selector: str = ""
    dom_id: str | None = None
    role: str = ""
    name: str = ""
    role_path: str = ""
    bbox: BBox | None = None
    text_hint: str = ""
    shadow_host: str | None = None
    frame_id: str | None = None
    max_bbox_drift_px: float = 120.0

    @classmethod
    def from_node(cls, node: CanonicalNode, *, max_bbox_drift_px: float = 120.0) -> HybridLocator:
        """Build a canonical multi-signal locator directly from a SnapshotGraph node."""
        return cls(
            css_selector=node.css_selector,
            dom_id=node.dom_id,
            role=node.ax_role,
            name=node.ax_name or node.text,
            role_path=node.role_path,
            bbox=node.bbox if node.bbox.is_valid() else None,
            text_hint=node.text or node.ax_description,
            shadow_host=node.shadow_host,
            frame_id=node.frame_id,
            max_bbox_drift_px=max_bbox_drift_px,
        )


@dataclass(frozen=True)
class LocatorResolution:
    """Resolution trace recording which cascade stage bound a target element."""

    node: CanonicalNode | None
    strategy_used: str | None
    confidence: float
    attempts: tuple[str, ...]
    needs_sparse_visual: bool
    elapsed_ms: float
    failure_reason: str = ""


class HybridLocatorEngine:
    """Resolves HybridLocator targets along DOM -> AX role+name -> geometric BBox cascade."""

    def resolve(
        self,
        graph: SnapshotGraph,
        locator: HybridLocator,
        allowed_strategies: tuple[str, ...] = DEFAULT_CASCADE,
    ) -> LocatorResolution:
        """Resolve locator against snapshot graph using configured fallback strategies."""
        t0 = time.perf_counter()
        attempts: list[str] = []

        def eligible(node: CanonicalNode | None, *, require_unobscured: bool = True) -> bool:
            if node is None or not node.visible:
                return False
            if require_unobscured and graph.active_modal and not node.in_active_modal:
                return False
            return True

        for strategy in allowed_strategies:
            attempts.append(strategy)
            if strategy == "dom_selector":
                node = self._resolve_dom(graph, locator, eligible)
                if node is not None:
                    return LocatorResolution(
                        node=node,
                        strategy_used="dom_selector",
                        confidence=1.0,
                        attempts=tuple(attempts),
                        needs_sparse_visual=node.visual_required,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    )
            elif strategy == "ax_role_name":
                node, conf = self._resolve_ax(graph, locator, eligible)
                if node is not None:
                    return LocatorResolution(
                        node=node,
                        strategy_used="ax_role_name",
                        confidence=conf,
                        attempts=tuple(attempts),
                        needs_sparse_visual=node.visual_required,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    )
            elif strategy == "bbox_anchor":
                node, conf = self._resolve_bbox(graph, locator, eligible)
                if node is not None:
                    return LocatorResolution(
                        node=node,
                        strategy_used="bbox_anchor",
                        confidence=conf,
                        attempts=tuple(attempts),
                        needs_sparse_visual=node.visual_required or conf < 0.75,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    )

        return LocatorResolution(
            node=None,
            strategy_used=None,
            confidence=0.0,
            attempts=tuple(attempts),
            needs_sparse_visual=locator.bbox is not None,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            failure_reason=f"No matching visible element across {attempts}",
        )

    def _resolve_dom(
        self,
        graph: SnapshotGraph,
        locator: HybridLocator,
        eligible: Callable[[CanonicalNode | None], bool],
    ) -> CanonicalNode | None:
        # Plain DOM selector fails cleanly when targeting Shadow DOM / cross-frame nodes unless CSS matches.
        if locator.dom_id and locator.dom_id in graph.by_dom_id:
            cand = graph.nodes[graph.by_dom_id[locator.dom_id]]
            if eligible(cand) and not cand.shadow_host:
                return cand
        if locator.css_selector and locator.css_selector in graph.by_css:
            cand = graph.nodes[graph.by_css[locator.css_selector]]
            if eligible(cand):
                return cand
        return None

    def _resolve_ax(
        self,
        graph: SnapshotGraph,
        locator: HybridLocator,
        eligible: Callable[[CanonicalNode | None], bool],
    ) -> tuple[CanonicalNode | None, float]:
        if locator.role_path and locator.role_path in graph.by_role_path:
            cand = graph.nodes[graph.by_role_path[locator.role_path]]
            if eligible(cand):
                return cand, 0.96

        norm_name = normalize_text(locator.name or locator.text_hint)
        role_lower = locator.role.strip().lower()
        if not norm_name:
            return None, 0.0

        exact_cands = [
            graph.nodes[nid]
            for nid in graph.by_role_name.get((role_lower, norm_name), [])
            if eligible(graph.nodes[nid])
        ]
        if exact_cands:
            return self._pick_nearest_to_bbox(exact_cands, locator.bbox), 0.92

        # Secondary AX fuzzy match by normalized text/description + compatible role or interactive widget
        fuzzy: list[CanonicalNode] = []
        if norm_name:
            for nid in graph.order:
                cand = graph.nodes[nid]
                if not eligible(cand):
                    continue
                if role_lower and cand.ax_role.lower() != role_lower:
                    continue
                cand_text = normalize_text(f"{cand.ax_name} {cand.text} {cand.ax_description}")
                if norm_name in cand_text or (cand_text and cand_text in norm_name):
                    fuzzy.append(cand)
        if fuzzy:
            return self._pick_nearest_to_bbox(fuzzy, locator.bbox), 0.82
        return None, 0.0

    def _resolve_bbox(
        self,
        graph: SnapshotGraph,
        locator: HybridLocator,
        eligible: Callable[[CanonicalNode | None], bool],
    ) -> tuple[CanonicalNode | None, float]:
        if locator.bbox is None or not locator.bbox.is_valid():
            return None, 0.0

        best_node: CanonicalNode | None = None
        best_score = -1.0
        for nid in graph.order:
            cand = graph.nodes[nid]
            if not eligible(cand) or not cand.bbox.is_valid():
                continue
            if not cand.interactive and not cand.visual_required:
                continue
            iou = locator.bbox.iou(cand.bbox)
            dist = locator.bbox.center_distance(cand.bbox)
            if iou < 0.10 and dist > locator.max_bbox_drift_px:
                continue
            role_bonus = 0.25 if locator.role and cand.ax_role.lower() == locator.role.lower() else 0.0
            dist_score = max(0.0, 1.0 - dist / max(locator.max_bbox_drift_px, 1.0))
            score = (0.55 * iou) + (0.45 * dist_score) + role_bonus
            if score > best_score:
                best_score = score
                best_node = cand

        if best_node is None:
            return None, 0.0
        confidence = min(0.90, max(0.45, best_score / 1.25))
        return best_node, round(confidence, 3)

    @staticmethod
    def _pick_nearest_to_bbox(cands: list[CanonicalNode], bbox: BBox | None) -> CanonicalNode:
        if bbox is None or not bbox.is_valid() or len(cands) == 1:
            return cands[0]
        return min(cands, key=lambda c: c.bbox.center_distance(bbox) if c.bbox.is_valid() else float("inf"))


@dataclass(frozen=True)
class DiffSnapshot:
    """Compact LLM-ready incremental diff payload between consecutive UI epochs."""

    epoch: int
    parent_epoch: int | None
    unchanged_count: int
    added: list[dict[str, Any]]
    updated: list[dict[str, Any]]
    removed: list[str]
    sparse_visual_regions: list[dict[str, Any]]
    compact_json: dict[str, Any]
    markdown: str
    token_estimate: int
    elapsed_ms: float


class IncrementalDiffSerializer:
    """Produces compact incremental AX+DOM diff views tuned for 24K small models."""

    def __init__(self, *, max_context_tokens: int = 24_000) -> None:
        self.max_context_tokens = max_context_tokens

    @staticmethod
    def assign_refs(graph: SnapshotGraph) -> dict[str, str]:
        """Assign deterministic compact element refs (e1, e2, ...) across ordered nodes."""
        return {nid: f"e{idx}" for idx, nid in enumerate(graph.order, start=1)}

    @staticmethod
    def _compact_record(ref: str, node: CanonicalNode) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "ref": ref,
            "id": node.node_id,
            "role": node.ax_role or node.tag,
        }
        label = node.ax_name or node.text
        if label:
            rec["name"] = label[:120]
        if node.bbox.is_valid():
            rec["bbox"] = node.bbox.compact_list()
        if node.value:
            rec["val"] = node.value[:80]
        if node.checked is not None:
            rec["checked"] = node.checked
        if node.disabled:
            rec["disabled"] = True
        if node.shadow_host:
            rec["shadow"] = node.shadow_host
        if node.frame_id:
            rec["frame"] = node.frame_id
        if node.visual_required:
            rec["visual_hint"] = True
        return rec

    @staticmethod
    def _format_line(rec: dict[str, Any], marker: str) -> str:
        parts = [f"[{rec['ref']}]", rec["role"]]
        if "name" in rec:
            parts.append(f'"{rec["name"]}"')
        if "val" in rec:
            parts.append(f'val="{rec["val"]}"')
        if "bbox" in rec:
            x, y, w, h = rec["bbox"]
            parts.append(f"@({x},{y},{w},{h})")
        if rec.get("disabled"):
            parts.append("(disabled)")
        if rec.get("visual_hint"):
            parts.append("[visual-crop]")
        if marker:
            parts.append(f"*{marker}*")
        return " ".join(parts)

    def serialize_diff(self, prev: SnapshotGraph | None, curr: SnapshotGraph) -> DiffSnapshot:
        """Serialize added, updated, and removed UI elements relative to prev epoch."""
        t0 = time.perf_counter()
        refs = self.assign_refs(curr)
        added: list[dict[str, Any]] = []
        updated: list[dict[str, Any]] = []
        removed: list[str] = []
        sparse_visual_regions: list[dict[str, Any]] = []
        unchanged_count = 0

        prev_nodes = prev.nodes if prev is not None else {}
        for nid in curr.order:
            node = curr.nodes[nid]
            if not node.visible:
                continue
            ref = refs[nid]
            if node.visual_required and node.bbox.is_valid():
                sparse_visual_regions.append(
                    {"ref": ref, "node_id": nid, "bbox": node.bbox.compact_list(), "tag": node.tag}
                )
            old = prev_nodes.get(nid)
            if old is None:
                added.append(self._compact_record(ref, node))
            elif old.content_hash != node.content_hash:
                updated.append(self._compact_record(ref, node))
            else:
                unchanged_count += 1

        if prev is not None:
            curr_ids = set(curr.nodes)
            removed = [nid for nid in prev.order if nid not in curr_ids]

        compact_json = {
            "epoch": curr.epoch,
            "parent": prev.epoch if prev else None,
            "url": curr.url,
            "modal": curr.active_modal,
            "unchanged": unchanged_count,
            "added": added,
            "updated": updated,
            "removed": removed,
            "visual_regions": sparse_visual_regions,
        }

        lines = [f"# Snapshot epoch={curr.epoch} url={curr.url} unchanged={unchanged_count}"]
        if curr.active_modal:
            lines.append(f"! active_modal: {curr.active_modal}")
        for rec in added:
            lines.append("+ " + self._format_line(rec, "new" if prev else ""))
        for rec in updated:
            lines.append("~ " + self._format_line(rec, "updated"))
        if removed:
            lines.append("- removed: " + ", ".join(removed[:25]))
        if sparse_visual_regions:
            lines.append(f"! sparse_visual_crops: {len(sparse_visual_regions)}")

        markdown = "\n".join(lines)
        tokens = estimate_tokens(markdown)
        return DiffSnapshot(
            epoch=curr.epoch,
            parent_epoch=prev.epoch if prev else None,
            unchanged_count=unchanged_count,
            added=added,
            updated=updated,
            removed=removed,
            sparse_visual_regions=sparse_visual_regions,
            compact_json=compact_json,
            markdown=markdown,
            token_estimate=tokens,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    @staticmethod
    def estimate_raw_dom_tokens(dom_tree: dict[str, Any] | None) -> int:
        """Compute baseline LLM token count for raw unpruned DOM JSON."""
        if not dom_tree:
            return 0
        raw_str = json.dumps(dom_tree, separators=(",", ":"), ensure_ascii=True)
        return estimate_tokens(raw_str)


class ActionStatus(str, Enum):
    """Lifecycle outcome of a hybrid UI action execution."""

    EXECUTED = "executed"
    IDEMPOTENT_SKIP = "idempotent_skip"
    ROLLED_BACK = "rolled_back"
    HANDOVER_REQUIRED = "handover_required"
    FAILED = "failed"


@dataclass(frozen=True)
class PostActionAssertion:
    """Declarative verification predicate evaluated immediately after action execution."""

    kind: str  # text_contains | value_equals | attribute_equals | state_changed | url_changed | modal_closed | element_absent
    expected: str = ""
    target_dom_id: str | None = None
    target_node_id: str | None = None
    attribute: str = ""


@dataclass(frozen=True)
class ActionRequest:
    """Idempotent execution command with hybrid locator and verification assertions."""

    action_id: str
    action_type: str  # click | type | select | scroll
    locator: HybridLocator
    payload: str = ""
    idempotency_key: str | None = None
    assertions: tuple[PostActionAssertion, ...] = ()
    max_retries: int = 2
    allowed_strategies: tuple[str, ...] = DEFAULT_CASCADE


@dataclass(frozen=True)
class ActionResult:
    """Full audit record for a hybrid action including verification and recovery trace."""

    action_id: str
    status: ActionStatus
    strategy_used: str | None
    attempts: int
    assertion_passed: bool
    rolled_back: bool
    handover_reason: str = ""
    failure_reason: str = ""
    elapsed_ms: float = 0.0


class ExecutionDriver(Protocol):
    """Protocol implemented by real CDP/AX bridges or deterministic state drivers."""

    def capture(self) -> SnapshotGraph:
        """Capture current UI SnapshotGraph."""

    def checkpoint(self) -> Any:
        """Capture restorable pre-action driver state."""

    def rollback(self, state: Any) -> None:
        """Restore driver state captured by checkpoint()."""

    def perform(self, action_type: str, node: CanonicalNode, payload: str, strategy: str) -> bool:
        """Execute a concrete UI action against resolved node."""


class SimulatedHybridDriver:
    """Deterministic in-memory UI/DOM+AX state driver for testing and benchmarking."""

    def __init__(
        self,
        dom_tree: dict[str, Any],
        ax_tree: dict[str, Any] | list[dict[str, Any]] | None = None,
        *,
        url: str = "https://app.local/workspace",
        title: str = "Linger Benchmark App",
        normalizer: UnifiedSnapshotNormalizer | None = None,
        on_action: Callable[[dict[str, Any], dict[str, Any] | None, str, CanonicalNode, str, str], bool] | None = None,
    ) -> None:
        self.dom_tree = copy.deepcopy(dom_tree)
        self.ax_tree = copy.deepcopy(ax_tree)
        self.url = url
        self.title = title
        self.epoch = 1
        self.normalizer = normalizer or UnifiedSnapshotNormalizer()
        self.on_action = on_action

    def capture(self) -> SnapshotGraph:
        return self.normalizer.normalize(
            self.dom_tree, self.ax_tree, epoch=self.epoch, url=self.url, title=self.title
        )

    def checkpoint(self) -> dict[str, Any]:
        return {
            "dom_tree": copy.deepcopy(self.dom_tree),
            "ax_tree": copy.deepcopy(self.ax_tree),
            "url": self.url,
            "title": self.title,
            "epoch": self.epoch,
        }

    def rollback(self, state: dict[str, Any]) -> None:
        self.dom_tree = copy.deepcopy(state["dom_tree"])
        self.ax_tree = copy.deepcopy(state["ax_tree"])
        self.url = state["url"]
        self.title = state["title"]
        self.epoch = state["epoch"] + 1

    def perform(self, action_type: str, node: CanonicalNode, payload: str, strategy: str) -> bool:
        self.epoch += 1
        if self.on_action is not None:
            return bool(self.on_action(self.dom_tree, self.ax_tree, action_type, node, payload, strategy))
        # Default mutation updates DOM value/text in-place if target matches node_id or dom id.
        return self._mutate_default(self.dom_tree, action_type, node, payload)

    def _mutate_default(
        self, dom_node: dict[str, Any], action_type: str, target: CanonicalNode, payload: str
    ) -> bool:
        nid = str(dom_node.get("node_id") or "")
        did = str(dom_node.get("id") or "")
        matched = (nid and nid == target.node_id) or (did and target.dom_id and did == target.dom_id)
        if matched:
            if action_type == "type":
                dom_node["value"] = payload
            elif action_type == "click":
                attrs = dom_node.setdefault("attributes", {})
                attrs["data-clicked"] = "true"
                if "checked" in dom_node:
                    dom_node["checked"] = not bool(dom_node["checked"])
            return True
        for child in dom_node.get("children", []) or []:
            if self._mutate_default(child, action_type, target, payload):
                return True
        if isinstance(dom_node.get("shadow_root"), dict):
            if self._mutate_default(dom_node["shadow_root"], action_type, target, payload):
                return True
        if isinstance(dom_node.get("iframe_content"), dict):
            if self._mutate_default(dom_node["iframe_content"], action_type, target, payload):
                return True
        return False


class IdempotentActionExecutor:
    """Executes verified actions with cascade fallback retries, rollback, and HITL safety."""

    def __init__(self, locator_engine: HybridLocatorEngine | None = None) -> None:
        self.locator_engine = locator_engine or HybridLocatorEngine()
        self._committed_keys: set[str] = set()

    def execute(self, driver: ExecutionDriver, request: ActionRequest) -> ActionResult:
        """Resolve, safety-check, execute, verify assertions, and rollback/retry on failure."""
        t0 = time.perf_counter()
        if request.idempotency_key and request.idempotency_key in self._committed_keys:
            return ActionResult(
                action_id=request.action_id,
                status=ActionStatus.IDEMPOTENT_SKIP,
                strategy_used=None,
                attempts=0,
                assertion_passed=True,
                rolled_back=False,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

        remaining_strategies = list(request.allowed_strategies)
        max_attempts = max(1, 1 + request.max_retries)
        attempts_made = 0
        last_failure = ""
        rolled_back = False

        while attempts_made < max_attempts and remaining_strategies:
            attempts_made += 1
            pre_graph = driver.capture()
            sensitive_dialog = next(
                (
                    n
                    for n in pre_graph.nodes.values()
                    if n.visible and n.sensitive and n.ax_role.lower() in ("dialog", "alertdialog")
                ),
                None,
            )
            if sensitive_dialog is not None:
                return ActionResult(
                    action_id=request.action_id,
                    status=ActionStatus.HANDOVER_REQUIRED,
                    strategy_used="safety_gate",
                    attempts=attempts_made,
                    assertion_passed=False,
                    rolled_back=False,
                    handover_reason=f"Sensitive modal boundary detected on {sensitive_dialog.ax_role} '{sensitive_dialog.ax_name or sensitive_dialog.text}'",
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )

            res = self.locator_engine.resolve(pre_graph, request.locator, tuple(remaining_strategies))
            if res.node is None or res.strategy_used is None:
                last_failure = res.failure_reason or "Element not found"
                break

            if res.node.disabled:
                last_failure = f"Target element {res.node.node_id} is disabled"
                break

            if res.node.sensitive:
                return ActionResult(
                    action_id=request.action_id,
                    status=ActionStatus.HANDOVER_REQUIRED,
                    strategy_used=res.strategy_used,
                    attempts=attempts_made,
                    assertion_passed=False,
                    rolled_back=False,
                    handover_reason=f"Sensitive or verification boundary detected on {res.node.ax_role} '{res.node.ax_name or res.node.text}'",
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )

            ckpt = driver.checkpoint()
            dispatched = driver.perform(request.action_type, res.node, request.payload, res.strategy_used)
            post_graph = driver.capture()
            ok, reason = self._verify_assertions(pre_graph, post_graph, request.assertions)

            if dispatched and ok:
                if request.idempotency_key:
                    self._committed_keys.add(request.idempotency_key)
                return ActionResult(
                    action_id=request.action_id,
                    status=ActionStatus.EXECUTED,
                    strategy_used=res.strategy_used,
                    attempts=attempts_made,
                    assertion_passed=True,
                    rolled_back=False,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )

            # Action failed verification ("false success"): rollback and cascade past failed strategy
            driver.rollback(ckpt)
            rolled_back = True
            last_failure = reason if not ok else "Driver rejected action dispatch"
            if res.strategy_used in remaining_strategies:
                remaining_strategies.remove(res.strategy_used)

        final_status = ActionStatus.ROLLED_BACK if rolled_back else ActionStatus.FAILED
        return ActionResult(
            action_id=request.action_id,
            status=final_status,
            strategy_used=None,
            attempts=attempts_made,
            assertion_passed=False,
            rolled_back=rolled_back,
            failure_reason=last_failure,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    @staticmethod
    def _verify_assertions(
        pre: SnapshotGraph,
        post: SnapshotGraph,
        assertions: tuple[PostActionAssertion, ...],
    ) -> tuple[bool, str]:
        if not assertions:
            return True, ""
        for assertion in assertions:
            kind = assertion.kind
            if kind == "url_changed":
                if post.url == pre.url or (assertion.expected and assertion.expected not in post.url):
                    return False, f"url_changed assertion failed: {post.url}"
            elif kind == "modal_closed":
                if post.active_modal is not None:
                    return False, f"modal_closed failed: {post.active_modal} still open"
            elif kind == "state_changed":
                if len(post.nodes) == len(pre.nodes) and all(
                    nid in pre.nodes and post.nodes[nid].content_hash == pre.nodes[nid].content_hash
                    for nid in post.order
                ):
                    return False, "state_changed failed: graph hashes identical"
            elif kind == "text_contains":
                needle = assertion.expected.lower()
                hay = " ".join(f"{n.text} {n.ax_name} {n.value}" for n in post.nodes.values()).lower()
                if needle not in hay:
                    return False, f"text_contains '{assertion.expected}' not found"
            elif kind == "value_equals":
                node = _find_assertion_node(post, assertion)
                if node is None or node.value != assertion.expected:
                    return False, f"value_equals mismatch for {assertion.target_dom_id or assertion.target_node_id}"
            elif kind == "attribute_equals":
                node = _find_assertion_node(post, assertion)
                if node is None or node.attributes.get(assertion.attribute) != assertion.expected:
                    return False, f"attribute_equals mismatch for {assertion.target_dom_id or assertion.target_node_id}.{assertion.attribute}"
            elif kind == "element_absent":
                if assertion.target_dom_id and assertion.target_dom_id in post.by_dom_id:
                    return False, f"element_absent failed: {assertion.target_dom_id} present"
                if assertion.target_node_id and assertion.target_node_id in post.nodes:
                    return False, f"element_absent failed: {assertion.target_node_id} present"
            else:
                return False, f"unknown assertion kind: {kind!r}"
        return True, ""


def _find_assertion_node(post: SnapshotGraph, assertion: PostActionAssertion) -> CanonicalNode | None:
    if assertion.target_node_id and assertion.target_node_id in post.nodes:
        return post.nodes[assertion.target_node_id]
    if assertion.target_dom_id and assertion.target_dom_id in post.by_dom_id:
        return post.nodes[post.by_dom_id[assertion.target_dom_id]]
    return None
