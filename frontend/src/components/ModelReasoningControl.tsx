import { useEffect, useRef, useState } from 'react';
import { Brain, ChevronDown } from 'lucide-react';
import type { EngineUsage, OllamaModel, ReasoningSelection } from '../types';
import { loadContextCompactionPercent, loadKodingActionSettings, MAX_CONTEXT_COMPACTION_PERCENT, saveKodingActionSettings } from '../utils/kodingActionSettings';

interface Props {
  model: OllamaModel;
  selection?: ReasoningSelection;
  contextUsage?: EngineUsage['contextUsage'];
  usagePending?: boolean;
  koding?: boolean;
  onChange: (value: string | boolean) => void;
}

export function ModelReasoningControl({ model, selection, contextUsage, usagePending, koding, onChange }: Props) {
  const [open, setOpen] = useState<'reasoning' | 'context' | null>(null);
  const [compaction, setCompaction] = useState(loadContextCompactionPercent);
  const control = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const contextTrigger = useRef<HTMLButtonElement>(null);
  const levels = model.reasoningEfforts ?? [];
  const label = (id: string) => model.reasoningEffortLabels?.[id] ?? id;
  const effort = selection && 'effort' in selection ? selection.effort : undefined;
  const active = effort !== undefined ? levels.indexOf(effort) : 0;
  const legacy = selection && 'enabled' in selection ? selection : undefined;
  const percent = contextUsage?.limitTokens ? Math.round(contextUsage.usedTokens / contextUsage.limitTokens * 100) : 0;
  const fill = Math.max(0, Math.min(percent, 100));
  const contextLabel = contextUsage
    ? `${contextUsage.usedTokens.toLocaleString()} of ${contextUsage.limitTokens.toLocaleString()} tokens used (${percent}%)`
    : usagePending ? 'Context usage pending' : 'Context usage is unavailable';

  useEffect(() => {
    if (!open) return;
    const dismiss = (event: PointerEvent) => {
      if (!control.current?.contains(event.target as Node)) setOpen(null);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      setOpen(null);
      (open === 'context' ? contextTrigger : trigger).current?.focus();
    };
    window.addEventListener('pointerdown', dismiss);
    window.addEventListener('keydown', escape);
    return () => {
      window.removeEventListener('pointerdown', dismiss);
      window.removeEventListener('keydown', escape);
    };
  }, [open]);

  if (!model.name) return null;

  return (
    <div ref={control} className="relative ml-auto flex min-w-0 max-w-full items-center gap-1.5">
      <span className="max-w-48 truncate px-1 text-[11px] text-gray-300" title={model.name} aria-label={`Host model: ${model.label || model.name}`}>
        {model.label || model.name}
      </span>
      {(levels.length > 0 || legacy) && (
        <button
          ref={trigger}
          type="button"
          aria-label="Reasoning settings"
          aria-expanded={open === 'reasoning'}
          aria-controls="model-reasoning"
          onClick={() => setOpen(open === 'reasoning' ? null : 'reasoning')}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-gray-700/50 bg-gray-800 px-2 py-1 text-[11px] font-medium text-gray-200 hover:bg-gray-700"
        >
          <Brain size={13} className="text-blue-400" />
          {effort !== undefined ? label(effort) : legacy?.enabled ? 'Thinking on' : 'Thinking off'}
          <ChevronDown size={11} className={open === 'reasoning' ? 'rotate-180' : ''} />
        </button>
      )}
      {(koding || model.provider === 'kasalix' || contextUsage || usagePending) && (
        <button
          ref={contextTrigger}
          type="button"
          className={`flex shrink-0 items-center rounded-lg p-1.5 hover:bg-gray-700 ${usagePending && !contextUsage ? 'motion-safe:animate-pulse' : ''}`}
          aria-label="Context usage"
          aria-expanded={open === 'context'}
          aria-controls="model-context"
          onClick={() => {
            if (open !== 'context' && koding) setCompaction(loadContextCompactionPercent());
            setOpen(open === 'context' ? null : 'context');
          }}
          title={contextLabel}
        >
          <svg width="19" height="19" viewBox="0 0 20 20" fill="none" aria-hidden="true">
            <circle cx="10" cy="10" r="7.5" stroke="currentColor" strokeWidth="2.5" className="text-gray-700" />
            {contextUsage && (
              <circle cx="10" cy="10" r="7.5" pathLength="100" stroke="currentColor" strokeWidth="2.5"
                strokeDasharray={`${fill} 100`} transform="rotate(-90 10 10)" className="text-blue-400" />
            )}
          </svg>
        </button>
      )}
      {open === 'context' && (
        <div id="model-context" className="absolute bottom-full right-0 z-30 mb-2 w-72 max-w-[calc(100vw-2rem)] rounded-xl border border-gray-700 bg-gray-800 px-3 py-2.5 text-center shadow-xl">
          {contextUsage ? (
            <>
              <p className="text-xs font-medium tabular-nums text-gray-200">
                {contextUsage.usedTokens.toLocaleString()} / {contextUsage.limitTokens.toLocaleString()} tokens
              </p>
              <div role="progressbar" aria-label="Context used" aria-valuenow={fill} aria-valuetext={contextLabel}
                className="mt-2 h-2.5 overflow-hidden rounded-full bg-gray-700">
                <div className="h-full rounded-full bg-blue-500" style={{ width: `${fill}%` }} />
              </div>
              <p className="mt-1 text-[11px] tabular-nums text-gray-300">{percent}% used</p>
            </>
          ) : <p className="text-xs text-gray-300">{contextLabel}</p>}
          {koding && (
            <div className="mt-2.5 border-t border-gray-700 pt-2.5 text-left">
              <label htmlFor="context-compaction" className="flex items-center justify-between gap-2 text-xs font-medium text-gray-200">
                Compact context at <span className="tabular-nums text-blue-300">{compaction}%</span>
              </label>
              <input id="context-compaction" type="range" min={10} max={MAX_CONTEXT_COMPACTION_PERCENT} step={10}
                value={compaction} aria-valuetext={`${compaction}%`}
                onChange={event => {
                  const value = event.currentTarget.valueAsNumber;
                  saveKodingActionSettings({ ...loadKodingActionSettings(), contextCompactionPercent: value });
                  setCompaction(value);
                }}
                aria-describedby="context-compaction-help"
                className="mt-2 block w-full cursor-pointer accent-blue-500" />
              <p id="context-compaction-help" className="mt-1 text-[11px] text-gray-400">
                Applies to the next Koding run. Maximum {MAX_CONTEXT_COMPACTION_PERCENT}%.
              </p>
            </div>
          )}
        </div>
      )}
      {open === 'reasoning' && (levels.length > 0 || legacy) && (
        <div id="model-reasoning" className="absolute bottom-full right-0 z-30 mb-2 w-72 max-w-[calc(100vw-2rem)] rounded-xl border border-gray-700 bg-gray-800 px-3 py-2.5 shadow-xl">
          <div className="text-xs font-medium text-gray-200">{legacy ? 'Thinking' : 'Reasoning level'}</div>
          {legacy ? (
            <label className="mt-2 flex items-center gap-2 text-xs text-gray-300">
              <input type="checkbox" checked={legacy.enabled} onChange={event => onChange(event.currentTarget.checked)} className="accent-blue-500" />
              Enable thinking
            </label>
          ) : (
            <>
              {levels.length > 1 && (
                <input
                  type="range"
                  min={0}
                  max={levels.length - 1}
                  step={1}
                  value={active}
                  aria-label="Reasoning level"
                  aria-valuetext={label(levels[active])}
                  onChange={event => onChange(levels[event.currentTarget.valueAsNumber])}
                  className="mt-2 block w-full cursor-pointer accent-blue-500"
                />
              )}
              <div className="mt-1 flex justify-between gap-1">
                {levels.map((id, index) => (
                  <button
                    key={id}
                    type="button"
                    aria-pressed={index === active}
                    onClick={() => onChange(id)}
                    className={`rounded px-1 py-1 text-[11px] leading-tight hover:bg-gray-700 ${index === active ? 'font-medium text-blue-300' : 'text-gray-300'}`}
                  >
                    {label(id)}
                  </button>
                ))}
              </div>
            </>
          )}
        </div>
      )}
    </div>
  );
}
