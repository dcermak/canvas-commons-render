#!/usr/bin/python3 -I
"""Submit only bytes from files explicitly selected by the caller."""
import argparse
import base64
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import stat
import struct
import sys
import time

MAX_INPUT = 16 * 1024 * 1024
MAX_VIDEO = 64 * 1024 * 1024
MAX_FILES = 128
MAX_HEADER = 8192
PRESETS = ('vertical', 'landscape', 'square', 'preview')
SUFFIXES = {'.ts', '.tsx', '.js', '.jsx', '.json', '.meta', '.svg', '.png',
            '.jpg', '.jpeg', '.webp', '.woff', '.woff2', '.ttf', '.otf'}
SEGMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z')


def path_ok(name):
    if not isinstance(name, str) or len(name) > 240:
        raise ValueError('invalid filename')
    parts = name.split('/')
    if any(not SEGMENT.fullmatch(p) or p.lower() == 'node_modules' for p in parts):
        raise ValueError('invalid path component')
    if PurePosixPath(name).suffix not in SUFFIXES:
        raise ValueError('unsupported file extension')
    return name


def validate_layout(scenes, file_names):
    if not isinstance(file_names, (dict, list, set)) or not 1 <= len(file_names) <= MAX_FILES:
        raise ValueError('invalid file count')
    if not isinstance(scenes, list) or not 1 <= len(scenes) <= 16:
        raise ValueError('invalid scene count')
    names = set(file_names)
    for name in names:
        path_ok(name)
        parts = name.split('/')
        if any('/'.join(parts[:i]) in names for i in range(1, len(parts))):
            raise ValueError('file/directory collision')
    seen = set()
    stems = set()
    for scene in scenes:
        path_ok(scene)
        p = PurePosixPath(scene)
        if scene not in names or p.suffix not in {'.ts', '.tsx', '.js', '.jsx'}:
            raise ValueError('missing or invalid scene')
        if scene in seen or p.stem in stems:
            raise ValueError('duplicate scene or scene basename')
        if any(str(p.with_suffix(ext)) in names for ext in ('.tsx', '.ts', '.jsx', '.js') if ext != p.suffix):
            raise ValueError('ambiguous scene extension')
        seen.add(scene)
        stems.add(p.stem)


def check_output_path(output):
    if output.exists() or output.is_symlink():
        raise FileExistsError(f'output already exists: {output}')
    if not output.parent.is_dir():
        raise FileNotFoundError(f'output directory does not exist: {output.parent}')


def validate_video(video):
    if len(video) < 16 or video[4:8] != b'ftyp':
        raise ValueError('renderer did not return an MP4 header')
    return video


def _read_exact(sock, size, deadline):
    result = bytearray()
    while len(result) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('protocol deadline exceeded')
        sock.settimeout(remaining)
        chunk = sock.recv(min(size - len(result), 65536))
        if not chunk:
            raise EOFError('truncated message')
        result.extend(chunk)
    return bytes(result)


def recv_packet(sock, limit, deadline):
    size, = struct.unpack('!I', _read_exact(sock, 4, deadline))
    if not 0 < size <= limit:
        raise ValueError('invalid packet length')
    return _read_exact(sock, size, deadline)


def packet(data):
    return struct.pack('!I', len(data)) + data


def json_bytes(obj):
    return json.dumps(obj, separators=(',', ':'), ensure_ascii=True).encode('ascii')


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


def submit(conn, request, deadline):
    conn.sendall(packet(request))
    response = json.loads(recv_packet(conn, MAX_HEADER, deadline))
    if response.get('status') != 'ok':
        raise RuntimeError(response.get('error', 'render failed'))
    return validate_video(recv_packet(conn, MAX_VIDEO, deadline))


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
        # Generous deadline covers an automatic first-time Quadlet image build.
        video = submit(conn, request, time.monotonic() + 600)
    # Client writes under its own nono permissions.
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
