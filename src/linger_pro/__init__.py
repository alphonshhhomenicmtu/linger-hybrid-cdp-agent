"""Pro-grade Hybrid DOM + AX + Visual BBox Merkle-Diff & Live-CDP Self-Healing Browser Agent."""

from src.linger_pro.cdp_bridge import (
    CDPCaptureBundle,
    CDPTransport,
    LiveCDPTransport,
    MockCDPTransport,
    ScenarioWebApp,
)
from src.linger_pro.merkle_dom_diff import (
    DeltaOp,
    DeltaPatch,
    MerkleDiffResult,
    MerkleNode,
    MerkleSnapshot,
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
    TaskRunResult,
    export_trajectories_jsonl,
)

__all__ = [
    "ActionSpec",
    "ActionVerdict",
    "AgentMode",
    "CDPCaptureBundle",
    "CDPTransport",
    "DeltaOp",
    "DeltaPatch",
    "GroundingTarget",
    "LiveCDPTransport",
    "MerkleDiffResult",
    "MerkleNode",
    "MerkleSnapshot",
    "MerkleTreeBuilder",
    "MockCDPTransport",
    "ScenarioWebApp",
    "SelfHealingAgent",
    "TaskRunResult",
    "diff_merkle_trees",
    "export_trajectories_jsonl",
    "normalize_attributes",
]
