# Track 5.2 (`linger-hybrid` v0.2.1) — Maintainer Brief & Dual-OS Launch Card

- **Target Maintainers**: `Simplex AI / Linger` Core Maintainers (Direction 5 Personal & Browser Agent)
- **Upstream Alignment**: Hybrid AX-tree + DOM/CDP browser execution engine with Merkle incremental diffing, 4-tier self-healing grounding, RFC 6455 WebSocket CDP bridge, and fail-closed HITL safety gates
- **Suggested Dual-OS Repo Slug**: `linger-hybrid-cdp-agent`
- **License**: `Apache-2.0` (verbatim `11,357 B` `LICENSE`)
- **Certified Release Artifact**: `domestic/modelscope-aiht2027-linger-hybrid/release/aiht2027-track52-linger-hybrid-v0.2.0.tar.gz` (`75,315 B`, `19` files, SHA-256 `e9ee7e38d3b915e9a34afe321221d82cc2f2c994d6b7b680240ed46237f4644b`)

---

## 1. ModelScope Repo Card YAML Frontmatter (Copy-Paste to ModelScope `README.md`)

```yaml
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
```

## 2. Reciprocal GitHub <-> ModelScope Cross-Link Block

```markdown
[![Open in ModelScope](https://img.shields.io/badge/Open_in-ModelScope-624AFF)](https://modelscope.cn/models/JoeyLee2026/linger-hybrid-cdp-agent)
[![GitHub Repository](https://img.shields.io/badge/GitHub-linger--hybrid--cdp--agent-181717?logo=github)](https://github.com/alphonshhhomenicmtu/linger-hybrid-cdp-agent)
[![CI](https://github.com/alphonshhhomenicmtu/linger-hybrid-cdp-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/alphonshhhomenicmtu/linger-hybrid-cdp-agent/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)

> **Dual Open-Source Mirror (AIHT2027 Track 5.2)**:
> - GitHub: `https://github.com/alphonshhhomenicmtu/linger-hybrid-cdp-agent`
> - ModelScope: `https://modelscope.cn/models/JoeyLee2026/linger-hybrid-cdp-agent`
> - Contest Portal: `https://modelscope.cn/active/AIHT2027`
```

---

## 3. Maintainer Pitch & Verified Technical Summary (EN)

`linger-hybrid` is a zero-dependency pure-Python hybrid AX-tree + DOM/CDP execution engine featuring Merkle-tree incremental DOM diffing, 4-tier self-healing element grounding, a live RFC 6455 WebSocket JSON-RPC CDP transport (`src/linger_pro/cdp_bridge.py`), and fail-closed HITL safety gates for CAPTCHA/payment walls.

- **Loopback RFC 6455 WebSocket CDP Multi-Step DOM-Mutation Stress (`[LOOPBACK PYTHON MOCK CDP HARNESS — 0 CHROMIUM BINARY]`, `benchmarks/run_live_ws_cdp_stress.py`)**:
  - Drives `SelfHealingAgent` over real loopback TCP RFC 6455 WebSocket JSON-RPC frames (`LiveCDPTransport` + Python `LoopbackCDPTestServer`, `0` Chromium binary) across 6 multi-step DOM-mutation scenarios (`SPA ID churn`, `modal occlusion + neighbor heal`, `virtual scroll + Shadow/iframe`, `Canvas visual BBox`, `optimistic rollback retry`, `Turnstile/payment HITL`).
  - **`linger_pro_hybrid 6/6 (100.0%)`** vs `dom_only 1/6 (16.7%)` and `ax_only 2/6 (33.3%)`.
  - **Wire-Level Telemetry**: **`75` loopback RFC 6455 WS frames**, **`p95 WS RTT 1.25 ms`**, **`p95 Merkle diff 0.131 ms`**, **`148.51x`** within-mode raw-vs-delta WS payload compression, **`3` self-healing recoveries** (`WS_02` modal+neighbor, `WS_03` scroll+Shadow/iframe, `WS_05` rollback retry), all 4 grounding tiers + safety gate exercised (`tier1_ax_semantic:4, tier2_structural_neighborhood:1, tier3_shadow_iframe_pierce:1, tier4_visual_bbox:1, safety_gate:1`), **`0` HITL input frames leaked**.
- **30-Scenario MockCDP Pro Benchmark**: **`30/30`** task pass with **`217.76x`** per-step raw-vs-delta Merkle payload compression (`605,587 / 2,781` tokens within `linger_pro_hybrid`; not cross-mode total token reduction vs early-failing `dom_only` `2,161` delta tokens / `279,358` raw tokens).
- **Verification**: **`22/22` pytest PASS** + 10-scenario MVP + 30-scenario Pro + Live WS CDP stress CLI & 3-panel SVG (`assets/linger_pro_telemetry_chart.svg`).

---

## 4. 开源维护者评审要点与验证摘要（中文）

`linger-hybrid` 是零外部依赖纯 Python 混合 AX 树 + DOM/CDP 浏览器执行引擎，集成了 Merkle 树增量 DOM 差分、四级自愈定位、真实 RFC 6455 WebSocket JSON-RPC CDP 桥接及验证码/支付场景 Fail-Closed 人工审批护栏：

- **回环 RFC 6455 WebSocket CDP 多步 DOM 变异自愈压测（`[LOOPBACK PYTHON MOCK CDP HARNESS — 0 CHROMIUM BINARY]`）**：在 6 大复杂动态页面场景（通过 Python 回环测试服务传输真实 TCP RFC 6455 WS 帧，无 Chromium 二进制）上，**`linger_pro_hybrid` 达 `6/6 (100.0%)`**，对比 `dom_only 1/6 (16.7%)` 与 `ax_only 2/6 (33.3%)`。
- **线级遥测指标**：收发 **`75` 帧 RFC 6455 WS 报文**，**`p95 WS RTT 1.25 ms`**，**`p95 Merkle 差分 0.131 ms`**，同模式单步 Merkle 负载压缩 **`148.51x`**，完成 **`3` 次动态自愈**（`WS_02` 弹窗+邻近、`WS_03` 滚动+Shadow/iframe、`WS_05` 回滚重试），四级定位与安全门全部触发（`tier1:4, tier2:1, tier3:1, tier4:1, safety_gate:1`），**`0` 条 HITL 拦截后输入帧泄露**。
- **30 场景 MockCDP 基准**：`30/30` 全通，同模式单步 Merkle 原始/增量负载压缩 **`217.76x`**（`605,587 / 2,781` Token；非跨模式总 Token 对比提前失败的 `dom_only` `2,161` 增量 / `279,358` 原始 Token）。**`22/22` pytest** 全绿。

---

## 5. Upstream Integration Roadmap & Honest Scope Caveats

- **Upstream Seams**: `LiveCDPTransport` speaks standard Chrome DevTools Protocol JSON-RPC over RFC 6455 WebSocket (`DOM`, `Accessibility`, `Input.dispatchMouseEvent`, `mouseWheel`), ready to point directly at a live Chrome `--remote-debugging-port` endpoint.
- **Honest Caveats**: Automated CI exercises `LiveCDPTransport` against a deterministic loopback RFC 6455 CDP harness server (`0` browser binary required in CI); live Chromium/Chrome end-to-end public-web benchmark runs are a post-screening integration step.

## 6. One-Command Reproducibility

```bash
tar -xzf aiht2027-track52-linger-hybrid-v0.2.0.tar.gz && cd aiht2027-track52-linger-hybrid-v0.2.0
bash verify_all.sh
```
