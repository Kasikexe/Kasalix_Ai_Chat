export interface KodingActionSettings {
  modelIdleTimeoutSeconds?: number;
  actionRetryLimit?: number;
}

const STORAGE_KEY = 'ai-chat:kodingActionSettings';
export const OPEN_KODING_ADVANCED = 'koding:open-advanced';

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
