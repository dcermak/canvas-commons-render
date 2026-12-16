# Canvas Commons rendering broker

A small Linux/rootless-Podman renderer for coding agents. The Python client and
broker use only the standard library. Run installation and image builds yourself,
**outside nono**, from a directory the agent cannot modify. This is a prototype,
not a security-certified service.

## Design

```
agent -> render-scene (nono command sandbox)
      -> Unix socket (length-prefixed JSON containing selected source bytes)
      -> trusted systemd user broker
      -> fixed rootless Podman image ID (job on stdin)
      -> Vite + headless Chromium + Canvas Commons -> PNG frames -> FFmpeg
      -> MP4 on stdout -> broker -> client -> new local file
```

No project bind mounts, no output mounts, no Podman socket, no host browser,
no runtime npm installs. Only selected files are transferred. Multi-scene
projects and local relative imports work through explicit `--include` files.
The broker does not read client-provided filesystem paths or write results to
host paths. The client writes the result within its own filesystem policy.

## Installation (trusted operator)

Requires Tumbleweed or compatible Linux, recent rootless Podman with cgroups v2,
subuid/subgid allocation, systemd user manager, Python 3 and a working user bus.
The scripts assume `/usr/bin/podman` and `/usr/bin/python3`, the standard
`/run/user/<uid>` runtime directory and standard XDG directories under the
account home from the passwd database. The broker will not inherit custom
XDG/storage overrides. Build and inspect using the same account and environment.
Define this helper in your trusted operator shell (not in the agent sandbox):

```sh
uid=$(id -u)
account_home=$(getent passwd "$uid" | cut -d: -f6)
trusted_podman() {
  env -i PATH=/usr/bin:/bin HOME="$account_home" \
    XDG_RUNTIME_DIR="/run/user/$uid" \
    XDG_CONFIG_HOME="$account_home/.config" \
    XDG_DATA_HOME="$account_home/.local/share" \
    XDG_CACHE_HOME="$account_home/.cache" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
    /usr/bin/podman --remote=false "$@"
}
```

If you use custom storage or XDG directories, explicitly review and configure
those paths in the trusted broker and helper; never forward ambient overrides.

1. Generate a dependency lock in a disposable **build-time** container. Review it
   and retain it before building the image; no agent-controlled files should
   enter this step. Pin the BCI digest as well for reproducible builds.

   ```sh
   trusted_podman run --rm --userns=keep-id --user "$(id -u):$(id -g)" \
     -e HOME=/tmp -v "$PWD/renderer:/work:Z" -w /work \
     --entrypoint /usr/bin/npm registry.opensuse.org/opensuse/bci/nodejs:24 \
     install --package-lock-only --ignore-scripts --no-audit --no-fund
   trusted_podman build -t localhost/canvas-render:local .
   ```

   The Containerfile can also resolve dependencies at build time without a lock,
   but do not use that mode for an unattended agent deployment. It deliberately
   does not add Packman or other third-party RPM repositories. Direct npm
   dependencies are version-pinned; transitive dependencies need the lock.

2. Install trusted scripts and units, and pin the **local image ID**. Run Podman
   as your normal user; only installation of files uses sudo.

   ```sh
   # For an existing installation, stop the socket and service first:
   # systemctl --user stop canvas-render.socket canvas-render.service
   sudo install -d -m 0755 /usr/local/libexec/canvas-render /etc/canvas-render /etc/systemd/user
   sudo install -m 0644 protocol.py /usr/local/libexec/canvas-render/
   sudo install -m 0755 client.py broker.py /usr/local/libexec/canvas-render/
   sudo ln -sfn /usr/local/libexec/canvas-render/client.py /usr/local/bin/render-scene
   sudo install -m 0644 systemd/canvas-render.service systemd/canvas-render.socket /etc/systemd/user/
   # Podman typically returns a bare 64-character ID. Normalize once and
   # reject unexpected output before changing the trusted configuration.
   image_id=$(trusted_podman image inspect --format '{{.Id}}' localhost/canvas-render:local) || exit 1
   image_id=${image_id#sha256:}
   case "$image_id" in
     ''|*[!0-9a-f]*) echo 'Invalid image ID' >&2; exit 1 ;;
   esac
   [ "${#image_id}" -eq 64 ] || { echo 'Invalid image ID length' >&2; exit 1; }
   printf 'sha256:%s\n' "$image_id" | sudo tee /etc/canvas-render/image-id >/dev/null
   sudo chmod 0644 /etc/canvas-render/image-id
   systemctl --user daemon-reload
   systemctl --user enable --now canvas-render.socket
   ```

   The service refuses to run as root. To update the image, build and review a new
   image, update the image ID and `systemctl --user restart canvas-render.service`.
   When upgrading an existing deployment, stop both the socket and service
   before replacing trusted files, then reload the manager and re-enable the
   socket. Otherwise the old broker process may continue using the old code.

