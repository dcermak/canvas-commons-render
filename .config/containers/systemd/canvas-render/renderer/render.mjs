import fs from 'node:fs/promises';
import net from 'node:net';
import path from 'node:path';
import {spawn} from 'node:child_process';
import {createLogger, createServer} from 'vite';
import canvasCommons from '@canvas-commons/vite-plugin';
import {chromium} from 'playwright-core';

// Disposable, offline, socket-activated container. Scene code is untrusted.
const PRESETS = {vertical: [1080, 1920], landscape: [1920, 1080],
  square: [1080, 1080], preview: [540, 960]};
const MAX_REQUEST = 24 * 1024 * 1024;
const MAX_INPUT = 16 * 1024 * 1024;
const MAX_VIDEO = 64 * 1024 * 1024;
const MAX_SNAPSHOT = 8 * 1024 * 1024;
const MAX_SNAPSHOTS = 16;
const MAX_FILES = 128;
const MAX_SCENES = 16;
const MAX_ERROR_CHARS = 4000;
const FPS = 30;
const MAX_SECONDS = 30;
const PNG_MAGIC = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

function stripAnsi(text) {
  return String(text || '').replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, '');
}

function isBenignConsoleError(text) {
  return text.includes('favicon.ico');
}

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
      if (expected !== null && total > 4 + expected) {
        return fail(Error('unexpected trailing data'));
      }
      if (expected !== null && total === 4 + expected) {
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

function runCommand(cmd, args, {signal, cwd, maxOutput = 65536} = {}) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(signal.reason || Error('aborted'));
    const child = spawn(cmd, args, {cwd, stdio: ['ignore', 'pipe', 'pipe']});
    const out = [];
    const err = [];
    let outLen = 0;
    let errLen = 0;
    let settled = false;
    const finish = (fn, value) => {
      if (settled) return;
      settled = true;
      signal?.removeEventListener('abort', onAbort);
      fn(value);
    };
    const onAbort = () => {
      try { child.kill('SIGKILL'); } catch {}
      finish(reject, signal.reason || Error('aborted'));
    };
    signal?.addEventListener('abort', onAbort, {once: true});
    child.stdout.on('data', chunk => {
      if (outLen < maxOutput) {
        const slice = chunk.subarray(0, maxOutput - outLen);
        out.push(slice);
        outLen += slice.length;
      }
    });
    child.stderr.on('data', chunk => {
      if (errLen < maxOutput) {
        const slice = chunk.subarray(0, maxOutput - errLen);
        err.push(slice);
        errLen += slice.length;
      }
    });
    child.on('error', e => finish(reject, e));
    child.on('close', (status, termSignal) => finish(resolve, {
      status,
      signal: termSignal,
      stdout: Buffer.concat(out).toString('utf8'),
      stderr: Buffer.concat(err).toString('utf8'),
    }));
  });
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

function validateSnapshotsSpec(spec) {
  if (spec === undefined || spec === null) return null;
  if (spec === 'auto') return 'auto';
  if (Array.isArray(spec) && spec.length >= 1 && spec.length <= MAX_SNAPSHOTS
      && spec.every(v => typeof v === 'number' && Number.isFinite(v) && v >= 0 && v <= MAX_SECONDS)) {
    return spec;
  }
  throw Error('invalid snapshots specification');
}

function selectSnapshotFrames(spec, frameCount, fps) {
  if (!spec) return [];
  const selected = [];
  const seen = new Set();
  const add = idx => {
    if (!seen.has(idx)) {
      seen.add(idx);
      selected.push(idx);
    }
  };
  if (spec === 'auto') {
    if (frameCount <= 1) return [0];
    const count = Math.min(5, frameCount);
    for (let i = 0; i < count; i++) {
      add(Math.round((i * (frameCount - 1)) / (count - 1)));
    }
    return selected;
  }
  for (const seconds of spec) {
    add(Math.min(Math.max(Math.round(seconds * fps), 0), frameCount - 1));
  }
  return selected;
}

function formatTscOutput(output, root) {
  return stripAnsi(output)
    .replaceAll(path.join(root, 'src/content') + '/', '')
    .replaceAll('src/content/', '')
    .trim();
}

