import fs from 'node:fs/promises';
import net from 'node:net';
import path from 'node:path';
import {spawnSync} from 'node:child_process';
import {createServer} from 'vite';
import canvasCommons from '@canvas-commons/vite-plugin';
import {chromium} from 'playwright-core';

// Disposable, offline, socket-activated container. Scene code is untrusted.
const PRESETS = {vertical: [1080, 1920], landscape: [1920, 1080],
  square: [1080, 1080], preview: [540, 960]};
const MAX_REQUEST = 24 * 1024 * 1024;
const MAX_INPUT = 16 * 1024 * 1024;
const MAX_VIDEO = 64 * 1024 * 1024;
const MAX_FILES = 128;
const MAX_SCENES = 16;
const FPS = 30;
const MAX_SECONDS = 30;

function recvPacket(sock, limit) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    let expected = null;
    const cleanup = () => {
      sock.off('data', onData);
      sock.off('end', onEnd);
      sock.off('error', onError);
    };
    const fail = err => { cleanup(); reject(err); };
    const onError = err => fail(err);
    const onEnd = () => fail(Error('truncated message'));
    const onData = chunk => {
      chunks.push(chunk);
      total += chunk.length;
      if (expected === null && total >= 4) {
        expected = Buffer.concat(chunks).readUInt32BE(0);
        if (expected === 0 || expected > limit) return fail(Error('invalid packet length'));
      }
      if (expected !== null && total >= 4 + expected) {
        cleanup();
        sock.pause();
        resolve(Buffer.concat(chunks).subarray(4, 4 + expected));
      } else if (total > 4 + limit) {
        fail(Error('invalid packet length'));
      }
    };
    sock.on('data', onData);
    sock.on('end', onEnd);
    sock.on('error', onError);
  });
}

async function sendPacket(sock, buf) {
  const header = Buffer.allocUnsafe(4);
  header.writeUInt32BE(buf.length, 0);
  for (const part of [header, buf]) {
    if (!sock.write(part)) {
      await new Promise((resolve, reject) => {
        sock.once('drain', resolve);
        sock.once('error', reject);
      });
    }
  }
}

function safeTarget(contentDir, name) {
  if (typeof name !== 'string' || !name || name.length > 240
      || name.split('/').some(p => !/^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$/.test(p) || p.toLowerCase() === 'node_modules')) {
    throw Error('invalid path');
  }
  const target = path.resolve(contentDir, name);
  if (!target.startsWith(contentDir + path.sep)) throw Error('invalid path');
  return target;
}