3. Smoke test from the included example directory, outside nono first:

   ```sh
   cd example
   render-scene scenes/intro.tsx --preset preview -o intro.mp4
   ffprobe -v error -show_streams intro.mp4
   journalctl --user -u canvas-render.service
   ```

## Agent usage

From the project's source directory:

```sh
render-scene scenes/intro.tsx --preset vertical -o intro.mp4
render-scene scenes/intro.tsx scenes/outro.tsx \
  --include components/terminal.tsx --include assets/logo.svg \
  --preset landscape -o full.mp4
```

Pass every local import/asset as a separate `--include`; this version does not
recursively discover imports, run package managers, or accept project configs.
Scene files must default-export a Canvas Commons scene (`makeScene2D`), not a
project. The renderer creates its own project and Vite configuration. Scene
basenames must be unique. For a larger existing project, run from its `src/`
folder to preserve relative imports. The output must not already exist.

Presets: `vertical` 1080x1920, `landscape` 1920x1080, `square` 1080x1080,
`preview` 540x960, all 30 FPS. One active job, maximum 16 scenes, 128 files,
16 MiB decoded input, 64 MiB output, 30 seconds timeline (longer timelines are
rejected based on preview duration; dimension-dependent timelines may be clipped
at the limit), 290 seconds container lifetime / 300 seconds broker deadline.
Audio is not exported in this first version. H.264 is preferred if available;
otherwise standard FFmpeg's MPEG-4 Part 2 is used inside the MP4 container.
For social media compatibility install a trusted H.264-capable FFmpeg build
and rebuild the image. No external codec repository is enabled automatically.

## nono integration (configure after the smoke test)

The client is the sole brokered executable: `/usr/local/bin/render-scene`
(resolves to the installed root-owned Python script). Give it read access only to
the project source, write access only to the desired output directory, and
pathname AF_UNIX connect access only to
`/run/user/<uid>/canvas-render/broker.sock`. Do not grant the command any extra
credentials, general network, Podman access, user bus, or broader home access.
Ensure Python's isolated invocation and the trusted protocol module are permitted.
Prefer executable hash verification where available.

Enable `linux.af_unix_mediation = "pathname"` on the relevant nono profiles.
The general agent sandbox should not be able to connect to the rendering socket
or other host sockets; only the command invocation sandbox should. Verify using
`nono why --profile <profile> --unix-socket <absolute-socket-path>` and a live
positive/negative test. See the upstream nono security model and flag docs:
https://github.com/nolabs-ai/nono/blob/main/docs/cli/internals/security-model.mdx
https://github.com/nolabs-ai/nono/blob/main/docs/cli/usage/flags.mdx

### Mandatory same-user protection (both agent and command sandbox)

Use a positive write allowlist (project/output only), not a broad writable
home directory with assumed exceptions. Verify that neither the agent nor the
client command can create, modify, rename, delete, or replace these paths,
including their ancestors and any alternative location referenced by trusted
configuration. Here `~` is the account home and `$R` is `/run/user/<uid>`.

| Deny writes to | Why |
| --- | --- |
| `/usr/local/libexec/canvas-render/`, `/usr/local/bin/render-scene`, `/etc/canvas-render/`, `/etc/systemd/user/` | Trusted executable, image ID and units |
| `~/.config/systemd/`, `~/.local/share/systemd/`, `$R/systemd/`, `$R/user.systemd/` if present | User units, drop-ins, transient units, generators and manager state |
| `~/.config/environment.d/`, `~/.config/autostart/`, user startup files and other host-executed configuration | Environment injection or code execution outside nono |
| `~/.config/containers/`, `~/.local/share/containers/`, `~/.cache/containers/` | Podman configuration, registries, mounts, storage, image layers and caches |
| `$R/containers/`, `$R/libpod/`, `$R/podman/`, `$R/canvas-render/` | Rootless runtime state and broker socket replacement |
| `/etc/containers/`, `/usr/share/containers/`, configured OCI hook directories, helper binaries, all non-default storage/config paths | Effective runtime configuration and trusted helpers |

