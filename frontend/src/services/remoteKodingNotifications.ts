import { registerPlugin } from '@capacitor/core';
import { getApiBaseUrl, getSessionToken } from './api';

export const RemoteKodingNotifications = registerPlugin<{
  checkPermissions(): Promise<{ notifications: string }>;
  requestPermissions(): Promise<{ notifications: string }>;
  watch(options: { url: string; token: string; runId: string }): Promise<void>;
  unwatch(options: { runId: string }): Promise<void>;
  clear(): Promise<void>;
}>('RemoteKodingNotifications');

export async function watchRemoteKoding(conversationId: string, runId: string) {
  const token = getSessionToken();
  const base = getApiBaseUrl();
  if (!token || !/^https?:\/\//.test(base)) return;
  const url = `${base}/chat/remote-koding/${encodeURIComponent(conversationId)}/${encodeURIComponent(runId)}?summary=true`;
  await RemoteKodingNotifications.watch({ url, token, runId });
}
