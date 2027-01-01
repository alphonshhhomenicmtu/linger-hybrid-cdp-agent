# ModelScope MS-455 AIHT2027 — Track 5.2 Official Spec (`Simplex AI / Linger`)

> **Source**: Read-only extraction from `https://modelscope.cn/active/AIHT2027` (`topic-5.2`) and sister ModelScope API metadata (`Race Id = 455`) on `2026-12-13`.  
> **Scope**: Strictly local engineering MVP & benchmark suite (`0` external registrations, `0` online submissions, `0` git pushes).

---

## 1. Track Metadata (`课题 5.2`)

- **Direction**: Direction 5 · Personal Agent (`方向五 · Personal Agent`)
- **Title**: `课题 5.2 · 高速高精度桌面与浏览器混合执行引擎（Computer / Browser Use）`
- **Problem Sponsor**: **Simplex AI** (open-source personal agent project **Linger**, `github.com/simplexai-labs/linger`)
- **Mentors**:
  - **张博**: Simplex AI founder, former DeepSeek algorithm scientist, former MSRA Principal Researcher
  - **宾俊文**: Former Tencent Senior Frontend Engineer, Linger Core Builder (Desktop & Browser Automation Architecture)
- **Competition Context (`AIHT2027`, MS-455)**:
  - Active registrants: `24` total across all `25` tracks (`1–3` members; solo allowed).
  - Rewards: Track Best Team cash awards + Grand Finale prizes + **ZhenFund RMB 50,000 Token Grant** & partner 1v1 fast-track; domestic RMB eligible (`0%` overseas KYC).
  - License requirement: Open-source dual hosting on **GitHub + ModelScope** (`Apache-2.0` code, `CC BY 4.0` docs/benchmarks).

---

## 2. Core Problem Statement & Technical Bottlenecks

The official problem statement highlights three critical failures in current GUI/Browser agents:

1. **Pure-Vision Loops Are Slow and Token-Expensive**:
   - Full-screen screenshots every step inflate prompt context rapidly, exceed small-model (`24K` context) capacity, increase inference latency, and suffer VLM grounding inaccuracies.
2. **Pure-Structured Automation Has Blind Spots & Silent Write Failures**:
   - Relying solely on OS Accessibility Trees (`macOS AX` / `Windows UIA`) or raw browser DOM breaks on dynamically generated IDs, Shadow DOM / custom widgets, `<canvas>` controls, dynamic modals, and cross-frame overlays—frequently causing silent "false success" writes.
3. **Safety, Focus Isolation & Human Handover (`人工接管`)**:
   - Engines must obey least-privilege CDP / window focus isolation, verify every critical write action post-execution, and cleanly pause for human takeover (`HANDOVER_REQUIRED`) on CAPTCHAs or sensitive authentication/payment boundaries rather than looping or attempting unauthorized bypasses.

---

## 3. Official Quantitative & Deliverable Rubric Mapping

| Official Requirement (`AIHT2027` Track 5.2) | MVP Architecture Module (`src/hybrid_executor.py`) | Verification Artifact |
|---|---|---|
| **Compact Structured View (`24K` Context Budget)** | `UnifiedSnapshotNormalizer` + `IncrementalDiffSerializer`: fuses DOM + AX nodes, strips wrapper bloat, serializes compact refs (`[e1] ...`) and `<100ms` incremental diffs + raw-DOM token ratio | `benchmarks/run_hybrid_benchmark.py` & latency/compression unit tests |
| **Deterministic Locator + Sparse Visual Fallback** | `HybridLocatorEngine`: strict cascade (`DOM CSS/ID selector -> AX role+name/path -> geometric BBox anchor`), annotating sparse visual crop regions when structural labels are missing | 10-scenario UI mutation benchmark (dynamic IDs, Shadow DOM, ARIA modal, bbox drift, canvas) |
| **No "False Success" Critical Writes + Recovery** | `IdempotentActionExecutor`: idempotency-key dedup, pre-action state checkpoint, `PostActionAssertion` validation, retry cascade, automatic rollback on assertion failure | `tests/test_hybrid_executor.py` |
| **Safety / Human Handover (`>=90%` Pass Target)** | Explicit sensitivity/verification boundary detection returning `ActionStatus.HANDOVER_REQUIRED` without attempting bypass | Scenario 10 (`HITL handover`) + safety unit tests |
