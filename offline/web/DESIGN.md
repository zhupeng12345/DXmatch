# DESIGN.md — B03 Network Resource Control Sandbox

Inspired by **`VoltAgent/awesome-design-md`** developer-focused design systems, shipping two faithful switchable themes:
- **Linear Dark (Default)** — adapted from `linear.app/DESIGN.md`
- **Vercel Light** — adapted from `vercel.com/DESIGN.md`

---

## 1. Visual Philosophy & Atmosphere

- **Engineering Precision, Zero Decoration**: High-density technical telemetry workbench designed for engineers inspecting dynamic network topologies, multi-hop paths, QoS margins, and shared-link bandwidth ledgers.
- **Restraint**: Neutral monochrome surfaces carry 95% of the UI. Chromatic colors are reserved strictly for functional states (brand/active route, link degradation, link outage, QoS pass/fail, event markers).
- **Hairline Separation**: Subtle `1px` borders (Linear Dark) and `shadow-as-border` rings (Vercel Light) replace heavy drop shadows or noisy gradients.

---

## 2. Color Tokens

### Theme A: Linear Dark (`data-theme="linear-dark"`, Default)
| Role | Token | Value | Usage |
| --- | --- | --- | --- |
| Canvas Base | `--bg-canvas` | `#08090a` | Application outer canvas |
| Surface L1 | `--bg-surface` | `#0f1011` | Sidebars, header, timeline dock |
| Surface L2 | `--bg-elevated` | `#141516` | Inspector cards, KPI tiles, canvas well |
| Surface Hover | `--bg-hover` | `#191a1b` | Interactive row / control hover |
| Border Hairline | `--border-subtle` | `#23252a` | Structural panel dividers |
| Border Strong | `--border-strong` | `#34343a` | Focused controls, pills, table headers |
| Ink Primary | `--text-primary` | `#f7f8f8` | Headings, IDs, primary telemetry values |
| Ink Secondary | `--text-secondary` | `#d0d6e0` | Body labels, path sequences |
| Ink Muted | `--text-muted` | `#8a8f98` | Metadata, units, descriptions |
| Ink Dim | `--text-dim` | `#62666d` | Secondary captions, timestamps |
| Primary Accent | `--accent` | `#5e6ad2` | Linear Lavender-Blue — active CTAs, selected path, focus ring |
| Accent Hover | `--accent-hover` | `#828fff` | Hover state & animated active path pulse |

### Theme B: Vercel Light (`data-theme="vercel-light"`)
| Role | Token | Value | Usage |
| --- | --- | --- | --- |
| Canvas Base | `--bg-canvas` | `#fafafa` | Off-white product surface |
| Surface L1 | `--bg-surface` | `#ffffff` | Sidebars, header, inspector cards |
| Surface L2 | `--bg-elevated` | `#f5f5f5` | Nested code/telemetry wells |
| Surface Hover | `--bg-hover` | `#efefef` | Interactive list hover |
| Shadow Border | `--border-subtle` | `rgba(0, 0, 0, 0.08)` | Vercel `0 0 0 1px` shadow-as-border |
| Border Strong | `--border-strong` | `rgba(0, 0, 0, 0.16)` | Active inputs & segmented controls |
| Ink Primary | `--text-primary` | `#171717` | Primary headings & figures |
| Ink Secondary | `--text-secondary` | `#4d4d4d` | Body text |
| Ink Muted | `--text-muted` | `#666666` | Captions & metadata |
| Primary Accent | `--accent` | `#0070f3` | Vercel Blue — primary CTA & active route |
| Accent Hover | `--accent-hover` | `#0068d6` | Hover state |

### Functional Status Palette (Both Themes)
- **Pass / Active / Recovered**: `#22c55e` (subtle tint `rgba(34,197,94,0.12)`)
- **Degraded / Warning / Overload**: `#f59e0b` (subtle tint `rgba(245,158,11,0.14)`)
- **Failed / Down / Violated**: `#ef4444` (subtle tint `rgba(239,68,68,0.14)`)
- **Dynamic Add / Purple Event**: `#a855f7`
- **Node Offline / Info Blue**: `#3b82f6`

---

## 3. Typography

- **Sans**: `'Inter', -apple-system, BlinkMacSystemFont, 'SF Pro Display', 'Noto Sans SC', 'PingFang SC', sans-serif`
- **Monospace**: `'JetBrains Mono', 'Geist Mono', 'SFMono-Regular', ui-monospace, 'Noto Sans Mono CJK SC', monospace`
- **Weights**: Strictly controlled (`400` reading, `500` interactive controls, `600` section headings).
- **Tracking & Numbers**: Tight negative letter-spacing on titles (`-0.02em`), `font-variant-numeric: tabular-nums` on all KPIs, timestamps, bandwidths, and QoS bars so scrubbing the timeline never jitters horizontally.

---

## 4. Layout & Component Rules

1. **Full-Viewport Workbench (`100vh`)**:
   - **Top Bar (48px)**: Brand title, active scope pill (`离线配置复算 · 非在线实测`), independent verification badge (`PASS`/`FAIL`), and Linear Dark / Vercel Light toggle.
   - **3-Column Split**:
     - Left Rail (`280px`): Presets, Scenario/Script selector, P1/P2 toggles, Run button.
     - Center Stage (`1fr`): Interactive SVG Topology Map + bottom Timeline Scrubber Dock (`t = 0s .. end`).
     - Right Inspector (`360px`): KPI summary, Service selector + 5-item QoS gauges, Current Tick Event & Decision cards.
2. **Radius Scale**: `6px` for buttons/inputs/pills, `8px` for cards/wells, `999px` for status dots and badges.
3. **Interactive Clarity**: Clicking a service highlights its exact hop-by-hop path (`oldPath` dashed crimson when rerouted, `activePath` glowing animated accent); hovering any node/link reveals real-time parameters and remaining bandwidth.
