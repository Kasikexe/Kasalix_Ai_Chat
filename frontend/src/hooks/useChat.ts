import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ConversationMode, EngineUsage, LiveConversationRun, ReasoningSelection, Message } from '../types';
import { api } from '../services/api';
import { useLiveRunDuration } from './useLiveRunDuration';
import { playKodingCompletionSound, prepareKodingCompletionSound } from '../utils/kodingCompletionSound';

const SYSTEM_PROMPT_KEY = 'ai-chat:systemPrompt';

function loadSystemPrompt(): string | null {
  try {
    return localStorage.getItem(SYSTEM_PROMPT_KEY) || null;
  } catch {
    return null;
  }
}

// Storage keys for advanced settings
const TEMP_KEY = 'ai-chat:temperature';
const TOP_P_KEY = 'ai-chat:top_p';
const MAX_TOKENS_KEY = 'ai-chat:maxTokens';
const AUTO_TITLE_KEY = 'ai-chat:autoTitle';

export function loadSettings() {
  return {
    temperature: parseFloat(localStorage.getItem(TEMP_KEY) ?? '') || undefined,
    top_p: parseFloat(localStorage.getItem(TOP_P_KEY) ?? '') || undefined,
    max_tokens: parseInt(localStorage.getItem(MAX_TOKENS_KEY) ?? '', 10) || undefined,
    autoTitle: localStorage.getItem(AUTO_TITLE_KEY) !== 'false',
  };
}

// ─── Live stream store ───────────────────────────────────────────────────────
// Streaming state lives here (module-level) instead of inside the hook so a
// conversation's in-flight reply survives view switches: when the ChatView for
// a conversation unmounts (you open another chat mid-answer) the stream keeps
// updating this entry, and when you come back the freshly mounted hook simply
// re-attaches to the same entry — your typed message, the partial answer and
// the stage progress are all still there.

interface StreamHandlers {
  onConversationUpdate?: (id: string, updates: Partial<{ title: string }>) => void;
  /** Fired the first time a brand-new chat gets its real conversation id. */
  onConversationStarted?: (id: string) => void;
  onAgentTool?: (call: { tool: string; args: Record<string, unknown> }) => void;
  onToolResult?: (r: { tool: string; ok: boolean; output: string }) => void;
  onFileWritten?: (write: { path: string; changeType: string; originalContent?: string | null; expectedContent?: string | null; snapshotAvailable?: boolean }) => void;
  onAgentCommand?: (cmd: { command: string; output: string; failed: boolean }) => void;
  onQuestion?: (q: { key: string; question: string }) => void;
  onApprovalRequest?: (q: { key: string; tool: string; args: Record<string, unknown> }) => void;
  onPlan?: (plan: string) => void;
}

interface LiveEntry {
  /** Scoped to the account, even before the backend assigns a conversation id. */
  key: string;
  conversationId: string | undefined;
  messages: Message[];
  serverMessages: Message[];
  serverRevision: number;
  reconciling: boolean;
  isStreaming: boolean;
  error: string | null;
  currentStage: string;
  stageHistory: string[];
  liveDuration: number;
  startTime: number;
  abort: AbortController | null;
  handlers: StreamHandlers;
  listeners: Set<() => void>;
  currentPlan: string;
  /** Accumulated thinking text since the last tool call (flushed to timeline on tool/finish) */
  thinkingBuffer: string;
  /** Live tokens/s estimate while streaming (chars/4 ÷ elapsed seconds) */
  liveTps: number | null;
  liveEngineUsage?: EngineUsage;
  /** Exact tokens/s from Ollama's final stats, applied to the message on done */
  finalTps: number | null;
  finalEvalCount: number | null;
  /** First content chunk timestamp — live tok/s starts from real generation, not request start */
  firstChunkAt: number;
  /** Content chars before the current visible round — excluded from the live rate */
  charsAtLastRoundStart: number;
  /** Sliding-window samples {time, roundChars} for the live tok/s rate */
  rateSamples: { t: number; chars: number }[];
  /** Last tick a live rate was computed (used to hide the badge when stalled) */
  lastRateAt: number;
  /** chars→tokens ratio for the live estimate — self-calibrated from Ollama's exact eval_count */
  charsPerToken: number;
}

const liveStore = new Map<string, LiveEntry>();
const conversationKey = (userId: string, id: string) => JSON.stringify([userId, id]);

function notify(entry: LiveEntry) {
  for (const listener of entry.listeners) listener();
}

