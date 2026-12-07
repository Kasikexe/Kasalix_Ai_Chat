import { useEffect, useMemo, useRef, useState } from 'react';
import type { OllamaModel, ReasoningPreferences, ReasoningSelection } from '../types';
import { useToast } from './useToast';

export interface ModelReasoningChoice {
  selection?: ReasoningSelection;
  select: (value: string | boolean) => void;
}

export function useModelReasoning(userId: string, model: OllamaModel, shared: ReasoningPreferences | null,
  save: (model: string, value: string | boolean, onlyIfMissing?: boolean) => Promise<void>): ModelReasoningChoice {
  const key = `ai-chat:modelReasoning:${userId}`;
  const [local, setLocal] = useState<Record<string, string | boolean>>(() => {
    try {
      const saved = localStorage.getItem(key) ?? localStorage.getItem(`ai-chat:kodingReasoning:${userId}`);
      const parsed = JSON.parse(saved ?? '{}');
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed;
    } catch { /* Start with the model's available levels. */ }
    return {};
  });
  const migrated = useRef(new Set<string>());
  const { error } = useToast();

  const levels = model.reasoningEfforts ?? [];
  const legacy = local[model.name];
  const saved = shared?.models[model.name] ?? legacy;
  const effort = typeof saved === 'string' && levels.includes(saved) ? saved :
    levels.includes('off') ? 'off' : levels[0];
  const supportsToggle = model.supportsThinking !== false && model.supportsThinking !== undefined;
  const enabled = supportsToggle && saved === true;
  const selection = useMemo<ReasoningSelection | undefined>(() => {
    if (!model.name) return undefined;
    if (effort !== undefined) return { model: model.name, effort };
    if (supportsToggle) return { model: model.name, enabled };
    return undefined;
  }, [model.name, effort, supportsToggle, enabled]);

  const validLegacy = levels.length ? typeof legacy === 'string' && levels.includes(legacy) : supportsToggle && typeof legacy === 'boolean';
  useEffect(() => {
    if (!shared || !validLegacy || !model.name || shared.models[model.name] !== undefined || migrated.current.has(model.name)) return;
    migrated.current.add(model.name);
    void save(model.name, legacy, true).catch(() => { /* Keep the device choice if migration fails. */ });
  }, [shared, validLegacy, legacy, model.name, save]);

  const select = (value: string | boolean) => {
    const remember = () => {
      try {
        const stored = JSON.parse(localStorage.getItem(key) ?? '{}');
        localStorage.setItem(key, JSON.stringify({ ...stored, [model.name]: value }));
      } catch { /* Keep the choice for this session. */ }
      setLocal(current => ({ ...current, [model.name]: value }));
    };
    if (!shared) {
      remember();
      return;
    }
    void save(model.name, value).then(remember).catch(() => error('Could not save your reasoning level.'));
  };

  return { selection, select };
}
