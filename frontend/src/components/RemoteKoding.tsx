import { useEffect, useMemo, useState } from 'react';
import { ArrowLeft, Bell, ChevronRight, FolderOpen, Monitor } from 'lucide-react';
import { ChatWindow } from './ChatWindow';
import { InputBar } from './InputBar';
import { ModelReasoningControl } from './ModelReasoningControl';
import { ToolApprovalPrompt } from './ToolApprovalPrompt';
import { useLiveRunDuration } from '../hooks/useLiveRunDuration';
import type { ModelReasoningChoice } from '../hooks/useModelReasoning';
import { api } from '../services/api';
import { RemoteKodingNotifications, watchRemoteKoding } from '../services/remoteKodingNotifications';
import type { Conversation, KodingPlanMode, KodingToolPermission, LiveConversationRun, Message, OllamaModel } from '../types';

interface Props {
  conversations: Conversation[];
  conversation: Conversation | null;
  loading: boolean;
  onSelect: (id: string | null) => void;
  onRefresh: () => Promise<void>;
  liveRun?: LiveConversationRun | null;
  model: OllamaModel;
  reasoning: ModelReasoningChoice;
  isKasalix: boolean;
}

const projectName = (path: string) => path.split(/[/\\]/).filter(Boolean).at(-1) || path;

export function RemoteKoding({ conversations, conversation, loading, onSelect, onRefresh, liveRun, model, reasoning, isKasalix }: Props) {
  const [notifications, setNotifications] = useState(false);
  const [notificationError, setNotificationError] = useState('');
  useEffect(() => {
    const refresh = () => RemoteKodingNotifications.checkPermissions()
      .then(result => setNotifications(result.notifications === 'granted')).catch(() => {});
    void refresh();
    window.addEventListener('focus', refresh);
    return () => window.removeEventListener('focus', refresh);
  }, []);

  const enableNotifications = async () => {
    try {
      const { notifications: permission } = await RemoteKodingNotifications.requestPermissions();
      const allowed = permission === 'granted';
      setNotifications(allowed);
      setNotificationError(allowed ? '' : 'Allow notifications in Android Settings to get completion alerts.');
    } catch {
      setNotificationError('Notifications are unavailable in this mobile build.');
    }
  };

  if (conversation?.workspacePath) {
    return <RemoteSession key={conversation.id} conversation={conversation} model={model} reasoning={reasoning} isKasalix={isKasalix}
      notifications={notifications} notificationError={notificationError} onEnableNotifications={enableNotifications}
      onBack={() => onSelect(null)} onRefresh={onRefresh} liveRun={liveRun} />;
  }

  const projects = new Map<string, Conversation[]>();
  for (const item of conversations) {
    if (item.mode !== 'agent' || !item.workspacePath || item.pluginModeId) continue;
    const sessions = projects.get(item.workspacePath) ?? [];
    sessions.push(item);
    projects.set(item.workspacePath, sessions);
  }

  return (
    <div className="min-h-0 flex-1 overflow-y-auto px-4 py-6">
      <div className="mx-auto max-w-lg">
        <div className="mb-5 flex items-center justify-between gap-3">
          <div>
            <h1 className="text-xl font-semibold text-white">Koding on your PC</h1>
            <p className="mt-1 flex items-center gap-1.5 text-xs text-emerald-400"><Monitor size={13} /> PC server connected</p>
          </div>
          {!notifications && <button type="button" onClick={enableNotifications}
            className="flex shrink-0 items-center gap-1.5 rounded-lg border border-gray-700 px-2.5 py-2 text-xs text-gray-200">
            <Bell size={14} /> Enable alerts
          </button>}
        </div>
        {notificationError && <p className="mb-4 text-xs text-amber-300" role="status">{notificationError}</p>}
        {loading && <p className="text-sm text-gray-400">Loading projects…</p>}
        {!loading && !projects.size && <p className="rounded-xl border border-gray-800 p-4 text-sm text-gray-400">
          Open a project in Koding on your PC using this account. Its sessions will appear here.
        </p>}
        <div className="space-y-3">
          {[...projects].map(([path, sessions]) => (
            <section key={path} className="overflow-hidden rounded-xl border border-gray-800 bg-gray-900/70">
              <div className="flex min-w-0 items-center gap-2 px-3 py-2.5">
                <FolderOpen size={16} className="shrink-0 text-[#9bb8d6]" />
                <h2 className="truncate text-sm font-medium text-gray-200" title={path}>{projectName(path)}</h2>
              </div>
              {sessions.map(item => (
                <button key={item.id} type="button" onClick={() => onSelect(item.id)}
                  className="flex w-full items-center justify-between gap-2 border-t border-gray-800 px-3 py-3 text-left text-sm text-gray-300 hover:bg-gray-800">
                  <span className="truncate">{item.title}</span><ChevronRight size={14} className="shrink-0 text-gray-500" />
                </button>
              ))}
            </section>
          ))}
        </div>
      </div>
    </div>
  );
}

