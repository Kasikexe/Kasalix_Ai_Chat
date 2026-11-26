const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { execFile, spawn } = require('node:child_process');
const { createHash, randomUUID } = require('node:crypto');
const { pipeline } = require('node:stream/promises');
const { promisify } = require('node:util');
const { setTimeout: delay } = require('node:timers/promises');

const repository = 'Kasikexe/KasalixAiEngine';
const installerName = 'KasalixAiEngine-Setup.exe';
const loopback = /^http:\/\/127\.0\.0\.1:([1-9]\d{0,4})$/;
const versionPattern = /^v?(\d+\.\d+\.\d+)$/;

// The installed tray app only exposes request cancellation over HTTP. Resolve
// its listener back to the same-user desktop process before stopping its tree.
const stopInstalledEngine = String.raw`
$ErrorActionPreference = 'Stop'
$port = [int]$env:KASALIX_RESTART_PORT
$enginePid = @(Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $port -State Listen | Select-Object -ExpandProperty OwningProcess -Unique)
if ($enginePid.Count -ne 1) { exit 4 }
$target = Get-Process -Id $enginePid[0]
$null = $target.Handle
$process = Get-CimInstance Win32_Process -Filter "ProcessId = $($target.Id)"
$sid = (Invoke-CimMethod -InputObject $process -MethodName GetOwnerSid).Sid
if ($target.SessionId -ne (Get-Process -Id $PID).SessionId -or $sid -ne [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) { exit 4 }
$launcher = $env:KASALIX_RESTART_LAUNCHER
$script = Join-Path (Split-Path -Parent $launcher) 'scripts\desktop_app.py'
$frozen = $process.ExecutablePath -ieq $launcher
$installedPython = $process.Name -ieq 'pythonw.exe' -and $process.CommandLine -and $process.CommandLine.TrimEnd().EndsWith((' -E -s "' + $script + '"'), [StringComparison]::OrdinalIgnoreCase)
if (!$frozen -and !$installedPython) { exit 4 }
$state = Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/status" -TimeoutSec 3
if ($state.apiVersion -ne 1 -or $state.instanceId -cne $env:KASALIX_RESTART_INSTANCE) { exit 4 }
if ($state.generating -or $state.phase -eq 'loading') { exit 3 }
if ($target.HasExited) { exit 4 }
& (Join-Path $env:SystemRoot 'System32\taskkill.exe') /PID $target.Id /T /F | Out-Null
exit $LASTEXITCODE
`;

function readJson(file) {
  if (!file) return null;
  return fs.promises.readFile(file, 'utf8').then(JSON.parse).catch(() => null);
}

async function fileExists(file) {
  return file && (await fs.promises.stat(file).catch(() => null))?.isFile();
}

function localStatus(baseUrl) {
  return new Promise((resolve) => {
    const request = http.get(`${baseUrl}/api/status`, { agent: false, timeout: 2000 }, (response) => {
      let body = '';
      response.setEncoding('utf8');
      response.on('data', (chunk) => {
        body += chunk;
        if (body.length > 64_000) request.destroy();
      });
      response.on('end', () => {
        try { resolve(response.statusCode === 200 ? JSON.parse(body) : null); }
        catch { resolve(null); }
      });
      response.on('error', () => resolve(null));
    });
    request.on('timeout', () => request.destroy());
    request.on('error', () => resolve(null));
    request.on('close', () => resolve(null));
  });
}

function newer(remote, local) {
  const left = remote.split('.').map(Number);
  const right = local.split('.').map(Number);
  const firstDifference = left.findIndex((part, i) => part !== right[i]);
  return firstDifference >= 0 && left[firstDifference] > right[firstDifference];
}

async function checksum(file) {
  const hash = createHash('sha256');
  for await (const chunk of fs.createReadStream(file)) hash.update(chunk);
  return hash.digest('hex');
}

