# BenchWarden design system, v0.1 (2026-10)

**For Claude Code:** read this file before any UI, report, website or visual work in this repo.
`tokens.css` is the source of truth for values; `components.css` is the reference implementation.
Never hard-code a hex value, font or spacing in a component; use the `--bw-*` tokens.
If this file and the spec (`REQUIREMENTS`, `POLICY_SPEC`, `MCP_INTERFACE`) disagree on wording,
reason codes or behaviour, the spec wins and the conflict goes into an ADR.

Visual reference: the "BenchWarden Design System" canvas (brand, type, states, components,
and three reference screens). Values in this file and the canvas match.

---

## 1. Files

| File | Use |
|---|---|
| `tokens.css` | CSS custom properties. Light is `:root`; dark is `[data-theme="dark"]`; OS preference honoured; print forced light. `.bw-paper-light` sets the light tokens on one element, for a light-only document inside a dark page (the console's report paper). |
| `tokens.json` | Same values in DTCG format, for Tailwind/Style Dictionary or Python (report generator). |
| `components.css` | Reference CSS for buttons, badges, fields, panels, readouts, latch banner, tables, code, terminal, nav, tabs. |
| `assets/mark.svg` | Mark on its own tile (works on any ground). |
| `assets/mark-mono.svg` | One-colour mark, `currentColor`. Print, favicons on coloured grounds, embossing. |
| `assets/favicon.svg` | Mark with heavier strokes for 16–32 px. |

**One master (ADR-0026).** This folder is the master for every BenchWarden surface. The fonts
live in `src/benchwarden/design/fonts/` and the shared report layout in
`src/benchwarden/core/reports/templates/report.css`. Other repos (Trace Triage, the validator, the
website, the demo video) hold byte-identical copies with a `design.lock.json`, written by
`scripts/sync_design.py`. Never edit a copy: change the master here, run
`uv run python scripts/sync_design.py`, then commit the copies in each repo.
`--check` reports stale or hand-edited copies, and each repo's own test fails on a hand edit.

## 2. Surfaces and themes

| Surface | Default theme | Notes |
|---|---|---|
| Admin console (localhost) | Dark | Light available via `data-theme="light"`. Approvals, latch reset, audit, policy, devices. |
| Morning report (HTML + PDF) | Light only | Must print on A4 and read correctly in greyscale. The console shows a report on a light paper (`.bw-paper-light`) in either theme. |
| Board validation report (`benchwarden board`) | Light only | Same layout as the morning report plus the traceability table; verdict badges glyph + word; model text labelled "AI hypothesis" (ADR-0027). |
| Website + free tools | Light, follows OS | Cookie-less. Tools run fully in the browser. |
| Marketing landing page | Dark | Owner decision 2026-11-09 (ADR-0026): dark tokens, probe buttons; the hero alone keeps a night-blue light-streak background as atmosphere. No other gradients or glows. |
| README / docs | GitHub's own theme | Use the mark, real terminal screenshots, SVG diagrams. |
| Social / LinkedIn visuals | Dark | Terminal, report tables, block diagrams, one accent. |
| CLI output | Terminal default | Colour only the verdict word (see §5). Respect `NO_COLOR`. |

## 3. Principles

1. **Show the artifact first.** Lead with the denial line, the readout, the report row. Real units. Explanation second.
2. **State is never colour alone.** Every verdict has a glyph + a word + a colour. Greyscale print must still read.
3. **One signal colour.** Probe (`#D4F53C`) is brand, primary action, dark-theme focus and RUNNING. It never means allowed, denied or safe.
4. **Flat and exact.** 1 px hairlines, radii ≤ 8 px, tabular numbers. No gradients, glows, glassmorphism, 3D, emoji, or generated images of hardware, labs or people.

## 4. Colour

### Neutrals
| Token | Light | Dark | Use |
|---|---|---|---|
| `--bw-bg` | `#F3F4F2` | `#0B0D0E` | App/page ground |
| `--bw-surface-1` | `#FFFFFF` | `#111416` | Panels, sidebar, paper |
| `--bw-surface-2` | `#F8F9F7` | `#171B1E` | Inputs, code, table heads (light) |
| `--bw-surface-3` | `#ECEEEB` | `#1E2327` | Hover, active nav item |
| `--bw-border-subtle` | `#E3E6E3` | `#23292D` | Dividers, table rules |
| `--bw-border` | `#D2D7D5` | `#2F363B` | Panel edges |
| `--bw-border-strong` | `#A9B1AF` | `#444D53` | Inputs, secondary buttons |
| `--bw-text-1` | `#111416` | `#E9EDEF` | Primary text, readouts |
| `--bw-text-2` | `#434C51` | `#A9B3B9` | Secondary text |
| `--bw-text-3` | `#636D72` | `#7D878D` | Meta, units, captions (≥ 4.5:1 on bg and surface-1/2) |

### Probe (brand signal)
| Token | Value | Use |
|---|---|---|
| `--bw-probe` | `#D4F53C` | Primary button fill (both themes), focus ring (dark), RUNNING, mark rails |
| `--bw-probe-hover` | `#E3FF70` | Primary hover; link hover on dark |
| `--bw-probe-on` | `#0B0D0E` | Text/icons on a probe fill. Never white on probe. |
| `--bw-probe-ink` | `#4B5E00` | Probe as text or link on light grounds |
| `--bw-probe-line` | `#9BB91C` | 1 px edge around probe fills on light grounds |

On light grounds the focus ring is ink (`#111416`), not probe: probe on white is ~1.2:1 and fails the 3:1 focus-indicator minimum.
For the same reason the active-tab underline is ink on light and probe on dark.

### States
| State | Token | Dark fg / tint | Light fg / tint | Glyph | Meaning |
|---|---|---|---|---|---|
| ALLOWED / PASS | `--bw-allow` | `#4CC38A` / `#11281D` | `#16794B` / `#E2F3E9` | ✓ | Passed policy and ran; test passed |
| DENIED / FAIL | `--bw-deny` | `#FF6A4D` / `#2D1511` | `#BE381C` / `#FBE5DF` | ⊘ (deny) · ✕ (fail) | Refused by policy (an event); test failed |
| APPROVAL NEEDED / APPROVED / EXPIRED | `--bw-pending` | `#6AAEFF` / `#10213A` | `#1C5DBD` / `#E2ECFA` | ◷ | Waiting on or decided by a human admin (EXPIRED uses the unknown style) |
| NEAR LIMIT / FLAKY | `--bw-warn` | `#F4B740` / `#2C220E` | `#855600` / `#FAEFD6` | △ · ≈ | Within policy but ≥ 90 % of a limit; passed on retry |
| LATCHED · SAFE STATE | `--bw-latch` | `#D12E19` solid, white text | same | lock | Bench held in safe state until a human resets |
| UNKNOWN | `--bw-unknown` | `#8A949A` dashed / `#171B1E` | `#6B757B` dashed / `#F8F9F7` | ? | No fresh reading / stale. Treated as not-allowed. |
| RUNNING | `--bw-running` | probe / `#1E2327` | probe-ink / `#F1F9CF` | pulsing dot | Agent holds a live lease |

All state text pairs are ≥ 4.5:1 on their tint and on the theme's bg/surface-1.

## 5. State rules (these matter more than the colours)

- **Badge anatomy:** Barlow Condensed 600, 12 px, uppercase, +0.08em, height 24 (22 in tables), radius 2, 1 px border in the state colour, tint fill, glyph left of the word. Use the `bw-badge--*` classes.
- **DENIED is an event.** Show it inline: decision feed, terminal, report. Outline badge. Never a modal; never a toast that disappears.
- **LATCHED is a state.** Solid red banner at the top of *every* console page, not dismissable. Its only action is **Reset latch…** (admins only) which opens a dialog requiring a checkbox ("I have inspected the bench and the device under test") and typing the bench name. Nothing in the UI may imply the latch can be reset from MCP or by the agent.
- **UNKNOWN** uses a dashed border on both the badge and its panel; values show `—`, never the last known value without a timestamp.
- **Never animate a safety-relevant state.** LATCHED and DENIED appear instantly. Only the RUNNING dot pulses.
- **The denial line** is the signature element. Order: time (text-3) · verdict (state colour, 600) · reason code (verbatim from POLICY_SPEC) · target `device.channel` · action · `requested > limit` (requested in deny colour, limit neutral) · audit ref (text-3). Only the verdict and the requested value are coloured. Exact format comes from MCP_INTERFACE.
- **Approvals** show: what will happen in plain words, who asked, the policy rule, the requested values next to the limits, the request hash (8 chars + …), and a live expiry countdown. Buttons: **Approve once** (primary) and **Reject** (secondary). Footnote: *"Single-use, bound to this request hash, and checked against policy again before it runs."*
- **Readouts never clamp.** The limit bar is a neutral fill with a white/ink rail at the limit; the fill turns warn at ≥ 90 %. An over-limit reading shows its real number.
- **CLI:** colour only the verdict word (allow/deny/pending/warn/latch colours from the dark set); honour `NO_COLOR` and non-TTY output; keep the plain-text form greppable.

## 6. Typography

Families (all OFL, **self-host**: no Google Fonts CDN, no third-party requests on tool pages or the console):
`@fontsource/barlow` (400, 500, 600, 700), `@fontsource/barlow-condensed` (600), `@fontsource/jetbrains-mono` (400, 500), or woff2 files in `static/fonts/` with `font-display: swap`.

| Role | Family | Rules |
|---|---|---|
| UI and body | Barlow | 400 body, 500 UI, 600 headings, 700 wordmark only. Sentence case headings. |
| Labels, annunciators, display | Barlow Condensed | 600 only. Uppercase + 0.08em for labels/badges/table heads. Mixed case for marketing display. |
| Values, IDs, code | JetBrains Mono | 400/500, `font-variant-numeric: tabular-nums slashed-zero`. Every measured/configured value, ID, hash, CAN ID, path, terminal line. |

Scale (`--bw-text-*`): display-xl 72/72 · display 48/52 · h1 32/40 · h2 24/32 · h3 18/26 · body-lg 18/28 · body 15/24 (16/26 on the website) · body-sm 13/20 · label 12/16 · readout 32/36 mono · mono 13/20 · mono-sm 12/18.

### Numbers and units
- Space before the unit, configured precision kept: `12.00 V`, `0.84 A`, `250 ms`. Never round a limit for display.
- Leading zero always. CAN IDs `0x7E0` (lowercase x, uppercase digits).
- Times: 24 h with zone, `03:14:07 UTC`; dates ISO `2026-10-06`.
- Hashes: first 8 chars + `…`; full value on hover and copy.
- Thousands: thin space (`1 284`) so EN and DE read the same.

## 7. Space, shape, elevation, motion

- **Space:** 4 px base: `--bw-space-1…20` = 4, 8, 12, 16, 20, 24, 32, 40, 48, 64, 80. Rows in dense tables use 8/12; panels pad 24; sections separate 48–80.
- **Radius:** 0 tables · 2 badges · 4 controls/code · 6 panels · 8 dialogs. Nothing rounder; no pills except the running dot.
- **Elevation:** surface steps + 1 px borders. One shadow, for menus and dialogs only (`--bw-shadow-overlay`).
- **Controls:** 40 px default, 32 px dense (desktop tables only), 44 px touch and website CTAs.
- **Motion:** 120 ms ease-out for hover/press/focus; 200 ms for menus/drawers/toasts; 1.6 s pulse for RUNNING only; `prefers-reduced-motion` removes all of it.

## 8. Layout

- **Console:** 56 px top bar (mark, bench selector, RUNNING/lease badge, user) + 240 px sidebar + fluid content (32 px padding). Under ~760 px the sidebar stacks above content. Latch banner sits under the top bar, full width, on every page.
- **Website:** 1200 px container, 12 columns, 24 px gutters, 24 px side gutter (16 px under 400 px). No horizontal page scroll at 360 px.
- **Report:** 960 px max, single column, light; A4 print with 15 mm margins; tables avoid page breaks inside rows.
- Wide tables scroll inside their own box (`.bw-table-wrap`), never the page.

## 9. Icons

16/20 px grid, 1.5 px stroke, round caps and joins, `currentColor`. Use [Lucide](https://lucide.dev) for anything beyond the state glyphs; match its stroke. Icon-only buttons need `aria-label`. No emoji anywhere.

State glyph SVGs (16 × 16 viewBox):
- allow `<path d="M3.5 8.5l3 3 6-7"/>`
- deny `<circle cx="8" cy="8" r="5.5"/><path d="M4.2 11.8l7.6-7.6"/>`
- pending `<circle cx="8" cy="8" r="5.5"/><path d="M8 5v3.2l2 1.3"/>`
- warn `<path d="M8 2.5l6 10.5H2z"/><path d="M8 6.5v3"/><path d="M8 11.3v.2"/>`
- latch `<rect x="3.5" y="7" width="9" height="6.5" rx="1"/><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2"/>`
- unknown `<circle cx="8" cy="8" r="5.5" stroke-dasharray="2 2"/><path d="M6.6 6.4a1.5 1.5 0 1 1 2.1 1.4c-.5.2-.7.6-.7 1.1"/><path d="M8 10.9v.2"/>`

## 10. Mark

A **W** drawn as a signal trace that stays between two limit rails: the rails are the policy, the trace is the agent.
- Tile `#111416` (or `#171B1E`/`#1E2327` on dark grounds), rails probe, trace white/`#E9EDEF`.
- Clear space: a quarter of the mark on every side. Minimum 16 px (use `favicon.svg` below 32 px).
- Lockup: mark + "BenchWarden" in Barlow 700, −0.01em, mark height ≈ 1.5 × cap height, 10–14 px gap.
- Don't: recolour the rails red, let the trace cross a rail, add glow/depth, rotate, or put it on a busy image.

## 11. Components (see `components.css`)

| Component | Key rules |
|---|---|
| Button | Variants: primary (probe fill, dark text; probe-line edge on light), secondary (outline), ghost, latch (red fill, admins only). One primary per view. Disabled = surface-2 + text-3. |
| Badge | §5. Never invent new colours for new verdicts; map them to an existing state. |
| Field | Label above in label style. Unit inside the field on the right (`V`, `A`, `ms`). Error border + message in deny colour with ⊘, naming the limit. |
| Panel | surface-1, 1 px border, radius 6, padding 24. Dashed when its device is UNKNOWN. |
| Channel readout | Header: `psu1.ch1` mono + output badge. Readout mono 32. Limit bar + rail + `limit 14.50 V`. Footer: set value, current, OVP/OCP as programmed. |
| Approval card | §5. Countdown in mono. Approve once / Reject. |
| Latch banner | §5. Non-dismissable; Reset latch… opens typed confirmation. |
| Data table | Condensed uppercase heads; 40 px rows (32 dense); mono for values/IDs; numeric columns right-aligned; zebra only on light; scroll in a box. |
| Code block | surface-2 (light) / `#07090A` (dark), radius 4, mono 13/20. |
| Terminal | Always dark, even on light pages. `$` prompt in probe. Colour only verdict words. |
| Nav | Active item = surface-3 + text-1. No coloured side bars. Counts use the colour of what they count (approvals → pending). |
| Tabs | 44 px; active = 2 px underline (probe on dark, ink on light). |
| Dropzone (tools) | 1.5 px dashed border-strong, surface-2, primary "Choose a file" + secondary "Load a sample". Privacy line with lock icon above it. |

## 12. Copy

Engineer to engineer: short sentences, active voice, real units. One idea per message.

**Write (recommended, qualified):** limits the agent can't override through BenchWarden's MCP tools · operational guardrail · enforces the limits you define · denies out-of-policy commands · programs the instrument's own over-voltage protection · keeps your hardwired safety chain in place · tamper-evident audit.

**Never write:** safety function · certified · SIL · ISO 26262 compliant/qualified · guarantee(d) · cannot fail · can't break · prevents all damage · 100 % safe · unhackable · revolutionary · seamless · supercharge · unleash · exclamation marks or "Oops" in product copy. No OEM or customer names, logos, data or internal tool names.

Microcopy patterns:
- Denial: *"Denied: 24.0 V is above the 14.5 V limit for psu1.ch1."*
- Approval: *"An admin must approve this before it runs. Expires in 4:32."*
- Latch: *"Bench is in its safe state. Outputs stay off until an admin resets it."*
- Unknown: *"No reading from psu1 for 2.0 s. Treated as unknown."*
- Tools: *"Runs in your browser. Your files never leave your machine."*
- AI text in reports/tools: label it: *"Written by the agent from the deterministic results below."* Deterministic checks decide; AI only explains.

German UI: write natively, "Sie" form, lab vocabulary (Prüfstand, Steuergerät, Netzteil, Nachtlauf, Freigabe, Grenzwert, Prüfling). Barlow covers ä ö ü ß and Albanian ë ç. Allow ~30 % longer strings; never truncate a verdict or a limit.

## 13. Accessibility checklist (every PR touching UI)

- [ ] Text ≥ 4.5:1 (≥ 3:1 at 24 px+); focus ring and non-text indicators ≥ 3:1.
- [ ] Every state shows glyph + word, not colour alone; report readable in greyscale.
- [ ] Real `<button>`, `<a href>`, `<input>` + `<label>`; icon-only buttons have `aria-label`; tables use `<th>`.
- [ ] Visible `:focus-visible` on every interactive element; full keyboard path for Approve / Reject / Reset latch.
- [ ] Live regions: new APPROVAL NEEDED → `aria-live="polite"`; LATCHED → `role="alert"`.
- [ ] Hit targets ≥ 40 px (≥ 44 px on touch); no horizontal page scroll at 360 px.
- [ ] `prefers-reduced-motion` respected; nothing safety-relevant animates.
- [ ] No third-party requests from tool pages or the console (fonts self-hosted, no CDNs, no analytics cookies).

## 14. Don't

- Use probe to mean success, or green to mean "brand".
- Put red/green side by side as the only difference (they always carry glyphs and words).
- Show a value clamped to a limit, or hide the real reading.
- Use coloured left-border cards, gradients, glows, blur, emoji, stock photos or AI images of hardware.
- Add a modal for a denial, or a dismiss button on the latch banner.
- Add Inter, Roboto, Arial, Space Grotesk or any fourth family.