function reconcileMessages(entry: LiveEntry, messages: Message[], revision: number, force = false) {
  if (revision < entry.serverRevision || (!force && revision === entry.serverRevision)) return;
  entry.serverRevision = revision;
  entry.serverMessages = messages;
  entry.messages = messages.map((message, index) => {
    const local = entry.messages[index];
    if (message.role === 'assistant' && local?.role === 'assistant' && local.content === message.content) {
      return { ...local, ...message, timeline: local.timeline ?? message.timeline };
    }
    return message;
  });
  notify(entry);
}

function getOrCreateLiveEntry(
  key: string,
  initialMessages: Message[],
  handlers: StreamHandlers = {},
  initialConversationId?: string
): LiveEntry {
  const existing = liveStore.get(key);
  if (existing) {
    // Re-attach: a live stream (or completed stream) owns the current state —
    // never overwrite it with possibly-stale server data on remount.
    existing.handlers = handlers;
    return existing;
  }
  const entry: LiveEntry = {
    key,
    // CRITICAL: seed with the existing conversation id so follow-up messages
    // continue the SAME conversation. Without this, every message in an
    // existing chat was sent without an id and the backend silently created a
    // brand-new conversation each time.
    conversationId: initialConversationId,
    messages: [...initialMessages],
    serverMessages: initialMessages,
    serverRevision: -1,
    reconciling: false,
    isStreaming: false,
    error: null,
    currentStage: '',
    stageHistory: [],
    liveDuration: 0,
    startTime: 0,
    abort: null,
    handlers,
    listeners: new Set(),
    currentPlan: '',
    thinkingBuffer: '',
    liveTps: null,
    finalTps: null,
    finalEvalCount: null,
    firstChunkAt: 0,
    charsAtLastRoundStart: 0,
    rateSamples: [],
    lastRateAt: 0,
    charsPerToken: 4,
  };
  liveStore.set(key, entry);
  return entry;
}

/** Move a live entry to a new key (a 'new' chat just got its real id). */
function migrateLiveEntry(fromKey: string, toKey: string): void {
  const entry = liveStore.get(fromKey);
  if (!entry || liveStore.has(toKey)) return;
  liveStore.delete(fromKey);
  entry.key = toKey;
  liveStore.set(toKey, entry);
}

/** Drop a conversation's cached stream state (used when it is deleted). */
export function discardLiveConversation(userId: string, id: string): void {
  liveStore.delete(conversationKey(userId, id));
}

// One shared timer drives every live duration counter, so it keeps counting
// even while the conversation's view is unmounted.
let timerStarted = false;
/** Sliding window for the live tok/s rate — only recent generation counts. */
const RATE_WINDOW_MS = 3000;
function ensureLiveTimer() {
  if (timerStarted) return;
  timerStarted = true;
  setInterval(() => {
    const now = Date.now();
    for (const entry of liveStore.values()) {
      if (entry.isStreaming && entry.startTime) {
        entry.liveDuration = now - entry.startTime;
        // LIVE tokens/s — a sliding-window INSTANTANEOUS rate, not a
        // cumulative average. (The old cumulative math spiked at the start
        // — first burst ÷ tiny elapsed — then decayed toward garbage
        // whenever thinking/tools/pauses added elapsed time without
        // content, making a steady 15 tok/s model read as 5.)
        const totalChars = entry.messages.reduce(
          (acc, m) => acc + (m.role === 'assistant' ? m.content.length : 0),
          0
        );
        const roundChars = Math.max(0, totalChars - entry.charsAtLastRoundStart);
        entry.rateSamples.push({ t: now, chars: roundChars });
        while (entry.rateSamples.length > 2 && now - entry.rateSamples[0].t > RATE_WINDOW_MS) {
          entry.rateSamples.shift();
        }
        const oldest = entry.rateSamples[0];
        const spanS = (now - oldest.t) / 1000;
        const delta = roundChars - oldest.chars;
        if (spanS >= 1.2 && delta > 2) {
          // Requires ~1.2s of window so an initial burst can't fake a huge
          // speed; the ratio is calibrated from Ollama's real eval_count.
          entry.liveTps = Math.max(1, Math.round(delta / entry.charsPerToken / spanS));
          entry.lastRateAt = now;
        } else if (now - entry.lastRateAt > 4000) {
          // No fresh content for 4s — thinking, running tools, or stalled.
          // Hide the badge instead of showing a decayed meaningless number.
          entry.liveTps = null;
        }
        notify(entry);
      }
    }
  }, 250);
}

