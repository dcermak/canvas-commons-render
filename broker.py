#!/usr/bin/python3 -I
"""Single-job rootless Podman broker; socket activated by systemd."""
import os
from pathlib import Path
import pwd
import re
import selectors
import socket
import struct
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from protocol import (FPS, MAX_REQUEST, MAX_SECONDS, MAX_VIDEO, PRESETS,
                      json_bytes, packet, recv_packet, validate)

PODMAN = '/usr/bin/podman'
JOB_TIMEOUT = 300
# Trusted local configuration: image ID, not an agent-selected tag or registry.
IMAGE_FILE = Path('/etc/canvas-render/image-id')


def podman_environment():
    """Use account metadata, never inherited HOME, XDG or Podman overrides.

    Assumes standard rootless storage and a local systemd user manager.
    The broker's own startup environment and the referenced files must still
    be trusted; this is not protection against a compromised user manager.
    """
    uid = os.getuid()
    home = pwd.getpwuid(uid).pw_dir
    runtime = f'/run/user/{uid}'
    return {
        'PATH': '/usr/bin:/bin',
        'HOME': home,
        'XDG_RUNTIME_DIR': runtime,
        'XDG_CONFIG_HOME': str(Path(home) / '.config'),
        'XDG_DATA_HOME': str(Path(home) / '.local/share'),
        'XDG_CACHE_HOME': str(Path(home) / '.cache'),
        'DBUS_SESSION_BUS_ADDRESS': f'unix:path={runtime}/bus',
    }


def command(image, name):
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
        raise ValueError('invalid configured image ID')
    return [PODMAN, '--remote=false', '--default-mounts-file=/dev/null', 'run', '--rm', '--name', name,
            '--pull=never', '--network=none', '--ipc=private', '--pid=private',
            '--userns=nomap', '--user=10001:10001', '--cap-drop=ALL',
            '--security-opt=no-new-privileges', '--read-only', '--read-only-tmpfs=false', '--image-volume=ignore',
            '--http-proxy=false', '--env-host=false', '--memory=6g', '--memory-swap=7g',
            '--cpus=4', '--pids-limit=256', '--shm-size=256m',
            '--tmpfs=/tmp:rw,nosuid,nodev,size=3g,mode=1777',
            '--log-driver=passthrough', '--timeout=290', '--stop-timeout=2',
            '--env=HOME=/tmp', '--env=XDG_CACHE_HOME=/tmp/cache',
            '--env=XDG_CONFIG_HOME=/tmp/config', '--interactive', image]


def pump(proc, request, deadline):
    """Bound output, drain stderr, and feed input without blocking indefinitely."""
    video, logs = bytearray(), bytearray()
    sent = 0
    with selectors.DefaultSelector() as sel:
        for pipe, mode, label in ((proc.stdin, selectors.EVENT_WRITE, 'in'),
                                  (proc.stdout, selectors.EVENT_READ, 'out'),
                                  (proc.stderr, selectors.EVENT_READ, 'err')):
            os.set_blocking(pipe.fileno(), False)
            sel.register(pipe, mode, label)
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('renderer timed out')
            for key, _ in sel.select(remaining):
                pipe = key.fileobj
                if key.data == 'in':
                    try:
                        sent += os.write(pipe.fileno(), request[sent:sent + 65536])
                    except BrokenPipeError:
                        sel.unregister(pipe)
                        pipe.close()
                        continue
                    except BlockingIOError:
                        continue
                    if sent == len(request):
                        sel.unregister(pipe)
                        pipe.close()
                else:
                    try:
                        chunk = os.read(pipe.fileno(), 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        sel.unregister(pipe)
                        pipe.close()
                    elif key.data == 'out':
                        if len(video) + len(chunk) > MAX_VIDEO:
                            raise ValueError('video exceeds output limit')
                        video.extend(chunk)
                    else:
                        logs.extend(chunk)
                        if len(logs) > 65536:
                            del logs[:-65536]
    status = proc.wait(timeout=max(0.01, deadline - time.monotonic()))
    if status != 0:
        # Bounded tail, decoded as data. Client prints escaped text.
        raise RuntimeError(f'renderer exited {status}: {bytes(logs[-1800:]).decode("utf-8", "replace")}')
    if len(video) < 16 or video[4:8] != b'ftyp':
        raise ValueError('renderer did not return an MP4 header')
    return bytes(video)


def render(raw, image):
    name = 'canvas-render-' + uuid.uuid4().hex
    env = podman_environment()
    proc = subprocess.Popen(command(image, name), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd='/', env=env, close_fds=True, start_new_session=True)
    try:
        return pump(proc, raw, time.monotonic() + JOB_TIMEOUT)
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5)
        finally:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                pipe.close()
            if proc.returncode != 0:
                # Killing the CLI is not sufficient to stop a container.
                try:
                    subprocess.run([PODMAN, '--remote=false', 'rm', '--force', '--ignore', name],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, cwd='/', env=env, timeout=15, check=False)
                except subprocess.SubprocessError:
                    pass


def handle(conn, image, render_job=render):
    response_started = False
    try:
        _, uid, _ = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid():
            raise PermissionError('unauthorized peer')
        raw = recv_packet(conn, MAX_REQUEST, time.monotonic() + 20)
        request = validate(raw)
        # Re-encode validated data with resolved preset dimensions; no original JSON ambiguities.
        width, height = PRESETS[request['preset']]
        job = {'width': width, 'height': height, 'fps': FPS, 'maxSeconds': MAX_SECONDS,
               'scenes': request['scenes'], 'files': request['files']}
        video = render_job(json_bytes(job), image)
        if not 0 < len(video) <= MAX_VIDEO:
            raise ValueError('invalid output size')
        conn.settimeout(20)
        response_started = True
        conn.sendall(packet(json_bytes({'status': 'ok'})))
        conn.sendall(struct.pack('!I', len(video)))
        conn.sendall(video)
    except (ValueError, OSError, EOFError, RuntimeError, subprocess.SubprocessError, RecursionError) as exc:
        if response_started:
            return
        try:
            conn.settimeout(2)
            conn.sendall(packet(json_bytes({'status': 'error', 'error': str(exc)[-900:]})))
        except OSError:
            pass


def main():
    if os.getuid() == 0:
        raise SystemExit('refusing to run as root')
    if os.environ.get('LISTEN_PID') != str(os.getpid()) or os.environ.get('LISTEN_FDS') != '1':
        raise SystemExit('start using the systemd user socket')
    image = IMAGE_FILE.read_text().strip()
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
        raise SystemExit('invalid trusted image ID')
    with socket.socket(fileno=3) as listener:
        while True:
            conn, _ = listener.accept()
            with conn:
                handle(conn, image)


if __name__ == '__main__':
    main()
