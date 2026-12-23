import { loadKodingActionSettings } from '../utils/kodingActionSettings';
import type { Conversation, ConversationMode, ConversationTurn, LiveConversationRun, EngineUsage, Message, OllamaModel, FileEntry, MemoryData, SearchSource, PluginMode, ReasoningSelection, ReasoningPreferences, KodingPlanMode, KodingToolPermission } from '../types';
import type { WorkFile, WorkFilePreview, WorkSheetPreview } from '../types';

export interface ToolCallingTest {
  model: string;
  source: 'local' | 'cloud';
  status: 'passed' | 'failed' | 'unknown';
  detail: string;
  testedAt: string;
}

// ─── Server URL Configuration ────────────────────────────
// On desktop (Electron / browser dev), the Vite proxy handles '/api' -> 'localhost:3001'.
// On Android (Capacitor), there's no proxy — the app needs the PC's local IP.
const SERVER_URL_KEY = 'ai-chat:serverUrl';

export function getApiBaseUrl(): string {
  // Check for a saved custom server URL (used on Android)
  try {
    const saved = localStorage.getItem(SERVER_URL_KEY);
    if (saved) {
      const url = saved.trim().replace(/\/+$/, ''); // Remove trailing slash
      return `${url}/api`;
    }
  } catch {}
  // Default: use proxy (works in Electron and Vite dev)
  return '/api';
}

export function getSavedServerUrl(): string | null {
  try {
    return localStorage.getItem(SERVER_URL_KEY);
  } catch { return null; }
}

export function saveServerUrl(url: string): void {
  localStorage.setItem(SERVER_URL_KEY, url.trim().replace(/\/+$/, ''));
  // Images cached from the previous server must not survive the switch.
  clearImageCache();
}

export function clearServerUrl(): void {
  localStorage.removeItem(SERVER_URL_KEY);
}

export function isInCapacitor(): boolean {
  try {
    // Check for Capacitor runtime (standard)
    if (typeof (window as any).Capacitor !== 'undefined') {
      // isNativePlatform might be a function or a boolean depending on version
      const cap = (window as any).Capacitor;
      if (typeof cap.isNativePlatform === 'function') {
        return cap.isNativePlatform() === true;
      }
      if (cap.isNative === true) return true;
    }
    // Check for Android WebView (Capacitor runs in a WebView)
    const ua = navigator.userAgent || '';
    if (ua.includes('Android') && ua.includes('wv')) {
      return true;
    }
    // Check for Capacitor-specific bridge
    if (typeof (window as any).androidBridge !== 'undefined') return true;
    if (typeof (window as any).CapacitorCookies !== 'undefined') return true;
    if (typeof (window as any).CapacitorWebView !== 'undefined') return true;
    return false;
  } catch {
    return false;
  }
}

const API_BASE = getApiBaseUrl();

// ─── Electron Detection ───────────────────────────────────
const isElectron = !!(window as any).electronAPI?.isElectron;

/** Call Electron IPC for file operations when in the desktop app */
function electronFileOp(op: string, ...args: any[]): Promise<any> {
  const api = (window as any).electronAPI;
  if (!api || !api[op]) throw new Error(`Electron API not available for ${op}`);
  return api[op](...args);
}

async function handleResponse<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const text = await res.text();
    // A 401 on a session-protected endpoint means our token is dead (expired,
    // server restarted and cleared sessions, or user deleted). Clear the local
    // auth state so the app drops to the login screen instead of limping along
    // with every request failing — that "broken UI until restart" state.
    if (res.status === 401) {
      try { clearSessionToken(); } catch {}
      window.dispatchEvent(new CustomEvent('auth:invalid'));
    }
    throw new Error(text || `HTTP ${res.status}`);
  }
  return res.json();
}

export interface ModelAssignments {
  chat: string;
  code: string;
  vision: string;
  extraction: string;
  search: string;
}

export const MODEL_ASSIGNMENT_KEYS: (keyof ModelAssignments)[] = [
  'chat',
  'code',
  'vision',
  'extraction',
  'search',
];

export const MODEL_ASSIGNMENT_LABELS: Record<keyof ModelAssignments, string> = {
  chat: 'Chat',
  code: 'Code Generation',
  vision: 'Vision Analysis',
  extraction: 'Memory Extraction',
  search: 'Web Search',
};

export const MODEL_ASSIGNMENT_ICONS: Record<keyof ModelAssignments, string> = {
  chat: '',
  code: '',
  vision: '',
  extraction: '',
  search: '',
};

export interface AppSettings {
  hiddenModels: string[];
  modelAssignments?: Record<string, string>;
  kasalixModelAssignments?: Record<string, string>;
  effectiveModelAssignments?: Record<string, string>;
  localEngine?: 'kasalix';
  cloudMode?: 'auto' | 'local' | 'cloud';
  cloudModelAssignments?: Record<string, string>;
  updatedAt: number;
}

export interface UserProfile {
  id: string;
  name: string;
  color: string;
}

const USER_KEY = 'ai-chat:userProfile';

