import fs from 'node:fs/promises';
import path from 'node:path';
import {spawnSync} from 'node:child_process';
import {createServer} from 'vite';
import canvasCommons from '@canvas-commons/vite-plugin';
import {chromium} from 'playwright';

// This process is inside a disposable, offline container. Scene code is untrusted.
const presets = {vertical: [1080, 1920], landscape: [1920, 1080],
  square: [1080, 1080], preview: [540, 960]};
const root = '/tmp/canvas-job';
const src = path.join(root, 'src');
const frames = path.join(root, 'frames');
const fps = 30;
const maxSeconds = 30;
let data = Buffer.alloc(0);
for await (const chunk of process.stdin) {
  if (data.length + chunk.length > 24 * 1024 * 1024) throw Error('request too large');
  data = Buffer.concat([data, chunk]);
}
const job = JSON.parse(data.toString('utf8'));
if (job.version !== 1 || !Object.hasOwn(presets, job.preset)) throw Error('invalid job');
const [width, height] = presets[job.preset];
await fs.mkdir(src, {recursive: true});
await fs.mkdir(frames);
await fs.symlink('/opt/renderer/node_modules', path.join(root, 'node_modules'));
await fs.writeFile(path.join(root, 'package.json'), '{"type":"module","private":true}');
await fs.writeFile(path.join(root, 'tsconfig.json'), JSON.stringify({
  compilerOptions: {target: 'ES2020', module: 'ESNext', moduleResolution: 'bundler',
    jsx: 'react-jsx', jsxImportSource: '@canvas-commons/2d', experimentalDecorators: true,
    useDefineForClassFields: false, allowJs: true},
}));
function validatePath(name) {
  if (typeof name !== 'string' || name.length > 240 || name.split('/').some(
    p => !/^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$/.test(p) || p.toLowerCase() === 'node_modules')) {
    throw Error('invalid path');
  }
}
// All provided files live below src/content; no generated or trusted file is overwritten.
for (const [name, content] of Object.entries(job.files)) {
  validatePath(name);
  const target = path.join(src, 'content', name);
  await fs.mkdir(path.dirname(target), {recursive: true});
  await fs.writeFile(target, Buffer.from(content, 'base64'), {flag: 'wx'});
}
const imports = job.scenes.map((name, i) => {
  validatePath(name);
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
  }, {width, height, fps, maxSeconds});
  if (result.status !== 0) throw Error(`Canvas Commons render failed: ${result.status}`);
  console.error(`Rendered scene timeline (${result.seconds}s)`);
} finally {
  if (browser) await browser.close();
  await server.close();
}
const dir = path.join(frames, 'job');
const pngs = (await fs.readdir(dir)).filter(n => /^\d{6}\.png$/.test(n)).sort();
if (!pngs.length || pngs.length > maxSeconds * fps + 1) throw Error('invalid frame count');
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
const encoded = spawnSync('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
  '-framerate', String(fps), '-start_number', '0', '-i', path.join(dir, '%06d.png'),
  '-frames:v', String(pngs.length), ...codec, '-threads', '4', '-pix_fmt', 'yuv420p',
  '-movflags', '+faststart', '-an', path.join(root, 'video.mp4')], {stdio: ['ignore', 'inherit', 'inherit']});
if (encoded.status !== 0) throw Error(`FFmpeg failed: ${encoded.status}`);
