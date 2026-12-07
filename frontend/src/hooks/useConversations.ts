import { useCallback, useEffect, useRef, useState } from 'react';
import type { Conversation, ConversationMode, LiveConversationRun, ReasoningPreferences } from '../types';
import { api } from '../services/api';

export function useConversations(activeId: string | null) {
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [loading, setLoading] = useState(true);
  const [liveRun, setLiveRun] = useState<LiveConversationRun | null>(null);
  const [reasoningPreferences, setReasoningPreferences] = useState<ReasoningPreferences | null>(null);
  const cache = useRef(new Map<string, Conversation>());
  const selected = useRef(activeId);
  selected.current = activeId;
  const pending = useRef<Promise<void> | null>(null);
  const supportsSync = useRef(true);
  const reasoningWrites = useRef<Promise<void>>(Promise.resolve());
  const updateReasoning = useCallback((next: ReasoningPreferences) => {
    setReasoningPreferences(current => current && current.revision >= next.revision ? current : next);
  }, []);

  const saveReasoningPreference = useCallback((model: string, value: string | boolean, onlyIfMissing?: boolean) => {
    const write = reasoningWrites.current.then(async () => {
      updateReasoning(await api.saveReasoningPreference(model, value, onlyIfMissing));
    });
    reasoningWrites.current = write.catch(() => {});
    return write;
  }, [updateReasoning]);

  const publish = useCallback(() => {
    setConversations([...cache.current.values()].sort((a, b) => b.updatedAt - a.updatedAt));
  }, []);

  const sync = useCallback(async () => {
    const snapshot = new Map(cache.current);
    const target = selected.current;
    try {
      const known = Object.fromEntries([...snapshot].map(([id, conversation]) => [id, conversation.updatedAt]));
      let result = supportsSync.current ? await api.syncConversations(known, target) : null;
      if (!result) {
        supportsSync.current = false;
        const remote = await api.getConversations();
        const ids = new Set(remote.map(conversation => conversation.id));
        result = { conversations: remote, deleted: [...snapshot.keys()].filter(id => !ids.has(id)), liveRun: null };
      }

      let changed = false;
      for (const id of result.deleted) {
        if (cache.current.get(id) === snapshot.get(id) && cache.current.delete(id)) changed = true;
      }
      for (const conversation of result.conversations) {
        const current = cache.current.get(conversation.id);
        if (current ? current.updatedAt >= conversation.updatedAt : snapshot.has(conversation.id)) continue;
        cache.current.set(conversation.id, conversation);
        changed = true;
      }
      if (changed) publish();
      if (result.reasoningPreferences) updateReasoning(result.reasoningPreferences);
      if (target === selected.current) setLiveRun(result.liveRun ? { ...result.liveRun, receivedAt: performance.now() } : null);
    } catch {
      // The health check handles offline UI. Keep the last snapshot for reconnect.
    } finally {
      setLoading(false);
    }
  }, [publish, updateReasoning]);

  const refresh = useCallback(() => {
    pending.current ??= sync().finally(() => { pending.current = null; });
    return pending.current;
  }, [sync]);

  useEffect(() => { void refresh(); }, [activeId, refresh]);
  const hasLiveRun = !!liveRun && liveRun.conversationId === activeId;
  useEffect(() => {
    const timer = setInterval(() => {
      if (!document.hidden && supportsSync.current) void refresh();
    }, hasLiveRun ? 800 : 1800);
    const onVisible = () => { if (!document.hidden) void refresh(); };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [refresh, hasLiveRun]);

  const update = useCallback((conv: Conversation) => {
    const current = cache.current.get(conv.id);
    if (current && current.updatedAt > conv.updatedAt) return;
    cache.current.set(conv.id, conv);
    publish();
  }, [publish]);

  const create = useCallback(async (model: string, title?: string, mode?: ConversationMode, workspacePath?: string, pluginModeId?: string, pluginItemId?: string) => {
    const conv = await api.createConversation(model, title, mode, workspacePath, pluginModeId, pluginItemId);
    update(conv);
    return conv;
  }, [update]);

  const remove = useCallback(async (id: string) => {
    await api.deleteConversation(id);
    cache.current.delete(id);
    publish();
  }, [publish]);

  const rename = useCallback(async (id: string, title: string) => {
    const updated = await api.updateConversation(id, { title });
    update(updated);
    return updated;
  }, [update]);

  return { conversations, loading, refresh, create, remove, rename, update, reasoningPreferences, saveReasoningPreference,
    liveRun: liveRun?.conversationId === activeId ? liveRun : null };
}
