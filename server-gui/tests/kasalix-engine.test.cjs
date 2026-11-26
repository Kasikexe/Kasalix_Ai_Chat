const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const project = 'Kasikexe/KasalixAiEngine';
const setup = 'KasalixAiEngine-Setup.exe';
const version = '1.2.3';
const releaseUrl = `https://github.com/${project}/releases/download/v${version}/${setup}`;

async function manager(t, files) {
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), 'kasalix-engine-test-'));
  t.after(() => fs.rm(temp, { recursive: true, force: true }));
  const code = await fs.readFile(require.resolve('../kasalix-engine.cjs'), 'utf8');
  const module = { exports: {} };
  vm.runInNewContext(code, {
    module, AbortSignal,
    process: { platform: 'win32', env: {} },
    require: (name) => name === 'node:child_process' ? {
      execFile: (_file, _args, _options, callback) => callback(new Error('No registry entry')),
      spawn: () => { throw new Error('The download flow must not run a process'); },
    } : require(name),
  });
  const fetch = async (url) => {
    assert.ok(files.has(url), `Unexpected request for ${url}`);
    return files.get(url)();
  };
  return [module.exports.makeEngineManager(temp, { fetch }), path.join(temp, 'engine-downloads', version, setup)];
}

function releaseFiles(content, digest, url = releaseUrl) {
  return new Map([
    [`https://api.github.com/repos/${project}/releases/latest`, () => Response.json({ tag_name: `v${version}`, assets: [
      { name: setup, browser_download_url: url },
      { name: `${setup}.sha256`, browser_download_url: `${releaseUrl}.sha256` },
    ] })],
    [`${releaseUrl}.sha256`, () => new Response(`${digest}  ${setup}\n`)],
    [releaseUrl, () => new Response(content)],
  ]);
}

test('stage only a verified installer and reuse it for the same release', async (t) => {
  const content = 'a mocked installer';
  const digest = createHash('sha256').update(content).digest('hex');
  const files = releaseFiles(content, digest);
  const [engine, destination] = await manager(t, files);
  await engine.prepare(false);
  assert.equal(await fs.readFile(destination, 'utf8'), content);
  assert.equal((await engine.updateInfo()).downloaded, true);
  files.delete(releaseUrl);
  await engine.prepare(false);
});

test('reject a corrupt installer and remove its partial download', async (t) => {
  const [engine, destination] = await manager(t, releaseFiles('bad bytes', '0'.repeat(64)));
  await assert.rejects(engine.prepare(false), /failed SHA-256 verification/);
  assert.deepEqual(await fs.readdir(path.dirname(destination)), []);
});

test('reject an installer URL outside the official release', async (t) => {
  const [engine] = await manager(t, releaseFiles('', '', 'https://example.invalid/installer.exe'));
  await assert.rejects(engine.prepare(false), /release is missing/);
});