// ─── Hook ────────────────────────────────────────────────────────────────────
export function useChat(
  model: string,
  userId: string,
  initialMessages: Message[],
  initialConversationId?: string,
  mode: ConversationMode = 'chat',
  workspacePath?: string,
  onConversationUpdate?: (id: string, updates: Partial<{ title: string }>) => void,
  planningEnabled = false,
  autoApply = false,
  onAgentTool?: (call: { tool: string; args: Record<string, unknown> }) => void,
  onFileWritten?: (write: { path: string; changeType: string; originalContent?: string | null; expectedContent?: string | null; snapshotAvailable?: boolean }) => void,
  onAgentCommand?: (cmd: { command: string; output: string; failed: boolean }) => void,
  onQuestion?: (q: { key: string; question: string }) => void,
  onConversationStarted?: (id: string) => void,
  onApprovalRequest?: (q: { key: string; tool: string; args: Record<string, unknown> }) => void,
  onPlan?: (plan: string) => void,
  planMode?: 'off' | 'on' | 'auto',
  toolPermission?: 'auto' | 'read-only' | 'ask-each' | 'suggest' | 'auto-edit',
  pluginModeId?: string,
  reasoning?: ReasoningSelection,
  isKasalix = false,
  sync?: { revision?: number; liveRun?: LiveConversationRun | null },
) {
  const key = conversationKey(userId, initialConversationId ?? (mode === 'work' ? 'new-mode:work' : pluginModeId ? `new:${pluginModeId}` : 'new'));
  ensureLiveTimer();

  const makeHandlers = (): StreamHandlers => ({
    onConversationUpdate,
    onConversationStarted,
    onAgentTool,
    onFileWritten,
    onAgentCommand,
    onQuestion,
    onApprovalRequest,
    onPlan,
  });

  // The entry lives in the module store; this ref ALWAYS points at the store
  // object itself (never a copy), so mutations hit the object the listeners
  // and other mount instances share. A version counter only triggers renders —
  // the render reads live values straight from the ref.
  const entryRef = useRef<LiveEntry | null>(null);
  if (entryRef.current === null) {
    entryRef.current = getOrCreateLiveEntry(key, initialMessages, makeHandlers(), initialConversationId);
  }
  const [, setTick] = useState(0);

  // Subscribe to the live entry for this conversation. Re-runs when the
  // conversation changes and re-attaches to whatever stream is running for it.
  useEffect(() => {
    const target = getOrCreateLiveEntry(key, initialMessages, makeHandlers(), initialConversationId);
    entryRef.current = target;
    const listener = () => setTick((t) => t + 1);
    target.listeners.add(listener);
    return () => {
      target.listeners.delete(listener);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  const revision = sync?.revision;
  const liveRun = sync?.liveRun;
  const canReconcile = !entryRef.current.isStreaming && !entryRef.current.reconciling;
  useEffect(() => {
    const entry = entryRef.current!;
    if (initialConversationId && revision !== undefined && canReconcile) {
      reconcileMessages(entry, initialMessages, revision);
    }
  }, [initialConversationId, initialMessages, revision, canReconcile]);

  const startStream = useCallback(async (pluginItemId?: string, replaceFrom?: number): Promise<string | undefined> => {
    if (mode === 'agent') prepareKodingCompletionSound();
    // Guaranteed non-null: the render body above assigns it before any
    // callback can run.
    const e = entryRef.current!;
    const controller = new AbortController();
    e.abort = controller;
    e.reconciling = true;
    e.liveEngineUsage = undefined;
    const currentConvId = e.conversationId;
    const turn = currentConvId ? {
      messageCount: e.serverMessages.length,
      lastTimestamp: e.serverMessages.at(-1)?.timestamp ?? null,
      replaceFrom,
    } : undefined;
    let usage: EngineUsage | undefined;

    // Build messages to send — prepend system prompt if set
    const messagesToSend = (() => {
      const msgs = e.messages.slice(0, -1).filter((m) => m.role !== 'activity')
        .map(({ role, content }) => ({ role, content }));
      const sp = mode === 'work' ? null : loadSystemPrompt();
      if (!sp) return msgs;
      // Check if a system message with this exact content is already present
      const alreadyHasSystem = msgs.some((m) => m.role === 'system' && m.content === sp);
      if (alreadyHasSystem) return msgs;
      // Remove any previous custom system prompts and add the current one
      const filtered = msgs.filter((m) => m.role !== 'system');
      return [{ role: 'system' as const, content: sp }, ...filtered];
    })();

    const settings = loadSettings();

    try {
      const appendTimelineText = (type: 'narration' | 'notice', text: string) => {
        const msgs = e.messages;
        let assistantIdx = -1;
        for (let i = msgs.length - 1; i >= 0; i--) {
          if (msgs[i].role === 'assistant') { assistantIdx = i; break; }
        }
        if (assistantIdx >= 0) {
          const msg = msgs[assistantIdx];
          const timeline = [...(msg.timeline || [])];
          // Finish the current thinking event before adding the status.
          if (e.thinkingBuffer.trim()) {
            const last = timeline[timeline.length - 1];
            if (last?.type === 'thinking' && last.live) {
              timeline[timeline.length - 1] = { type: 'thinking', content: e.thinkingBuffer };
            } else {
              timeline.push({ type: 'thinking', content: e.thinkingBuffer });
            }
            e.thinkingBuffer = '';
          }
          timeline.push({ type, content: text });
          e.messages = msgs.map((m, i) => i === assistantIdx ? { ...m, timeline } : m);
        }
        notify(e);
      };
      await api.streamChat(
        model,
        messagesToSend,
        currentConvId,
        {
          onChunk: (chunk) => {
            if (!e.firstChunkAt) e.firstChunkAt = Date.now();
            const msgs = e.messages;
            // Find the last assistant message, not just the last message.
            // During the agent loop, onAgentTool inserts 'activity' role
            // messages between tool calls — appending to lastIdx would land
            // chunks on an activity message instead of the assistant reply.
            let assistantIdx = -1;
            for (let i = msgs.length - 1; i >= 0; i--) {
              if (msgs[i].role === 'assistant') { assistantIdx = i; break; }
            }
            if (assistantIdx >= 0) {
              e.messages = msgs.map((m, i) =>
                i === assistantIdx ? { ...m, content: m.content + chunk } : m
              );
            }
            notify(e);
          },
          onThinking: (chunk) => {
            // Accumulate thinking and surface it LIVE: the growing text goes
            // into a temporary live timeline event (pulsing indicator in the
            // UI). On flush (tool call / done) it becomes a normal collapsed
            // thinking event. Previously thinking only appeared AFTER the next
            // tool call — the user stared at nothing during long model rounds.
            e.thinkingBuffer += chunk;
            if (e.thinkingBuffer.trim()) {
              const msgs = e.messages;
              let assistantIdx = -1;
              for (let i = msgs.length - 1; i >= 0; i--) {
                if (msgs[i].role === 'assistant') { assistantIdx = i; break; }
              }
              if (assistantIdx >= 0) {
                const msg = msgs[assistantIdx];
                const timeline = [...(msg.timeline || [])];
                const last = timeline[timeline.length - 1];
                if (last?.type === 'thinking' && last.live) {
                  timeline[timeline.length - 1] = { type: 'thinking', content: e.thinkingBuffer, live: true };
                } else {
                  timeline.push({ type: 'thinking', content: e.thinkingBuffer, live: true });
                }
                e.messages = msgs.map((m, i) => i === assistantIdx ? { ...m, timeline } : m);
              }
            }
            notify(e);
          },
          onNarration: (text) => appendTimelineText('narration', text),
          onNotice: (text) => appendTimelineText('notice', text),
          onWorkFile: (file) => {
            let index = e.messages.length - 1;
            while (index >= 0 && e.messages[index].role !== 'assistant') index--;
            if (index < 0) return;
            e.messages = e.messages.map((message, i) => i === index
              ? { ...message, workFiles: [...(message.workFiles ?? []), file] } : message);
            notify(e);
          },
          onConversationId: (id) => {
            const firstAssignment = !e.conversationId;
            e.conversationId = id;
            if (firstAssignment) migrateLiveEntry(e.key, conversationKey(userId, id));
            notify(e);
            // Only surface new conversations (regenerates/follow-ups reuse the
            // same id and are already registered).
            if (firstAssignment) e.handlers.onConversationStarted?.(id);
          },
          onStage: (stage) => {
            e.currentStage = stage;
            e.stageHistory = e.stageHistory[e.stageHistory.length - 1] === stage
              ? e.stageHistory
              : [...e.stageHistory, stage];
            // A new tool round is starting — remember how much content exists
            // so the live rate only counts the final visible round, and clear
            // the sliding window so old samples don't leak across rounds.
            if (stage === 'chat:thinking' || stage === 'tool:executing') {
              e.charsAtLastRoundStart = e.messages.reduce(
                (acc, m) => acc + (m.role === 'assistant' ? m.content.length : 0),
                0
              );
              e.rateSamples = [];
            }
            notify(e);
            // Cloud unavailable notification — show a toast so the user knows
            if (stage === 'cloud:unavailable') {
              // Dynamic import to avoid circular deps; ToastProvider is always mounted
              import('./useToast').then(({ useToast }) => {
                // We can't call the hook here (it's a callback, not a component),
                // so we dispatch a custom event that App.tsx listens for.
                window.dispatchEvent(new CustomEvent('cloud-unavailable'));
              }).catch(() => {});
            }
          },
          onMetrics: (m) => {
            // Exact stats from Ollama's final stream chunk — attached to the
            // last assistant message immediately and used on done.
            e.finalTps = m.tokensPerSecond;
            e.finalEvalCount = m.evalCount;
            e.liveTps = null;
            e.rateSamples = [];
            // Self-calibration: chars just generated ÷ exact token count
            // gives the real chars→token ratio for THIS model's output style
            // (code-heavy output is ~1.5, prose ~4 — a fixed guess was off
            // by 3x). Clamp to sane bounds so one weird round can't poison it.
            const roundChars = Math.max(0,
              e.messages.reduce((acc, msg) => acc + (msg.role === 'assistant' ? msg.content.length : 0), 0)
              - e.charsAtLastRoundStart
            );
            if (m.evalCount > 0 && roundChars > 0) {
              const measured = roundChars / m.evalCount;
              e.charsPerToken = Math.min(12, Math.max(1, measured));
            }
            const msgs = e.messages;
            let assistantIdx = -1;
            for (let i = msgs.length - 1; i >= 0; i--) {
              if (msgs[i].role === 'assistant') { assistantIdx = i; break; }
            }
            if (assistantIdx >= 0) {
              e.messages = msgs.map((msg, i) =>
                i === assistantIdx ? { ...msg, tokensPerSecond: m.tokensPerSecond, evalCount: m.evalCount } : msg
              );
            }
            notify(e);
          },
          onEngineUsage: (id, received, final) => {
            if (id !== e.conversationId || e.abort !== controller) return;
            if (final) usage = received;
            e.liveEngineUsage = received;
            notify(e);
          },
          onModelInfo: (model, source) => {
            const msgs = e.messages;
            let assistantIdx = -1;
            for (let i = msgs.length - 1; i >= 0; i--) {
              if (msgs[i].role === 'assistant') { assistantIdx = i; break; }
            }
            if (assistantIdx >= 0) {
              e.messages = msgs.map((m, i) =>
                i === assistantIdx ? { ...m, generatedBy: model, modelSource: source as 'local' | 'cloud' } : m
              );
              notify(e);
            }
          },
          onSources: (sources) => {
            // Pages the web search used — attached to the streaming reply so
            // they show (and stay) with it. Arrives before 'done'.
            if (!sources.length) return;
            const msgs = e.messages;
            let assistantIdx = -1;
            for (let i = msgs.length - 1; i >= 0; i--) {
              if (msgs[i].role === 'assistant') { assistantIdx = i; break; }
            }
            if (assistantIdx >= 0) {
              e.messages = msgs.map((m, i) =>
                i === assistantIdx ? { ...m, sources } : m
              );
              notify(e);
            }
          },
          onDone: async (receivedDone) => {
            const shouldPlaySound = mode === 'agent' && receivedDone && e.abort === controller && !controller.signal.aborted;
            // Flush any remaining thinking buffer to the timeline (finalize the
            // live event in place if present — no duplicate row)
            if (e.thinkingBuffer.trim()) {
              const msgs = e.messages;
              let assistantIdx = -1;
              for (let i = msgs.length - 1; i >= 0; i--) {
                if (msgs[i].role === 'assistant') { assistantIdx = i; break; }
              }
              if (assistantIdx >= 0) {
                const msg = msgs[assistantIdx];
                const timeline = [...(msg.timeline || [])];
                const last = timeline[timeline.length - 1];
                if (last?.type === 'thinking' && last.live) {
                  timeline[timeline.length - 1] = { type: 'thinking', content: e.thinkingBuffer };
                } else {
                  timeline.push({ type: 'thinking' as const, content: e.thinkingBuffer });
                }
                e.messages = msgs.map((m, i) => i === assistantIdx ? { ...m, timeline } : m);
              }
              e.thinkingBuffer = '';
            }
            // IMPORTANT: clear the streaming state FIRST — the auto-title call
            // below makes network requests that can hang (slow Ollama model
            // load, backend busy). If we cleared the state after it, the UI
            // would stay stuck in "replying" forever even though the reply
            // finished streaming.
            e.isStreaming = false;
            e.currentStage = '';
            e.abort = null;
            e.liveTps = null;
            notify(e);

            // Store response duration on the last assistant message
            const duration = Date.now() - e.startTime;
            let durationIdx = -1;
            for (let i = e.messages.length - 1; i >= 0; i--) {
              if (e.messages[i].role === 'assistant') { durationIdx = i; break; }
            }
            if (durationIdx >= 0) {
              if (shouldPlaySound && e.messages[durationIdx].content.trim()) playKodingCompletionSound();
              e.messages = e.messages.map((m, i) =>
                i === durationIdx ? { ...m, durationMs: duration, engineUsage: usage } : m
              );
              notify(e);
            }

            // Auto-title: if this is the first response and autoTitle is enabled
            if (mode !== 'work' && settings.autoTitle && currentConvId) {
              const lastMsg = e.messages[e.messages.length - 1];
              const hasContent = lastMsg && lastMsg.role === 'assistant' && lastMsg.content.length > 0;
              if (hasContent && e.messages.length <= 3) {
                const userMsg = messagesToSend.find((m) => m.role === 'user');
                if (userMsg) {
                  const textOnly = userMsg.content.replace(/\[image:[^\]]+\]/g, '').trim();
                  if (textOnly) {
                    try {
                      const title = await api.generateTitle(textOnly, model);
                      await api.updateConversation(currentConvId, { title });
                      // Notify parent to update local conversation state immediately
                      e.handlers.onConversationUpdate?.(currentConvId, { title });
                    } catch (err) {
                      console.error('[useChat] Auto-title failed:', err);
                    }
                  }
                }
              }
            }
          },
          onAgentTool: (call) => {
            e.handlers.onAgentTool?.(call);
            // Append a tool event to the assistant message's timeline
            const argPreview = call.tool === 'browser'
              ? [call.args?.operation, call.args?.path || call.args?.url || call.args?.selector].filter((v) => typeof v === 'string').join(' ')
              : call.tool === 'run_command' && typeof call.args?.operation === 'string' && call.args.operation !== 'start'
              ? [call.args.operation, call.args.process_id].filter((v) => typeof v === 'string').join(' ')
              : call.tool === 'run_command' && typeof call.args?.command === 'string'
              ? call.args.command + (typeof call.args.cwd === 'string' ? ` (cwd: ${call.args.cwd})` : '')
              : typeof call.args?.path === 'string'
              ? call.args.path
              : typeof call.args?.command === 'string'
              ? call.args.command
              : typeof call.args?.query === 'string'
              ? call.args.query
              : mode === 'work' && typeof call.args?.title === 'string'
              ? call.args.title
              : '';
            // Search backwards for the LAST assistant message (not the first)
            let assistantIdx = -1;
            for (let i = e.messages.length - 1; i >= 0; i--) {
              if (e.messages[i].role === 'assistant') { assistantIdx = i; break; }
            }
            if (assistantIdx >= 0) {
              const msg = e.messages[assistantIdx];
              const timeline = [...(msg.timeline || [])];
              // Flush accumulated thinking buffer as a timeline event before this tool call.
              // If the live event exists, finalize it in place (no duplicate row).
              if (e.thinkingBuffer.trim()) {
                const last = timeline[timeline.length - 1];
                if (last?.type === 'thinking' && last.live) {
                  timeline[timeline.length - 1] = { type: 'thinking', content: e.thinkingBuffer };
                } else {
                  timeline.push({ type: 'thinking', content: e.thinkingBuffer });
                }
                e.thinkingBuffer = '';
              }
              timeline.push({ type: 'tool', tool: call.tool, args: argPreview, status: 'running' as const });
              e.messages = e.messages.map((m, i) => i === assistantIdx ? { ...m, timeline } : m);
            } else {
              // Fallback: create activity message if no assistant message exists yet
              e.messages = [...e.messages, {
                role: 'activity' as const,
                content: `${call.tool}${argPreview ? ': ' + argPreview : ''}`,
                activityTool: call.tool,
                activityArgs: argPreview,
                activityStatus: 'running' as const,
                activityMs: 0,
                timestamp: Date.now(),
              }];
            }
            notify(e);
          },
          onFileWritten: (write) => e.handlers.onFileWritten?.(write),
          onToolResult: (r) => {
            // Attach the tool's output (command stdout, edit diff) to the most
            // recent matching tool event without a result yet — makes tool rows
            // clickable to reveal what actually happened.
            for (let i = e.messages.length - 1; i >= 0; i--) {
              const m = e.messages[i];
              if (m.role !== 'assistant' || !m.timeline) continue;
              const timeline = [...m.timeline];
              for (let j = timeline.length - 1; j >= 0; j--) {
                const ev = timeline[j];
                if (ev.type === 'tool' && ev.tool === r.tool && ev.result === undefined) {
                  timeline[j] = { ...ev, result: r.output, ok: r.ok, status: r.ok ? 'done' : 'error' };
                  e.messages = e.messages.map((mm, k) => k === i ? { ...mm, timeline } : mm);
                  notify(e);
                  return;
                }
              }
            }
          },
          onAgentCommand: (cmd) => e.handlers.onAgentCommand?.(cmd),
          onQuestion: (q) => e.handlers.onQuestion?.(q),
          onApprovalRequest: (q) => e.handlers.onApprovalRequest?.(q),
          onPlan: (plan) => {
            e.currentPlan = plan;
            // Chat message is emitted by the backend (onChunk) — no duplicate injection here.
            notify(e);
          },
          onError: (err) => {
            // Store duration even on error if there's partial content
            const duration = Date.now() - e.startTime;
            const lastIdx = e.messages.length - 1;
            if (lastIdx >= 0 && e.messages[lastIdx].role === 'assistant') {
              e.messages = e.messages.map((m, i) =>
                i === lastIdx ? { ...m, durationMs: duration } : m
              );
            }
            e.error = err;
            e.isStreaming = false;
            e.currentStage = '';
            e.abort = null;
            e.liveTps = null;
            e.messages = e.messages.filter(
              (m) => !(m.role === 'assistant' && m.content === '')
            );
            notify(e);
            // Show the cloud-fallback toast only for genuinely cloud-specific
            // failures. This used to match "ollama error" anywhere, so a local
            // model error (e.g. "does not support tools") claimed the cloud
            // provider was unavailable and that we were falling back to local
            // models — while already running local models.
            if (mode !== 'work' && /cloud|api[ _-]?key|authentication|unauthorized|ollama\.com|getaddrinfo/i.test(err)) {
              import('./useToast').then(({ useToast }) => {
                window.dispatchEvent(new CustomEvent('cloud-unavailable'));
              }).catch(() => {});
            }
          },
        },
        controller.signal,
        mode,
        workspacePath,
        settings.temperature,
        settings.top_p,
        isKasalix ? undefined : settings.max_tokens,
        planningEnabled,
        autoApply,
        planMode,
        toolPermission,
        pluginModeId,
        pluginItemId,
        reasoning,
        turn,
      );
      return e.conversationId;
    } catch (err) {
      if (err instanceof Error && err.name === 'AbortError') return e.conversationId;
      e.error = err instanceof Error ? err.message : 'Unknown error';
      e.isStreaming = false;
      e.currentStage = '';
      e.abort = null;
      e.liveTps = null;
      notify(e);
    } finally {
      if (e.conversationId && !controller.signal.aborted) {
        try {
          const saved = await api.getConversation(e.conversationId, AbortSignal.timeout(6000));
          reconcileMessages(e, saved.messages, saved.updatedAt, true);
        } catch { /* The conversation sync will retry after the server is reachable. */ }
      }
      e.reconciling = false;
      notify(e);
    }
  }, [model, userId, mode, workspacePath, planningEnabled, autoApply, planMode, toolPermission, pluginModeId, reasoning, isKasalix]);

  const entry = entryRef.current!;
  const externalRun = !entry.reconciling && !entry.isStreaming && liveRun
    && liveRun.userTimestamp === entry.serverMessages.at(-1)?.timestamp ? liveRun : null;
  const externalDuration = useLiveRunDuration(externalRun);
  const visibleMessages = useMemo<Message[]>(() => externalRun ? [...entry.messages, {
    role: 'assistant', content: externalRun.content, thinking: externalRun.thinking, timeline: externalRun.timeline,
    thinkingActive: externalRun.thinkingActive, workFiles: externalRun.workFiles,
  }] : entry.messages, [entry.messages, externalRun]);

  const sendMessage = useCallback(
    async (content: string, pluginItemId?: string): Promise<string | undefined> => {
      const e = entryRef.current!;
      if (!content.trim() || e.isStreaming || e.reconciling || externalRun) return;

      const userMessage: Message = { role: 'user', content: content.trim(), timestamp: Date.now() };
      const assistantMessage: Message = { role: 'assistant', content: '', timestamp: Date.now() };

      e.messages = [...e.messages, userMessage, assistantMessage];
      e.isStreaming = true;
      e.error = null;
      e.startTime = Date.now();
      e.stageHistory = [];
      e.liveTps = null;
      e.finalTps = null;
      e.finalEvalCount = null;
      e.firstChunkAt = 0;
      e.charsAtLastRoundStart = 0;
      e.rateSamples = [];
      e.lastRateAt = 0;
      // charsPerToken persists — it's calibrated from Ollama's exact counts
      // and carries across messages for a better live estimate.
      notify(e);

      return startStream(pluginItemId);
    },
    [startStream, externalRun]
  );

  const regenerate = useCallback(
    async (): Promise<string | undefined> => {
      const e = entryRef.current!;
      if (e.isStreaming || e.reconciling || externalRun) return;

      const msgs = e.messages;
      let lastUserIdx = -1;
      for (let i = msgs.length - 1; i >= 0; i--) {
        if (msgs[i].role === 'user') {
          lastUserIdx = i;
          break;
        }
      }
      if (lastUserIdx === -1 || lastUserIdx === msgs.length - 1) return;

      e.messages = msgs.slice(0, lastUserIdx + 1);
      const assistantMessage: Message = { role: 'assistant', content: '', timestamp: Date.now() };
      e.messages = [...e.messages, assistantMessage];
      e.isStreaming = true;
      e.error = null;
      e.startTime = Date.now();
      e.stageHistory = [];
      e.liveTps = null;
      e.finalTps = null;
      e.finalEvalCount = null;
      e.firstChunkAt = 0;
      e.charsAtLastRoundStart = 0;
      e.rateSamples = [];
      e.lastRateAt = 0;
      // charsPerToken persists — it's calibrated from Ollama's exact counts
      // and carries across messages for a better live estimate.
      notify(e);

      return startStream(undefined, lastUserIdx);
    },
    [startStream, externalRun]
  );

  const editMessage = useCallback(
    async (index: number, newContent: string): Promise<string | undefined> => {
      const e = entryRef.current!;
      if (!newContent.trim() || e.isStreaming || e.reconciling || externalRun) return;

      e.messages = e.messages.slice(0, index);
      const editedMessage: Message = { role: 'user', content: newContent.trim(), timestamp: Date.now() };
      const assistantMessage: Message = { role: 'assistant', content: '', timestamp: Date.now() };
      e.messages = [...e.messages, editedMessage, assistantMessage];
      e.isStreaming = true;
      e.error = null;
      e.startTime = Date.now();
      e.stageHistory = [];
      e.liveTps = null;
      e.finalTps = null;
      e.finalEvalCount = null;
      e.firstChunkAt = 0;
      e.charsAtLastRoundStart = 0;
      e.rateSamples = [];
      e.lastRateAt = 0;
      // charsPerToken persists — it's calibrated from Ollama's exact counts
      // and carries across messages for a better live estimate.
      notify(e);
      return startStream(undefined, index);
    },
    [startStream, externalRun]
  );

  const deleteMessage = useCallback(
    async (index: number): Promise<void> => {
      const e = entryRef.current!;
      if (e.isStreaming || e.reconciling || externalRun) return;
      if (!e.conversationId) {
        // Not saved yet — just remove locally
        e.messages = e.messages.filter((_, i) => i !== index);
        notify(e);
        return;
      }
      try {
        const updated = await api.deleteConversationMessage(e.conversationId, index);
        reconcileMessages(e, updated.messages, updated.updatedAt);
      } catch (err) {
        console.error('[useChat] Failed to delete message:', err);
      }
    },
    [externalRun]
  );

  const stopGeneration = useCallback(() => {
    const e = entryRef.current!;
    e.abort?.abort();
    // Also tell the server to stop the pipeline and persist resume state —
    // client-side fetch abort alone doesn't reliably stop it server-side.
    const convId = e.conversationId;
    if (convId) api.stopChat(convId);
    e.isStreaming = false;
    e.currentStage = '';
    e.abort = null;
    e.liveTps = null;
    notify(e);
  }, []);

  const e = entryRef.current!;
  let engineUsage = e.liveEngineUsage;
  if (!e.isStreaming) {
    engineUsage = undefined;
    for (let i = e.messages.length - 1; i >= 0; i--) {
      if (e.messages[i].role !== 'assistant') continue;
      engineUsage = e.messages[i].engineUsage;
      break;
    }
  }
  const addActivity = useCallback((activity: { tool: string; args: Record<string, unknown> }) => {
    const e = entryRef.current!;
    const argPreview = typeof activity.args?.path === 'string'
      ? activity.args.path
      : typeof activity.args?.command === 'string'
      ? activity.args.command
      : typeof activity.args?.query === 'string'
      ? activity.args.query
      : '';
    e.messages = [...e.messages, {
      role: 'activity' as const,
      content: `${activity.tool}${argPreview ? ': ' + argPreview : ''}`,
      activityTool: activity.tool,
      activityArgs: argPreview,
      activityStatus: 'done' as const,
      activityMs: 0,
      timestamp: Date.now(),
    }];
    notify(e);
  }, []);

  return {
    messages: visibleMessages,
    isStreaming: e.isStreaming || !!externalRun,
    isSettling: e.reconciling && !e.isStreaming,
    error: e.error,
    sendMessage,
    regenerate,
    editMessage,
    deleteMessage,
    stopGeneration,
    addActivity,
    conversationId: e.conversationId,
    currentStage: externalRun?.stage || e.currentStage,
    stageHistory: e.stageHistory,
    liveDuration: externalDuration ?? e.liveDuration,
    liveTps: e.liveTps,
    engineUsage: externalRun ? externalRun.engineUsage : engineUsage,
    currentPlan: e.currentPlan,
  };
}
