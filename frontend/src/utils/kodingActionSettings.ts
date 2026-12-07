export interface KodingActionSettings {
  modelIdleTimeoutSeconds?: number;
  actionRetryLimit?: number;
  contextCompactionPercent?: number;
}

const STORAGE_KEY = 'ai-chat:kodingActionSettings';
export const OPEN_KODING_ADVANCED = 'koding:open-advanced';
export const MAX_CONTEXT_COMPACTION_PERCENT = 80;

export function loadKodingActionSettings(): KodingActionSettings {
  try {
    const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? '{}');
    if (saved && typeof saved === 'object') return saved;
  } catch {
    // Use workspace defaults if the saved preferences cannot be read.
  }
  return {};
}

export function saveKodingActionSettings(settings: KodingActionSettings): void {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(settings));
}

export function loadContextCompactionPercent(): number {
  const saved = loadKodingActionSettings().contextCompactionPercent;
  return typeof saved === 'number' && Number.isInteger(saved)
    ? Math.max(10, Math.min(MAX_CONTEXT_COMPACTION_PERCENT, Math.floor(saved / 10) * 10))
    : MAX_CONTEXT_COMPACTION_PERCENT;
}
