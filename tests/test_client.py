import base64
import importlib.machinery
import importlib.util
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

MP4 = b'\x00\x00\x00\x18ftypisom' + b'\x00' * 12
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 24
REPO_ROOT = Path(__file__).resolve().parent.parent
CLIENT_PATH = REPO_ROOT / '.local' / 'bin' / 'render-scene'


def _load_client():
    loader = importlib.machinery.SourceFileLoader('client', str(CLIENT_PATH))
    spec = importlib.util.spec_from_loader('client', loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules['client'] = module
    loader.exec_module(module)
    return module


client = _load_client()


def make_request(**updates):
    obj = {'version': 1, 'preset': 'vertical', 'scenes': ['intro.tsx'],
           'files': {'intro.tsx': base64.b64encode(b'test').decode()}}
    obj.update(updates)
    return client.json_bytes(obj)


class ClientTests(unittest.TestCase):
    def test_valid_layout(self):
        client.validate_layout(['scenes/intro.tsx'], ['scenes/intro.tsx', 'assets/logo.svg'])

    def test_invalid_paths(self):
        for path in ('../secret.ts', '/etc/test.ts', 'a/../b.ts', 'a//b.ts', 'a\\b.ts',
                     'a/node_modules/x.ts', '.hidden.ts', 'foo.ts?scene', 'a/./b.ts',
                     'audio.mp3', 'audio.wav'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                client.path_ok(path)

    def test_layout_rejects_bad_scenes_and_collisions(self):
        for scenes, names in (
            ([], ['intro.tsx']),
            (['assets/logo.svg'], ['assets/logo.svg']),
            (['a/intro.tsx', 'b/intro.tsx'], ['a/intro.tsx', 'b/intro.tsx']),
            (['intro.tsx'], ['intro.tsx', 'intro.ts']),
            (['intro.tsx'], ['intro.tsx', 'intro.tsx/sub.ts']),
            (['missing.tsx'], ['intro.tsx']),
        ):
            with self.subTest(scenes=scenes, names=names), self.assertRaises(ValueError):
                client.validate_layout(scenes, names)

    def test_validate_video_header(self):
        self.assertEqual(client.validate_video(MP4), MP4)
        for bad in (b'', b'short', b'\x00' * 16, b'not-an-mp4-header'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                client.validate_video(bad)

    def test_validate_png_header(self):
        self.assertEqual(client.validate_png(PNG), PNG)
        for bad in (b'', b'\x89PNG\r\n\x1a\n', b'not-a-png-at-all-1234567890'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                client.validate_png(bad)

    def test_parse_snapshots_and_paths(self):
        self.assertIsNone(client.parse_snapshots(None))
        self.assertEqual(client.parse_snapshots('auto'), 'auto')
        self.assertEqual(client.parse_snapshots('0, 2.5, 10, 30'), [0.0, 2.5, 10.0, 30.0])
        for bad in ('', '   ', '-1', '31', 'nan', 'inf', 'abc', ','.join(['0'] * 17)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                client.parse_snapshots(bad)
        out = Path('dir/preview.mp4')
        self.assertEqual(client.snapshot_path(out, 0), Path('dir/preview.snap-0s.png'))
        self.assertEqual(client.snapshot_path(out, 75), Path('dir/preview.snap-2.5s.png'))
        self.assertEqual(client.snapshot_path(out, 900), Path('dir/preview.snap-30s.png'))
        for bad_frame in (-1, 901, True, '0'):
            with self.subTest(bad_frame=bad_frame), self.assertRaises(ValueError):
                client.snapshot_path(out, bad_frame)

    def test_sanitize_error(self):
        raw = 'line1\n\tline2 \x1b[31mred\x1b[0m\r\x07\x7f\x9b'
        cleaned = client.sanitize_error(raw)
        self.assertIn('line1\n\tline2 ', cleaned)
        self.assertNotIn('\x1b', cleaned)
        self.assertNotIn('\r', cleaned)
        self.assertNotIn('\x07', cleaned)
        self.assertNotIn('\x7f', cleaned)
        self.assertNotIn('\x9b', cleaned)

    def test_symlink_and_fifo(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / 'real.ts').write_text('ok')
            (p / 'link.ts').symlink_to('real.ts')
            (p / 'sub').mkdir()
            (p / 'linkdir').symlink_to('sub', target_is_directory=True)
            os.mkfifo(p / 'fifo.ts')
            fd = os.open(tmp, os.O_DIRECTORY | os.O_RDONLY)
            try:
                self.assertEqual(client.read_local(fd, 'real.ts', 2), b'ok')
                with self.assertRaises(ValueError):
                    client.read_local(fd, 'real.ts', 1)
                for name in ('link.ts', 'linkdir/x.ts', 'fifo.ts'):
                    with self.subTest(name=name), self.assertRaises((OSError, ValueError)):
                        client.read_local(fd, name, 32)
            finally:
                os.close(fd)

    def test_check_output_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            client.check_output_path(p / 'new.mp4')
            (p / 'existing.mp4').write_bytes(b'x')
            with self.assertRaises(FileExistsError):
                client.check_output_path(p / 'existing.mp4')
            (p / 'dangling.mp4').symlink_to('missing.mp4')
            with self.assertRaises(FileExistsError):
                client.check_output_path(p / 'dangling.mp4')
            with self.assertRaises(FileNotFoundError):
                client.check_output_path(p / 'no-such-dir' / 'out.mp4')

    def test_submit_roundtrip(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with a, b:
            def fake_container():
                end = time.monotonic() + 2
                raw = client.recv_packet(b, 1024 * 1024, end)
                job = json.loads(raw)
                self.assertEqual(job['preset'], 'vertical')
                self.assertEqual(job['scenes'], ['intro.tsx'])
                b.sendall(client.packet(client.json_bytes({'status': 'ok'})))
                b.sendall(client.packet(MP4))
            t = threading.Thread(target=fake_container)
            t.start()
            video = client.submit(a, make_request(), time.monotonic() + 2)
            t.join(2)
            self.assertFalse(t.is_alive())
            self.assertEqual(video, MP4)

    def test_submit_propagates_renderer_error(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with a, b:
            def fake_container():
                client.recv_packet(b, 1024 * 1024, time.monotonic() + 2)
                b.sendall(client.packet(client.json_bytes({'status': 'error', 'error': 'scene failed'})))
            t = threading.Thread(target=fake_container)
            t.start()
            with self.assertRaisesRegex(RuntimeError, 'scene failed'):
                client.submit(a, make_request(), time.monotonic() + 2)
            t.join(2)

    def test_submit_rejects_oversized_or_non_mp4_output(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with a, b:
            def fake_container():
                client.recv_packet(b, 1024 * 1024, time.monotonic() + 2)
                b.sendall(client.packet(client.json_bytes({'status': 'ok'})))
                b.sendall(client.packet(b'not-an-mp4-header-at-all'))
            t = threading.Thread(target=fake_container)
            t.start()
            with self.assertRaises(ValueError):
                client.submit(a, make_request(), time.monotonic() + 2)
            t.join(2)

        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with a, b:
            def fake_oversized():
                client.recv_packet(b, 1024 * 1024, time.monotonic() + 2)
                b.sendall(client.packet(client.json_bytes({'status': 'ok'})))
                b.sendall(struct.pack('!I', 100) + b'x' * 100)
            t = threading.Thread(target=fake_oversized)
            t.start()
            with patch.object(client, 'MAX_VIDEO', 32), self.assertRaises(ValueError):
                client.submit(a, make_request(), time.monotonic() + 2)
            t.join(2)

    def test_submit_check_mode(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with a, b:
            def fake_container():
                raw = client.recv_packet(b, 1024 * 1024, time.monotonic() + 2)
                job = json.loads(raw)
                self.assertTrue(job['check'])
                b.sendall(client.packet(client.json_bytes({'status': 'ok', 'checked': True})))
            t = threading.Thread(target=fake_container)
            t.start()
            header, video, snaps = client.submit_job(
                a, make_request(check=True), time.monotonic() + 2, check=True
            )
            t.join(2)
            self.assertTrue(header['checked'])
            self.assertIsNone(video)
            self.assertEqual(snaps, [])

    def test_submit_with_snapshots(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with a, b:
            def fake_container():
                raw = client.recv_packet(b, 1024 * 1024, time.monotonic() + 2)
                job = json.loads(raw)
                self.assertEqual(job['snapshots'], [0.0, 5.0])
                b.sendall(client.packet(client.json_bytes({
                    'status': 'ok',
                    'duration': 10.0,
                    'fps': 30,
                    'snapshots': [{'frame': 0, 'time': 0.0}, {'frame': 150, 'time': 5.0}],
                })))
                b.sendall(client.packet(MP4))
                b.sendall(client.packet(PNG))
                b.sendall(client.packet(PNG))
            t = threading.Thread(target=fake_container)
            t.start()
            _, video, snaps = client.submit_job(
                a, make_request(snapshots=[0.0, 5.0]), time.monotonic() + 2, expect_snapshots=True
            )
            t.join(2)
            self.assertEqual(video, MP4)
            self.assertEqual(snaps, [(0, PNG), (150, PNG)])

    def test_submit_rejects_unexpected_or_bad_snapshots(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with a, b:
            def fake_unexpected():
                client.recv_packet(b, 1024 * 1024, time.monotonic() + 2)
                b.sendall(client.packet(client.json_bytes({
                    'status': 'ok', 'snapshots': [{'frame': 0, 'time': 0.0}],
                })))
                b.sendall(client.packet(MP4))
                b.sendall(client.packet(PNG))
            t = threading.Thread(target=fake_unexpected)
            t.start()
            with self.assertRaisesRegex(ValueError, 'unexpected snapshots'):
                client.submit_job(a, make_request(), time.monotonic() + 2, expect_snapshots=False)
            t.join(2)

        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with a, b:
            def fake_bad_png():
                client.recv_packet(b, 1024 * 1024, time.monotonic() + 2)
                b.sendall(client.packet(client.json_bytes({
                    'status': 'ok', 'snapshots': [{'frame': 0, 'time': 0.0}],
                })))
                b.sendall(client.packet(MP4))
                b.sendall(client.packet(b'not-a-valid-png-payload-at-all'))
            t = threading.Thread(target=fake_bad_png)
            t.start()
            with self.assertRaisesRegex(ValueError, 'PNG'):
                client.submit_job(
                    a, make_request(snapshots=[0.0]), time.monotonic() + 2, expect_snapshots=True
                )
            t.join(2)

    def test_send_request_busy_retry_and_exhaustion(self):
        class ConnectedSocket:
            def __init__(self, sock):
                self._sock = sock

            def connect(self, _addr):
                return None

            def __enter__(self):
                self._sock.__enter__()
                return self

            def __exit__(self, *exc):
                return self._sock.__exit__(*exc)

            def __getattr__(self, name):
                return getattr(self._sock, name)

        def make_fake_socket_factory(behaviors):
            pairs = [(behavior, *socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM))
                     for behavior in behaviors]
            it = iter(pairs)
            threads = []

            def factory(*_args, **_kwargs):
                behavior, a, b = next(it)

                def peer():
                    with b:
                        if behavior == 'reset':
                            return
                        client.recv_packet(b, 1024 * 1024, time.monotonic() + 2)
                        b.sendall(client.packet(client.json_bytes({'status': 'ok'})))
                        b.sendall(client.packet(MP4))

                t = threading.Thread(target=peer)
                t.start()
                threads.append(t)
                return ConnectedSocket(a)

            return factory, threads

        factory, threads = make_fake_socket_factory(['reset', 'reset', 'ok'])
        with patch.object(client.socket, 'socket', side_effect=factory):
            _, video, _ = client.send_request(
                '/unused/broker.sock', make_request(), time.monotonic() + 5,
                retries=3, retry_delay=0.02,
            )
        for t in threads:
            t.join(2)
        self.assertEqual(video, MP4)

        factory2, threads2 = make_fake_socket_factory(['reset', 'reset', 'reset'])
        with patch.object(client.socket, 'socket', side_effect=factory2):
            with self.assertRaisesRegex(RuntimeError, 'renderer busy'):
                client.send_request(
                    '/unused/broker.sock', make_request(), time.monotonic() + 5,
                    retries=2, retry_delay=0.02,
                )
        for t in threads2:
            t.join(2)

    def test_node_fd3_disconnect_cancellation(self):
        """Verify Node detects client disconnect after sock.resume()."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        node_code = r"""
import net from 'node:net';
const sock = new net.Socket({fd: 3, readable: true, writable: true});
function recvPacket(s, limit) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0, expected = null;
    const done = (fn, v) => { s.off('data', onData); s.off('end', onEnd); s.off('error', onErr); fn(v); };
    const onErr = e => done(reject, e);
    const onEnd = () => done(reject, Error('truncated'));
    const onData = c => {
      chunks.push(c); total += c.length;
      if (expected === null && total >= 4) expected = Buffer.concat(chunks).readUInt32BE(0);
      if (expected !== null && total === 4 + expected) {
        s.pause();
        done(resolve, Buffer.concat(chunks).subarray(4, 4 + expected));
      }
    };
    s.on('data', onData); s.on('end', onEnd); s.on('error', onErr);
  });
}
await recvPacket(sock, 1024 * 1024);
await new Promise(resolve => {
  sock.once('end', resolve);
  sock.once('close', resolve);
  sock.resume();
});
process.exit(42);
"""
        def preexec():
            os.dup2(b.fileno(), 3)
            os.set_inheritable(3, True)
        proc = subprocess.Popen(['node', '--input-type=module', '-e', node_code],
                                pass_fds=(3,), preexec_fn=preexec)
        b.close()
        try:
            a.sendall(client.packet(make_request()))
            time.sleep(0.1)
            a.close()
            self.assertEqual(proc.wait(timeout=3), 42)
        finally:
            a.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_quadlet_and_nono_policy_files(self):
        quadlet_dir = REPO_ROOT / '.config' / 'containers' / 'systemd' / 'canvas-render'
        container = (quadlet_dir / 'canvas-render@.container').read_text()
        for expected in ('Image=canvas-render.build', 'Pull=never', 'Network=none',
                         'UserNS=nomap', 'DropCapability=ALL', 'NoNewPrivileges=true',
                         'ReadOnly=true', 'RuntimeMaxSec=310'):
            self.assertIn(expected, container)
        build = (quadlet_dir / 'canvas-render.build').read_text()
        self.assertIn('ImageTag=localhost/canvas-render:local', build)
        self.assertIn('SetWorkingDirectory=unit', build)
        policy = json.loads((REPO_ROOT / '.config' / 'nono' / 'profiles' / 'canvas-render.json').read_text())
        self.assertEqual(policy['linux']['af_unix_mediation'], 'pathname')
        self.assertIn('render-scene', policy['command_policies']['commands'])

    def test_node_fd3_protocol_compatibility(self):
        """Verify Node's net.Socket({fd: 3}) framing matches render-scene over AF_UNIX."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        node_code = r"""
import net from 'node:net';
const sock = new net.Socket({fd: 3, readable: true, writable: true});
function recvPacket(s, limit) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0, expected = null;
    const done = (fn, v) => { s.off('data', onData); s.off('end', onEnd); s.off('error', onErr); fn(v); };
    const onErr = e => done(reject, e);
    const onEnd = () => done(reject, Error('truncated'));
    const onData = c => {
      chunks.push(c); total += c.length;
      if (expected === null && total >= 4) {
        expected = Buffer.concat(chunks).readUInt32BE(0);
        if (expected === 0 || expected > limit) return done(reject, Error('bad length'));
      }
      if (expected !== null && total >= 4 + expected) {
        s.pause();
        done(resolve, Buffer.concat(chunks).subarray(4, 4 + expected));
      }
    };
    s.on('data', onData); s.on('end', onEnd); s.on('error', onErr);
  });
}
async function sendPacket(s, buf) {
  const h = Buffer.allocUnsafe(4); h.writeUInt32BE(buf.length, 0);
  for (const p of [h, buf]) if (!s.write(p)) await new Promise((r, j) => { s.once('drain', r); s.once('error', j); });
}
const raw = await recvPacket(sock, 1024 * 1024);
const req = JSON.parse(raw.toString('utf8'));
if (req.preset !== 'preview') throw Error('unexpected preset');
await sendPacket(sock, Buffer.from(JSON.stringify({status: 'ok'})));
await sendPacket(sock, Buffer.from(process.env.TEST_MP4, 'base64'));
await new Promise(resolve => sock.end(resolve));
"""
        def preexec():
            os.dup2(b.fileno(), 3)
            os.set_inheritable(3, True)
        env = {**os.environ, 'TEST_MP4': base64.b64encode(MP4).decode('ascii')}
        proc = subprocess.Popen(['node', '--input-type=module', '-e', node_code],
                                pass_fds=(3,), preexec_fn=preexec, env=env)
        b.close()
        try:
            with a:
                video = client.submit(a, make_request(preset='preview'), time.monotonic() + 5)
            self.assertEqual(video, MP4)
            self.assertEqual(proc.wait(timeout=5), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


if __name__ == '__main__':
    unittest.main()