function loadProfile(): UserProfile | null {
  try {
    const raw = localStorage.getItem(USER_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function saveProfile(profile: UserProfile): void {
  localStorage.setItem(USER_KEY, JSON.stringify(profile));
}

const COLORS = [
  '#ef4444', '#f97316', '#eab308', '#22c55e',
  '#06b6d4', '#3b82f6', '#8b5cf6', '#ec4899',
];

function pickColor(name: string): string {
  let hash = 0;
  for (let i = 0; i < name.length; i++) {
    hash = name.charCodeAt(i) + ((hash << 5) - hash);
  }
  return COLORS[Math.abs(hash) % COLORS.length];
}

function hashName(name: string): string {
  let hash = 0;
  for (let i = 0; i < name.length; i++) {
    hash = ((hash << 5) - hash) + name.charCodeAt(i);
    hash |= 0;
  }
  return 'user_' + Math.abs(hash).toString(36) + '_' + name.toLowerCase().replace(/[^a-z0-9]/g, '');
}

export function getUserProfile(): UserProfile | null {
  return loadProfile();
}

export function createUserProfile(name: string): UserProfile {
  const cleanName = name.trim();
  const profile: UserProfile = {
    id: hashName(cleanName),
    name: cleanName,
    color: pickColor(cleanName),
  };
  saveProfile(profile);
  return profile;
}

export function updateUserProfile(updates: Partial<UserProfile>): UserProfile {
  const current = loadProfile();
  if (!current) throw new Error('No profile to update');
  const next = { ...current, ...updates };
  saveProfile(next);
  return next;
}

export function clearUserProfile(): void {
  localStorage.removeItem(USER_KEY);
}

// Session token management
const TOKEN_KEY = 'ai-chat:sessionToken';

export function getSessionToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch { return null; }
}

export function setSessionToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token);
}

export function clearSessionToken(): void {
  localStorage.removeItem(TOKEN_KEY);
  clearImageCache();
}

export function isLoggedIn(): boolean {
  return !!getSessionToken();
}

// Build fetch options with the user ID injected + Bearer token for session auth
function authedFetch(url: string, options: RequestInit = {}): RequestInit {
  const profile = loadProfile();
  const headers = new Headers(options.headers);
  options.credentials = 'include';

  if (profile?.id) {
    headers.set('X-User-Id', profile.id);
  }

  // Add Bearer token for session-based auth
  const token = getSessionToken();
  if (token) {
    headers.set('Authorization', `Bearer ${token}`);
  }

  return { ...options, headers };
}

async function handleBrowserAction(action: { key: string; sessionId: string; conversationId?: string; args: Record<string, unknown> }, signal?: AbortSignal): Promise<void> {
  let result: Record<string, unknown>;
  const desktop = (window as any).electronAPI;
  const cancel = () => { void desktop?.kodingBrowserCancel?.(action.key); };
  try {
    if (signal?.aborted) return;
    signal?.addEventListener('abort', cancel, { once: true });
    result = desktop?.kodingBrowserAction
      ? await desktop.kodingBrowserAction(action)
      : { ok: false, error: 'The visible Koding browser requires the desktop app.' };
  } catch (error) {
    result = { ok: false, error: error instanceof Error ? error.message : 'Browser action failed.' };
  } finally {
    signal?.removeEventListener('abort', cancel);
  }
  if (signal?.aborted) return;
  try {
    await fetch(`${API_BASE}/chat/browser-result`, authedFetch(`${API_BASE}/chat/browser-result`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: action.key, result }),
    }));
  } catch (error) {
    console.error('Could not return the browser action result', error);
  }
}


// ─── Authenticated image loading ────────────────────────────
// An <img src> cannot carry the session token, and on Android a relative
// /api/... URL points at the WebView instead of the PC running the server. So
// images that live behind the session are fetched with the same headers as any
// other call and handed to the UI as blob URLs, memoized per key.
const imageBlobUrls = new Map<string, Promise<string>>();

function fetchImageBlobUrl(key: string, url: string): Promise<string> {
  const cached = imageBlobUrls.get(key);
  if (cached) return cached;
  const pending = (async () => {
    const res = await fetch(url, authedFetch(url));
    if (!res.ok) {
      let detail = `Image request failed (${res.status})`;
      try {
        const body = await res.json();
        if (body && typeof body.error === 'string') detail = body.error;
      } catch { /* not JSON — keep the status message */ }
      throw new Error(detail);
    }
    return URL.createObjectURL(await res.blob());
  })();
  imageBlobUrls.set(key, pending);
  // Never cache a failure — the image may be written a moment later.
  pending.catch(() => imageBlobUrls.delete(key));
  return pending;
}

/** Drop every cached image blob URL (server switch, logout). */
export function clearImageCache(): void {
  for (const pending of imageBlobUrls.values()) {
    pending.then(URL.revokeObjectURL).catch(() => {});
  }
  imageBlobUrls.clear();
}


