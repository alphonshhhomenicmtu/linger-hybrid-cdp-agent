"""Structural Merkle-hash tree over normalized DOM+AX nodes with O(changed-subtree) diffing.

Strips volatile runtime noise (e.g. data-v-*, CSS-in-JS hashes, nonces, UUIDs,
animation timestamps) and emits token-budget-clipped structural patches prioritizing
interactive landmarks and focused controls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import math
import re
import time
from typing import Any, Mapping, Sequence


VOLATILE_ATTR_KEYS = frozenset(
    {
        "nonce",
        "data-nonce",
        "data-reactid",
        "data-timestamp",
        "data-render-ts",
        "data-anim-frame",
        "data-hydration-id",
    }
)
VOLATILE_ATTR_PREFIXES = ("data-v-", "data-css-", "data-emotion-", "data-chakra-")
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
)
_RAND_ID_RE = re.compile(r"^(?:id|el|node|btn|row|item)[_-][0-9a-f]{4,}$", re.IGNORECASE)
_INTERACTIVE_TAGS = frozenset({"a", "button", "input", "select", "textarea", "option", "canvas"})
_INTERACTIVE_ROLES = frozenset(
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
        "option",
        "dialog",
        "alertdialog",
        "canvas",
        "imgbutton",
    }
)
_LANDMARK_ROLES = frozenset({"dialog", "alertdialog", "main", "navigation", "form", "region", "list", "table"})


class DeltaOp(str, Enum):
    """Canonical incremental patch operations emitted by Merkle tree diffing."""

    ADD = "ADD"
    REMOVE = "REMOVE"
    ATTR_CHANGE = "ATTR_CHANGE"
    TEXT_CHANGE = "TEXT_CHANGE"
    OCCLUSION_CHANGE = "OCCLUSION_CHANGE"


def _collapse_ws(val: str | None) -> str:
    if not val:
        return ""
    return " ".join(str(val).strip().split())


def _is_volatile_class(cls_name: str) -> bool:
    low = cls_name.lower()
    return low.startswith(("css-", "sc-", "v-enter-", "v-leave-")) or bool(_UUID_RE.search(low))


def normalize_attributes(raw_attrs: Mapping[str, Any] | None) -> dict[str, str]:
    """Strip ephemeral runtime attributes, nonces, and random scoped hashes."""
    if not raw_attrs:
        return {}
    cleaned: dict[str, str] = {}
    for k in sorted(raw_attrs.keys()):
        ks = str(k).strip().lower()
        if ks in VOLATILE_ATTR_KEYS or ks.startswith(VOLATILE_ATTR_PREFIXES):
            continue
        vs = _collapse_ws(str(raw_attrs[k]))
        if ks == "id" and _RAND_ID_RE.match(vs):
            continue
        if ks == "class":
            kept = [c for c in vs.split(" ") if c and not _is_volatile_class(c)]
            if not kept:
                continue
            vs = " ".join(sorted(kept))
        elif _UUID_RE.search(vs):
            vs = _UUID_RE.sub("<uuid>", vs)
        cleaned[ks] = vs
    return cleaned


def _stable_digest(parts: Sequence[str]) -> str:
    h = hashlib.blake2b(digest_size=16)
    for part in parts:
        b = part.encode("utf-8")
        h.update(len(b).to_bytes(4, "little"))
        h.update(b)
    return h.hexdigest()


@dataclass(frozen=True)
class MerkleNode:
    """Normalized structural DOM+AX tree node with hierarchical Merkle hash."""

    node_id: str
    parent_id: str | None
    tag: str
    role: str
    name: str
    text: str
    value: str
    attrs: dict[str, str]
    bbox: tuple[int, int, int, int]
    visible: bool
    disabled: bool
    occluded: bool
    focused: bool
    interactive: bool
    landmark: bool
    shadow_host: str | None
    frame_id: str | None
    children_ids: tuple[str, ...]
    content_hash: str
    subtree_hash: str
    subtree_size: int
    raw_repr_chars: int


@dataclass(frozen=True)
class MerkleSnapshot:
    """Complete Merkle-hashed snapshot graph for O(changed-subtree) comparison."""

    epoch: int
    url: str
    root_id: str
    nodes: dict[str, MerkleNode]
    raw_prompt_tokens: int


@dataclass(frozen=True)
class DeltaPatch:
    """Single compact structural delta entry emitted for LLM/agent consumption."""

    op: DeltaOp
    node_id: str
    parent_id: str | None
    tag: str
    role: str
    name: str
    priority: int
    summary: str
    estimated_tokens: int


@dataclass(frozen=True)
class MerkleDiffResult:
    """Output of incremental Merkle diff including latency and token budget stats."""

    prev_epoch: int
    curr_epoch: int
    patches: tuple[DeltaPatch, ...]
    omitted_low_priority: int
    pruned_subtrees: int
    visited_nodes: int
    raw_tokens: int
    delta_tokens: int
    compression_ratio: float
    diff_latency_ms: float


class MerkleTreeBuilder:
    """Builds canonical MerkleSnapshots from raw DOM+AX node lists."""

    @staticmethod
    def build(
        raw_nodes: Sequence[Mapping[str, Any]],
        *,
        epoch: int = 0,
        url: str = "about:blank",
    ) -> MerkleSnapshot:
        if not raw_nodes:
            raise ValueError("raw_nodes must contain at least a root node")

        by_id: dict[str, Mapping[str, Any]] = {}
        children_map: dict[str, list[str]] = {}
        root_candidates: list[str] = []

        for raw in raw_nodes:
            nid = str(raw["id"])
            by_id[nid] = raw
            children_map.setdefault(nid, [])

        for raw in raw_nodes:
            nid = str(raw["id"])
            pid = raw.get("parent_id")
            if pid is None or str(pid) not in by_id:
                root_candidates.append(nid)
            else:
                children_map[str(pid)].append(nid)

        root_id = root_candidates[0] if root_candidates else str(raw_nodes[0]["id"])
        built: dict[str, MerkleNode] = {}
        visiting: set[str] = set()
        total_raw_chars = 0

        def _safe_coord(val: Any) -> int:
            try:
                f = float(val)
            except (TypeError, ValueError):
                return 0
            return round(f) if math.isfinite(f) else 0

        def _parse_bbox(raw_bbox: Any) -> tuple[int, int, int, int]:
            if isinstance(raw_bbox, Mapping):
                return (
                    _safe_coord(raw_bbox.get("x", 0.0)),
                    _safe_coord(raw_bbox.get("y", 0.0)),
                    _safe_coord(raw_bbox.get("width", raw_bbox.get("w", 0.0))),
                    _safe_coord(raw_bbox.get("height", raw_bbox.get("h", 0.0))),
                )
            if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
                return (
                    _safe_coord(raw_bbox[0]),
                    _safe_coord(raw_bbox[1]),
                    _safe_coord(raw_bbox[2]),
                    _safe_coord(raw_bbox[3]),
                )
            return (0, 0, 0, 0)

        def dfs_build(nid: str) -> MerkleNode:
            nonlocal total_raw_chars
            if nid in built:
                return built[nid]
            visiting.add(nid)
            raw = by_id[nid]
            # Break parent-child cycles cleanly so malformed DOM snapshots never hit RecursionError
            c_ids = tuple(cid for cid in children_map.get(nid, ()) if cid not in visiting)
            child_nodes = [dfs_build(cid) for cid in c_ids]

            tag = str(raw.get("tag", "div")).strip().lower()
            role = str(raw.get("role", tag)).strip().lower()
            name = _collapse_ws(raw.get("name", ""))
            text = _collapse_ws(raw.get("text", ""))
            value = _collapse_ws(raw.get("value", ""))
            attrs = normalize_attributes(raw.get("attrs"))
            bbox = _parse_bbox(raw.get("bbox", (0, 0, 0, 0)))

            visible = bool(raw.get("visible", True))
            disabled = bool(raw.get("disabled", False))
            occluded = bool(raw.get("occluded", False))
            focused = bool(raw.get("focused", False))
            shadow_host = str(raw["shadow_host"]) if raw.get("shadow_host") else None
            frame_id = str(raw["frame_id"]) if raw.get("frame_id") else None
            interactive = bool(raw.get("interactive", tag in _INTERACTIVE_TAGS or role in _INTERACTIVE_ROLES))
            landmark = bool(raw.get("landmark", role in _LANDMARK_ROLES))

            attrs_repr = "|".join(f"{k}={v}" for k, v in attrs.items())
            content_hash = _stable_digest(
                [
                    tag,
                    role,
                    name,
                    text,
                    value,
                    attrs_repr,
                    f"{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}",
                    f"v={int(visible)},d={int(disabled)},o={int(occluded)},f={int(focused)}",
                    f"sh={shadow_host or ''},fr={frame_id or ''}",
                ]
            )
            subtree_hash = _stable_digest([content_hash] + [ch.subtree_hash for ch in child_nodes])
            subtree_size = 1 + sum(ch.subtree_size for ch in child_nodes)

            # Conservative character footprint of naive serialized DOM+AX entry for token ratio comparison
            raw_chars = (
                42
                + len(nid)
                + len(tag)
                + len(role)
                + len(name)
                + len(text)
                + len(value)
                + sum(len(str(k)) + len(str(v)) + 4 for k, v in (raw.get("attrs") or {}).items())
            )
            total_raw_chars += raw_chars

            node = MerkleNode(
                node_id=nid,
                parent_id=str(raw["parent_id"]) if raw.get("parent_id") is not None else None,
                tag=tag,
                role=role,
                name=name,
                text=text,
                value=value,
                attrs=attrs,
                bbox=bbox,  # type: ignore[arg-type]
                visible=visible,
                disabled=disabled,
                occluded=occluded,
                focused=focused,
                interactive=interactive,
                landmark=landmark,
                shadow_host=shadow_host,
                frame_id=frame_id,
                children_ids=c_ids,
                content_hash=content_hash,
                subtree_hash=subtree_hash,
                subtree_size=subtree_size,
                raw_repr_chars=raw_chars,
            )
            built[nid] = node
            visiting.discard(nid)
            return node

        dfs_build(root_id)
        # Ensure disconnected components (such as portal modals or extra roots) are also indexed
        for nid in by_id:
            if nid not in built:
                dfs_build(nid)

        raw_tokens = max(1, math.ceil(total_raw_chars / 4))
        return MerkleSnapshot(
            epoch=epoch,
            url=url,
            root_id=root_id,
            nodes=built,
            raw_prompt_tokens=raw_tokens,
        )


def _node_priority(node: MerkleNode) -> int:
    score = 1
    if node.visible:
        score += 2
    if node.landmark:
        score += 4
    if node.interactive:
        score += 6
    if node.focused:
        score += 10
    if node.occluded:
        score += 3
    return score


def _est_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


def _format_node_brief(node: MerkleNode) -> str:
    label = node.name or node.text or node.value or node.attrs.get("aria-label", "")
    flags = []
    if node.occluded:
        flags.append("occluded")
    if node.disabled:
        flags.append("disabled")
    if not node.visible:
        flags.append("hidden")
    if node.shadow_host:
        flags.append(f"shadow:{node.shadow_host}")
    if node.frame_id:
        flags.append(f"frame:{node.frame_id}")
    flag_str = f" [{' '.join(flags)}]" if flags else ""
    return f"{node.role}/{node.tag} '{label[:48]}'{flag_str} @{list(node.bbox)}"


def diff_merkle_trees(
    prev: MerkleSnapshot | None,
    curr: MerkleSnapshot,
    *,
    max_tokens: int = 1024,
) -> MerkleDiffResult:
    """Compute O(changed-subtree) diff between two MerkleSnapshots within max_tokens."""
    if max_tokens <= 0:
        raise ValueError("max_tokens must be > 0")
    t0 = time.perf_counter()

    if prev is None:
        raw_patches: list[DeltaPatch] = []
        for node in curr.nodes.values():
            if node.interactive or node.landmark or node.focused or node.node_id == curr.root_id:
                summary = f"+ {node.node_id}: {_format_node_brief(node)}"
                raw_patches.append(
                    DeltaPatch(
                        op=DeltaOp.ADD,
                        node_id=node.node_id,
                        parent_id=node.parent_id,
                        tag=node.tag,
                        role=node.role,
                        name=node.name,
                        priority=_node_priority(node),
                        summary=summary,
                        estimated_tokens=_est_tokens(summary),
                    )
                )
        raw_patches.sort(key=lambda p: (-p.priority, p.node_id))
        kept, used_tok, omitted = _clip_patches_to_budget(raw_patches, max_tokens)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        return MerkleDiffResult(
            prev_epoch=-1,
            curr_epoch=curr.epoch,
            patches=tuple(kept),
            omitted_low_priority=omitted,
            pruned_subtrees=0,
            visited_nodes=len(curr.nodes),
            raw_tokens=curr.raw_prompt_tokens,
            delta_tokens=max(1, used_tok),
            compression_ratio=float(curr.raw_prompt_tokens) / float(max(1, used_tok)),
            diff_latency_ms=dt_ms,
        )

    patches: list[DeltaPatch] = []
    pruned_subtrees = 0
    visited_nodes = 0

    def walk_pair(p_node: MerkleNode, c_node: MerkleNode) -> None:
        nonlocal pruned_subtrees, visited_nodes
        visited_nodes += 1

        if p_node.subtree_hash == c_node.subtree_hash:
            pruned_subtrees += 1
            return

        if p_node.content_hash != c_node.content_hash:
            if p_node.occluded != c_node.occluded or p_node.visible != c_node.visible:
                op = DeltaOp.OCCLUSION_CHANGE
                reason = f"visible={c_node.visible}, occluded={c_node.occluded}"
            elif p_node.text != c_node.text or p_node.value != c_node.value:
                op = DeltaOp.TEXT_CHANGE
                reason = f"text='{c_node.text[:32]}' val='{c_node.value[:24]}'"
            else:
                op = DeltaOp.ATTR_CHANGE
                reason = f"attrs={len(c_node.attrs)} bbox={list(c_node.bbox)}"
            summary = f"~ {c_node.node_id} ({op.value}): {_format_node_brief(c_node)} | {reason}"
            patches.append(
                DeltaPatch(
                    op=op,
                    node_id=c_node.node_id,
                    parent_id=c_node.parent_id,
                    tag=c_node.tag,
                    role=c_node.role,
                    name=c_node.name,
                    priority=_node_priority(c_node) + (4 if op == DeltaOp.OCCLUSION_CHANGE else 2),
                    summary=summary,
                    estimated_tokens=_est_tokens(summary),
                )
            )

        p_children = set(p_node.children_ids)
        c_children = set(c_node.children_ids)

        for cid in c_node.children_ids:
            c_child = curr.nodes[cid]
            if cid in p_children and cid in prev.nodes:
                walk_pair(prev.nodes[cid], c_child)
            else:
                # Newly inserted subtree: emit interactive / landmark / changed nodes
                _emit_subtree_adds(c_child, patches)

        for cid in p_node.children_ids:
            if cid not in c_children and cid in prev.nodes:
                p_child = prev.nodes[cid]
                summary = f"- {p_child.node_id}: {_format_node_brief(p_child)}"
                patches.append(
                    DeltaPatch(
                        op=DeltaOp.REMOVE,
                        node_id=p_child.node_id,
                        parent_id=p_child.parent_id,
                        tag=p_child.tag,
                        role=p_child.role,
                        name=p_child.name,
                        priority=_node_priority(p_child),
                        summary=summary,
                        estimated_tokens=_est_tokens(summary),
                    )
                )

    def _emit_subtree_adds(node: MerkleNode, out: list[DeltaPatch]) -> None:
        nonlocal visited_nodes
        visited_nodes += 1
        if node.interactive or node.landmark or node.focused or node.text or not node.children_ids:
            summary = f"+ {node.node_id}: {_format_node_brief(node)}"
            out.append(
                DeltaPatch(
                    op=DeltaOp.ADD,
                    node_id=node.node_id,
                    parent_id=node.parent_id,
                    tag=node.tag,
                    role=node.role,
                    name=node.name,
                    priority=_node_priority(node) + 1,
                    summary=summary,
                    estimated_tokens=_est_tokens(summary),
                )
            )
        for cid in node.children_ids:
            _emit_subtree_adds(curr.nodes[cid], out)

    def _top_level_roots(snap: MerkleSnapshot) -> list[str]:
        roots = [
            nid
            for nid, node in snap.nodes.items()
            if node.parent_id is None or node.parent_id not in snap.nodes
        ]
        if snap.root_id in snap.nodes and snap.root_id not in roots:
            roots.insert(0, snap.root_id)
        return roots

    prev_roots = _top_level_roots(prev)
    curr_roots = _top_level_roots(curr)
    prev_root_set = set(prev_roots)
    curr_root_set = set(curr_roots)

    for rid in curr_roots:
        if rid in prev_root_set:
            walk_pair(prev.nodes[rid], curr.nodes[rid])
        else:
            _emit_subtree_adds(curr.nodes[rid], patches)

    for rid in prev_roots:
        if rid not in curr_root_set:
            p_root = prev.nodes[rid]
            summary = f"- {p_root.node_id}: {_format_node_brief(p_root)}"
            patches.append(
                DeltaPatch(
                    op=DeltaOp.REMOVE,
                    node_id=p_root.node_id,
                    parent_id=p_root.parent_id,
                    tag=p_root.tag,
                    role=p_root.role,
                    name=p_root.name,
                    priority=_node_priority(p_root),
                    summary=summary,
                    estimated_tokens=_est_tokens(summary),
                )
            )

    patches.sort(key=lambda p: (-p.priority, p.node_id))
    kept, used_tok, omitted = _clip_patches_to_budget(patches, max_tokens)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    delta_tok = max(1, used_tok)
    return MerkleDiffResult(
        prev_epoch=prev.epoch,
        curr_epoch=curr.epoch,
        patches=tuple(kept),
        omitted_low_priority=omitted,
        pruned_subtrees=pruned_subtrees,
        visited_nodes=visited_nodes,
        raw_tokens=curr.raw_prompt_tokens,
        delta_tokens=delta_tok,
        compression_ratio=float(curr.raw_prompt_tokens) / float(delta_tok),
        diff_latency_ms=dt_ms,
    )


def _clip_patches_to_budget(
    patches: Sequence[DeltaPatch], max_tokens: int
) -> tuple[list[DeltaPatch], int, int]:
    kept: list[DeltaPatch] = []
    used = 0
    for patch in patches:
        if used + patch.estimated_tokens <= max_tokens:
            kept.append(patch)
            used += patch.estimated_tokens
    omitted = len(patches) - len(kept)
    return kept, used, omitted
