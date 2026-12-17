# DESIGN_SYSTEM.md — Apple Motion Telemetry UI

Design contract for the **Personal MCP Probe & Analytics Dashboard** served by [servers/dashboard.py](servers/dashboard.py). Read this document before modifying any dashboard markup, CSS tokens, canvas rendering, motion timing, or responsive layout.

---

## 1. Creative Direction

The dashboard is a **personal precision telemetry instrument**, not a marketing site or generic admin template. It follows Apple Human Interface Guidelines principles:

- **Clarity**: Legible `>= 12px` typography, aligned `tabular-nums`, high contrast in both light and dark modes, and explicit probe semantics (never fake low latency or hide failures).
- **Deference**: Frosted chrome and quiet Bento surfaces recede so probe health, credits, tokens, latency percentiles, and real-time logs carry all visual attention.
- **Depth**: Layered translucent surfaces, `1px` hairline borders, subtle ambient shadows, and physical spring motion communicate hierarchy and state transitions without decorative noise.

Avoid marketing slogans, glowing neon borders, arbitrary multi-stop gradients, decorative empty-space filler, and third-party UI/CDN dependencies.

---

## 2. Shared Foundations

### Semantic Color Tokens

Use semantic CSS custom properties on `:root` rather than hardcoded inline hex values inside components. Theme colors automatically follow the operating system / browser preference via `@media (prefers-color-scheme: dark)` (paired with `<meta name="color-scheme" content="light dark" />` and a `matchMedia('(prefers-color-scheme: dark)')` Canvas redraw listener) without manual toggle overrides:

| Token | Light Mode | Dark Mode | Purpose |
| :--- | :--- | :--- | :--- |
| `--bg` | `#f5f5f7` | `#000000` | Page canvas |
| `--card` / `--card-solid` | `#ffffff` | `#1c1c1e` | Solid Bento surface / tooltip / active thumb surface |
| `--border` / `--card-border` | `rgba(0, 0, 0, 0.08)` | `rgba(255, 255, 255, 0.11–0.12)` | `1px` hairline dividers & card borders |
| `--fg` | `#1d1d1f` | `#f5f5f7` | Primary text & numerals |
| `--muted` | `#6e6e73` | `#98989d` | Secondary labels, timestamps, metadata |
| `--primary` / `--chart-1` | `#0071e3` | `#0a84ff` | Primary focus, GitHub & Calls series |
| `--success` / `--chart-5` | `#28cd41` / `#34c759` | `#30d158` | Healthy probes & ok status |
| `--warning` / `--chart-2` | `#ff9500` | `#ff9f0a` | Partial degradation & Firecrawl series |
| `--error` | `#ff3b30` | `#ff453a` | Offline probes & errors |
| `--chart-3` | `#30b0c7` | `#64d2ff` | SiYuan Notes & Token series |
| `--chart-4` | `#af52de` | `#bf5af2` | Travel & SerpApi domain, quota bar & series |

### Adaptive Brand Icon & Favicons

- **Unified Telemetry Emblem (`64×64`)**: Combines the `"M"` telemetry pulse stroke (`#1d1d1f` light / `#f5f5f7` dark), `--primary` vertical area wash, live `--success` probe beacon (`.dot-core` + halo), and 3-domain segmented indicator (`--chart-2` Firecrawl, `--chart-1` GitHub, `--chart-3` SiYuan Notes).
- **Light & Dark Theme Parity**: Served as self-contained `./icon-light.svg`, `./icon-dark.svg`, CSS-adaptive `./favicon.svg`, full-bleed `180×180` `./apple-touch-icon.png` / `./apple-touch-icon-dark.png`, and `./favicon.ico` (all relative URLs, zero external assets), paired with `<meta name="theme-color">` (`#f5f5f7` light / `#000000` dark) and a `matchMedia('(prefers-color-scheme: dark)')` icon sync listener (`syncThemeIcons()`).
- **Header Brand Tile (`.brand-icon`)**: Uses the same tile-less inline SVG bound directly to `--fg`, `--primary`, `--success`, and `--chart-1..3` tokens inside the `36px` (`32px` mobile) `--card-solid` hairline container.

