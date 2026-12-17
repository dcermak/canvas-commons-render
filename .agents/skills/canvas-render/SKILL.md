---
name: canvas-render
description: Render Canvas Commons (.tsx/.ts/.jsx/.js) 2D animation scenes to MP4 video using the local render-scene command. Use when creating, editing, previewing, or exporting Canvas Commons animations or videos.
---

# Render Canvas Commons scenes with `render-scene`

Use the `render-scene` command to turn Canvas Commons scene files into an `.mp4` video.

Do **not** install npm packages, create `package.json`/`tsconfig.json`/`project.ts`, or run `vite`, `node`, `chromium`, `ffmpeg`, `podman`, or `systemctl`. `render-scene` handles all of that inside an offline container.

## Command

Run `render-scene` from the project directory containing your files:

```sh
render-scene <scene1.tsx> [scene2.tsx ...] [--include <file> ...] [--preset <preset>] [--snapshots <auto|t1,t2,...>] -o <output.mp4>
render-scene <scene1.tsx> [scene2.tsx ...] [--include <file> ...] --check
```

Presets (all 30 FPS, no audio):

| Preset | Resolution | When to use |
| --- | --- | --- |
| `preview` | 540x960 | Fast drafts while iterating |
| `vertical` | 1080x1920 | Default; portrait / mobile video |
| `landscape` | 1920x1080 | Widescreen / 16:9 video |
| `square` | 1080x1080 | 1:1 square video |

Examples:

```sh
# Fast TypeScript/import/prop check without rendering (no -o)
render-scene scenes/intro.tsx --include assets/logo.svg --check

# Single scene, fast preview with PNG keyframes saved alongside the MP4
render-scene scenes/intro.tsx --preset preview --snapshots auto -o preview.mp4

# Specific timestamps (in seconds), e.g. preview.snap-0s.png, preview.snap-5s.png
render-scene scenes/intro.tsx --preset preview --snapshots 0,5,10 -o preview.mp4

# Multiple scenes in playback order, with helper code and an asset
render-scene scenes/intro.tsx scenes/outro.tsx \
  --include components/card.tsx \
  --include assets/logo.svg \
  --preset landscape \
  -o final.mp4
```

## Workflow

1. Write your scene file(s) in the project directory.
2. Optionally run `render-scene <scenes...> [--include ...] --check` to catch TypeScript, prop, and missing-import errors before launching the browser.
3. Render a draft with `--preset preview --snapshots auto -o preview-1.mp4` (or `--snapshots 0,5,10,...`) and inspect the emitted `preview-1.snap-*.png` files to verify layout, alignment, and contrast.
4. Pass **every** local file your scenes import (components, JSON, images, fonts) with `--include`.
5. To re-render, delete the old output and snapshot files first (`rm -f preview-1.mp4 preview-1.snap-*.png`) or use a new name (`preview-2.mp4`). `render-scene` never overwrites existing files.
6. Render the final video with `vertical`, `landscape`, or `square`.
7. Run only **one** `render-scene` command at a time.

## Scene requirement

Each scene file must default-export a Canvas Commons `makeScene2D` generator (`@canvas-commons/2d`), and total duration across all scenes must be `> 0` and `<= 30` seconds. Use the `canvas-commons` skill for writing scenes.

## Rules and limits

Follow all of these or the command will fail:

- **Imports:** Only `@canvas-commons/2d` and `@canvas-commons/core` are installed. Do not import any other npm packages.
- **Offline:** No internet access inside the renderer. Never use `http://` or `https://` URLs for images or fonts.
- **Explicit includes:** Only files listed as scenes or `--include` are sent to the renderer. Include every local import and asset using paths relative to the current directory.
- **Clean relative paths:** Write `scenes/intro.tsx`, **never** `./scenes/intro.tsx`, `../foo.tsx`, or `/abs/path.tsx`. Path segments must start with a letter or digit, use only `A-Za-z0-9_.-` (no spaces, no dotfiles, no `node_modules`), and point to regular files (no symlinks).
- **Allowed extensions:**
  - Scenes: `.tsx`, `.ts`, `.jsx`, `.js`
  - Includes: `.tsx`, `.ts`, `.jsx`, `.js`, `.json`, `.meta`, `.svg`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.woff`, `.woff2`, `.ttf`, `.otf`
  - No `.css` and no audio files (`.mp3`, `.wav`); audio is not exported.
- **Unique scene names:** Every scene must have a unique filename stem (so `a/intro.tsx` and `b/intro.tsx` fail). Do not include both `intro.tsx` and `intro.ts`.
- **Fonts:** `DejaVu Sans`, `DejaVu Serif`, `DejaVu Sans Mono`, `Liberation Sans`, `Liberation Serif`, and `Liberation Mono` are built in. For other fonts, bundle `.woff`/`.woff2`/`.ttf`/`.otf` with `--include`.
- **Output file & snapshots:** `-o` is required unless `--check` is set, and `--check` cannot be combined with `-o` or `--snapshots`. Neither `-o` nor any emitted `<stem>.snap-<t>s.png` file may already exist, and the parent directory must exist. `--snapshots` accepts `auto` (up to 5 evenly spaced keyframes) or 1–16 comma-separated timestamps in seconds (`0`–`30`). Keep inputs and outputs inside the current working directory.
- **Hard limits:** 1 active job, 1–16 scenes, 1–128 total files, 16 MiB total input size, animation duration `> 0` and `<= 30` seconds total, 64 MiB max output MP4, up to 16 PNG snapshots (8 MiB max each).

## Troubleshooting

| Error | Fix |
| --- | --- |
| `output already exists` | Delete the file (`rm -f out.mp4 out.snap-*.png`) or pick a new `-o` filename. |
| `output directory does not exist` | Run `mkdir -p <dir>` before rendering. |
| `invalid path component` | Remove `./`, `../`, leading `/`, spaces, hidden names, or `node_modules` from paths. |
| `unsupported file extension` | Use only allowed extensions; drop `.css` and audio files. |
| `duplicate scene or scene basename` | Give each scene a unique basename (e.g. `part1.tsx`, `part2.tsx`). |
| Missing import / module not found / TS error | Add `--include <relative-path>` for local files, fix prop/import names shown by `--check` or browser errors, or remove unsupported npm imports. |
| `Animation must be between 0 and 30 seconds` | Ensure total `yield*` duration across all scenes is greater than 0 s and at most 30 s. |
| `renderer busy` | Wait a couple of seconds for the previous render job to finish or clean up, then retry. |
| Socket connection refused / not found | The host render service is not running or `render-scene` is unavailable; report this to the user. |
