import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import broker
import client
import protocol

IMAGE = 'sha256:' + 'a' * 64
MP4 = b'\x00\x00\x00\x18ftypisom' + b'\x00' * 12


def request(**updates):
    obj = {'version': 1, 'preset': 'vertical', 'scenes': ['intro.tsx'],
           'files': {'intro.tsx': base64.b64encode(b'test').decode()}}
    obj.update(updates)
    return protocol.json_bytes(obj)


class ProtocolTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(protocol.validate(request())['preset'], 'vertical')

    def test_invalid_paths(self):
        for path in ('../secret.ts', '/etc/test.ts', 'a/../b.ts', 'a//b.ts', 'a\\b.ts',
                     'a/node_modules/x.ts', '.hidden.ts', 'foo.ts?scene', 'a/./b.ts'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                protocol.validate(request(scenes=[path], files={path: 'dGVzdA=='}))

    def test_reject_arbitrary_podman_parameters(self):
        with self.assertRaises(ValueError):
            protocol.validate(request(podman_args=['--privileged']))

    def test_reject_invalid_base64(self):
        with self.assertRaises(ValueError):
            protocol.validate(request(files={'intro.tsx': '!'}))

    def test_duplicate_json_key(self):
        with self.assertRaises(ValueError):
            protocol.validate(b'{"version":1,"version":1}')

    def test_ambiguous_scene(self):
        with self.assertRaises(ValueError):
            protocol.validate(request(files={'intro.tsx': '', 'intro.ts': ''}))

    def test_fixed_command(self):
        args = broker.command(IMAGE, 'test-job')
        self.assertIn('--network=none', args)
        self.assertIn('--userns=nomap', args)
        self.assertIn('--pull=never', args)
        self.assertFalse(any(a.startswith(('--volume', '--mount', '--privileged')) for a in args))
        with self.assertRaises(ValueError):
            broker.command('--privileged', 'test-job')

    def test_strict_image_id(self):
        for image in ('a' * 64, 'sha256:' + 'A' * 64, 'sha256:' + 'a' * 63,
                      'sha256:' + 'a' * 65, 'sha256:sha256:' + 'a' * 64):
            with self.subTest(image=image), self.assertRaises(ValueError):
                broker.command(image, 'test-job')
        self.assertEqual(broker.command(IMAGE, 'test-job')[-1], IMAGE)

    def test_input_size(self):
        with patch.object(protocol, 'MAX_INPUT', 2), self.assertRaises(ValueError):
            protocol.validate(request())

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
                for name in ('link.ts', 'linkdir/x.ts', 'fifo.ts'):
                    with self.subTest(name=name), self.assertRaises((OSError, ValueError)):
                        client.read_local(fd, name, 32)
            finally:
                os.close(fd)

    def test_validate_layout_rejects_bad_scenes_and_collisions(self):
        protocol.validate_layout(['scenes/intro.tsx'], ['scenes/intro.tsx', 'assets/logo.svg'])
        for scenes, names in (
            (['assets/logo.svg'], ['assets/logo.svg']),
            (['a/intro.tsx', 'b/intro.tsx'], ['a/intro.tsx', 'b/intro.tsx']),
            (['intro.tsx'], ['intro.tsx', 'intro.tsx/sub.ts']),
        ):
            with self.subTest(scenes=scenes, names=names), self.assertRaises(ValueError):
                protocol.validate_layout(scenes, names)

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


class BrokerTests(unittest.TestCase):
    def test_podman_environment_ignores_ambient_overrides(self):
        hostile = {key: '/untrusted' for key in (
            'PATH', 'HOME', 'XDG_RUNTIME_DIR', 'XDG_CONFIG_HOME',
            'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'DBUS_SESSION_BUS_ADDRESS',
            'STORAGE_DRIVER', 'STORAGE_OPTS', 'CONTAINERS_CONF',
            'CONTAINERS_STORAGE_CONF', 'CONTAINER_HOST', 'LD_PRELOAD',
            'HTTP_PROXY', 'SSH_AUTH_SOCK', 'UNEXPECTED_VARIABLE')}
        with patch.dict(os.environ, hostile, clear=True), \
             patch.object(broker.os, 'getuid', return_value=1234), \
             patch.object(broker.pwd, 'getpwuid', return_value=Mock(pw_dir='/home/render')):
            self.assertEqual(broker.podman_environment(), {
                'PATH': '/usr/bin:/bin', 'HOME': '/home/render',
                'XDG_RUNTIME_DIR': '/run/user/1234',
                'XDG_CONFIG_HOME': '/home/render/.config',
                'XDG_DATA_HOME': '/home/render/.local/share',
                'XDG_CACHE_HOME': '/home/render/.cache',
                'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/1234/bus',
            })

    def test_render_uses_fixed_environment_and_skips_rm_on_clean_exit(self):
        env = broker.podman_environment()
        proc = Mock(returncode=0)
        proc.poll.return_value = 0
        with patch.dict(os.environ, {'STORAGE_DRIVER': 'malicious'}), \
             patch.object(broker.subprocess, 'Popen', return_value=proc) as start, \
             patch.object(broker.subprocess, 'run') as cleanup, \
             patch.object(broker, 'pump', return_value=MP4):
            self.assertEqual(broker.render(request(), IMAGE), MP4)
        self.assertEqual(start.call_args.kwargs['env'], env)
        cleanup.assert_not_called()

    def test_failed_render_cleanup_uses_fixed_environment(self):
        env = broker.podman_environment()
        proc = Mock(returncode=-9)
        proc.poll.return_value = None
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': '/untrusted'}), \
             patch.object(broker.subprocess, 'Popen', return_value=proc) as start, \
             patch.object(broker.subprocess, 'run') as cleanup, \
             patch.object(broker, 'pump', side_effect=TimeoutError('timed out')):
            with self.assertRaises(TimeoutError):
                broker.render(request(), IMAGE)
        proc.kill.assert_called_once()
        self.assertEqual(start.call_args.kwargs['env'], env)
        self.assertEqual(cleanup.call_args.kwargs['env'], env)
        self.assertEqual(cleanup.call_args.args[0][-1], start.call_args.args[0][start.call_args.args[0].index('--name') + 1])

    def test_cleanup_failure_does_not_mask_render_error(self):
        proc = Mock(returncode=-9)
        proc.poll.return_value = None
        with patch.object(broker.subprocess, 'Popen', return_value=proc), \
             patch.object(broker.subprocess, 'run', side_effect=subprocess.TimeoutExpired('podman', 15)), \
             patch.object(broker, 'pump', side_effect=TimeoutError('timed out')):
            with self.assertRaises(TimeoutError):
                broker.render(request(), IMAGE)

    def exchange(self, raw, render):
        a, b = socket.socketpair()
        with a, b:
            t = threading.Thread(target=broker.handle, args=(b, IMAGE, render))
            t.start()
            a.sendall(protocol.packet(raw))
            end = time.monotonic() + 2
            reply = json.loads(protocol.recv_packet(a, protocol.MAX_HEADER, end))
            video = protocol.recv_packet(a, protocol.MAX_VIDEO, end) if reply['status'] == 'ok' else None
            t.join(2)
            self.assertFalse(t.is_alive())
            return reply, video

    def test_roundtrip(self):
        def fake(raw, image):
            self.assertEqual(image, IMAGE)
            job = json.loads(raw)
            self.assertEqual(job['scenes'], ['intro.tsx'])
            self.assertEqual((job['width'], job['height']), (1080, 1920))
            self.assertEqual((job['fps'], job['maxSeconds']), (protocol.FPS, protocol.MAX_SECONDS))
            return MP4
        reply, video = self.exchange(request(), fake)
        self.assertEqual(reply, {'status': 'ok'})
        self.assertEqual(video, MP4)

    def test_invalid_not_rendered(self):
        def fake(*args):
            self.fail('invalid request reached renderer')
        reply, _ = self.exchange(request(preset='--privileged'), fake)
        self.assertEqual(reply['status'], 'error')

    def process(self, code, payload=b'x', limit=2):
        with subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
            try:
                return broker.pump(p, payload, time.monotonic() + limit)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()

    def test_pump(self):
        self.assertEqual(self.process(f'import sys; sys.stdin.buffer.read(); sys.stderr.write("x" * 100000); sys.stdout.buffer.write({MP4!r})'), MP4)

    def test_pump_limit(self):
        with patch.object(broker, 'MAX_VIDEO', 32), self.assertRaises(ValueError):
            self.process('import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b"x" * 100)')

    def test_pump_timeout(self):
        with self.assertRaises(TimeoutError):
            self.process('import time; time.sleep(10)', limit=0.1)


if __name__ == '__main__':
    unittest.main()
