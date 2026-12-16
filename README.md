# Canvas Commons renderer

A local Linux renderer for coding agents using rootless Podman Quadlets and
systemd socket activation. The Python client (`client.py`) is a single
standalone script using only the standard library. Install it outside `nono`
from a trusted shell. This is a prototype, not a security-certified service.

## Design

```
agent -> render-scene (nono mediated command sandbox)
      -> Unix socket (%t/canvas-render/broker.sock, Accept=yes, MaxConnections=1)
      -> Podman Quadlet (canvas-render@.container -> canvas-render.build)
      -> offline rootless container receiving socket on fd 3 (LISTEN_FDS=1)
      -> Vite + headless Chromium + Canvas Commons -> PNG frames -> FFmpeg
      -> MP4 over fd 3 -> client -> new local file
```

No host broker daemon, no project bind mounts, no output mounts, no Podman
socket, no host browser, and no runtime `npm` installs. Only explicitly selected
files are sent over the Unix socket. Multi-scene projects and relative imports
work through repeated `--include` flags. The client writes the MP4 under its own
filesystem permissions.

## Installation (user-local, no root required)

Requires openSUSE Tumbleweed or a compatible Linux distribution with rootless
Podman (with Quadlet `.build` and templated `@.container` support), cgroups v2,
`subuid`/`subgid` allocation, systemd user manager, and Python 3.

1. (Recommended) Generate and review `renderer/package-lock.json` before
   installing the build context:

   ```sh
   podman run --rm --userns=keep-id --user "$(id -u):$(id -g)" \
     -e HOME=/tmp -v "$PWD/renderer:/work:Z" -w /work \
     --entrypoint /usr/bin/npm registry.opensuse.org/opensuse/bci/nodejs:24 \
     install --package-lock-only --ignore-scripts --no-audit --no-fund
   ```

2. Install the Quadlet units, socket unit, and client script under your user
   directories:

   ```sh
   mkdir -p ~/.local/bin ~/.config/systemd/user ~/.config/containers/systemd/canvas-render
   cp -a Containerfile .containerignore renderer canvas-render.build canvas-render@.container \
     ~/.config/containers/systemd/canvas-render/
   cp systemd/canvas-render.socket ~/.config/systemd/user/
   install -m 0755 client.py ~/.local/bin/render-scene
   systemctl --user daemon-reload
   systemctl --user enable --now canvas-render.socket
   ```

   Quadlet scans subdirectories under `~/.config/containers/systemd/` and
   generates `canvas-render-build.service` and `canvas-render@.service`. The
   first render builds `localhost/canvas-render:local` automatically, or you can
   trigger the build manually up front to watch progress:

   ```sh
   systemctl --user start canvas-render-build.service
   ```

   To rebuild after changing `Containerfile` or `renderer/`, copy the updated
   files into `~/.config/containers/systemd/canvas-render/` and run
   `systemctl --user restart canvas-render-build.service`.

3. Test rendering from the included example directory outside `nono`:

   ```sh
   cd example
   render-scene scenes/intro.tsx --preset preview -o intro.mp4
   ffprobe -v error -show_streams intro.mp4
   journalctl --user -u 'canvas-render@*'
   ```

## Usage

From the project source directory:

```sh
render-scene scenes/intro.tsx --preset vertical -o intro.mp4
render-scene scenes/intro.tsx scenes/outro.tsx \
  --include components/terminal.tsx --include assets/logo.svg \
  --preset landscape -o full.mp4
```

Pass every local import or asset with `--include`. Scene files must
default-export a Canvas Commons scene (`makeScene2D`). Scene basenames must be
unique, and the output file must not already exist.

Presets: `vertical` (1080x1920), `landscape` (1920x1080), `square` (1080x1080),
`preview` (540x960), all at 30 FPS. Limits: 1 active job (`MaxConnections=1`),
16 scenes, 128 files, 16 MiB decoded input, 64 MiB MP4 output, 30 seconds
timeline, 290 s container timeout, and 310 s systemd `RuntimeMaxSec`. Audio is
not exported. `libx264` or `libopenh264` is used if available in the container's
FFmpeg build, falling back to `mpeg4`.

## nono integration

The repository includes a standalone composable `nono` profile at
`nono/canvas-render.json`. It enables `linux.af_unix_mediation = "pathname"` so
the agent session cannot connect to host Unix sockets directly. It denies access
to Podman and systemd user directories, and mediates `render-scene` from
`~/.local/bin` inside its own command sandbox. Inside that sandbox, access is
limited to `$WORKDIR`, `/usr/bin/python3`, and connect-only access to
`$XDG_RUNTIME_DIR/canvas-render/broker.sock`.

On Linux, `nono` uses a default-deny write allowlist, and command mediation
refuses to run if a mediated command or its parent directory is writable by the
session sandbox. As a result, the agent cannot modify
`~/.local/bin/render-scene`, `~/.config/containers/systemd/canvas-render/`, or
`~/.config/systemd/user/canvas-render.socket`.

Install and check the profile from your trusted shell:

```sh
nono profile validate nono/canvas-render.json
mkdir -p ~/.config/nono/profiles
cp nono/canvas-render.json ~/.config/nono/profiles/canvas-render.json
```

Compose it with your agent profile (for example `nolabs-ai/pi`):

```sh
nono run --profile nolabs-ai/pi --extends canvas-render -- pi
```

Check the effective policy before autonomous use:

```sh
nono why --profile nolabs-ai/pi --extends canvas-render --path ~/.local/bin/render-scene --op write
nono why --profile nolabs-ai/pi --extends canvas-render --path ~/.config/containers/systemd --op write
nono why --profile nolabs-ai/pi --extends canvas-render --unix-socket "$XDG_RUNTIME_DIR/canvas-render/broker.sock"
nono why --profile nolabs-ai/pi --extends canvas-render --command render-scene -- scenes/intro.tsx -o intro.mp4
```

For stricter executable pinning, you can set `commands.render-scene.executable`
to your absolute `/home/<user>/.local/bin/render-scene` path and set `sha256` to
the output of `sha256sum ~/.local/bin/render-scene` in your installed copy of
`~/.config/nono/profiles/canvas-render.json`.

## Security boundaries and remaining risk

- The render container runs with `Network=none`, `Pull=never`, `UserNS=nomap`,
  `User=10001:10001`, `DropCapability=ALL`, `NoNewPrivileges=true`,
  `ReadOnly=true`, `ReadOnlyTmpfs=false`, `ImageVolume=ignore`, bounded `tmpfs`,
  CPU/memory/PID limits, `--default-mounts-file=/dev/null`, and
  `RuntimeMaxSec=310`.
- Chromium's internal sandbox is disabled inside the disposable container; the
  container is the isolation boundary.
- Both `canvas-render@.container` and `nono` run under the same host UID. Keep
  write access denied to `~/.local/bin`, `~/.config/containers`,
  `~/.local/share/containers`, `~/.config/systemd`, and `$XDG_RUNTIME_DIR` in
  every agent profile, and do not grant broad write access to `$HOME`.
- Container output is untrusted. Only its byte length and MP4 `ftyp` header are
  checked on the host.
- A shared-kernel container escape remains possible; use an offline VM for
  stronger isolation against actively malicious inputs.

## Tests

```sh
python3 -m unittest discover -s tests -v
node --check renderer/render.mjs
nono profile validate nono/canvas-render.json
```