### Typography & Geometry

- **Font Stack**: `-apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "PingFang SC", "Helvetica Neue", sans-serif` (system-native SF Pro on Apple devices; zero webfont requests).
- **Monospace**: `ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace` for endpoints, commit SHAs, tool identifiers, IP addresses, and redacted argument previews.
- **Numerals**: Apply `.num` (`font-variant-numeric: tabular-nums; letter-spacing: -0.025em`) to all KPI figures, latencies, token counts, quotas, and timestamps so live updates never jitter horizontally.
- **Typography Scale (Apple HIG SF Pro)**: `18px` (`16px` mobile) header title, `15px` (`14px` probe) card titles, `32px`/`28px` (`24px`/`22px` mobile) primary/split KPI numerals, `13px` interactive controls, quota headers, tool rows, and log rows, with a strict **`12px` minimum floor** for badges, subtitles, footnotes, chart axes, and drawer metadata.
- **Radii**: `20px` for Bento cards, `14px–16px` for nested metric/drawer panels, `9999px` for segmented pills, badges, and buttons.

### Frosted Glass & Card Elevation

- Sticky top bar uses `.apple-glass`: `background: color-mix(in srgb, var(--bg) 74%, transparent)` with `backdrop-filter: blur(22px) saturate(180%)` and a `1px` bottom `--border`. Floating overlays (`#chartTooltip`, `.toast-pill`) also use `backdrop-filter`, while Bento cards (`.apple-card`, `.apple-card-static`) use solid `--card` surfaces to avoid unnecessary offscreen GPU compositing layers during scroll.
- Interactive summary cards (`.apple-card`) elevate gently on hover (`translateY(-2px)`), while dense analytical containers (`.apple-card-static`) remain grounded to prevent distracting motion while reading charts or logs.

---

## 3. Motion & Physics Contract

All movement must explain state changes or spatial continuity:

- **Tactile Spring (`cubic-bezier(0.22, 1.28, 0.36, 1)`)**:
  - Used for the sliding `.segmented-thumb` pill inside segmented controls (`serviceSeg`, `rangeSeg`, `metricSeg`, `logFilterSeg`), `.apple-card` hover lift, `.toast-pill` pop-in, and `.btn-pill` press (`scale(0.96)`).
- **Smooth Deceleration (`cubic-bezier(0.16, 1, 0.3, 1)`)**:
  - Used for `.stagger-in` card entrance (`appleFadeUp`, 40ms–280ms stagger), `.progress-fill` and `.domain-bar` width transitions, `.log-detail` grid-row expansion (`grid-template-rows: 0fr -> 1fr`), and `requestAnimationFrame` ease-out quart KPI number counters.
- **Live Status Pulse**:
  - `.dot-pulse` radiates gently on the header status indicator only when live polling is healthy.
- **Reduced Motion Fallback (Mandatory)**:
  - `@media (prefers-reduced-motion: reduce)` must disable `.stagger-in`, `.dot-pulse`, and `.new-flash` keyframe animations (`opacity: 1 !important; transform: none !important;`) and collapse transition durations to `0.01ms !important`.

---

## 4. Chart & Visualization Standards

