# UI Finish-Gate Reviewer & Screen Design Contract (`msitarzewski/agency-agents`)

Distilled from `msitarzewski/agency-agents` (`★ 165k+`, `design/design-ui-finish-gate-reviewer.md`). Use before shipping any new screen, dashboard, onboarding flow, or mobile layout to catch interchangeable "AI-generated SaaS" defaults and enforce a hard `PASS` / `HOLD` finish gate.

---

## 1. Establish the Product Lens & Screen Design Contract

Before writing or critiquing UI pixels, define the **Screen Design Contract** so every layout decision serves the user's real workflow rather than component-library defaults:

```markdown
# [Screen Name] Design Contract
- **User + Job**: [Who uses this screen and what concrete task they must finish]
- **First-Read Object**: [The single metric, status, or domain object the eye must find in <1s]
- **Primary Action**: [One observable primary CTA above the fold]
- **Density Decision**: [Compact / Balanced / Spacious — justified by daily scan frequency]
- **Visual Hierarchy**: [1. Primary Signal -> 2. Action Controls -> 3. Supporting Context]
- **Interaction Model**: [Data table, canvas, split-pane editor, timeline, command queue, form]
- **Responsive Priority (390px)**: [What stays pinned in the compact row vs collapses into detail drawer]
- **Forbidden Defaults**: [Interchangeable patterns banned on this screen]
```

### Common Forbidden Generic Defaults
- **Four Equal-Weight Top Metric Cards**: Makes every number look equally urgent while burying the actual operational decision below the fold.
- **Decorative Card Grids for Linear Decisions**: Using 3-column marketing cards with stock icons where the user needs a direct configuration chooser with live preview.
- **Naive Mobile Column Stacking**: Stacking 8 desktop table columns into tall vertical cards on `390px` mobile, hiding the status/action operators scan for.

---

## 2. The 6-Axis Pre-Ship Implementation Audit

Audit the rendered implementation across both desktop (`1440px`) and mobile (`390px`) viewports in this strict order:

| Audit Axis | Pass Requirement | Hold Trigger |
|---|---|---|
| **1. Product Legibility** | A new user can identify the domain object and primary workflow in the first viewport without reading body paragraphs. | Screen looks like an interchangeable template that could belong to any SaaS. |
| **2. Visual Weight Hierarchy** | Contrast, size, and placement follow user decision priority. | Secondary metadata or decorative chrome competes with the primary signal. |
| **3. Pattern Fit** | Layout structure matches task frequency (e.g., dense scannable rows for daily ops; guided steps for rare high-risk setup). | Using a hero banner or card gallery for a high-frequency operational tool. |
| **4. Complete State Matrix** | `loading` (skeleton matching layout), `empty` (with direct creation CTA), `error` (actionable retry), `focus-visible`, and `disabled` states are intentional. | Blank white flash on load, raw error strings, or dead-end empty states. |
| **5. Narrow-Viewport Job Preservation (`390px`)** | Preserves status, owner, and primary action in a compact prioritized row (`>= 44x44px` touch targets); moves secondary history to a detail sheet. | Horizontal overflow or tall stacked cards that require excessive scrolling to compare items. |
| **6. Token & System Fidelity** | Uses semantic design tokens, consistent radius/border rhythm, and tabular numerals (`tabular-nums`) for all numeric columns. | Arbitrary magic hex colors, mixed icon styles, or jittering number widths. |

---

## 3. Hard `PASS` / `HOLD` Finish Gate Verdict

Never conclude a UI review with vague adjectives ("looks clean and modern"). Emit an explicit `PASS` or `HOLD` gate:
- **Return `HOLD`** whenever the first-read object is buried, forbidden generic defaults remain, or mobile/empty/error states are unverified. List exact required code changes and the viewport/state verification method for each.
- **Return `PASS`** only when the primary object, primary action, state matrix, and `1440px`/`390px` viewports are verified with runtime evidence.

---

## 4. Mandatory Pre-Done Automated & Visual Finish Gate Protocol

Run both automated and live rendered verification before closing any frontend UI, layout, or design-system task:

### Gate A — Deterministic Static & Compiled-CSS Scan
1. Run the bundled scanner in strict mode against the target frontend workspace (use `--json` for CI parsing):
   ```bash
   python3 $HOME/.agents/skills/frontend-ui-engineering/scripts/audit_design_system.py <app-dir> --strict
   ```
   A `HOLD` verdict (`P0 > 0`) MUST block task completion until every `P0` trap is fixed and `--strict` exits `0`.
2. Whenever modifying CSS entrypoints, Tailwind config, or UI/Radix primitives, run the production build and inspect the emitted `dist/assets/*.css` bundle to prove active selectors match the runtime DOM attributes:
   - `[data-orientation=horizontal]` maps to `flex-direction: column` (for horizontal `Tabs`), NOT only bare `[data-horizontal]`.
   - `[data-state=active]` maps to active trigger surface/text/underline rules, NOT only bare `[data-active]`.
   - `[data-state=checked]` maps to primary filled Checkbox/Switch rules, NOT only bare `[data-checked]`.
   - `[data-side=right]` / `[data-side=left]` contains NO high-specificity `max-width` override clamping `sm:max-w-lg` / `sm:max-w-2xl` sheets.

