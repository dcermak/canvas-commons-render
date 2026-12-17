---
name: canvas-commons
description: Author 2D animated scenes with Canvas Commons 0.4.0 (@canvas-commons/2d and @canvas-commons/core) for sandboxed rendering via render-scene. Use when writing, editing, or debugging Canvas Commons scene files.
---

# Writing Canvas Commons scenes (0.4.0)

This project renders Canvas Commons **0.4.0** scenes inside an offline container via `render-scene` (see the `canvas-render` skill for CLI usage and file rules).

You do **not** have npm, extra packages, network access during rendering, or local `node_modules`. Stick to `@canvas-commons/2d` and `@canvas-commons/core` (root imports only) and verify unfamiliar APIs before using them.

## Minimal scene

```tsx
import {Circle, Txt, makeScene2D} from '@canvas-commons/2d';
import {createRef, waitFor} from '@canvas-commons/core';

export default makeScene2D(function* (view) {
  view.fill('#101820');
  const dot = createRef<Circle>();
  view.add(<Circle ref={dot} x={-200} width={120} height={120} fill="#30ba78" />);
  view.add(<Txt y={160} text="Hello" fill="#ffffff" fontFamily="DejaVu Sans" fontSize={48} />);
  yield* dot().position.x(200, 1);
  yield* waitFor(0.5);
});
```

## Core concepts

- **Scenes are generators, not React or `async`:** Default-export `makeScene2D(function* (view) { ... })`. Do not use React hooks, HTML/CSS/Tailwind, or `await`.
- **Root imports only:** Import from `'@canvas-commons/2d'` and `'@canvas-commons/core'`. Never import `@motion-canvas/*` or deep subpaths.
- **Refs and signals:**
  - `const box = createRef<Rect>()` attaches via `ref={box}`; call `box()` to access the node.
  - Signals (including node props) support three forms: `sig()` reads, `sig(v)` sets immediately, `yield* sig(v, seconds)` animates over time (optional 3rd arg: easing function such as `easeInOutCubic`).
  - Reactive JSX props must be functions: ``text={() => `${Math.round(count())}`}``.
- **Timing and flow (`@canvas-commons/core`):**
  - Sequential: consecutive `yield*` statements, or `chain(a(), b())` inside `all(...)`.
  - Parallel: `yield* all(a(), b())`.
  - Staggered: `yield* sequence(0.15, a(), b(), c())`.
  - Pause / delay / background: `yield* waitFor(1)`, `delay(0.5, a())`, `spawn(task)`.
  - Randomness: use `useRandom(seed)` instead of `Math.random()` so frames stay deterministic.
- **Coordinates and presets:**
  - `(0, 0)` is the **center** of `view` (`+x` right, `+y` down).
  - Size and position relative to `view.width()` and `view.height()` when possible. Note that `render-scene --preset preview` renders a `540x960` canvas (not a scaled-down `1080x1920`), so hardcoded large pixel coordinates can clip in `preview`.
  - When authoring in a fixed target coordinate space (for example `1920x1080` landscape) while iterating with `--preset preview`, wrap the scene root in `<Node scale={Math.min(view.width() / 1920, view.height() / 1080)}>` so the layout fits cleanly across both `preview` and final presets.
- **Common 2D nodes (`@canvas-commons/2d`):**
  - Shapes & layout: `Node`, `Rect`, `Circle`, `Line`, `Layout`, `VStack`, `HStack`.
  - Content: `Txt`, `Img`, `SVG`.
  - Layout uses Yoga (not DOM). `view` is not a layout container by default. `VStack` and `HStack` already enable layout and direction—do not pass `layout` or `direction` props to them.
  - Node alignment uses `anchor` (e.g. `anchor={[-1, -1]}` for top-left), **not** `offset` (gradient stops still use `offset`).
  - `Txt` wraps inside a constrained width; use `textWrap="pre"` to preserve explicit newlines. Set initial `opacity={0}` before fade-in animations.
  - Local assets: `<Img src={url} />` with a normal relative import; animatable paths with `<SVG svg={raw} />` using a `?raw` import. Pass every local asset to `render-scene --include`.
    - Standalone SVGs loaded via `<Img src={...} />` must declare `xmlns="http://www.w3.org/2000/svg"`.
    - Complex multi-gradient or `<style>` SVGs work best via `<Img>`, while simple monochrome icons or path-animatable shapes work cleanly via `<SVG>`.
  - Multi-scene transitions: add the incoming scene's nodes to `view` before yielding a transition.

## Sandbox boundaries (do not hallucinate)

- **Only two packages exist:** `@canvas-commons/2d` (`0.4.0`) and `@canvas-commons/core` (`0.4.0`). No third-party npm packages.
- **Built-in fonts only (unless bundled):** `DejaVu Sans`, `DejaVu Serif`, `DejaVu Sans Mono`, `Liberation Sans`, `Liberation Serif`, `Liberation Mono`. Never use Google Fonts or remote URLs.
- **Offline, no audio, <= 30 s:** No `http(s)://` URLs, no network `Icon` lookups, no audio tracks, and total timeline duration across all scenes must be `> 0` and `<= 30` seconds (30 FPS).

## Where to find the rest

**Do not guess** props, method names, or advanced nodes (`Code`, `Latex`, `Spline`, `Camera`, gradients, filters, transitions, layout helpers). Look them up first:

1. **Official documentation:** `https://canvascommons.io/docs/`
2. **Upstream repo:** `https://github.com/canvas-commons/canvas-commons`
   - Browse `packages/2d/` for component props/methods, `packages/core/` for signals, flow, tweening, and transitions, and `packages/examples/` for working scenes.
   - Note: `main` tracks `0.5.0-next` and may include APIs not present in the installed `0.4.0` release—if a `main` API fails to render, check the `0.4.0` npm package declarations or avoid it.
3. **Avoid Motion Canvas memory/tutorials:** `@motion-canvas/*` differs in package names, root-only imports, `offset` vs `anchor`, and layout APIs. Always verify against Canvas Commons `0.4.0`.
4. **If you have no web access:** Stay within the verified basics above, run `render-scene ... --check` to catch import/prop type mistakes quickly, and test-render early with `render-scene --preset preview --snapshots auto`. Never claim a scene renders cleanly without running `render-scene`.
