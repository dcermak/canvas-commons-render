"""Wire format and validation shared by the trusted client and broker."""
import base64
import json
import re
import struct
import time
from pathlib import PurePosixPath

MAX_INPUT = 16 * 1024 * 1024
MAX_REQUEST = 24 * 1024 * 1024
MAX_VIDEO = 64 * 1024 * 1024
MAX_FILES = 128
MAX_HEADER = 8192
FPS = 30
MAX_SECONDS = 30
PRESETS = {'vertical': (1080, 1920), 'landscape': (1920, 1080),
           'square': (1080, 1080), 'preview': (540, 960)}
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


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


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


def validate(raw):
    request = json.loads(raw, object_pairs_hook=unique_pairs)
    if not isinstance(request, dict) or set(request) != {'version', 'preset', 'scenes', 'files'}:
        raise ValueError('invalid request fields')
    if type(request['version']) is not int or request['version'] != 1:
        raise ValueError('unsupported protocol')
    if not isinstance(request['preset'], str) or request['preset'] not in PRESETS:
        raise ValueError('unknown preset')
    scenes, files = request['scenes'], request['files']
    if not isinstance(files, dict):
        raise ValueError('invalid file count')
    validate_layout(scenes, files)
    total = 0
    for value in files.values():
        if not isinstance(value, str):
            raise ValueError('file must be base64')
        total += len(base64.b64decode(value, validate=True))
        if total > MAX_INPUT:
            raise ValueError('input too large')
    return request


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
