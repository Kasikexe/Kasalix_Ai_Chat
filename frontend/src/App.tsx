import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Bot } from 'lucide-react';
import { Sidebar } from './components/Sidebar';
import { Header } from './components/Header';
import { ChatView } from './components/ChatView';
import { AgentWorkspace } from './components/AgentWorkspace';
import { RemoteKoding } from './components/RemoteKoding';
import { ServerConnect } from './components/ServerConnect';
import { ServerConfig } from './components/ServerConfig';
import { ServerDownOverlay } from './components/ServerDownOverlay';
import { UserSettingsModal } from './components/UserSettingsModal';
import { UpdateBanner } from './components/UpdateBanner';
import { UserSetup } from './components/UserSetup';
import { ToastProvider, useToast } from './hooks/useToast';
import { useModelAssignments } from './hooks/useModelAssignments';
import { useModelReasoning } from './hooks/useModelReasoning';
import { useConversations } from './hooks/useConversations';
import { discardLiveConversation } from './hooks/useChat';
import { useIsMobile } from './hooks/useIsMobile';
import { useTheme } from './hooks/useTheme';
import { useMemory } from './hooks/useMemory';
import {
 api,
 getUserProfile,
 createUserProfile,
 updateUserProfile,
 clearUserProfile,
 clearSessionToken,
 isLoggedIn,
 isInCapacitor,
} from './services/api';
import { RemoteKodingNotifications } from './services/remoteKodingNotifications';
import type { ConversationMode, OllamaModel, UserProfile, PluginMode } from './types';
import { OPEN_KODING_ADVANCED } from './utils/kodingActionSettings';

function App() {
 const [user, setUser] = useState<UserProfile | null>(() => getUserProfile());
 const [serverConnected, setServerConnected] = useState(false);
 const [sessionChecked, setSessionChecked] = useState(false);
 // Check for existing session on startup
 useEffect(() => {
 (async () => {
 if (isLoggedIn()) {
 const result = await api.checkSession();
 if (result.authenticated && result.user) {
 setUser(result.user);
 } else if (!(isInCapacitor() && result.unreachable && getUserProfile())) {
 // Session expired or invalid — user will need to login
 clearSessionToken();
 setUser(null);
 }
 } else {
 setUser(null);
 }
 setSessionChecked(true);
 })();
 }, []);

 // Backend told us our token is dead (401 from a session-protected route).
 // Drop to the login screen instead of letting every request fail silently —
 // this is what previously left the client looking frozen/"lost connection".
 useEffect(() => {
 const onAuthInvalid = () => {
 if (isInCapacitor()) void RemoteKodingNotifications.clear().catch(() => {});
 clearUserProfile();
 setUser(null);
 };
 window.addEventListener('auth:invalid', onAuthInvalid);
 return () => window.removeEventListener('auth:invalid', onAuthInvalid);
 }, []);

 // Backend watchdog: when the server stops answering, flip serverConnected off
 // so the reconnect screen appears; when it answers again, flip back on —
 // ChatApp remounts fresh and refetches everything. The app heals itself after
 // a backend crash — no client restart needed. (Previously a backend error
 // left the UI half-dead: sends did nothing, new-chat created nothing, until
 // the user restarted the app.)
 // Two consecutive failures are required before tearing down — a single
 // dropped health check (Wi-Fi blip, GC pause) must not unmount the whole
 // app mid-chat and throw away the user's state.
 useEffect(() => {
 if (!user) return;
 let cancelled = false;
 let failures = 0;
 const poll = async () => {
 const healthy = await api.getHealth();
 if (cancelled) return;
 failures = healthy ? 0 : failures + 1;
 if (healthy) {
 setServerConnected(true);
 } else if (failures >= 2) {
 setServerConnected(false);
 }
 };
 const timer = setInterval(poll, 5000);
 poll();
 return () => { cancelled = true; clearInterval(timer); };
 }, [user]);

 if (!sessionChecked) {
 // Show a loading state while checking session
 return (
 <div style={{
 height: '100vh',
 display: 'flex',
 alignItems: 'center',
 justifyContent: 'center',
 backgroundColor: '#030712',
 color: 'white',
 fontSize: '14px',
 }}>
 <div style={{ textAlign: 'center' }}>
 <div style={{ fontSize: '24px', marginBottom: '12px' }}><Bot size={28} color="#fff" /></div>
 <div style={{ color: '#9ca3af' }}>Checking session...</div>
 </div>
 </div>
 );
 }

 if (!user) {
 return (
 <UserSetup
 onSubmit={(name) => {
 // Profile is already saved by api.register()/api.login() — just load it
 const existing = getUserProfile();
 if (existing) {
 setUser(existing);
 } else {
 const profile = createUserProfile(name);
 setUser(profile);
 }
 }}
 />
 );
 }

 if (!serverConnected) {
 return <ServerConnect onConnected={() => setServerConnected(true)} />;
 }

 return (
 <ToastProvider>
 <ChatApp
 user={user}
 onSwitchUser={async () => {
 if (isInCapacitor()) void RemoteKodingNotifications.clear().catch(() => {});
 await api.logout();
 setUser(null);
 }}
 />
 </ToastProvider>
 );
}

