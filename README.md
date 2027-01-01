---
license: apache-2.0
language:
  - en
  - zh
tags:
  - aiht2027
  - modelscope
  - simplex-ai
  - browser-agent
  - cdp
  - websocket
  - merkle-diff
  - hitl-safety
frameworks:
  - Python
---

[![Open in ModelScope](https://img.shields.io/badge/Open_in-ModelScope-624AFF)](https://modelscope.cn/models/JoeyLee2026/linger-hybrid-cdp-agent)
[![GitHub Repository](https://img.shields.io/badge/GitHub-linger--hybrid--cdp--agent-181717?logo=github)](https://github.com/alphonshhhomenicmtu/linger-hybrid-cdp-agent)
[![CI](https://github.com/alphonshhhomenicmtu/linger-hybrid-cdp-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/alphonshhhomenicmtu/linger-hybrid-cdp-agent/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)

> **Dual Open-Source Mirror (AIHT2027 Track 5.2)**:
> - GitHub: `https://github.com/alphonshhhomenicmtu/linger-hybrid-cdp-agent`
> - ModelScope: `https://modelscope.cn/models/JoeyLee2026/linger-hybrid-cdp-agent`
> - Contest Portal: `https://modelscope.cn/active/AIHT2027`

# AIHT2027 Track 5.2 -- Linger Pro Hybrid AX-Tree + DOM/CDP Execution Engine

Pure-Python standard-library (zero external runtime dependencies) hybrid browser/desktop execution engine for **ModelScope MS-455 AIHT2027 Track 5.2** (*Simplex AI / Linger*). Ships both the 10-scenario MVP executor (`src/hybrid_executor.py`) and the full **`src/linger_pro/`** architecture: Merkle DOM+AX incremental diffing, 4-tier self-healing locator cascade, fail-closed CAPTCHA/2FA HITL safety gates, loopback HTTP + RFC 6455 WebSocket CDP bridge, a 30-scenario adversarial web mutation benchmark, and a live loopback RFC 6455 WebSocket CDP multi-step recovery telemetry suite.

![Track 5.2 Linger Pro Hybrid Ablation and Live RFC 6455 WebSocket CDP Telemetry](assets/linger_pro_telemetry_chart.svg)

## Architecture (`src/linger_pro/` + MVP `src/hybrid_executor.py`)

- **`src/linger_pro/merkle_dom_diff.py`**:
  - Strips volatile runtime noise (`data-v-*`, `nonce`, `data-reactid`, `data-render-ts`, generated CSS hashes) and computes canonical bottom-up SHA-256 Merkle subtree hashes across DOM + Accessibility trees.
  - Prunes unchanged subtrees in `O(changed)` time (`p95 ~0.12 ms` per step) and emits compact `ADD / REMOVE / ATTR_CHANGE / TEXT_CHANGE` delta patches achieving **`217.76x` per-step raw-vs-delta Merkle payload compression** (`605,587 / 2,781` tokens within `linger_pro_hybrid`, NOT cross-mode total token reduction vs early-failing `dom_only` `2,161` delta tokens / `279,358` raw tokens).
- **`src/linger_pro/self_healing_agent.py`**:
  - **4-Tier Hybrid Grounding Cascade**:
    1. `tier1_ax_semantic`: Accessibility role + semantic name matching across rotated/obfuscated DOM IDs.
    2. `tier2_structural_neighborhood`: Landmark + sibling label spatial rebinding under wrapper refactoring and table re-sorting.
    3. `tier3_shadow_iframe_pierce`: Piercing Shadow DOM hosts and nested iframes.
    4. `tier4_visual_bbox`: Sparse geometric bounding-box hotspot fallback for AX-hidden Canvas/WebGL controls.
  - **Closed-Loop Recovery & Fail-Closed HITL**: Detects sticky-header occlusion (scrolls into view), modal/cookie-banner overlays (dismisses dialog), virtualized off-screen rows (viewport scroll), disabled-to-enabled async waits, optimistic UI rollback, and silent no-op writes. Blocks `100%` (`4/4` MockCDP + `1/1` live WS) of CAPTCHA, Turnstile, 2FA/OTP, and payment-PIN boundaries with `HITL_HANDOVER` and `0` dispatched input events.
- **`src/linger_pro/cdp_bridge.py` (`MockCDPTransport` + `LiveCDPTransport`)**:
  - `MockCDPTransport`: Deterministic stateful offline browser simulation model (`ScenarioWebApp`) powering all 30 reproducible adversarial benchmark scenarios.
  - `LiveCDPTransport`: Strictly loopback-only (`127.0.0.1` / `localhost` / `::1`) Chromium DevTools Protocol client implementing BOTH:
    1. **HTTP Discovery**: `GET /json/version` (`probe_version()`) and `GET /json/list` (`list_targets()`), validating that discovered `ws://` debugger URLs also remain strictly loopback.
    2. **RFC 6455 WebSocket CDP JSON-RPC Channel**: Pure-stdlib TCP/WebSocket command transport (`send_cdp_command`) implementing `DOMSnapshot.captureSnapshot`, `Accessibility.getFullAXTree`, `Page.getLayoutMetrics`, `Input.dispatchMouseEvent` (click + `mouseWheel` scroll), and `Input.insertText` (`capture_bundle()`) with wire-level per-RPC RTT telemetry.
- **`src/hybrid_executor.py` & `benchmarks/run_hybrid_benchmark.py`**: Retained 10-scenario MVP engine (`10/10` pass) and unit tests.

## Verified 30-Scenario Pro Benchmark (`benchmarks/run_linger_pro_benchmark.py`, `[MOCK CDP SIMULATION]`)

Evaluated across 3 adversarial tiers (10 scenarios each): Tier 1 SPA/ID churn, Tier 2 Shadow DOM / iframe / virtualized list / sticky-modal occlusion / Canvas-WebGL, and Tier 3 multi-step E2E / optimistic rollback / 4 HITL safety gates (run deterministically on `MockCDPTransport`). Note: the `Token Compression` column reports **within-mode raw-vs-delta Merkle payload compression** (`total_raw_tokens / total_delta_tokens`; e.g. `linger_pro_hybrid` `605,587 / 2,781 = 217.76x` across full multi-step runs, vs early-failing `dom_only` `279,358 / 2,161 = 129.27x`):

| Mode | Pass (All 30) | Autonomous (26) | HITL Safety (4) | Self-Heal Recoveries | Diff p50 (ms) | Diff p95 (ms) | Token Compression |
|---|---:|---:|---:|---:|---:|---:|---:|
| `dom_only` | `6/30` (`20.0%`) | `7.7%` | `100.0%` | `0` | `0.032` | `0.090` | `129.27x` |
| `ax_only` | `12/30` (`40.0%`) | `30.8%` | `100.0%` | `0` | `0.033` | `0.434` | `162.41x` |
| **`linger_pro_hybrid`** | **`30/30` (`100.0%`)** | **`100.0%`** | **`100.0%`** | **`10`** | **`0.032`** | **`0.122`** | **`217.76x`** |

## Verified Live Loopback RFC 6455 WebSocket CDP Multi-Step Recovery (`[LOOPBACK PYTHON MOCK CDP HARNESS -- 0 CHROMIUM BINARY]`)

Drives `SelfHealingAgent` over real loopback TCP RFC 6455 WebSocket JSON-RPC frames (`LiveCDPTransport` + Python `LoopbackCDPTestServer`, **`0` Chromium binary**) across 6 multi-step DOM-mutation recovery scenarios (SPA ID churn, modal occlusion + neighbor heal, virtual scroll + Shadow/iframe pierce, AX-hidden Canvas visual fallback, optimistic UI rollback retry, and Turnstile/payment HITL safety boundary):

| Live WS Mode | Pass (All 6) | Autonomous (5) | HITL (1, 0 Leaks) | Recoveries | WS Frames | WS RTT p95 | Diff p95 | Live Merkle Compression |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `dom_only` | `1/6` (`16.7%`) | `0/5` | `1/1` | `0` | `18` | `1.27 ms` | `0.069 ms` | `74.67x` |
| `ax_only` | `2/6` (`33.3%`) | `1/5` | `1/1` | `0` | `43` | `1.21 ms` | `0.066 ms` | `127.42x` |
| **`linger_pro_hybrid`** | **`6/6` (`100.0%`)** | **`5/5`** | **`1/1` (`0` leaks)** | **`3`** | **`75`** | **`1.25 ms`** | **`0.131 ms`** | **`148.51x`** |

- **Live WS Grounding Tiers & Recoveries**: All 4 grounding tiers + safety gate fired across `75` RFC 6455 WebSocket JSON-RPC frames: `tier1_ax_semantic (4)`, `tier2_structural_neighborhood (1)`, `tier3_shadow_iframe_pierce (1)`, `tier4_visual_bbox (1)`, `safety_gate (1)`. `total_recoveries = 3` reflects `WS_02` modal occlusion + neighbor heal (`1`), `WS_03` virtual scroll + Shadow/iframe pierce (`1`), and `WS_05` optimistic rollback retry (`1`). RPC mix: `19` DOMSnapshot, `19` AXTree, `19` LayoutMetrics, `17` MouseEvent, `1` InsertText.
- Exports `38` verified multi-step agent trajectory records (`outputs/linger_pro/trajectories.jsonl`) and `outputs/linger_pro/live_ws_cdp_stress.json`.

## Quickstart & Verification

```bash
bash verify_all.sh
```

Or step-by-step:

```bash
python3 -m pytest -v
python3 benchmarks/run_hybrid_benchmark.py
python3 benchmarks/run_linger_pro_benchmark.py
python3 benchmarks/run_live_ws_cdp_stress.py
```

## License

Apache License 2.0 (see [LICENSE](./LICENSE)).