### Gate B — The 7 High-Impact UI Regression Traps

| Trap ID & Severity | Visible Symptom | Root Cause | Exact Fix |
|---|---|---|---|
| `TW4_RADIX_DATA_VARIANT` (`P0`) | Tabs stretch vertically in a giant side column; active tab pill & checked checkbox stay invisible | `shadcn` bare variants (`data-horizontal:`, `data-active:`, `data-checked:`, `data-open:`) compile to `[data-*]` in Tailwind v4 while Radix emits `data-orientation` / `data-state`, or `<TabsPrimitive.Root>` misses `orientation={orientation}` | Define `@custom-variant` rules mapping BOTH Base UI (`[data-*]`) and Radix (`[data-state=...]`, `[data-orientation=...]`) in `index.css`, OR use explicit bracketed `data-[state=...]:` / `data-[orientation=...]:`; always pass `orientation={orientation}` to `TabsPrimitive.Root` |
| `SHEET_WIDTH_SPECIFICITY_CLAMP` (`P0`) | Side drawers clip action buttons at `384px` even when `sm:max-w-lg` / `sm:max-w-2xl` is passed | `data-[side=right]:sm:max-w-sm` (`0,2,0`) out-specifies consumer `sm:max-w-lg` (`0,1,0`) and cannot be deduped by `tailwind-merge` | Apply side width defaults conditionally inside `cn(...)` before `className`; add sticky padded `SheetHeader` (`pr-12`) + `flex-1 overflow-y-auto` scrollable body |
| `LIGHT_MODE_INVISIBLE_BADGE` (`P0`) | Status badges (`Success`, `Info`, `Destructive`) appear white-on-white in Light Mode | `:root` defines `--*-foreground` as near-white for solid buttons, then `-light` variants reuse `text-*-foreground` on `bg-*/10` subtle backgrounds | Keep `:root` `--*-foreground` for solid fills only; give `-light` and `-outline` badge/chip variants dark text tokens (`text-emerald-800`, `text-sky-800`, `text-amber-800`, `text-red-700`) with `dark:text-*-300` |
| `FLEX_SELECT_OVERFLOW` (`P1`) | `<SelectTrigger>` + adjacent `<Input>`/`<Button>` clip off the right edge of narrow cards/drawers | `SelectTrigger` with `flex-1` omits `min-w-0`, forcing `whitespace-nowrap` labels wider than the parent container | Add `min-w-0` alongside `flex-1`, or split Select onto row 1 and Input + CTA onto row 2 inside cards/sheets |
| `INVALID_LINK_BUTTON_NESTING` (`P1`) | Accessibility/DOM warnings or clipped focus outlines on navigation CTAs | Wrapping `<Button>` inside `<Link>`/`<NavLink>` nests `<button>` inside `<a>` | Compose `<Button asChild><Link to="...">...</Link></Button>` (Radix) or `render`/`nativeButton={false}` (Base UI) |
| `RECHARTS_DARK_TOOLTIP_UNSTYLED` (`P1`) | Hovering charts in Dark Mode pops up a blinding bright-white box with faint text | `<Tooltip />` defaults to `#ffffff` inline style when `contentStyle` / custom `content` is omitted | Bind `contentStyle` to `var(--popover)`, `var(--border)`, `var(--popover-foreground)` and style axes/gridlines with `var(--muted-foreground)` / `var(--border)` |
| `NGINX_SPA_DIR_SHADOW` (`P0`) | Direct load or hard browser reload of `/assets` returns Nginx `403 Forbidden` | Vite emits static bundles under `/assets/`, so `try_files $uri $uri/ /index.html` hits `$uri/` (directory index disabled -> 403) instead of `index.html` | Add exact `location = /assets` and `location = /assets/` blocks serving `/index.html` before `location /`, and drop `$uri/` (`try_files $uri /index.html;`) while preserving `location ~* \.(?:css|js|...)$` |

### Gate C — Real Browser Pre-Done Verification Matrix (`1440px` + `390px`, Dark + Light)
Whenever a local preview/dev server or deployed URL is reachable, exercise and visually inspect the rendered UI (via browser subagent or Playwright) before reporting done:
1. **Console & Network**: **0** runtime console errors and **0** failed HTTP requests (`status >= 400`), including hard-reloading deep SPA routes such as `/assets`.
2. **Tabs & Alignment (`1440px`)**: Horizontal tabs stack above their panels (compact `~36–44px` height, visible active pill/underline), and sticky header left/right edges align flush with `<main>` container edges.
3. **Themes (`Dark` + `Light`)**: Toggle Light and Dark modes on data-dense views; confirm badges, alerts, tables, steppers, checkboxes, and Recharts tooltips/axes maintain WCAG AA readability.
4. **Drawers & Tables (`1440px` + `390px`)**: Open detail drawers/sheets to verify consumer width overrides (`sm:max-w-lg`, `sm:max-w-2xl`) and check with bounding boxes that trailing buttons/inputs stay cleanly inside container bounds (`gap >= 12px`); confirm DataGrid `tableWidth <= wrapperWidth` at `1440px`.
