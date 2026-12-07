import { useEffect, useState } from 'react';
import type { LiveConversationRun } from '../types';

export function useLiveRunDuration(run?: LiveConversationRun | null): number | undefined {
  const [now, setNow] = useState(() => performance.now());
  const active = !!run;
  useEffect(() => {
    if (!active) return;
    const timer = setInterval(() => setNow(performance.now()), 250);
    return () => clearInterval(timer);
  }, [active]);
  if (!run) return undefined;
  return Math.floor(run.elapsedMs + Math.max(0, now - (run.receivedAt ?? now)));
}
