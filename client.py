#!/usr/bin/python3 -I
"""Submit only bytes from files explicitly selected by the caller."""
import argparse
import base64
import json
import os
from pathlib import Path
import socket
import stat
import sys
import time

# -I ignores PYTHONPATH and the current directory. This directory must be trusted.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from protocol import (MAX_INPUT, MAX_HEADER, MAX_VIDEO, PRESETS,
                      json_bytes, packet, path_ok, recv_packet, validate_layout)


def read_local(root_fd, name, limit):
    path_ok(name)
    parts = name.split('/')
    fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(leaf, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('only regular files are supported')
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError('input too large')
            return data
    finally:
        os.close(fd)


def check_output_path(output):
    if output.exists() or output.is_symlink():
        raise FileExistsError(f'output already exists: {output}')
    if not output.parent.is_dir():
        raise FileNotFoundError(f'output directory does not exist: {output.parent}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('scenes', nargs='+', help='scene files relative to cwd, in playback order')
    parser.add_argument('--include', action='append', default=[], metavar='FILE', help='extra source or asset; repeatable')
    parser.add_argument('--preset', choices=PRESETS, default='vertical')
    parser.add_argument('-o', '--output', required=True, type=Path, help='new MP4 file; refuses overwrite')
    args = parser.parse_args()
    check_output_path(args.output)
    names = list(dict.fromkeys(args.scenes + args.include))
    validate_layout(args.scenes, names)
    files = {}
    remaining = MAX_INPUT
    root_fd = os.open('.', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in names:
            data = read_local(root_fd, name, remaining)
            remaining -= len(data)
            files[name] = base64.b64encode(data).decode('ascii')
    finally:
        os.close(root_fd)
    request = json_bytes(dict(version=1, preset=args.preset, scenes=args.scenes, files=files))
    # No socket override from arguments or environment.
    address = f'/run/user/{os.getuid()}/canvas-render/broker.sock'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(30)
        conn.connect(address)
        conn.sendall(packet(request))
        deadline = time.monotonic() + 390
        response = json.loads(recv_packet(conn, MAX_HEADER, deadline))
        if response.get('status') != 'ok':
            raise RuntimeError(response.get('error', 'render failed'))
        video = recv_packet(conn, MAX_VIDEO, deadline)
    # Client writes under its own nono permissions, never the broker's.
    with args.output.open('xb') as stream:
        stream.write(video)
    print(f'{args.output} ({len(video):,} bytes)')


if __name__ == '__main__':
    try:
        main()
    except (OSError, EOFError, ValueError, RuntimeError) as exc:
        # Escape control characters from untrusted errors before printing.
        print(f'render-scene: {str(exc)!r}', file=sys.stderr)
        sys.exit(1)