Do not permit direct use of `podman`, `docker`, `buildah`, `skopeo`, `crun`,
`runc`, `systemctl`, `systemd-run`, or `busctl` (including copied executables,
wrappers, or equivalent APIs). A command-name denylist alone is not a security
boundary: arbitrary Python or another interpreter can speak D-Bus or call
runtime APIs. Deny connections to the user/system D-Bus and systemd private
manager sockets (`$R/bus`, `$R/systemd/private`, `/run/dbus/system_bus_socket`),
Podman/Docker sockets (`$R/podman/podman.sock`, `/run/podman/podman.sock`,
`/run/docker.sock`) and other host IPC, including abstract sockets where
applicable. Only the brokered client gets the rendering socket. Block ptrace,
process memory access and cross-sandbox signaling as well. Prevent agents from
altering any user-manager environment, not just Podman's environment.

Before enabling autonomous use, inspect the effective unit and load paths
(`systemctl --user cat canvas-render.service canvas-render.socket`,
`systemd-analyze --user unit-paths`) and `trusted_podman info --debug` from the
trusted operator shell. Check all actual storage, hook, executable and unit
paths, including alternate XDG paths used by the user manager. Test denial of
writes, runtime execution and socket connections from **both** nono contexts,
without modifying real configuration or issuing destructive host commands.
Do not enable the broker if these checks fail. A pinned local image ID does
not reverify the unpacked storage layers on each invocation.

No version-specific command policy is supplied: use the schema from the installed
nono version. A policy which permits arbitrary Python with the client's socket or
wider file privileges is not equivalent to granting this specific executable.

## Security boundaries and remaining risk

- Rootless Podman, private PID and IPC namespaces, `--network=none`, no host UID
  mapping (`nomap`), all capabilities dropped, no-new-privileges, read-only image,
  bounded tmpfs, CPU/memory/PID constraints, no image pulls, and no default
  subscription mounts (`--default-mounts-file=/dev/null`). The latter is a hidden
  Podman flag; if unsupported, fail closed and investigate rather than removing it.
- Chromium's own sandbox is intentionally disabled inside the disposable container.
  The container, not the browser, is the isolation boundary. All Vite processing,
  browser execution, and media encoding take place there.
- The service uses same-user rootless Podman, so nono must deny writes to the
  broker/client installation, service configuration and environment, Podman
  storage/configuration, OCI hooks and helper executables. It must also block
  interference with host processes (ptrace, signals, etc.) and user D-Bus.
  Unix peer credentials authenticate the UID, **not the agent identity**. Any
  unsandboxed process of that UID can submit jobs. No secrets should be granted
  to the client or transmitted to the renderer. The broker now passes a fixed,
  minimal environment to Podman for both rendering and cleanup, including the
  local user bus for rootless systemd cgroups. It derives HOME from passwd and
  runtime/XDG paths from fixed conventions; it never merges `os.environ`.
  This does not sanitize the broker's own pre-start environment or protect a
  compromised user manager. The manager, its environment, and effective Podman
  configuration/storage must remain outside the agent's control.
- Audit effective Podman settings before use: containers.conf may inject mounts,
  devices, environment, OCI hooks, or insecure defaults independently of explicit
  CLI flags. Inspect a test container's actual OCI mounts/devices and namespaces
  and assert no host credentials/sockets are exposed. A dedicated service account
  with separate Podman storage is stronger; this same-user prototype avoids that
  setup complexity but does not provide equivalent isolation.
- Container output is **untrusted**. Only its byte length and MP4 magic are checked
  on the host. A malicious scene can forge media; don't automatically decode it in
  a privileged host process. The broker never extracts archives or parses media.
- A hostile workload may consume its full quota repeatedly or block other jobs.
  One active job, bounded buffers, deadlines, and an external cleanup command
  limit impact, but this is not multi-tenant scheduling or a full rate limiter.
  A shared-kernel container escape remains possible. Use an offline VM for stronger
  isolation against actively malicious inputs.

## Tests and verification status

```sh
python3 -m unittest discover -s tests -v
node --check renderer/render.mjs
sh -n renderer/entrypoint.sh
```

18 host-side tests pass, including request validation, traversal, symlink/FIFO
rejection, socket round-trip with a fake renderer, bounded output, timeout,
strict image IDs and fixed subprocess environments (including failure cleanup).
JS and shell syntax checks pass. No Podman is available in the authoring
environment, so the image build, dependency resolution, actual MP4 generation,
rootless flags, systemd units and nono integration have **not** been verified
end to end. A package lock is not bundled. Do not grant autonomous rendering
until you have smoke-tested those parts and inspected effective container mounts.

Renderer implementation references: Canvas Commons v0.4.0 project/scene model,
image sequence exporter, and renderer event API:
https://canvascommons.io/docs/quickstart/
https://github.com/canvas-commons/canvas-commons/blob/main/packages/core/src/app/Renderer.ts
https://github.com/canvas-commons/canvas-commons/blob/main/packages/core/src/app/ImageExporter.ts
