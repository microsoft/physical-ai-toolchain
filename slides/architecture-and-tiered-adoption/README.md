---
title: Architecture and Tiered Adoption deck
description: Build, test, and deliver the Physical AI Toolchain architecture presentation.
author: Microsoft Robotics-AI Team
ms.date: 2026-12-11
---

Build this static repository presentation from approved Physical AI Toolchain documentation. It has no audio, video, narration, or time-based media.

## 📦 Build and view

Use Node.js 24 or later. In this deck's directory:

```bash
npm ci --ignore-scripts --no-audit --no-fund
npm run bundle
npm test
```

Restore dependencies only when needed. `bundle` builds the folder first, then writes
`docs/slides/<directory-name>.html` at the repository root. For a deck under `slides/my-deck/`,
the bundle is `docs/slides/my-deck.html`. Open that file directly in a desktop browser. Alternatively,
`npm run build` writes `dist/index.html` with local sibling files. Open generated output,
not the source HTML. No server, live agent or authentication is needed.

Commit `docs/slides/architecture-and-tiered-adoption.html` with its source updates. The intermediate `dist/` assets
and `node_modules/` remain ignored. Edit source files rather than the generated HTML.
The documentation site lists committed bundles on its Slides page after the next
site build. Its links open the HTML directly, preserving the presentation controls.
The page displays the `title` and `description` from `deck.json`. Bundling embeds
these fields as inert JSON in the HTML; adding or renaming a catalog entry requires
only source metadata edits and a rebuild, not hand-editing the HTML or site.
The embedded metadata also records the approved publication state, exact source
revision, and deterministic source digest. Docusaurus validates those fields and
separately records the SHA-256 of the committed bundle in its gallery catalog.

Run source and generated-byte checks from the repository root:

```bash
npm --prefix slides/architecture-and-tiered-adoption test
npm --prefix slides/architecture-and-tiered-adoption run check
```

Pull request validation selects the Docusaurus lane for `slides/` changes and runs
both commands before building or staging the site. When
Dependabot updates reveal.js here, rebuild and commit the bundle on that branch.

The approved source set is recorded in `deck.json`. Slide text and notes provide the
accessibility equivalent for the architecture relationships. No captions or transcripts
are required because the deck has no audio or video.

## 📁 Source owners

| File                              | Edit here                                                                  |
|-----------------------------------|----------------------------------------------------------------------------|
| `deck.json`                       | Presentation title, description and source qualification                   |
| `index.html`                      | Slide order, stable IDs, headings, notes, citation keys and example mounts |
| `content.js`                      | Sources, examples, walkthrough steps and state/diff helpers                |
| `components.js`, `components.css` | Code, request, question/answer and implementation views                    |
| `theme.css`                       | Presentation colors, typography, layouts and controls                      |
| `deck.js`                         | Slide/step navigation, dialogs, focus and keyboard behavior                |
| `build.mjs`                       | Local asset list and generation of `dist/config.js` from `deck.json`       |
| `bundle.mjs`                      | Self-contained HTML packaging and resource checks                          |
| `deck.test.cjs`                   | Source, state, configuration and bundling tests                            |

Keep source and generated files separate. Changes to `deck.json` require a rebuild;
the browser reads its generated classic script, not a runtime JSON fetch.
For new slides, provide unique `id`, `data-title`, `data-chapter` and appropriate
`data-sources` values. Keep private evidence out of the source registry and notes.

For a static example, add a `data-example` mount whose key exists in `examples`.
For a walkthrough, add one `data-demo` host and its entry in `demos`. Each step's
phase must appear in that demo's `phases` array. Unknown data fails visibly.
Use a different demo key for another independent walkthrough.

Keep `vendor/reveal.js`, `config.js`, `content.js`, `components.js` and `deck.js`
in that order. The bundler recognizes the declared stylesheet and deferred classic-script
tag shapes. Do not change their attributes or introduce new resource types without
updating the parser and tests. Keep styles in declared CSS files: source inline style
blocks and `style` attributes are rejected by the bundler.

## ⌨️ Presenter controls

| Control                           | Behavior                                                 |
|-----------------------------------|----------------------------------------------------------|
| Left / Right, Page Up / Page Down | Previous / next slide, including from a focused button   |
| Space / Shift+Space               | Next / previous slide                                    |
| Home / End                        | First / last slide                                       |
| Back / Next step, \[ / \]         | Previous / next walkthrough step                         |
| Reset or R                        | Reset only the current walkthrough                       |
| O / S / N / ?                     | Slide index / sources / notes / keyboard help            |
| F                                 | Browser full screen when available                       |
| Escape                            | Close an overlay and return focus                        |
| Tab / Enter                       | Reach and activate controls                              |
| Motion                            | Optional fades; reduced-motion preference takes priority |

Left / Right and Page Up / Page Down keep paging after a presenter button or link is
clicked, because those controls do not use the keys. Editable fields, open dialogs and
modifier shortcuts keep their normal behavior, and so does selected text unless a button
or link has focus. A component that needs the keys, such as a roving-focus diagram or
focusable scroll region, handles them on its own element and calls `preventDefault()` or
`stopPropagation()`. Other shortcuts wait while a control has focus, so Space and Enter
activate it. Walkthroughs retain their step when revisiting slides. Reload restores the
slide hash but resets walkthroughs. Nothing advances automatically. The unused reveal.js
cross-window `postMessage` API is disabled.