export const api = {
  async listWorkFiles(conversationId: string, signal?: AbortSignal): Promise<WorkFile[]> {
    const url = `${API_BASE}/work/${encodeURIComponent(conversationId)}/files`;
    const result = await handleResponse<{ files: WorkFile[] }>(await fetch(url, authedFetch(url, { signal })));
    return result.files;
  },
  async uploadWorkFile(conversationId: string, file: File): Promise<WorkFile> {
    const params = new URLSearchParams({ filename: file.name });
    const url = `${API_BASE}/work/${encodeURIComponent(conversationId)}/files?${params}`;
    const result = await handleResponse<{ file: WorkFile }>(await fetch(url, authedFetch(url, {
      method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file,
    })));
    return result.file;
  },
  async previewWorkFile(conversationId: string, fileId: string, offset: number, signal?: AbortSignal, sheet?: string): Promise<WorkFilePreview | WorkSheetPreview> {
    const params = new URLSearchParams({ offset: String(offset) });
    if (sheet) params.set('sheet', sheet);
    const url = `${API_BASE}/work/${encodeURIComponent(conversationId)}/files/${encodeURIComponent(fileId)}/preview?${params}`;
    return handleResponse(await fetch(url, authedFetch(url, { signal })));
  },
  async downloadWorkFile(conversationId: string, fileId: string): Promise<Blob> {
    const url = `${API_BASE}/work/${encodeURIComponent(conversationId)}/files/${encodeURIComponent(fileId)}`;
    const response = await fetch(url, authedFetch(url));
    if (!response.ok) await handleResponse(response);
    return response.blob();
  },
  async closeKodingBrowser(conversationId: string): Promise<void> {
    await handleResponse(await fetch(`${API_BASE}/chat/browser-close`, authedFetch(`${API_BASE}/chat/browser-close`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ conversationId }),
    })));
  },
  async getModels(): Promise<OllamaModel[]> {
    const data = await handleResponse<{ models: OllamaModel[] }>(
      await fetch(`${API_BASE}/models`, authedFetch(`${API_BASE}/models`))
    );
    return data.models;
  },

  async getConversations(): Promise<Conversation[]> {
    const data = await handleResponse<{ conversations: Conversation[] }>(
      await fetch(`${API_BASE}/conversations`, authedFetch(`${API_BASE}/conversations`))
    );
    return data.conversations;
  },
  async syncConversations(known: Record<string, number>, conversationId: string | null) {
    const url = `${API_BASE}/conversations/sync`;
    const response = await fetch(url, authedFetch(url, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ known, conversationId }), signal: AbortSignal.timeout(6000),
    }));
    if (response.status === 404 || response.status === 405) return null;
    return handleResponse<{ conversations: Conversation[]; deleted: string[]; liveRun: LiveConversationRun | null; reasoningPreferences?: ReasoningPreferences }>(response);
  },
  async saveReasoningPreference(model: string, value: string | boolean, onlyIfMissing?: boolean): Promise<ReasoningPreferences> {
    const url = `${API_BASE}/auth/reasoning`;
    return handleResponse(await fetch(url, authedFetch(url, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      signal: AbortSignal.timeout(6000), body: JSON.stringify({ model, value, onlyIfMissing }),
    })));
  },

  async getConversation(id: string, signal?: AbortSignal): Promise<Conversation> {
    const data = await handleResponse<{ conversation: Conversation }>(
      await fetch(`${API_BASE}/conversations/${id}`, authedFetch(`${API_BASE}/conversations/${id}`, { signal }))
    );
    return data.conversation;
  },

  async getPluginModes(): Promise<PluginMode[]> {
    const data = await handleResponse<{ modes: PluginMode[] }>(await fetch(`${API_BASE}/plugins/modes`, authedFetch(`${API_BASE}/plugins/modes`)));
    return data.modes;
  },

  async invokePluginAction(pluginId: string, action: string, payload: Record<string, unknown>): Promise<unknown> {
    const url = `${API_BASE}/plugins/${encodeURIComponent(pluginId)}/actions/${encodeURIComponent(action)}`;
    const data = await handleResponse<{ result: unknown }>(await fetch(url, authedFetch(url, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
    })));
    return data.result;
  },

  async clearPluginStorage(pluginId: string): Promise<void> {
    const url = `${API_BASE}/plugins/${encodeURIComponent(pluginId)}/storage`;
    await handleResponse(await fetch(url, authedFetch(url, { method: 'DELETE' })));
  },

  async createConversation(model: string, title?: string, mode?: ConversationMode, workspacePath?: string, pluginModeId?: string, pluginItemId?: string): Promise<Conversation> {
    const data = await handleResponse<{ conversation: Conversation }>(
      await fetch(`${API_BASE}/conversations`, authedFetch(`${API_BASE}/conversations`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model, title, mode, workspacePath, pluginModeId, pluginItemId }),
      }))
    );
    return data.conversation;
  },

  async startRemoteKoding(conversationId: string, runId: string, content: string, options: {
    reasoning?: ReasoningSelection; planMode: KodingPlanMode; toolPermission: KodingToolPermission;
  }): Promise<void> {
    const url = `${API_BASE}/chat/remote-koding`;
    await handleResponse(await fetch(url, authedFetch(url, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ conversationId, runId, content, ...options, kodingActionSettings: loadKodingActionSettings() }),
    })));
  },

  async updateConversation(
    id: string,
    updates: { title?: string; model?: string; mode?: ConversationMode; workspacePath?: string }
  ): Promise<Conversation> {
    const data = await handleResponse<{ conversation: Conversation }>(
      await fetch(`${API_BASE}/conversations/${id}`, authedFetch(`${API_BASE}/conversations/${id}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(updates),
      }))
    );
    return data.conversation;
  },

  async deleteConversation(id: string): Promise<void> {
    await handleResponse(
      await fetch(`${API_BASE}/conversations/${id}`, authedFetch(`${API_BASE}/conversations/${id}`, {
        method: 'DELETE',
      }))
    );
  },

  async addConversationMessage(
    id: string,
    role: 'user' | 'assistant',
    content: string
  ): Promise<Conversation> {
    const data = await handleResponse<{ conversation: Conversation }>(
      await fetch(`${API_BASE}/conversations/${id}/messages`, authedFetch(`${API_BASE}/conversations/${id}/messages`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ role, content }),
      }))
    );
    return data.conversation;
  },

  async deleteConversationMessage(id: string, messageIndex: number): Promise<Conversation> {
    const data = await handleResponse<{ conversation: Conversation }>(
      await fetch(`${API_BASE}/conversations/${id}/messages/${messageIndex}`, authedFetch(`${API_BASE}/conversations/${id}/messages/${messageIndex}`, {
        method: 'DELETE',
      }))
    );
    return data.conversation;
  },

  async getSettings(): Promise<AppSettings> {
    return handleResponse<AppSettings>(
      await fetch(`${API_BASE}/settings`, authedFetch(`${API_BASE}/settings`))
    );
  },

  async saveSettings(payload: Pick<Partial<AppSettings>, 'hiddenModels' | 'modelAssignments' | 'kasalixModelAssignments' | 'cloudModelAssignments'>): Promise<AppSettings> {
    return handleResponse<AppSettings>(
      await fetch(`${API_BASE}/settings`, authedFetch(`${API_BASE}/settings`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }))
    );
  },

  async resetSettings(): Promise<AppSettings> {
    return handleResponse<AppSettings>(
      await fetch(`${API_BASE}/settings/reset`, authedFetch(`${API_BASE}/settings/reset`, {
        method: 'POST',
      }))
    );
  },

  async isAuthenticated(): Promise<boolean> {
    try {
      const data = await handleResponse<{ authenticated: boolean }>(
        await fetch(`${API_BASE}/settings/auth`, authedFetch(`${API_BASE}/settings/auth`))
      );
      return data.authenticated;
    } catch {
      return false;
    }
  },

  async authenticate(password: string): Promise<boolean> {
    try {
      const res = await fetch(`${API_BASE}/settings/auth`, authedFetch(`${API_BASE}/settings/auth`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password }),
      }));
      return res.ok;
    } catch {
      return false;
    }
  },

  // ─── Health / watchdog ─────────────────────────────────
  /** Cheap liveness check for the backend. Fails fast (2.5s) so the UI can
   *  distinguish "server down" from "server slow" without hanging. */
  async getHealth(): Promise<boolean> {
    try {
      const res = await fetch(`${API_BASE}/health`, { signal: AbortSignal.timeout(2500) });
      return res.ok;
    } catch {
      return false;
    }
  },

  // ─── User Authentication ────────────────────────────────
  async register(username: string, password: string, rememberMe = false): Promise<{ success: boolean; error?: string }> {
    try {
      const res = await fetch(`${API_BASE}/auth/register`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password, rememberMe }),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        return { success: false, error: data.error || 'Registration failed' };
      }
      const data = await res.json();
      if (data.token) {
        setSessionToken(data.token);
        // Ensure user profile is set
        if (data.user) {
          const current = loadProfile();
          if (!current || current.id !== data.user.id) {
            saveProfile({ id: data.user.id, name: data.user.username, color: data.user.color });
          }
        }
      }
      return { success: true };
    } catch (e) {
      return { success: false, error: 'Connection failed' };
    }
  },

  async login(username: string, password: string, rememberMe = false): Promise<{ success: boolean; error?: string }> {
    try {
      const res = await fetch(`${API_BASE}/auth/login`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password, rememberMe }),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        return { success: false, error: data.error || 'Invalid username or password' };
      }
      const data = await res.json();
      if (data.token) {
        setSessionToken(data.token);
        if (data.user) {
          const current = loadProfile();
          if (!current || current.id !== data.user.id) {
            saveProfile({ id: data.user.id, name: data.user.username, color: data.user.color });
          }
        }
      }
      return { success: true };
    } catch (e) {
      return { success: false, error: 'Connection failed' };
    }
  },

  async checkSession(): Promise<{ authenticated: boolean; user?: UserProfile; unreachable?: boolean }> {
    try {
      const url = `${API_BASE}/auth/me`;
      const res = await fetch(url, authedFetch(url, { signal: AbortSignal.timeout(4000) }));
      if (res.status >= 500) return { authenticated: false, unreachable: true };
      const data = await handleResponse<{ authenticated: boolean; user?: { id: string; username: string; color: string } }>(
        res,
      );
      if (data.authenticated && data.user) {
        return {
          authenticated: true,
          user: { id: data.user.id, name: data.user.username, color: data.user.color },
        };
      }
      return { authenticated: false };
    } catch (error) {
      const unreachable = error instanceof TypeError || (error instanceof DOMException && error.name === 'TimeoutError');
      return { authenticated: false, unreachable };
    }
  },

  async logout(): Promise<void> {
    try {
      await fetch(`${API_BASE}/auth/logout`, authedFetch(`${API_BASE}/auth/logout`, {
        method: 'POST',
      }));
    } catch { /* ignore */ }
    clearSessionToken();
    clearUserProfile();
  },

  /** List files in a directory — uses local IPC in Electron, backend API on web */
  async getFiles(dirPath: string): Promise<{ entries: FileEntry[] }> {
    if (isElectron) {
      return electronFileOp('listDir', dirPath);
    }
    const data = await handleResponse<{ entries: FileEntry[] }>(
      await fetch(`${API_BASE}/files?path=${encodeURIComponent(dirPath)}`, authedFetch(`${API_BASE}/files`))
    );
    return data;
  },

  /** Read file content — uses local IPC in Electron, backend API on web.
   *  workspacePath is the workspace root the file must live inside (sandbox). */
  async getFileContent(filePath: string, workspacePath?: string): Promise<{
    content: string | null;
    language: string | null;
    size: number;
    truncated: boolean;
    binary: boolean;
  }> {
    if (isElectron) {
      const result = await electronFileOp('readFile', filePath, workspacePath);
      // Normalize: if IPC returned an error, treat as file doesn't exist
      const normalized = {
        content: result.content ?? null,
        binary: result.binary ?? false,
        size: result.size ?? 0,
        truncated: result.truncated ?? false,
        language: result.language ?? null,
      };
      // Add language detection from file extension
      if (!normalized.language && !normalized.binary && normalized.content !== null) {
        const ext = filePath.split('.').pop()?.toLowerCase();
        const langMap: Record<string, string> = {
          ts: 'typescript', tsx: 'tsx', js: 'javascript', jsx: 'jsx',
          json: 'json', md: 'markdown', css: 'css', scss: 'scss',
          html: 'html', py: 'python', go: 'go', rs: 'rust',
          sh: 'bash', yaml: 'yaml', yml: 'yaml', xml: 'xml',
        };
        normalized.language = ext ? langMap[ext] || null : null;
      }
      return normalized;
    }
    return handleResponse(
      await fetch(`${API_BASE}/files/content?path=${encodeURIComponent(filePath)}&workspacePath=${encodeURIComponent(workspacePath || '')}`, authedFetch(`${API_BASE}/files`))
    );
  },

  /** Koding edits the server workspace, which may differ from the desktop machine. */
  async getAgentFileContent(filePath: string, workspacePath: string): Promise<{ content: string | null; binary: boolean }> {
    return handleResponse(await fetch(`${API_BASE}/files/content?path=${encodeURIComponent(filePath)}&workspacePath=${encodeURIComponent(workspacePath)}`, authedFetch(`${API_BASE}/files`)));
  },

  async revertAgentFile(conversationId: string, filePath: string): Promise<void> {
    await handleResponse(await fetch(`${API_BASE}/conversations/${encodeURIComponent(conversationId)}/revert-file`, authedFetch(`${API_BASE}/conversations`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ filePath }),
    })));
  },

  async listAgentLogs(): Promise<{ logs: { runId: string; mtime: string }[] }> {
    return handleResponse(await fetch(`${API_BASE}/session-logs`, authedFetch(`${API_BASE}/session-logs`)));
  },

  async deleteAgentLog(runId: string): Promise<void> {
    await handleResponse(await fetch(`${API_BASE}/session-logs/${encodeURIComponent(runId)}`, authedFetch(`${API_BASE}/session-logs`, { method: 'DELETE' })));
  },

  async getToolCallingTests(): Promise<{ tests: ToolCallingTest[] }> {
    return handleResponse(await fetch(`${API_BASE}/models/tool-tests`, authedFetch(`${API_BASE}/models/tool-tests`)));
  },

  async testToolCalling(model?: string): Promise<{ test: ToolCallingTest }> {
    return handleResponse(await fetch(`${API_BASE}/models/tool-test`, authedFetch(`${API_BASE}/models/tool-test`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(model ? { model } : {}),
    })));
  },

  /** Delete a file — uses local IPC in Electron, backend API on web */
  async deleteFile(filePath: string, workspacePath?: string): Promise<{ success: boolean; path: string }> {
    if (isElectron) {
      return electronFileOp('deleteFile', filePath, workspacePath);
    }
    return handleResponse(
      await fetch(`${API_BASE}/files/delete?path=${encodeURIComponent(filePath)}&workspacePath=${encodeURIComponent(workspacePath || '')}`, authedFetch(`${API_BASE}/files/delete`, {
        method: 'DELETE',
      }))
    );
  },

  /** Write content to a file — uses local IPC in Electron, backend API on web */
  async writeFile(filePath: string, content: string, workspacePath?: string): Promise<{ success: boolean; path: string; isNew: boolean; size: number }> {
    if (isElectron) {
      return electronFileOp('writeFile', filePath, content, workspacePath);
    }
    return handleResponse(
      await fetch(`${API_BASE}/files/write`, authedFetch(`${API_BASE}/files/write`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filePath, content, workspacePath }),
      }))
    );
  },

  /** Surgical edit: replace oldString with newString inside an existing file */
  async editFile(filePath: string, oldString: string, newString: string, workspacePath?: string): Promise<{ success: boolean; path: string; size: number }> {
    if (isElectron) {
      return electronFileOp('editFile', filePath, oldString, newString, workspacePath);
    }
    return handleResponse(
      await fetch(`${API_BASE}/files/edit`, authedFetch(`${API_BASE}/files/edit`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filePath, oldString, newString, workspacePath }),
      }))
    );
  },

  /** Answer an agent's ask_user question (key from the agent_question event). */
  async answerAgentQuestion(key: string, answer: string): Promise<void> {
    await handleResponse(
      await fetch(`${API_BASE}/chat/answer`, authedFetch(`${API_BASE}/chat/answer`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ key, answer }),
      }))
    );
  },

  /** Phase 3: Approve or deny a tool call (key from agent_approval_request event). */
  async approveAgentTool(key: string, approved: boolean): Promise<void> {
    await handleResponse(
      await fetch(`${API_BASE}/chat/approve`, authedFetch(`${API_BASE}/chat/approve`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ key, approved }),
      }))
    );
  },

  async generateTitle(message: string, model: string): Promise<string> {
    try {
      // Hard timeout: title generation is a cosmetic nicety — it must never
      // leave the app hanging (e.g. slow Ollama model load on the backend).
      const res = await fetch(`${API_BASE}/chat/title`, authedFetch(`${API_BASE}/chat/title`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message, model }),
        signal: AbortSignal.timeout(15000),
      }));
      const data = await handleResponse<{ title: string }>(res);
      return data.title;
    } catch {
      return 'New Chat';
    }
  },

streamChat(
  model: string,
  messages: Message[],
  conversationId: string | undefined,
  callbacks: {
    onChunk: (chunk: string) => void;
    onConversationId: (id: string) => void;
    onStage: (stage: string) => void;
    onDone: (receivedDone: boolean) => void;
    onError: (err: string) => void;
    /** Agent mode: fired when the AI starts a tool call */
    onAgentTool?: (call: { tool: string; args: Record<string, unknown> }) => void;
    onToolResult?: (r: { tool: string; ok: boolean; output: string }) => void;
    /** Agent mode: fired when the AI writes/deletes a file */
    onFileWritten?: (write: { path: string; changeType: string; originalContent?: string | null; expectedContent?: string | null; snapshotAvailable?: boolean }) => void;
    /** Fired with each reasoning chunk from thinking models (qwen3, deepseek-r1, etc.) */
    onThinking?: (chunk: string) => void;
    /** Agent mode: fired when the AI runs a shell command or auto-verify (terminal feed) */
    onAgentCommand?: (cmd: { command: string; output: string; failed: boolean }) => void;
    /** Agent mode: fired when the AI asks the user a clarifying question (ask_user) */
    onQuestion?: (q: { key: string; question: string }) => void;
    /** Phase 3: fired when the agent wants to execute a mutating tool and needs approval */
    onApprovalRequest?: (q: { key: string; tool: string; args: Record<string, unknown> }) => void;
    /** Fired once with the model that generated the response */
    onModelInfo?: (model: string, source: string) => void;
    /** Fired when the reply finishes with Ollama's real generation stats */
    onMetrics?: (m: { evalCount: number; evalDurationMs: number; tokensPerSecond: number }) => void;
    onEngineUsage?: (conversationId: string, usage: EngineUsage, final: boolean) => void;
    onWorkFile?: (file: WorkFile) => void;
    /** Pages a web search used for this reply — shown as source links */
    onSources?: (sources: SearchSource[]) => void;
    /** Agent mode: fired when the planning phase produces a plan */
    onPlan?: (plan: string) => void;
    /** Agent mode: the model's own words between tool calls */
    onNarration?: (text: string) => void;
    /** Agent mode: a status message generated by the app */
    onNotice?: (text: string) => void;
  },
  signal?: AbortSignal,
  mode?: ConversationMode,
  workspacePath?: string,
  temperature?: number,
  top_p?: number,
  max_tokens?: number,
  planningEnabled?: boolean,
  autoApply?: boolean,
  planMode?: 'off' | 'on' | 'auto',
  toolPermission?: 'auto' | 'read-only' | 'ask-each' | 'suggest' | 'auto-edit',
  pluginModeId?: string,
  pluginItemId?: string,
  reasoning?: ReasoningSelection,
  turn?: ConversationTurn,
): Promise<void> {
  return (async () => {
    const profile = loadProfile();

  // Dead-server watchdogs. Without these, a backend that dies mid-request
  // (crash, sleep, network change) leaves a half-open socket: fetch never
  // resolves, isStreaming stays true forever, and the client looks frozen —
  // sends do nothing, new chat does nothing, until the app is restarted.
  // 1) HEADERS timeout: the server must at least answer within 45s.
  // 2) IDLE timeout: once streaming, some SSE data must arrive within 120s
  //    (generous — covers slow cold model loads).
  const controller = new AbortController();
  const onOuterAbort = () => controller.abort();
  signal?.addEventListener('abort', onOuterAbort);
  let headerTimer: ReturnType<typeof setTimeout> | null = setTimeout(
    () => controller.abort(), 45000
  );
  let idleTimer: ReturnType<typeof setTimeout> | null = null;
  const armIdleWatchdog = () => {
    if (idleTimer) clearTimeout(idleTimer);
    idleTimer = setTimeout(() => controller.abort(), 120000);
  };
  const clearWatchdogs = () => {
    if (headerTimer) { clearTimeout(headerTimer); headerTimer = null; }
    if (idleTimer) { clearTimeout(idleTimer); idleTimer = null; }
  };

  try {
    // CapacitorHttp buffers POST responses. Work needs the WebView's
    // streaming fetch so thinking and tool progress arrive before completion.
    const streamFetch = mode === 'work'
      ? (window as Window & { CapacitorWebFetch?: typeof fetch }).CapacitorWebFetch ?? fetch
      : fetch;
    const request = authedFetch(`${API_BASE}/chat`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model,
        messages,
        conversationId,
        mode,
        pluginModeId,
        pluginItemId,
        workspacePath,
        temperature,
        top_p,
        max_tokens,
        userName: profile?.name || 'User',
        planningEnabled: planningEnabled === true,
        autoApply: autoApply === true,
        planMode: planMode || 'off',
        toolPermission: toolPermission || 'auto',
        kodingActionSettings: mode === 'agent' ? loadKodingActionSettings() : undefined,
        reasoning,
        turn,
      }),
      signal: controller.signal,
    });
    if (mode === 'work') request.credentials = 'omit'; // The explicit Bearer header authenticates cross-origin Work streams.
    const res = await streamFetch.call(window, `${API_BASE}/chat`, request);

    // Headers arrived — the server is alive. Switch to the idle watchdog.
    if (headerTimer) { clearTimeout(headerTimer); headerTimer = null; }



      if (!res.ok || !res.body) {
        // Dead session token (server restarted, sessions cleared): drop the
        // local auth state so the UI falls back to login instead of failing
        // on every send.
        if (res.status === 401) {
          try { clearSessionToken(); } catch {}
          window.dispatchEvent(new CustomEvent('auth:invalid'));
        }
        const detail = await res.json().catch(() => null);
        callbacks.onError(typeof detail?.error === 'string' ? detail.error : `Chat request failed: ${res.statusText}`);
        return;
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let completed = false;

      // Process one SSE "data:" payload. Returns true if it was a terminal
      // event (done/error) — the stream is then finished.
      const handlePayload = (payload: string): boolean => {
        if (!payload) return false;
        try {
          const parsed = JSON.parse(payload);
          switch (parsed.type) {
            case 'chunk': callbacks.onChunk(parsed.content); break;
            case 'ping': break; // keepalive — data already re-armed the idle watchdog above
            case 'conversationId': callbacks.onConversationId(parsed.conversationId); break;
            case 'stage': callbacks.onStage(parsed.stage); break;
            case 'agent_tool': callbacks.onAgentTool?.({ tool: parsed.tool, args: parsed.args || {} }); break;
            case 'agent_tool_result': callbacks.onToolResult?.({ tool: parsed.tool, ok: !!parsed.ok, output: parsed.output || '' }); break;
            case 'work_file': callbacks.onWorkFile?.(parsed.file); break;
            case 'agent_browser_action': void handleBrowserAction(parsed, signal); break;
            case 'file_written': callbacks.onFileWritten?.({ path: parsed.path, changeType: parsed.changeType, originalContent: parsed.originalContent, expectedContent: parsed.expectedContent, snapshotAvailable: parsed.snapshotAvailable }); break;
            case 'agent_command': callbacks.onAgentCommand?.({ command: parsed.command, output: parsed.output, failed: !!parsed.failed }); break;
            case 'agent_question': callbacks.onQuestion?.({ key: parsed.key, question: parsed.question }); break;
            case 'agent_approval_request': callbacks.onApprovalRequest?.({ key: parsed.key, tool: parsed.tool, args: parsed.args || {} }); break;
            case 'thinking': callbacks.onThinking?.(parsed.content); break;
            case 'narration': callbacks.onNarration?.(parsed.content); break;
            case 'agent_notice': callbacks.onNotice?.(parsed.content); break;
            case 'model_info': callbacks.onModelInfo?.(parsed.model, parsed.source); break;
            case 'plan': callbacks.onPlan?.(parsed.plan); break;
            case 'metrics': callbacks.onMetrics?.({ evalCount: parsed.evalCount, evalDurationMs: parsed.evalDurationMs, tokensPerSecond: parsed.tokensPerSecond }); break;
            case 'engine_usage_progress':
            case 'engine_usage': callbacks.onEngineUsage?.(parsed.conversationId, parsed.usage, parsed.type === 'engine_usage'); break;
            case 'sources': callbacks.onSources?.(Array.isArray(parsed.sources) ? parsed.sources : []); break;
            case 'done': callbacks.onDone(true); return true;
            case 'error': callbacks.onError(parsed.error); return true;
          }
        } catch (e) {
          console.error('SSE parse error:', e);
        }
        return false;
      };

      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          armIdleWatchdog();
          buffer += decoder.decode(value, { stream: true });
          const events = buffer.split('\n\n');
          buffer = events.pop() || '';

          for (const evt of events) {
            const line = evt.trim();
            if (!line.startsWith('data:')) continue;
            if (handlePayload(line.slice(5).trim())) {
              completed = true;
              return;
            }
          }
        }
        // The stream ended. Flush any leftover event that never got a trailing
        // "\n\n" (e.g. the final "done" was split across network chunks).
        if (!completed && buffer.trim()) {
          const line = buffer.trim();
          if (line.startsWith('data:')) {
            completed = handlePayload(line.slice(5).trim()) || completed;
          }
        }
        // Safety net: if the connection closed without a terminal event
        // (server crash, proxy drop, network blip), still end the stream so
        // the UI doesn't stay stuck in "replying" forever.
        if (!completed) {
          callbacks.onDone(false);
        }
      } finally {
        clearWatchdogs();
        signal?.removeEventListener('abort', onOuterAbort);
        reader.releaseLock();
      }
  } catch (e) {
    clearWatchdogs();
    signal?.removeEventListener('abort', onOuterAbort);
    // Surface watchdog aborts as a readable error — the catch in useChat
    // turns it into the UI's error state and unlocks isStreaming.
    if (e instanceof Error && e.name === 'AbortError') {
      if (signal?.aborted) throw e; // genuine user Stop — keep AbortError semantics
      throw new Error('The server stopped responding. Check that the backend is running.');
    }
    throw e;
  }
  })();
},

  // --- Images ---
  getGeneratedImageUrl(filename: string): string {
    // Absolute base: on Android the app runs from the WebView, not the PC.
    return `${getApiBaseUrl()}/generated/${encodeURIComponent(filename)}`;
  },

  getGeneratedImageDownloadUrl(filename: string): string {
    return `${getApiBaseUrl()}/generated/${encodeURIComponent(filename)}/download`;
  },

  /** An image attached to a chat message (needs the session token). */
  attachmentImageUrl(filename: string): Promise<string> {
    return fetchImageBlobUrl(`attachment:${filename}`, `${getApiBaseUrl()}/attachments/${encodeURIComponent(filename)}`);
  },

  /** An image file inside the workspace (needs the session token). */
  workspaceImageUrl(filePath: string, workspacePath: string): Promise<string> {
    const query = new URLSearchParams({ path: filePath, workspacePath });
    return fetchImageBlobUrl(`workspace:${filePath}`, `${getApiBaseUrl()}/files/raw?${query.toString()}`);
  },

  downloadGeneratedImage(filename: string): void {
    const a = document.createElement('a');
    a.href = `${getApiBaseUrl()}/generated/${encodeURIComponent(filename)}/download`;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
  },

  async saveGeneratedImageToWorkspace(filename: string, workspacePath: string): Promise<{ success: boolean; path: string; filename: string }> {
    return handleResponse(
      await fetch(`${API_BASE}/generated/${filename}/save-to-workspace`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ workspacePath }),
      })
    );
  },

  // --- Folder Dialog (Electron only) ---
  async openFolderDialog(): Promise<{ canceled: boolean; path?: string; name?: string; error?: string }> {
    if (!isElectron) return { canceled: true, error: 'Not available in browser' };
    return electronFileOp('openFolderDialog');
  },

  // --- Planned Features API ---
  async getPlannedFeatures(): Promise<{ features: any[] }> {
    return handleResponse<{ features: any[] }>(
      await fetch(`${API_BASE}/planned`, authedFetch(`${API_BASE}/planned`))
    );
  },

  async addPlannedFeature(feature: { title: string; description: string; status?: string; icon?: string }): Promise<{ feature: any }> {
    return handleResponse<{ feature: any }>(
      await fetch(`${API_BASE}/planned`, authedFetch(`${API_BASE}/planned`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(feature),
      }))
    );
  },

  async updatePlannedFeature(id: string, updates: { title?: string; description?: string; status?: string; icon?: string; order?: number }): Promise<{ feature: any }> {
    return handleResponse<{ feature: any }>(
      await fetch(`${API_BASE}/planned/${encodeURIComponent(id)}`, authedFetch(`${API_BASE}/planned/${encodeURIComponent(id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(updates),
      }))
    );
  },

  async deletePlannedFeature(id: string): Promise<{ success: boolean }> {
    return handleResponse<{ success: boolean }>(
      await fetch(`${API_BASE}/planned/${encodeURIComponent(id)}`, authedFetch(`${API_BASE}/planned/${encodeURIComponent(id)}`, {
        method: 'DELETE',
      }))
    );
  },



  // --- Changelog API ---
  async getChangelog(): Promise<{ entries: any[] }> {
    return handleResponse<{ entries: any[] }>(
      await fetch(`${API_BASE}/changelog`, authedFetch(`${API_BASE}/changelog`))
    );
  },

  async addChangelogEntry(entry: { version: string; title: string; description: string; type: string }): Promise<{ entry: any }> {
    return handleResponse<{ entry: any }>(
      await fetch(`${API_BASE}/changelog`, authedFetch(`${API_BASE}/changelog`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(entry),
      }))
    );
  },

  async deleteChangelogEntry(version: string): Promise<{ success: boolean }> {
    return handleResponse<{ success: boolean }>(
      await fetch(`${API_BASE}/changelog/${encodeURIComponent(version)}`, authedFetch(`${API_BASE}/changelog/${encodeURIComponent(version)}`, {
        method: 'DELETE',
      }))
    );
  },

  // --- Changelog Draft API ---
  async getChangelogDraft(): Promise<{ draft: { description: string; autoSavedAt: number } }> {
    return handleResponse(
      await fetch(`${API_BASE}/changelog/draft`, authedFetch(`${API_BASE}/changelog/draft`))
    );
  },

  async saveChangelogDraft(description: string): Promise<{ draft: { description: string; autoSavedAt: number } }> {
    return handleResponse(
      await fetch(`${API_BASE}/changelog/draft`, authedFetch(`${API_BASE}/changelog/draft`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ description }),
      }))
    );
  },

  async publishChangelogDraft(version: string, title: string, type: string): Promise<{ entry: any }> {
    return handleResponse(
      await fetch(`${API_BASE}/changelog/draft/publish`, authedFetch(`${API_BASE}/changelog/draft/publish`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ version, title, type }),
      }))
    );
  },

  // --- Terminal API ---
  async executeTerminal(
    command: string,
    cwd?: string,
    workspacePath?: string
  ): Promise<{
    success: boolean;
    stdout: string;
    stderr: string;
    code: number;
    killed?: boolean;
    timeout?: boolean;
  }> {
    return handleResponse(
      await fetch(`${API_BASE}/terminal`, authedFetch(`${API_BASE}/terminal`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ command, cwd, workspacePath: workspacePath || cwd }),
      }))
    );
  },

  // --- Memory API ---
  async getMemory(): Promise<MemoryData> {
    return handleResponse<MemoryData>(
      await fetch(`${API_BASE}/memory`, authedFetch(`${API_BASE}/memory`))
    );
  },

  async getPluginMemory(conversationId: string): Promise<{ enabled: boolean; categories: Record<string, Record<string, string>> }> {
    const url = `${API_BASE}/memory/plugin?conversationId=${encodeURIComponent(conversationId)}`;
    return handleResponse(await fetch(url, authedFetch(url)));
  },

  async clearPluginMemory(conversationId: string): Promise<void> {
    const url = `${API_BASE}/memory/plugin?conversationId=${encodeURIComponent(conversationId)}`;
    await handleResponse(await fetch(url, authedFetch(url, { method: 'DELETE' })));
  },

  async updateMemory(updates: Partial<MemoryData> & { categories?: Record<string, Record<string, string>> }): Promise<MemoryData> {
    return handleResponse<MemoryData>(
      await fetch(`${API_BASE}/memory`, authedFetch(`${API_BASE}/memory`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(updates),
      }))
    );
  },

  async resetMemory(): Promise<MemoryData> {
    return handleResponse<MemoryData>(
      await fetch(`${API_BASE}/memory`, authedFetch(`${API_BASE}/memory`, {
        method: 'DELETE',
      }))
    );
  },

  // --- Chat control ---
  /** Tell the server to stop an active run (Stop button). Fire-and-forget. */
  async stopChat(conversationId: string): Promise<void> {
    try {
      await fetch(`${API_BASE}/chat/stop`, authedFetch(`${API_BASE}/chat/stop`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ conversationId }),
      }));
    } catch (e) {
      // Stop is best-effort — the local fetch abort still works.
      console.error('[api] stopChat failed:', e);
    }
  },
};