function formatJobError(err, errors) {
  const base = stripAnsi(err?.message || err);
  if (!errors.length) return base;
  return `${base}\n\nBrowser/Vite errors:\n${errors.join('\n')}`;
}

async function renderJob(raw, signal) {
  const job = JSON.parse(raw.toString('utf8'));
  const checkOnly = job?.check === true;
  if (!job || job.version !== 1 || !Object.hasOwn(PRESETS, job.preset)
      || (job.check !== undefined && typeof job.check !== 'boolean')
      || !Array.isArray(job.scenes) || !job.scenes.length || job.scenes.length > MAX_SCENES
      || !job.files || typeof job.files !== 'object' || Array.isArray(job.files)) {
    throw Error('invalid job');
  }
  const snapshotsSpec = validateSnapshotsSpec(job.snapshots);
  if (checkOnly && snapshotsSpec) throw Error('check mode does not support snapshots');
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
    compilerOptions: {
      target: 'ES2020',
      module: 'ESNext',
      moduleResolution: 'bundler',
      jsx: 'react-jsx',
      jsxImportSource: '@canvas-commons/2d',
      experimentalDecorators: true,
      useDefineForClassFields: false,
      allowJs: true,
      resolveJsonModule: true,
    },
  }));
  await fs.writeFile(path.join(src, 'env.d.ts'), '/// <reference types="vite/client" />\n');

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
  for (const name of job.scenes) {
    safeTarget(contentDir, name);
    if (!Object.hasOwn(job.files, name)) throw Error('missing scene');
  }

  process.chdir(root);
  if (signal.aborted) throw signal.reason || Error('aborted');

  if (checkOnly) {
    const checkImports = job.scenes.map((name, i) =>
      `import scene${i} from ${JSON.stringify('./content/' + name)};\nvoid scene${i};`
    );
    await fs.writeFile(path.join(src, 'check-entry.ts'), checkImports.join('\n') + '\n');
    await fs.writeFile(path.join(root, 'tsconfig.check.json'), JSON.stringify({
      extends: './tsconfig.json',
      compilerOptions: {
        noEmit: true,
        skipLibCheck: true,
        allowImportingTsExtensions: true,
        types: ['vite/client'],
      },
      include: ['src/env.d.ts', 'src/check-entry.ts', 'src/content/**/*'],
    }));
    const tscPath = '/opt/renderer/node_modules/typescript/bin/tsc';
    const checked = await runCommand(
      process.execPath, [tscPath, '-p', 'tsconfig.check.json', '--pretty', 'false'],
      {signal, cwd: root}
    );
    if (checked.status !== 0) {
      const diag = formatTscOutput([checked.stdout, checked.stderr].filter(Boolean).join('\n'), root);
      throw Error(diag || `TypeScript check failed: ${checked.status}`);
    }
    return {checked: true};
  }

  const imports = job.scenes.map((name, i) =>
    `import scene${i} from ${JSON.stringify('./content/' + name + '?scene')};`
  );
  await fs.writeFile(path.join(src, 'project.ts'), [
    "import {makeProject} from '@canvas-commons/core';", ...imports,
    `export default makeProject({scenes: [${job.scenes.map((_, i) => `scene${i}`).join(',')}]});`,
  ].join('\n'));

  const errors = [];
  let errorChars = 0;
  const recordError = (source, rawMsg) => {
    const text = stripAnsi(rawMsg).trim();
    if (!text) return;
    const line = `[${source}] ${text}`;
    if (errors[errors.length - 1] === line) return;
    console.error(line);
    if (errors.length < 25 && errorChars < MAX_ERROR_CHARS) {
      const clipped = line.slice(0, MAX_ERROR_CHARS - errorChars);
      errors.push(clipped);
      errorChars += clipped.length;
    }
  };

  let failWait;
  let waitActive = false;
  let failTimer = null;
  let pendingFatal = null;
  const waitFailed = new Promise((_, reject) => { failWait = reject; });
  waitFailed.catch(() => {});
  const clearFailTimer = () => {
    if (failTimer) {
      clearTimeout(failTimer);
      failTimer = null;
    }
  };
  const scheduleFailFast = (delayMs, reason, fatal = false) => {
    if (!waitActive) {
      if (!pendingFatal || (fatal && !pendingFatal.fatal)) {
        pendingFatal = {delayMs, reason, fatal};
      }
      return;
    }
    if (failTimer) return;
    failTimer = setTimeout(() => {
      if (waitActive) failWait(Error(reason));
    }, delayMs);
  };

  const viteLogger = createLogger();
  const origViteError = viteLogger.error.bind(viteLogger);
  viteLogger.error = (msg, options) => {
    recordError('vite', msg);
    scheduleFailFast(800, 'Vite failed to compile scene', true);
    origViteError(msg, options);
  };

  const server = await createServer({
    configFile: false, root, cacheDir: path.join(root, '.vite'),
    customLogger: viteLogger,
    plugins: [canvasCommons({project: './src/project.ts', output: frames, proxy: false})],
    server: {host: '127.0.0.1', port: 9000, strictPort: true, fs: {strict: true,
      allow: [root, '/opt/renderer/node_modules']}},
  });
  let browser;
  let durationSeconds;
  const onAbort = () => {
    clearFailTimer();
    waitActive = false;
    failWait(signal.reason || Error('aborted'));
    if (browser) browser.close().catch(() => {});
    server.close().catch(() => {});
  };
  signal.addEventListener('abort', onAbort, {once: true});
  try {
    await server.listen();
    if (signal.aborted) throw signal.reason || Error('aborted');
    browser = await chromium.launch({executablePath: '/usr/bin/chromium', headless: true,
      chromiumSandbox: false, args: ['--disable-gpu', '--disable-dev-shm-usage']});
    const page = await browser.newPage({viewport: {width: 1280, height: 800}});
    page.on('pageerror', error => {
      recordError('pageerror', error.stack || error.message);
      scheduleFailFast(800, 'Scene threw an uncaught browser error', true);
    });
    page.on('console', message => {
      if (message.type() === 'error') {
        const text = message.text();
        if (!isBenignConsoleError(text)) {
          recordError('console', text);
          scheduleFailFast(2500, 'Scene logged browser errors and failed to initialize', false);
        }
      }
    });
    page.on('requestfailed', req => {
      const url = req.url();
      if (!url.endsWith('/favicon.ico')) {
        recordError('requestfailed', `${url} (${req.failure()?.errorText || 'failed'})`);
        scheduleFailFast(2500, 'Asset or module request failed', false);
      }
    });
    page.on('response', res => {
      if (res.status() >= 500 && res.url().includes('/src/')) {
        recordError('http', `${res.status()} ${res.url()}`);
        scheduleFailFast(800, 'Vite failed to serve scene module', true);
      }
    });
    await page.goto('http://127.0.0.1:9000/', {timeout: 60000});
    waitActive = true;
    if (pendingFatal) scheduleFailFast(pendingFatal.delayMs, pendingFatal.reason, true);
    try {
      await Promise.race([
        page.waitForFunction(() => window.commons?.player?.playback?.duration > 0,
          undefined, {timeout: 60000}),
        waitFailed,
      ]);
    } finally {
      waitActive = false;
      clearFailTimer();
    }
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
    durationSeconds = result.seconds;
    console.error(`Rendered scene timeline (${result.seconds}s)`);
  } catch (err) {
    if (signal.aborted) throw signal.reason || Error('aborted');
    throw Error(formatJobError(err, errors));
  } finally {
    clearFailTimer();
    signal.removeEventListener('abort', onAbort);
    if (browser) await browser.close().catch(() => {});
    await server.close().catch(() => {});
  }

  if (signal.aborted) throw signal.reason || Error('aborted');
  const dir = path.join(frames, 'job');
  const pngs = (await fs.readdir(dir)).filter(n => /^\d{6}\.png$/.test(n)).sort();
  if (!pngs.length || pngs.length > MAX_SECONDS * FPS + 1) throw Error('invalid frame count');
  for (let i = 0; i < pngs.length; i++) {
    if (Number(pngs[i].slice(0, 6)) !== i) throw Error('noncontiguous frames');
  }

  const snapshotIndices = selectSnapshotFrames(snapshotsSpec, pngs.length, FPS);
  const snapshots = [];
  for (const frame of snapshotIndices) {
    const data = await fs.readFile(path.join(dir, pngs[frame]));
    if (data.length < 24 || data.length > MAX_SNAPSHOT || !data.subarray(0, 8).equals(PNG_MAGIC)) {
      throw Error(`invalid snapshot PNG for frame ${frame}`);
    }
    snapshots.push({frame, time: Number((frame / FPS).toFixed(2)), data});
  }

  const encoders = await runCommand('ffmpeg', ['-hide_banner', '-encoders'], {signal});
  if (encoders.status !== 0) throw Error('cannot list FFmpeg encoders');
  // openSUSE's standard FFmpeg may omit H.264. Do not silently add an external repo.
  const codec = /\blibx264\b/.test(encoders.stdout) ? ['-c:v', 'libx264', '-crf', '18', '-preset', 'fast']
    : /\blibopenh264\b/.test(encoders.stdout) ? ['-c:v', 'libopenh264', '-b:v', '8M']
    : ['-c:v', 'mpeg4', '-q:v', '3'];
  console.error(`Encoding ${pngs.length} frames with ${codec[1]}`);
  const outPath = path.join(root, 'video.mp4');
  const encoded = await runCommand('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
    '-framerate', String(FPS), '-start_number', '0', '-i', path.join(dir, '%06d.png'),
    '-frames:v', String(pngs.length), ...codec, '-threads', '4', '-pix_fmt', 'yuv420p',
    '-movflags', '+faststart', '-an', outPath], {signal});
  if (encoded.status !== 0) {
    const detail = stripAnsi(encoded.stderr).trim();
    throw Error(detail ? `FFmpeg failed (${encoded.status}): ${detail}` : `FFmpeg failed: ${encoded.status}`);
  }
  const video = await fs.readFile(outPath);
  if (video.length < 16 || video.length > MAX_VIDEO || video.subarray(4, 8).toString('ascii') !== 'ftyp') {
    throw Error('invalid rendered MP4');
  }
  return {video, duration: durationSeconds, fps: FPS, snapshots};
}