The design canvas is 1600 by 900 and should also be checked at 1280 by 720.
Reading view switches to unscaled, scrollable content. It starts automatically on compact
viewports and can be toggled at any size. Character shortcuts, including Space, work only
while the presentation surface itself has focus; Tab reaches that surface and its controls.
New layouts must preserve reading-view reflow as well as the projected layout.

The bottom bar shows the Physical AI Toolchain mark and current chapter, the presenter buttons, then
slide navigation. `--presenter-height` sizes both the bar and the slide area above it. The
bar keeps its ends `--presenter-inset` from the window edges, so viewer overlays such as the
Copilot button SharePoint places at the bottom right do not cover the chapter label or slide
navigation. With reading view off, the bar compacts at 1366 pixels wide and stacks
centered rows at 1240 pixels or narrower. Keep chapter labels short: the bottom-chrome
test allows 28 characters, which keeps the bar on one row at desktop widths.

Opening and closing slides use `.slide-bottom` for repository and fidelity labels above a
divider. Each walkthrough keeps Back, Next step and Reset in the footer of its example
frame, so the controls stay in place between steps. Fit every step inside that frame
without internal scrolling. The bottom-chrome test in `deck.test.cjs` records this
contract; change it only with a deliberate redesign.

## ✅ Verify and share

After editing, run the scoped tests and inspect the actual browser result, including
all changed slides and walkthrough states, keyboard/focus, dialogs and reduced motion.
Check 320px reflow, 200% browser zoom, increased text spacing, contrast and accessible
names/roles. Keep inactive slides out of the reading and focus order and preserve the
single announcement channel. Test keyboard interactions separately from static scans.
Node tests do not establish rendered quality or interaction correctness.

Copy only the single HTML file to an empty temporary directory, rename it and open it
with network disabled. It must work without the source folder. Retain the full reveal.js
notice embedded by the bundler and this starter's MIT license in source distributions.

OneDrive can share the file for download; its preview is not website hosting. A hosted
interactive URL requires a separate approved publishing step. Recipients can read every
note, example and embedded source string. Do not include credentials or private data.

## 📄 Template provenance

This deck was scaffolded from the shared HVE Slides starter.

| Source contract           | Immutable value                                          |
|---------------------------|----------------------------------------------------------|
| Upstream template root    | `.github/skills/experimental/hve-slides/templates/deck/` |
| Actual scaffold source    | `e13fbf9cdd3f93eacdfbb3c3ea0631c3cbe79e83`               |
| Reviewed equivalent       | `d059ef41abdd1364a717014a544e9b65ef6bb944`               |
| Target narrative revision | `46651e30db21d085b3e157c9af8a07270f1e2b9c`               |

The table records the current state: exact copy, scaffold-generated identity, or
substantive adaptation. These are source-lineage classifications, not runtime imports.

The repository template is the maintained source for future scaffolds. The full HVE
Updates example may use a thin build-time wrapper around that canonical bundler; a newly
scaffolded deck includes its own complete copy and does not need that wrapper.

| Target file         | Classification              | Current delta or retained identity                                   |
|---------------------|-----------------------------|----------------------------------------------------------------------|
| `.gitignore`        | Exact starter copy          | Reviewed starter bytes retained                                      |
| `.npmrc`            | Exact starter copy          | Reviewed starter bytes retained                                      |
| `LICENSE`           | Exact starter copy          | Reviewed starter MIT notice retained                                 |
| `build.mjs`         | Exact starter copy          | Reviewed starter build module retained                               |
| `components.css`    | Exact starter copy          | Reviewed starter component styles retained                           |
| `deck.js`           | Exact starter copy          | Reviewed starter controls and focus behavior retained                |
| `package-lock.json` | Scaffold-generated identity | Only the scaffold package name changed                               |
| `package.json`      | Adapted starter file        | Target name and `check` command added                                |
| `deck.json`         | Adapted starter file        | Target-owned title, sources, rights, and publication metadata        |
| `index.html`        | Adapted starter file        | Target-owned nine-slide story and controls                           |
| `content.js`        | Adapted starter file        | Target-owned citations and empty display registries                  |
| `components.js`     | Adapted starter file        | Static renderer retained; starter sample scenes removed              |
| `theme.css`         | Adapted starter file        | Target architecture, tier, and roadmap styles added                  |
| `bundle.mjs`        | Adapted starter file        | Target source identity, publication metadata, and bundle check added |
| `deck.test.cjs`     | Adapted starter file        | Target metadata, source, static-media, and identity assertions added |
| `README.md`         | Adapted starter file        | Target operations and provenance added                               |

`docs/slides/architecture-and-tiered-adoption.html`
is generated delivery, not a seventeenth starter file. Its HVE provenance block identifies
the generator and reveal.js security checks, while the bundled third-party notice preserves
the reveal.js license. `dist/` and `node_modules/` are ignored generated and dependency state.

The source code is licensed under MIT; see `LICENSE`. Adapted starter documentation from
the upstream `README.md` remains available under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
