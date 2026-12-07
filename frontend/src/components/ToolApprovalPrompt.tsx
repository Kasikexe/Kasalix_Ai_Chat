import { useState } from 'react';
import { AlertTriangle, Check, Loader } from 'lucide-react';
import { api } from '../services/api';
import type { ToolApproval } from '../types';

export function ToolApprovalPrompt({ approval, onResolved }: { approval: ToolApproval; onResolved?: () => void }) {
  const [approving, setApproving] = useState(false);
  const [resolved, setResolved] = useState(false);
  const [error, setError] = useState('');

  const respond = async (approved: boolean) => {
    if (approving) return;
    setApproving(true);
    setError('');
    try {
      await api.approveAgentTool(approval.key, approved);
      setResolved(true);
      onResolved?.();
    } catch (reason) {
      if (reason instanceof Error && /no pending approval/i.test(reason.message)) {
        setResolved(true);
        onResolved?.();
      } else {
        setError('Could not send your decision. Try again.');
      }
    } finally {
      setApproving(false);
    }
  };

  if (resolved) return null;
  return (
    <div role="dialog" aria-modal="true" aria-label="Tool approval"
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
      <div className="w-full max-w-md rounded-lg border border-[#5a4a30] bg-gray-900">
        <div className="flex items-center gap-3 border-b border-gray-800 p-4">
          <div className="rounded-xl bg-amber-600/20 p-2"><AlertTriangle size={20} className="text-[#b8966a]" /></div>
          <h3 className="text-base font-semibold text-white">Allow {approval.tool}?</h3>
        </div>
        <div className="space-y-2 p-4">
          <pre className="max-h-40 overflow-y-auto whitespace-pre-wrap break-words rounded-xl bg-gray-800/50 p-3 font-mono text-xs text-gray-300">
            {JSON.stringify(approval.args, null, 2)}
          </pre>
          {error && <p role="status" className="text-xs text-amber-300">{error}</p>}
        </div>
        <div className="flex justify-end gap-2 border-t border-gray-800 bg-gray-950/50 p-4">
          <button type="button" onClick={() => void respond(false)} disabled={approving}
            className="rounded-xl border border-gray-700 bg-gray-800 px-4 py-2 text-sm text-gray-300 hover:bg-gray-700 disabled:opacity-50">Deny</button>
          <button type="button" onClick={() => void respond(true)} disabled={approving}
            className="flex items-center gap-2 rounded-xl bg-[#1a3a33] px-4 py-2 text-sm font-medium text-white hover:bg-[#24504a] disabled:opacity-50">
            {approving ? <Loader size={16} className="animate-spin" /> : <Check size={16} />} Approve
          </button>
        </div>
      </div>
    </div>
  );
}