function makeEngineManager(userData, network) {
  const supported = process.platform === 'win32' || Boolean(process.env.KASALIX_ENGINE_URL);
  const localAppData = process.env.LOCALAPPDATA;
  const descriptor = localAppData && path.join(localAppData, 'KasalixAiEngine', 'connection.json');
  const downloads = path.join(userData, 'engine-downloads');
  const receipt = path.join(downloads, 'installed.json');
  let operation;

  async function executable() {
    if (process.platform !== 'win32') return null;
    const reg = path.join(process.env.SystemRoot || 'C:\\Windows', 'System32', 'reg.exe');
    let directory;
    try {
      const { stdout } = await promisify(execFile)(reg, ['query', 'HKCU\\Software\\KasalixAiEngine', '/v', 'InstallDir', '/reg:64'], { windowsHide: true, timeout: 3000 });
      directory = stdout.match(/^\s*InstallDir\s+REG_SZ\s+(.+)$/mi)?.[1].trim();
    } catch { /* Try the default install directory. */ }
    const paths = [directory, localAppData && path.join(localAppData, 'Programs', 'Kasalix AI Engine')];
    for (const candidate of paths) {
      if (!candidate || !/^[a-z]:\\/i.test(candidate)) continue;
      const launcher = path.join(candidate, 'KasalixAiEngine.exe');
      if (await fileExists(launcher)) return launcher;
    }
    return null;
  }

  async function connection() {
    const override = process.env.KASALIX_ENGINE_URL;
    const record = override ? { baseUrl: override, apiVersion: 1 } : await readJson(descriptor);
    const match = record?.apiVersion === 1 && loopback.exec(record.baseUrl);
    if (!match || Number(match[1]) > 65535 || (!override && !record.instanceId)) return null;
    const status = await localStatus(record.baseUrl);
    if (status?.apiVersion !== 1 || !status.instanceId || (!override && status.instanceId !== record.instanceId)) return null;
    return { status, port: match[1] };
  }

  async function running() {
    return (await connection())?.status ?? null;
  }

  async function status() {
    const [launcher, live, installedReceipt] = await Promise.all([executable(), running(), readJson(receipt)]);
    const launcherStat = launcher && await fs.promises.stat(launcher).catch(() => null);
    const recorded = launcherStat && installedReceipt?.launcher === launcher && installedReceipt?.mtime === launcherStat.mtimeMs
      ? installedReceipt.version : null;
    return { supported, canInstall: process.platform === 'win32', installed: Boolean(launcher), running: Boolean(live),
      canRestart: Boolean(launcher && !process.env.KASALIX_ENGINE_URL),
      version: versionPattern.exec(live?.appVersion || live?.version || recorded || '')?.[1] || null };
  }

  async function start() {
    if (await running()) return { success: true };
    const launcher = await executable();
    if (!launcher) return { success: false, missing: !process.env.KASALIX_ENGINE_URL, error: 'Start or install Kasalix AI Engine.' };
    return launch(launcher);
  }

  async function launch(launcher, previousInstance) {
    await new Promise((resolve, reject) => {
      const child = spawn(launcher, [], { detached: true, stdio: 'ignore', cwd: path.dirname(launcher) });
      child.once('error', reject);
      child.once('spawn', () => { child.unref(); resolve(); });
    });
    const deadline = Date.now() + 25_000;
    while (Date.now() < deadline) {
      const live = await running();
      if (live && live.instanceId !== previousInstance) return { success: true };
      await delay(500);
    }
    return { success: false, error: 'Kasalix AI Engine did not publish its connection. Open it from the Start menu and try again.' };
  }

  async function restart() {
    if (operation) throw new Error('Wait for the current engine operation to finish.');
    operation = true;
    try {
      const launcher = await executable();
      if (!launcher || process.env.KASALIX_ENGINE_URL) throw new Error('Restart is available for the installed Windows engine.');
      const current = await connection();
      if (!current) return await launch(launcher);
      const busy = 'Wait for the engine to finish generating or loading its model before restarting.';
      if (current.status.generating || current.status.phase === 'loading') throw new Error(busy);
      const powershell = path.join(process.env.SystemRoot || 'C:\\Windows', 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
      try {
        await promisify(execFile)(powershell, ['-NoProfile', '-NonInteractive', '-Command', stopInstalledEngine], {
          windowsHide: true, timeout: 15_000,
          env: { ...process.env, KASALIX_RESTART_PORT: current.port, KASALIX_RESTART_LAUNCHER: launcher,
            KASALIX_RESTART_INSTANCE: current.status.instanceId },
        });
      } catch (error) {
        if (error.code === 3) throw new Error(busy);
        throw new Error('Could not verify and close the engine. Choose Quit engine in the tray, then click Restart engine again.');
      }
      return await launch(launcher, current.status.instanceId);
    } finally {
      operation = false;
    }
  }

  async function latest() {
    const response = await network.fetch(`https://api.github.com/repos/${repository}/releases/latest`, {
      headers: { Accept: 'application/vnd.github+json' }, redirect: 'error', signal: AbortSignal.timeout(12_000),
    });
    if (response.status === 404) throw new Error('No public Kasalix AI Engine release is available yet.');
    if (!response.ok) throw new Error(`Engine release check failed (HTTP ${response.status}).`);
    const release = await response.json();
    const version = versionPattern.exec(release.tag_name)?.[1];
    const assets = release.assets || [];
    const assetUrl = (name) => {
      const url = assets.find((asset) => asset.name === name)?.browser_download_url;
      const expected = `https://github.com/${repository}/releases/download/${release.tag_name}/${name}`;
      if (url !== expected) throw new Error(`The engine release is missing ${name}.`);
      return url;
    };
    if (!version) throw new Error('The engine release has an invalid version tag.');
    return { version, url: assetUrl(installerName), checksum: assetUrl(`${installerName}.sha256`) };
  }

  async function expectedChecksum(release) {
    const response = await network.fetch(release.checksum, { signal: AbortSignal.timeout(20_000) });
    if (!response.ok) throw new Error('The engine installer checksum could not be downloaded.');
    const digest = (await response.text()).trim().match(/^([a-f0-9]{64})\s+\*?KasalixAiEngine-Setup\.exe$/i)?.[1];
    if (!digest) throw new Error('The engine installer checksum is invalid.');
    return digest.toLowerCase();
  }

  function installer(version) {
    return path.join(downloads, version, installerName);
  }

  async function updateInfo() {
    const [local, release] = await Promise.all([status(), latest()]);
    return { ...local, latestVersion: release.version, downloaded: Boolean(await fileExists(installer(release.version))),
      updateAvailable: local.version ? newer(release.version, local.version) : false };
  }

  async function download(release) {
    const digest = await expectedChecksum(release);
    const file = installer(release.version);
    if (await fileExists(file) && await checksum(file) === digest) return file;
    await fs.promises.mkdir(path.dirname(file), { recursive: true });
    const partial = `${file}.${randomUUID()}.download`;
    try {
      const signal = AbortSignal.timeout(30 * 60_000);
      const response = await network.fetch(release.url, { signal });
      if (!response.ok || !response.body) throw new Error('Could not download the engine installer.');
      await pipeline(response.body, fs.createWriteStream(partial, { flags: 'wx' }), { signal });
      if (await checksum(partial) !== digest) throw new Error('The engine installer failed SHA-256 verification.');
      await fs.promises.rename(partial, file);
      return file;
    } finally {
      await fs.promises.unlink(partial).catch(() => {});
    }
  }

  async function prepare(install) {
    if (process.platform !== 'win32') throw new Error('The Kasalix AI Engine installer requires Windows.');
    if (operation) throw new Error('Another engine installation or download is already in progress.');
    operation = true;
    try {
      const release = await latest();
      const local = await status();
      if (local.version && local.version !== release.version && !newer(release.version, local.version)) {
        throw new Error('The installed engine is newer than the latest published release.');
      }
      const file = await download(release);
      if (!install) return { success: true, version: release.version };
      if (await running()) throw new Error('Choose Quit engine from its tray menu, then apply the update.');
      await new Promise((resolve, reject) => {
        const setup = spawn(file, [], { stdio: 'ignore', cwd: path.dirname(file) });
        setup.once('error', reject);
        setup.once('exit', (code) => code === 0 ? resolve() : reject(new Error('Engine setup did not finish successfully.')));
      });
      const launcher = await executable();
      if (!launcher) throw new Error('Engine setup finished without an installed launcher.');
      const mtime = (await fs.promises.stat(launcher)).mtimeMs;
      await fs.promises.writeFile(receipt, JSON.stringify({ version: release.version, launcher, mtime }));
      return { success: true, version: release.version };
    } finally {
      operation = false;
    }
  }

  return { supported, running, status, start, restart, updateInfo, prepare };
}

module.exports = { makeEngineManager };