async function renderJob(raw) {
  const job = JSON.parse(raw.toString('utf8'));
  if (!job || job.version !== 1 || !Object.hasOwn(PRESETS, job.preset)
      || !Array.isArray(job.scenes) || !job.scenes.length || job.scenes.length > MAX_SCENES
      || !job.files || typeof job.files !== 'object' || Array.isArray(job.files)) {
    throw Error('invalid job');
  }
  const entries = Object.entries(job.files);
  if (!entries.length || entries.length > MAX_FILES) throw Error('invalid file count');
  const [width, height] = PRESETS[job.preset];
  const root = '/tmp/canvas-job';
  const src = path.join(root, 'src');
  const contentDir = path.join(src, 'content');
  const frames = path.join(root, 'frames');
  await fs.mkdir(contentDir, {recursive: true});
  await fs.mkdir(frames);
  await fs.symlink('/opt/renderer/node_modules', path.join(root, 'node_modules'));
  await fs.writeFile(path.join(root, 'package.json'), '{"type":"module","private":true}');
  await fs.writeFile(path.join(root, 'tsconfig.json'), JSON.stringify({
    compilerOptions: {target: 'ES2020', module: 'ESNext', moduleResolution: 'bundler',
      jsx: 'react-jsx', jsxImportSource: '@canvas-commons/2d', experimentalDecorators: true,
      useDefineForClassFields: false, allowJs: true},
  }));
  let totalBytes = 0;
  for (const [name, content] of entries) {
    if (typeof content !== 'string') throw Error('invalid file content');
    const target = safeTarget(contentDir, name);
    const decoded = Buffer.from(content, 'base64');
    totalBytes += decoded.length;
    if (totalBytes > MAX_INPUT) throw Error('input too large');
    await fs.mkdir(path.dirname(target), {recursive: true});
    await fs.writeFile(target, decoded, {flag: 'wx'});
  }
  const imports = job.scenes.map((name, i) => {
    safeTarget(contentDir, name);
    if (!Object.hasOwn(job.files, name)) throw Error('missing scene');
    return `import scene${i} from ${JSON.stringify('./content/' + name + '?scene')};`;
  });
  await fs.writeFile(path.join(src, 'project.ts'), [
    "import {makeProject} from '@canvas-commons/core';", ...imports,
    `export default makeProject({scenes: [${job.scenes.map((_, i) => `scene${i}`).join(',')}]});`,
  ].join('\n'));
  process.chdir(root);
  const server = await createServer({
    configFile: false, root, cacheDir: path.join(root, '.vite'),
    plugins: [canvasCommons({project: './src/project.ts', output: frames, proxy: false})],
    server: {host: '127.0.0.1', port: 9000, strictPort: true, fs: {strict: true,
      allow: [root, '/opt/renderer/node_modules']}},
  });
  let browser;
  try {
    await server.listen();
    browser = await chromium.launch({executablePath: '/usr/bin/chromium', headless: true,
      chromiumSandbox: false, args: ['--disable-gpu', '--disable-dev-shm-usage']});
    const page = await browser.newPage({viewport: {width: 1280, height: 800}});
    page.on('pageerror', error => console.error('Browser error:', error.message));
    page.on('console', message => {if (message.type() === 'error') console.error(message.text());});
    await page.goto('http://127.0.0.1:9000/', {timeout: 60000});
    await page.waitForFunction(() => window.commons?.player?.playback?.duration > 0,
      undefined, {timeout: 60000});
    const result = await page.evaluate(async ({width, height, fps, maxSeconds}) => {
      const {meta, player, renderer} = window.commons;
      const settings = meta.getFullRenderingSettings();
      const seconds = player.playback.duration / player.playback.fps;
      if (!Number.isFinite(seconds) || seconds <= 0 || seconds > maxSeconds)
        throw Error(`Animation must be between 0 and ${maxSeconds} seconds`);
      // Renderer reports failures through its event rather than rejecting render().
      let status;
      const unsubscribe = renderer.onFinished.subscribe(value => {status = value;});
      try {
        await renderer.render({...settings, name: 'job', fps,
          size: new settings.size.constructor(width, height), resolutionScale: 1,
          range: [0, maxSeconds],
          exporter: {name: '@canvas-commons/core/image-sequence',
            options: {fileType: 'image/png', quality: 100, groupByScene: false}}});
      } finally {unsubscribe();}
      return {status, seconds};
    }, {width, height, fps: FPS, maxSeconds: MAX_SECONDS});
    if (result.status !== 0) throw Error(`Canvas Commons render failed: ${result.status}`);
    console.error(`Rendered scene timeline (${result.seconds}s)`);
  } finally {
    if (browser) await browser.close();
    await server.close();
  }
  const dir = path.join(frames, 'job');
  const pngs = (await fs.readdir(dir)).filter(n => /^\d{6}\.png$/.test(n)).sort();
  if (!pngs.length || pngs.length > MAX_SECONDS * FPS + 1) throw Error('invalid frame count');
  for (let i = 0; i < pngs.length; i++) {
    if (Number(pngs[i].slice(0, 6)) !== i) throw Error('noncontiguous frames');
  }
  const encoders = spawnSync('ffmpeg', ['-hide_banner', '-encoders'], {encoding: 'utf8'});
  if (encoders.status !== 0) throw Error('cannot list FFmpeg encoders');
  // openSUSE's standard FFmpeg may omit H.264. Do not silently add an external repo.
  const codec = /\blibx264\b/.test(encoders.stdout) ? ['-c:v', 'libx264', '-crf', '18', '-preset', 'fast']
    : /\blibopenh264\b/.test(encoders.stdout) ? ['-c:v', 'libopenh264', '-b:v', '8M']
    : ['-c:v', 'mpeg4', '-q:v', '3'];
  console.error(`Encoding ${pngs.length} frames with ${codec[1]}`);
  const outPath = path.join(root, 'video.mp4');
  const encoded = spawnSync('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
    '-framerate', String(FPS), '-start_number', '0', '-i', path.join(dir, '%06d.png'),
    '-frames:v', String(pngs.length), ...codec, '-threads', '4', '-pix_fmt', 'yuv420p',
    '-movflags', '+faststart', '-an', outPath], {stdio: ['ignore', 'inherit', 'inherit']});
  if (encoded.status !== 0) throw Error(`FFmpeg failed: ${encoded.status}`);
  const video = await fs.readFile(outPath);
  if (video.length < 16 || video.length > MAX_VIDEO || video.subarray(4, 8).toString('ascii') !== 'ftyp') {
    throw Error('invalid rendered MP4');
  }
  return video;
}

if (process.env.LISTEN_FDS !== '1' || process.env.LISTEN_PID !== String(process.pid)) {
  throw Error('start via systemd socket activation');
}
const sock = new net.Socket({fd: 3, readable: true, writable: true});
try {
  const raw = await recvPacket(sock, MAX_REQUEST);
  const video = await renderJob(raw);
  await sendPacket(sock, Buffer.from(JSON.stringify({status: 'ok'})));
  await sendPacket(sock, video);
} catch (err) {
  console.error(err);
  try {
    await sendPacket(sock, Buffer.from(JSON.stringify({
      status: 'error', error: String(err?.message || err).slice(-900),
    })));
  } catch {}
  process.exitCode = 1;
} finally {
  await new Promise(resolve => sock.end(resolve));
}