- **HiDPI Canvas (`#trendCanvas`)**: Scale backing store by `window.devicePixelRatio`, redraw on `resize` and theme switches, and render cubic Bezier splines with subtle vertical gradient fills (`globalAlpha: 0.22` fading to transparent). Narrow viewports (`< 480px`) tighten canvas padding (`getChartPad`) and anchor first/last X-axis labels `left`/`right` with `4–5` ticks to prevent edge clipping.
- **Scrub & Tooltip**: Hovering (`mousemove`) or touch scrubbing (`touchstart`/`touchmove` with `touch-action: pan-y` so vertical page scrolling remains fluid) displays a dashed vertical crosshair, outer translucent halo + inner dot, and a frosted `#chartTooltip` flipped away from the right edge and clamped cleanly inside container bounds. Touch tooltips stay pinned on `touchend` for comfortable reading until tapping outside `#chartContainer` or pressing `Escape`. Dynamic `getChartPad` measures Y-axis labels so large numbers (`1.25M`) never clip on narrow screens.
- **Browser-Local Timezone**: Always format chart bucket timestamps (`series.timestamps`) and event timestamps (`ev.ts`) in the viewer's browser timezone via `new Date(ts * 1000)` rather than displaying server-local strings.

---

## 5. Responsive, Accessibility & Data-Freshness Contract

- **Breakpoints & Mobile Ergonomics**:
  - **Mobile (`< 640px`, tested at `~360px–390px`)**: Compact non-sticky header (`position: relative; padding-top: env(safe-area-inset-top, 0px)`), single-row brand + compact status pill, full-width segmented filter tracks (`#serviceSeg`, `#rangeSeg`, `#metricSeg`, `#logFilterSeg`) synced via `ResizeObserver` + `orientationchange`, 2-column compact KPI grid (`14px` card padding, `16px` radius, `24px` KPI numerals, min `12px` labels), single-column probes, unified quota cards (`Keenable Router` + merged `Firecrawl Credits` + `SerpApi Monthly Searches`), `16px` full-width `.search-input` preventing iOS Safari focus-zoom, `44px` minimum mobile `.log-row` tap targets with 2-row stacked layout (`.log-time` right-aligned on row 2), and safe-area-aware `.toast-pill` (`env(safe-area-inset-bottom)`).
  - **Touch Hover Guard**: Wrap pointer-only `:hover` lifts/highlights inside `@media (hover: hover)` so mobile taps never leave cards stuck elevated; pair with `<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />`.
  - **Tablet (`>= 768px`)**: 2×2 compact four-node probe grid (`.grid-probes`: Notes & Web, GitHub, Travel & SerpApi, SiYuan Share) and sticky frosted header (`header.apple-glass`).
  - **Desktop (`>= 1024px`)**: Single-row 4-column compact probe strip (`.grid-probes`), 4-column KPI strip, full-width timeline chart, and balanced `6:6` unified API Quota (`Keenable` + merged `Firecrawl` slot pool card + `SerpApi`) & Top Tools split.
- **Keyboard & Screen Reader Semantics**:
  - Visible focus rings (`:focus-visible { outline: 2px solid var(--primary); outline-offset: 2px; }`) on all tabs, buttons, top-tool drill-down rows, search inputs, and expandable log rows.
  - Segmented tracks expose `role="tablist"` and `role="tab"` with synchronized `aria-selected` and `ArrowLeft`/`ArrowRight`/`Home`/`End` keyboard navigation; expandable log rows maintain `aria-expanded`; toasts announce via `role="status" aria-live="polite"`.
- **DOM & Polling Discipline**:
  - Live log polling (`after_id` every 3s) pauses when `document.visibilityState !== 'visible'` or when the user toggles `Live` off; queues incoming rows behind a non-disruptive pill when a log drawer is expanded or `#logList` is scrolled past the top (`getBoundingClientRect().top < -120`); uses `AbortController` to cancel stale requests; appends/prepends logs incrementally with a single delegated click handler; caps DOM rows at `100` (updating `nextBeforeId` on trim) and pages older rows via `before_id`.
  - Clicking a tool in **Top Tools** (`.tool-row-btn`) filters `#logSearch` and scrolls directly to `#logList`.
- **Self-Contained Delivery**: Never link external CDNs (Tailwind CDN, Google Fonts, Chart.js CDN) inside `servers/dashboard.py`.