function RemoteSession({ conversation, liveRun, model, reasoning, notifications, notificationError, onEnableNotifications, isKasalix, onBack, onRefresh }: {
  conversation: Conversation; model: OllamaModel; reasoning: ModelReasoningChoice; notifications: boolean; isKasalix: boolean;
  notificationError: string; onEnableNotifications: () => void;
  liveRun?: LiveConversationRun | null; onBack: () => void; onRefresh: () => Promise<void>;
}) {
  const last = Object.values(conversation.remoteRuns ?? {}).at(-1);
  const [pending, setPending] = useState<{ id: string; content: string } | null>(null);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState('');
  const [monitorError, setMonitorError] = useState('');
  const [planMode, setPlanMode] = useState<KodingPlanMode>('off');
  const [toolPermission, setToolPermission] = useState<KodingToolPermission>('auto');
  const { selection, select } = reasoning;
  const liveDuration = useLiveRunDuration(liveRun);
  const recorded = pending && conversation.remoteRuns?.[pending.id];
  const waiting = pending && !recorded ? pending : null;
  const running = !!(liveRun || waiting);

  useEffect(() => {
    if (recorded) setPending(null);
  }, [recorded]);

  const send = async (content: string, planning = planMode) => {
    if (sending || running || !content.trim()) return;
    setError('');
    setMonitorError('');
    setSending(true);
    const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
    try {
      if (notifications) {
        await watchRemoteKoding(conversation.id, id).catch(() => {
          setMonitorError('Android could not start background completion alerts for this run.');
        });
      }
      await api.startRemoteKoding(conversation.id, id, content, { reasoning: selection, planMode: planning, toolPermission });
      setPending({ id, content });
      void onRefresh();
    } catch (reason) {
      if (notifications) void RemoteKodingNotifications.unwatch({ runId: id }).catch(() => {});
      setError(reason instanceof Error ? reason.message : 'Could not start Koding on the PC.');
    } finally {
      setSending(false);
    }
  };

  const messages = useMemo<Message[]>(() => {
    if (!running) return conversation.messages;
    const visible = [...conversation.messages];
    if (waiting) visible.push({ role: 'user', content: waiting.content });
    visible.push({ role: 'assistant', content: liveRun?.content ?? '', thinking: liveRun?.thinking,
      thinkingActive: liveRun?.thinkingActive, timeline: liveRun?.timeline });
    return visible;
  }, [conversation.messages, running, waiting, liveRun]);
  const usage = running ? liveRun?.engineUsage : [...messages].reverse().find(item => item.role === 'assistant')?.engineUsage;
  const status = error || monitorError || notificationError || (!running && !sending && last?.error);
  return (
    <>
      <div className="flex items-center gap-3 border-b border-gray-800 px-3 py-2">
        <button type="button" onClick={onBack} aria-label="Back to PC projects" className="p-2 text-gray-300"><ArrowLeft size={17} /></button>
        <div className="min-w-0">
          <h1 className="truncate text-sm font-semibold text-white">{conversation.title}</h1>
          <p className="truncate text-xs text-gray-400">{projectName(conversation.workspacePath!)} · {running ? 'Running on PC' : 'On your PC'}</p>
        </div>
        {!notifications && <button type="button" onClick={onEnableNotifications} aria-label="Enable completion alerts"
          className="ml-auto shrink-0 rounded-lg border border-gray-700 p-2 text-gray-300"><Bell size={16} /></button>}
      </div>
      <ChatWindow messages={messages} isStreaming={running} currentStage={liveRun?.stage || 'agent:thinking'} liveDuration={liveDuration} />
      {status && <p role="status" className="px-4 py-2 text-xs text-amber-300">{status}</p>}
      {conversation.pendingPlan && !running && <button type="button" disabled={sending}
        className="mx-4 mb-2 self-start rounded-lg bg-[#1a3a33] px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50"
        onClick={() => { setPlanMode('off'); void send('Execute the saved plan.', 'off'); }}>Implement plan</button>}
      <InputBar onSend={content => { void send(content); }} onStop={() => { void api.stopChat(conversation.id).catch(() => setError('Could not stop the PC run.')); }}
        isStreaming={running} disabled={sending} draftKey={`remote:${conversation.id}`}
        promptCache={liveRun?.engineUsage?.sessionPromptCache ?? conversation.sessionPromptCache}
        planMode={planMode} onPlanModeChange={setPlanMode} toolPermission={toolPermission} onToolPermissionChange={setToolPermission}
        usagePending={running && isKasalix} toolbarEnd={<ModelReasoningControl key={model.name} model={model} selection={selection}
          contextUsage={usage?.contextUsage} usagePending={running && isKasalix} onChange={select} koding />} />
      {liveRun?.approval && <ToolApprovalPrompt key={liveRun.approval.key} approval={liveRun.approval} onResolved={() => { void onRefresh(); }} />}
    </>
  );
}