if (process.env.LISTEN_FDS !== '1' || process.env.LISTEN_PID !== String(process.pid)) {
  throw Error('start via systemd socket activation');
}
const sock = new net.Socket({fd: 3, readable: true, writable: true});
const ac = new AbortController();
let clientGone = false;
const onDisconnect = () => {
  if (clientGone) return;
  clientGone = true;
  ac.abort(Error('client disconnected'));
};
try {
  const raw = await recvPacket(sock, MAX_REQUEST);
  sock.on('end', onDisconnect);
  sock.on('close', onDisconnect);
  sock.on('error', onDisconnect);
  sock.on('data', onDisconnect);
  sock.resume();

  const result = await renderJob(raw, ac.signal);
  sock.off('end', onDisconnect);
  sock.off('close', onDisconnect);
  sock.off('data', onDisconnect);

  if (result.checked) {
    await sendPacket(sock, Buffer.from(JSON.stringify({status: 'ok', checked: true})));
  } else {
    const header = {
      status: 'ok',
      duration: result.duration,
      fps: result.fps,
    };
    if (result.snapshots.length) {
      header.snapshots = result.snapshots.map(({frame, time}) => ({frame, time}));
    }
    await sendPacket(sock, Buffer.from(JSON.stringify(header)));
    await sendPacket(sock, result.video);
    for (const snap of result.snapshots) {
      await sendPacket(sock, snap.data);
    }
  }
} catch (err) {
  console.error(err);
  if (!clientGone) {
    try {
      const msg = String(err?.message || err);
      const error = msg.length > MAX_ERROR_CHARS
        ? `${msg.slice(0, MAX_ERROR_CHARS)}\n... (truncated)`
        : msg;
      await sendPacket(sock, Buffer.from(JSON.stringify({status: 'error', error})));
    } catch {}
  }
  process.exitCode = 1;
} finally {
  sock.off('end', onDisconnect);
  sock.off('close', onDisconnect);
  sock.off('error', onDisconnect);
  sock.off('data', onDisconnect);
  if (!sock.destroyed) {
    await new Promise(resolve => sock.end(resolve));
  }
}