interface ChatAppProps {
 user: UserProfile;
 onSwitchUser: () => void;
}

function ChatApp({ user, onSwitchUser }: ChatAppProps) {
 const remoteKoding = isInCapacitor();
 const remoteSelectionKey = `ai-chat:remote-koding:${user.id}`;
 const [initialRemoteSelection] = useState(() => remoteKoding ? sessionStorage.getItem(remoteSelectionKey) : null);
 const workSelectionKey = `ai-chat:work-session:${user.id}`;
 const [initialWorkSelection] = useState(() => localStorage.getItem(workSelectionKey));
 const initialMode = initialWorkSelection !== null ? 'work' : initialRemoteSelection !== null ? 'agent' : 'chat';
 const [serverConfigOpen, setServerConfigOpen] = useState(false);
 const {
 loading: assignmentsLoading,
 isKasalix,
 getChatModel,
 getResolvedModel,
 } = useModelAssignments();
 const { theme, toggleTheme } = useTheme();
 const {
 memory,
 toggleMemory,
 addEntry: addMemoryEntry,
 editEntry: editMemoryEntry,
 removeEntry: removeMemoryEntry,
 addCategory: addMemoryCategory,
 removeCategory: removeMemoryCategory,
 resetMemory,
 refresh: refreshMemory,
 } = useMemory();
 const [activeId, setActiveId] = useState<string | null>((initialWorkSelection ?? initialRemoteSelection) || null);
 const { conversations, loading: conversationsLoading, create, remove, rename, update, refresh, liveRun,
   reasoningPreferences, saveReasoningPreference } = useConversations(activeId);
 const [sidebarOpen, setSidebarOpen] = useState(false);
 const [settingsSection, setSettingsSection] = useState<'core' | 'koding' | null>(null);
 useEffect(() => {
 const openKoding = () => setSettingsSection('koding');
 window.addEventListener(OPEN_KODING_ADVANCED, openKoding);
 return () => window.removeEventListener(OPEN_KODING_ADVANCED, openKoding);
 }, []);
 const [mode, setMode] = useState<ConversationMode>(initialMode);
 const [viewTab, setViewTab] = useState<ConversationMode>(initialMode);
 useEffect(() => {
 if (mode === 'work') localStorage.setItem(workSelectionKey, activeId ?? '');
 else localStorage.removeItem(workSelectionKey);
 }, [workSelectionKey, mode, activeId]);
 useEffect(() => {
 if (!remoteKoding) return;
 if (mode === 'agent') sessionStorage.setItem(remoteSelectionKey, activeId ?? '');
 else sessionStorage.removeItem(remoteSelectionKey);
 }, [remoteKoding, remoteSelectionKey, mode, activeId]);
 const [pluginModes, setPluginModes] = useState<PluginMode[]>([]);
 const [selectedPluginModeId, setSelectedPluginModeId] = useState<string | null>(null);
 const selectedPluginMode = pluginModes.find((item) => item.id === selectedPluginModeId) || null;
 const currentViewRef = useRef(selectedPluginModeId || mode);
 currentViewRef.current = selectedPluginModeId || mode;
 const [offlineWorkspace, setOfflineWorkspace] = useState<string | null>(null);
 const [searchQuery, setSearchQuery] = useState('');
 const [searchActive, setSearchActive] = useState(false);
 const [installedModels, setInstalledModels] = useState<OllamaModel[] | null>(null);
 const chatModel = assignmentsLoading ? 'qwen3:4b' : getChatModel();
 const chatModelName = assignmentsLoading ? '' : getResolvedModel('chat').model;
 const codeAssignment = getResolvedModel('code');

 const handleSearchChange = (query: string) => {
 setSearchQuery(query);
 if (query) setSearchActive(true);
 };

 const handleSearchClose = () => {
 setSearchActive(false);
 setSearchQuery('');
 };

 const [localUser, setLocalUser] = useState(user);

 useEffect(() => {
 setLocalUser(user);
 }, [user]);

 // Refresh capabilities after returning from the Engine or Server App.
 useEffect(() => {
 let cancelled = false;
 const loadModels = async () => {
 try {
 const list = await api.getModels();
 if (cancelled) return;
 setInstalledModels(list);
 } catch {
 // Keep the last known list while the server is offline.
 }
 };
 void loadModels();
 window.addEventListener('focus', loadModels);
 return () => {
 cancelled = true;
 window.removeEventListener('focus', loadModels);
 };
 }, [chatModelName, codeAssignment.model]);

 const installedChatModel = installedModels?.find(item => item.name === chatModelName)
 ?? installedModels?.find(item => item.provider !== 'kasalix' && item.name === `${chatModelName}:latest`);
 const chatModelDetails = { ...installedChatModel, name: chatModelName };
 const workModelName = assignmentsLoading ? '' : chatModel;
 const installedWorkModel = installedModels?.find(item => item.name === workModelName)
 ?? installedModels?.find(item => item.provider !== 'kasalix' && item.name === `${workModelName}:latest`);
 const workModelDetails = { ...installedWorkModel, name: workModelName };
 const installedCodeModel = installedModels?.find(item => item.name === codeAssignment.model ||
 (item.provider !== 'kasalix' && item.name.split(':')[0] === codeAssignment.model.split(':')[0]));
 const codeModelName = assignmentsLoading ? '' :
 ((!installedModels || installedCodeModel) && codeAssignment.model) || chatModel;
 const codingModel = { ...(installedModels?.find(item => item.name === codeModelName) ?? installedCodeModel), name: codeModelName };
 const chatReasoning = useModelReasoning(user.id, chatModelDetails, reasoningPreferences, saveReasoningPreference);
 const workReasoning = useModelReasoning(user.id, workModelDetails, reasoningPreferences, saveReasoningPreference);
 const codingReasoning = useModelReasoning(user.id, codingModel, reasoningPreferences, saveReasoningPreference);

 const model = chatModel;

 // Web search is always enabled (no toggle needed)

 // Cloud unavailable notification — listen for the custom event from useChat
 const toastHook = useToast();
 useEffect(() => {
 const handler = () => toastHook.warning('Cloud provider unavailable. Falling back to local models.');
 window.addEventListener('cloud-unavailable', handler);
 return () => window.removeEventListener('cloud-unavailable', handler);
 }, [toastHook]);

 const isMobile = useIsMobile();

 const activeConv = useMemo(
 () => (activeId ? conversations.find((c) => c.id === activeId) ?? null : null),
 [activeId, conversations]
 );

 const refreshPluginModes = useCallback(async () => {
 try {
 const modes = await api.getPluginModes();
 setPluginModes(modes);
 setSelectedPluginModeId((id) => id && !modes.some((item) => item.id === id) ? null : id);
 } catch (error) { console.warn('[App] Could not load plugin modes:', error); }
 }, []);
 useEffect(() => { void refreshPluginModes(); }, [refreshPluginModes]);

 // Refresh conversations when the window regains focus (helps Electron on startup)
 useEffect(() => {
 const onFocus = () => { refresh(); void refreshPluginModes(); };
 window.addEventListener('focus', onFocus);
 return () => window.removeEventListener('focus', onFocus);
 }, [refresh, refreshPluginModes]);

 // On mount in Electron: auto-detect the backend server on the network
 useEffect(() => {
 (async () => {
 const isElectron = !!(window as any).electronAPI?.isElectron;
 if (!isElectron) return;

 try {
 // Check if we already have a saved config
 const current = await (window as any).electronAPI.getBackendUrl();
 if (current?.hasSavedConfig) return; // Already configured

 // Auto-scan the subnet for the backend server
 const scanResult = await (window as any).electronAPI.scanSubnet();
 if (scanResult?.found && scanResult?.url) {
 // Save it automatically — no user interaction needed
 await (window as any).electronAPI.setBackendUrl(scanResult.url);
 // Reload so the proxy uses the new URL
 window.location.reload();
 }
 } catch (err) {
 console.warn('[App] Auto-detect failed:', err);
 }
 })();
 }, []);

 const handleNewChat = async () => {
 try {
 const conv = await create(model, undefined, mode, undefined, selectedPluginModeId || undefined);
 setActiveId(conv.id);
 setSidebarOpen(false);
 } catch (e) {
 // Never leave the button silently dead — if the backend hiccuped the
 // user gets a visible error and can simply try again.
 console.error('[App] Create conversation failed:', e);
 toastHook.error('Could not create a new chat. Is the server running? Try again.');
 }
 };

 const handleSelect = (id: string) => {
 setActiveId(id);
 setSidebarOpen(false);
 };

 const handleDelete = async (id: string) => {
 try {
 await remove(id);
 discardLiveConversation(user.id, id);
 if (activeId === id) setActiveId(null);
 } catch (e) {
 console.error('[App] Delete conversation failed:', e);
 toastHook.error('Could not delete the conversation. Try again.');
 }
 };

 // A brand-new chat becomes real server-side the moment its first stream
 // starts (the backend assigns the id as the very first SSE event). Register
 // it in the sidebar right away so the user can switch back to it mid-answer
 // and still see the live progress.
 const handleConversationStarted = useCallback((id: string) => {
 api.getConversation(id).then((conv) => update(conv)).catch(() => {});
 // If we're still on the fresh (unsaved) chat, adopt the real id so the
 // view re-attaches to the live stream instead of losing it.
 if (currentViewRef.current === (selectedPluginModeId || mode)) setActiveId((cur) => cur ?? id);
 }, [update, selectedPluginModeId, mode]);

 // Never yank the user back to a conversation whose stream finished while
 // they were browsing another chat — only adopt the id if they're still on
 // the fresh view.
 const handleConversationCreated = useCallback((id: string) => {
 if (currentViewRef.current === (selectedPluginModeId || mode)) setActiveId((cur) => cur ?? id);
 }, [selectedPluginModeId, mode]);

 const handleModeChange = (newMode: ConversationMode) => {
 const isElectron = !!(window as any).electronAPI?.isElectron;
 if (!isElectron && !remoteKoding && newMode === 'agent') return;
 setMode(newMode);
 setSelectedPluginModeId(null);
 setViewTab(newMode);
 setActiveId(null);
 if (remoteKoding && newMode === 'agent') {
 void refresh();
 setSidebarOpen(false);
 }
 };

 const handlePluginModeChange = (pluginMode: PluginMode) => {
 if (pluginMode.baseMode === 'agent' && !(window as any).electronAPI?.isElectron) return;
 setMode(pluginMode.baseMode);
 setViewTab(pluginMode.baseMode);
 setSelectedPluginModeId(pluginMode.id);
 setActiveId(null);
 };

 // Global keyboard shortcuts
 useEffect(() => {
 const handleKeyDown = (e: KeyboardEvent) => {
 // Ignore when typing in inputs
 const isInput = e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement;
 
 // Ctrl+N: New conversation
 if (e.ctrlKey && e.key === 'n') {
 e.preventDefault();
 handleNewChat();
 return;
 }
 // Ctrl+Shift+Delete: Delete current conversation
 if (e.ctrlKey && e.shiftKey && (e.key === 'Delete' || e.key === 'Backspace')) {
 e.preventDefault();
 if (activeId) handleDelete(activeId);
 return;
 }
 // Ctrl+F: Search messages
 if (e.ctrlKey && e.key === 'f' && mode === 'chat') {
 e.preventDefault();
 setSearchActive((prev) => !prev);
 if (searchActive) setSearchQuery('');
 return;
 }
 // Escape: Close search
 if (e.key === 'Escape' && searchActive) {
 handleSearchClose();
 return;
 }
 };
 document.addEventListener('keydown', handleKeyDown);
 return () => document.removeEventListener('keydown', handleKeyDown);
 }, [activeId, searchActive, mode, selectedPluginModeId]);

 return (
 <div className={`h-screen-dynamic flex bg-gray-950 text-white overflow-hidden ${selectedPluginMode ? 'plugin-mode' : ''}`}
 style={selectedPluginMode ? {
 '--plugin-accent': selectedPluginMode.theme.accent || '#7b9fc6',
 '--plugin-background': selectedPluginMode.theme.background || '#030712',
 '--plugin-surface': selectedPluginMode.theme.surface || '#111827',
 '--plugin-text': selectedPluginMode.theme.text || '#f9fafb',
 } as React.CSSProperties : undefined}>
 <Sidebar
 conversations={conversations}
 activeId={activeId}
 onSelect={handleSelect}
 onCreate={handleNewChat}
 onDelete={handleDelete}
 onRename={rename}
 isOpen={sidebarOpen}
 onClose={() => setSidebarOpen(false)}
 user={localUser}
 onSwitchUser={onSwitchUser}
 onUserSettings={() => setSettingsSection('core')}
 mode={mode}
 remoteKoding={remoteKoding}
 onModeChange={handleModeChange}
 pluginModes={pluginModes}
 selectedPluginModeId={selectedPluginModeId}
 onPluginModeChange={handlePluginModeChange}
 loading={conversationsLoading}
 />
 <div className="flex-1 flex flex-col min-w-0">
 <Header
 onMenuClick={() => setSidebarOpen(true)}
 conversation={activeConv}
 onConfigureServer={() => setServerConfigOpen(true)}
 />
 <div className="flex-1 flex flex-col min-h-0 overflow-hidden relative">
 {/* Smooth mode transition wrapper */}
 <div
 key={selectedPluginModeId || viewTab}
 className="flex-1 flex flex-col min-h-0 animate-mode-fade-in"
 >  {mode === 'agent' && remoteKoding ? (
 <RemoteKoding conversations={conversations} conversation={activeConv} loading={conversationsLoading}
 onSelect={id => { setActiveId(id); setSidebarOpen(false); }} onRefresh={refresh} liveRun={liveRun} model={codingModel}
 reasoning={codingReasoning} isKasalix={isKasalix} />
 ) : mode === 'agent' ? (
 <AgentWorkspace
 isKasalix={isKasalix}
 pluginMode={selectedPluginMode}
 key={activeConv?.id || 'new'}
 conversation={activeConv}
 liveRun={liveRun}
 offlineWorkspace={offlineWorkspace}
 onCreateNew={handleNewChat} model={model}
 codingModel={codingModel}
 reasoning={codingReasoning}
 userId={user.id}
 onMessageSent={() => { refresh(); refreshMemory(); }}
 onConversationCreated={handleConversationCreated}
 onConversationStarted={handleConversationStarted}
 onForkConversation={async (forkMessages) => {
 try {
 const conv = await create(model, undefined, 'agent', activeConv?.workspacePath, selectedPluginModeId || undefined, activeConv?.pluginSelection?.id);
 for (const msg of forkMessages) {
 await api.addConversationMessage(conv.id, msg.role as 'user' | 'assistant', msg.content);
 }
 try {
 const updatedConv = await api.getConversation(conv.id);
 update(updatedConv);
 setActiveId(updatedConv.id);
 refresh();
 } catch {
 setActiveId(conv.id);
 }
 setSidebarOpen(false);
 } catch (e) {
 console.error('[App] Fork (agent) failed:', e);
 toastHook.error('Could not start the agent session. Try again.');
 }
 }}
 />
 ) : (
 <ChatView
 isKasalix={isKasalix}
 pluginMode={selectedPluginMode}
 pluginSelection={activeConv?.pluginSelection}
 key={activeConv?.id || 'new'}
 initialMessages={activeConv?.messages || []}
 conversationId={activeConv?.id}
 revision={activeConv?.updatedAt}
 liveRun={liveRun}
 sessionPromptCache={activeConv?.sessionPromptCache}
 model={mode === 'work' ? workModelName : model}
 chatModel={mode === 'work' ? workModelDetails : chatModelDetails}
 reasoning={mode === 'work' ? workReasoning : chatReasoning}
 userId={user.id}
 onMessageSent={() => { refresh(); if (mode !== 'work') refreshMemory(); }}
 onConversationCreated={handleConversationCreated}
 onConversationStarted={handleConversationStarted}
 searchQuery={searchActive ? searchQuery : undefined}
 onSearchChange={handleSearchChange}
 onConversationUpdate={(id, updates) => {
 // Update local state immediately without waiting for API refresh
 api.getConversation(id).then((conv) => update(conv)).catch(() => {});
 }}
 onCreateWorkSession={mode === 'work' ? async () => (await create(workModelName, undefined, 'work')).id : undefined}
 onForkConversation={mode === 'work' ? undefined : async (forkMessages) => {
 try {
 const conv = await create(model, undefined, 'chat', undefined, selectedPluginModeId || undefined, activeConv?.pluginSelection?.id);
 // Add the forked messages to the new conversation
 for (const msg of forkMessages) {
 await api.addConversationMessage(conv.id, msg.role as 'user' | 'assistant', msg.content);
 }
 // Fetch the full conversation data so ChatView mounts with all messages
 try {
 const updatedConv = await api.getConversation(conv.id);
 update(updatedConv);
 setActiveId(updatedConv.id);
 // Force refresh sidebar immediately
 refresh();
 } catch {
 setActiveId(conv.id);
 }
 setSidebarOpen(false);
 } catch (e) {
 console.error('[App] Fork (chat) failed:', e);
 toastHook.error('Could not fork the conversation. Try again.');
 }
 }}
 />
 )}
 </div>
 </div>
 </div>

 <UserSettingsModal
 isKasalix={isKasalix}
 open={settingsSection !== null}
 initialSection={settingsSection ?? 'core'}
 onClose={() => setSettingsSection(null)}
 profile={localUser}
 onUpdate={(updates) => {
 const updated = updateUserProfile(updates);
 setLocalUser(updated);
 return updated;
 }}
 onSwitch={onSwitchUser}
 theme={theme}
 onToggleTheme={toggleTheme}
 memoryEnabled={memory.enabled}
 memoryCategories={memory.categories}
 onToggleMemory={toggleMemory}
 onAddMemoryEntry={addMemoryEntry}
 onEditMemoryEntry={editMemoryEntry}
 onRemoveMemoryEntry={removeMemoryEntry}
 onAddMemoryCategory={addMemoryCategory}
 onRemoveMemoryCategory={removeMemoryCategory}
 onResetMemory={resetMemory}
 onRefreshMemory={refreshMemory}
 />

 {/* Update notification banner — shows in Electron when new version is available */}
 <UpdateBanner />

 {/* Server configuration modal — lets the user change the backend address when the app can't reach it */}
 {serverConfigOpen && (
 <ServerConfig
 onSaved={() => { window.location.reload(); }}
 showClose
 onClose={() => setServerConfigOpen(false)}
 />
 )}

 {/* Server down overlay — shows only when running in Electron and server is offline */}
 <ServerDownOverlay
 isElectron={!!(window as any).electronAPI?.isElectron}
 onConfigure={() => setServerConfigOpen(true)}
 onBrowseFolder={async () => {
 try {
 const result = await (window as any).electronAPI.openFolderDialog();
 if (!result.canceled && result.path) {
 setOfflineWorkspace(result.path);
 handleModeChange('agent');
 }
 } catch (e) {
 console.error('Browse folder failed:', e);
 }
 }}
 />

 </div>
 );
}

export default App;
