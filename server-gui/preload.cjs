const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('serverAPI', {
  // ─── Server Control ────────────────────────
  startServer: (httpMode, context) => ipcRenderer.invoke('server-start', httpMode, context),
  stopServer: () => ipcRenderer.invoke('server-stop'),
  getServerStatus: () => ipcRenderer.invoke('server-status'),
  isPortOpen: (port) => ipcRenderer.invoke('server-is-port-open', port),
  selectEngine: (engine) => ipcRenderer.invoke('engine-select', engine),
  getEngineStatus: () => ipcRenderer.invoke('engine-status'),
  getEngineInstalledModels: () => ipcRenderer.invoke('engine-installed-models'),
  getEngineBundledCatalog: () => ipcRenderer.invoke('engine-bundled-catalog'),
  getEngineModelSettings: () => ipcRenderer.invoke('engine-model-settings'),
  saveEngineModelSettings: (model, settings) => ipcRenderer.invoke('engine-save-model-settings', model, settings),
  getEngineRelease: () => ipcRenderer.invoke('engine-release'),
  downloadEngine: () => ipcRenderer.invoke('engine-download'),
  installEngine: () => ipcRenderer.invoke('engine-install'),
  startEngine: () => ipcRenderer.invoke('engine-start'),
  restartEngine: () => ipcRenderer.invoke('engine-restart'),

  // ─── System Stats ──────────────────────────
  getStats: () => ipcRenderer.invoke('get-stats'),
  getIPs: () => ipcRenderer.invoke('get-ips'),

  // ─── Ollama ────────────────────────────────
  getOllamaModels: () => ipcRenderer.invoke('get-ollama-models'),
  checkOllama: () => ipcRenderer.invoke('check-ollama'),
  startOllama: () => ipcRenderer.invoke('start-ollama'),
  isOllamaInstalled: () => ipcRenderer.invoke('is-ollama-installed'),
  getOllamaStatus: () => ipcRenderer.invoke('get-ollama-status'),
  restartOllama: (confirm) => ipcRenderer.invoke('restart-ollama', confirm),
  applyOllamaSettings: (payload) => ipcRenderer.invoke('apply-ollama-settings', payload),

  // ─── Bun / Ollama Auto-Install ───────
  // Bun is no longer required — stubs kept so the renderer checklist passes.
  checkBun: () => Promise.resolve({ installed: true }),
  installBun: () => Promise.resolve({ installed: true, success: true }),
  onBunNotFound: (_callback) => () => {},
  installOllama: () => ipcRenderer.invoke('install-ollama'),
  onInstallProgress: (callback) => {
    const handler = (_event, data) => callback(data);
    ipcRenderer.on('install-progress', handler);
    return () => ipcRenderer.removeListener('install-progress', handler);
  },

  // ─── External Links ────────────────────────
  openExternal: (url) => ipcRenderer.invoke('open-external', url),

  // ─── App Info ──────────────────────────────
  getAppInfo: () => ipcRenderer.invoke('get-app-info'),

  // ─── Real-time Updates (main → renderer) ───
  onDashboardUpdate: (callback) => {
    const handler = (_event, data) => callback(data);
    ipcRenderer.on('dashboard-update', handler);
    return () => ipcRenderer.removeListener('dashboard-update', handler);
  },
  onServerLog: (callback) => {
    const handler = (_event, text) => callback(text);
    ipcRenderer.on('server-log', handler);
    return () => ipcRenderer.removeListener('server-log', handler);
  },
  onServerStatus: (callback) => {
    const handler = (_event, status) => callback(status);
    ipcRenderer.on('server-status', handler);
    return () => ipcRenderer.removeListener('server-status', handler);
  },
  // ─── Window Control ──────────────────────────
  minimizeWindow: () => ipcRenderer.invoke('minimize-window'),

  // ─── GUI Settings Persistence ─────────────────
  saveGuiSettings: (settings) => ipcRenderer.invoke('save-gui-settings', settings),
  loadGuiSettings: () => ipcRenderer.invoke('load-gui-settings'),

  // ─── Icon Picker ───────────────────────────────

  // ─── Settings Password ─────────────────────────

  // ─── User Management ───────────────────────────
  getUsers: () => ipcRenderer.invoke('get-users'),

  // ─── Model Settings ────────────────────────────
  getInstalledModels: () => ipcRenderer.invoke('get-installed-models'),
  getModelUsageMap: () => ipcRenderer.invoke('get-model-usage-map'),
  pullModel: (name) => ipcRenderer.invoke('pull-model', name),
  getSettings: () => ipcRenderer.invoke('get-settings'),
  saveSettings: (payload) => ipcRenderer.invoke('save-settings', payload),

  // ─── API Keys / Cloud Mode ────────────────────────
  saveApiKeySettings: (payload) => ipcRenderer.invoke('save-api-key-settings', payload),
  getApiKeySettings: () => ipcRenderer.invoke('get-api-key-settings'),
  testCloudKey: (payload) => ipcRenderer.invoke('test-cloud-key', payload),
  testTavilyKey: (payload) => ipcRenderer.invoke('test-tavily-key', payload),
  fetchCloudModels: () => ipcRenderer.invoke('fetch-cloud-models'),

  // ─── Cloud Usage ────────────────────────────────────────
  getCloudUsage: () => ipcRenderer.invoke('cloud-usage-get'),
  setCloudUsageLimit: (payload) => ipcRenderer.invoke('cloud-usage-set-limit', payload),
  resetCloudUsage: () => ipcRenderer.invoke('cloud-usage-reset'),

  // ─── Session Logs ────────────────────────────────────────
  listSessionLogs: () => ipcRenderer.invoke('session-logs-list'),
  readSessionLog: (runId) => ipcRenderer.invoke('session-logs-read', runId),

  // ─── Plugins ────────────────────────────────────────
  getDockerStatus: () => ipcRenderer.invoke('plugins-docker-status'),
  downloadDockerInstaller: () => ipcRenderer.invoke('plugins-docker-download'),
  getPlugins: () => ipcRenderer.invoke('plugins-list'),
  getPluginCatalog: () => ipcRenderer.invoke('plugins-catalog'),
  installPlugin: (repo) => ipcRenderer.invoke('plugins-install', repo),
  installLocalUiPlugin: (folder) => ipcRenderer.invoke('plugins-install-local-ui', folder),
  uninstallPlugin: (id) => ipcRenderer.invoke('plugins-uninstall', id),
  togglePlugin: (id, enabled) => ipcRenderer.invoke('plugins-toggle', id, enabled),
  updatePlugin: (id) => ipcRenderer.invoke('plugins-update', id),
  getPluginPermissions: (id) => ipcRenderer.invoke('plugins-permissions-get', id),
  setPluginPermissions: (id, approved, grants) => ipcRenderer.invoke('plugins-permissions-set', id, approved, grants),

  // ─── Speed Test ─────────────────────────────────
  runSpeedTests: () => ipcRenderer.invoke('speedtest-run'),
  getSpeedTestResults: () => ipcRenderer.invoke('speedtest-results'),
  deleteSpeedTestResult: (id) => ipcRenderer.invoke('speedtest-delete', id),

  // ─── Download Manager ─────────────────────────
  downloadRelease: (assetName) => ipcRenderer.invoke('download-release', assetName),
  /** Run a previously downloaded installer without re-downloading */
  installRelease: () => ipcRenderer.invoke('install-release'),
  /** Latest GitHub release + local downloaded-installer state */
  getLatestRelease: () => ipcRenderer.invoke('get-latest-release'),

  onDownloadProgress: (callback) => {
    const handler = (_event, data) => callback(data);
    ipcRenderer.on('download-progress', handler);
    return () => ipcRenderer.removeListener('download-progress', handler);
  },

  onPullProgress: (callback) => {
    const handler = (_event, data) => callback(data);
    ipcRenderer.on('pull-progress', handler);
    return () => ipcRenderer.removeListener('pull-progress', handler);
  },
});
