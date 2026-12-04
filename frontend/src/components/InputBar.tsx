import { useRef, useState, KeyboardEvent, useEffect, DragEvent } from 'react';
import { Send, Square, Paperclip, X, Mic, Zap, Lock, HelpCircle, SlidersHorizontal } from 'lucide-react';
import { useToast } from '../hooks/useToast';
import { loadKodingActionSettings, OPEN_KODING_ADVANCED, saveKodingActionSettings } from '../utils/kodingActionSettings';
import type { KodingActionSettings } from '../utils/kodingActionSettings';

interface Props {
  onSend: (content: string, imageDataUrl?: string) => void;
  onStop: () => void;
  isStreaming: boolean;
  disabled?: boolean;
  planningEnabled?: boolean;
  onPlanningToggle?: () => void;
  planMode?: 'off' | 'on' | 'auto';
  onPlanModeChange?: (mode: 'off' | 'on' | 'auto') => void;
  toolPermission?: 'auto' | 'read-only' | 'ask-each' | 'suggest' | 'auto-edit';
  onToolPermissionChange?: (mode: 'auto' | 'read-only' | 'ask-each' | 'suggest' | 'auto-edit') => void;
  /** Key identifying which conversation this draft belongs to (survives remounts). */
  draftKey?: string;
}

// Per-conversation draft cache — keeps the text you were typing (and any
// attached image) when the view remounts (switching chats, mid-stream
// re-attach, etc.) instead of silently wiping it.
const draftCache = new Map<string, { value: string; image: string | null }>();

export function InputBar({ onSend, onStop, isStreaming, disabled, planningEnabled, onPlanningToggle, planMode, onPlanModeChange, toolPermission, onToolPermissionChange, draftKey }: Props) {
  const [value, setValue] = useState(() => (draftKey ? draftCache.get(draftKey)?.value ?? '' : ''));
  const [image, setImage] = useState<string | null>(() => (draftKey ? draftCache.get(draftKey)?.image ?? null : null));

  // Persist the draft whenever it changes, and clear it when the component
  // unmounts only if it was submitted (empty).
  useEffect(() => {
    if (!draftKey) return;
    if (value || image) {
      draftCache.set(draftKey, { value, image });
    } else {
      draftCache.delete(draftKey);
    }
  }, [value, image, draftKey]);
  const [isRecording, setIsRecording] = useState(false);
  const [isDragOver, setIsDragOver] = useState(false);
  const ref = useRef<HTMLTextAreaElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const recognitionRef = useRef<any>(null);
  const { error: toastError, info: toastInfo, success: toastSuccess } = useToast();

  const adjust = () => {
    const el = ref.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, 200) + 'px';
  };

  // Scroll the input into view when the keyboard opens
  useEffect(() => {
    const handleResize = () => {
      if (window.visualViewport) {
        const vv = window.visualViewport;
        document.documentElement.style.setProperty(
          '--viewport-height',
          `${vv.height}px`
        );
      }
    };

    if (window.visualViewport) {
      window.visualViewport.addEventListener('resize', handleResize);
      window.visualViewport.addEventListener('scroll', handleResize);
      handleResize();
    }

    return () => {
      if (window.visualViewport) {
        window.visualViewport.removeEventListener('resize', handleResize);
        window.visualViewport.removeEventListener('scroll', handleResize);
      }
    };
  }, []);

  /** Validate + read one picked/pasted/dropped image into a data URL. */
  const attachFile = (file: File, toast?: string) => {
    if (!file.type.startsWith('image/')) {
      toastInfo('Only image files are supported.');
      return;
    }
    if (file.size > 10 * 1024 * 1024) {
      toastError('Image must be under 10MB');
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      setImage(reader.result as string);
      if (toast) toastSuccess(toast);
    };
    reader.onerror = () => toastError('Could not read that image');
    reader.readAsDataURL(file);
  };

  const handleFile = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (file) attachFile(file);
  };

  // Paste an image straight from the clipboard (Win+Shift+S, a copied
  // screenshot, a browser image) — the fastest way in, and there was no
  // paste path before.
  const handlePaste = (e: React.ClipboardEvent) => {
    const items = e.clipboardData?.items;
    if (!items) return;
    for (const item of items) {
      if (!item.type.startsWith('image/')) continue;
      const file = item.getAsFile();
      if (!file) continue;
      e.preventDefault();
      attachFile(file, 'Image pasted');
      return;
    }
  };

  // Drag & drop image support
  const handleDragOver = (e: DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    e.dataTransfer.dropEffect = 'copy';
    setIsDragOver(true);
  };

  const handleDragLeave = (e: DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragOver(false);
  };

  const handleDrop = (e: DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragOver(false);

    const files = e.dataTransfer?.files;
    if (!files || files.length === 0) return;

    attachFile(files[0], 'Image attached');
  };

  const submit = () => {
    const trimmed = value.trim();
    if ((!trimmed && !image) || isStreaming || disabled) return;

    let content = trimmed;
    if (image) {
      content = `${trimmed} [image:${image}]`;
    }

    onSend(content);
    setValue('');
    setImage(null);
    if (draftKey) draftCache.delete(draftKey);
    if (ref.current) ref.current.style.height = 'auto';
    if (fileRef.current) fileRef.current.value = '';
  };

  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      submit();
    }
  };

  const toggleRecording = () => {
    if (isRecording) {
      recognitionRef.current?.stop();
      setIsRecording(false);
      return;
    }

    const SpeechRecognition = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition;
    if (!SpeechRecognition) {
      toastInfo('Voice input is not supported in this browser.');
      return;
    }

    const recognition = new SpeechRecognition();
    recognition.lang = 'en-US';
    recognition.interimResults = false;
    recognition.continuous = false;

    recognition.onresult = (event: any) => {
      let transcript = '';
      for (let i = event.resultIndex; i < event.results.length; i++) {
        if (event.results[i].isFinal) {
          transcript += event.results[i][0].transcript;
        }
      }
      if (transcript) {
        setValue((prev) => {
          const combined = prev ? prev + ' ' + transcript : transcript;
          return combined.trim();
        });
      }
    };

    recognition.onerror = () => {
      setIsRecording(false);
    };

    recognition.onend = () => {
      setIsRecording(false);
    };

    recognitionRef.current = recognition;
    recognition.start();
    setIsRecording(true);
  };

  const hasToolbar = onPlanModeChange !== undefined || onToolPermissionChange !== undefined;
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [actionSettings, setActionSettings] = useState(loadKodingActionSettings);
  const advancedButton = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!hasToolbar) return;
    const open = () => {
      setAdvancedOpen(true);
      advancedButton.current?.focus();
    };
    window.addEventListener(OPEN_KODING_ADVANCED, open);
    return () => window.removeEventListener(OPEN_KODING_ADVANCED, open);
  }, [hasToolbar]);

  const changeActionSetting = (key: keyof KodingActionSettings, value: string) => {
    const settings = { ...actionSettings, [key]: value === '' ? undefined : Number(value) };
    saveKodingActionSettings(settings);
    setActionSettings(settings);
  };

  return (
    <div
      className={`border-t border-gray-800 bg-gray-900 safe-bottom transition-all duration-200 ${
        isDragOver ? 'bg-blue-900/30' : ''
      }`}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      {/* Drag & drop overlay */}
      {isDragOver && (
        <div className="absolute inset-0 z-50 flex items-center justify-center pointer-events-none">
          <div className="bg-[#0e1a28] border-2 border-dashed border-[#5b7fa6] rounded-lg px-8 py-6">
            <p className="text-blue-200 text-sm font-medium">Drop image to attach</p>
          </div>
        </div>
      )}
      <div className="max-w-3xl mx-auto p-2 md:p-3 relative">
        {image && (
          <div className="mb-2 relative inline-block">
            <img src={image} alt="Upload preview" className="max-h-32 rounded-lg border border-gray-700"/>
            <button
              onClick={() => setImage(null)}
              className="absolute -top-2 -right-2 w-6 h-6 bg-red-600 rounded-full flex items-center justify-center text-white"
            >
              <X size={14} />
            </button>
          </div>
        )}

        {/* Toolbar row — plan mode + tool permission (agent mode only) */}
        {hasToolbar && (
          <div className="flex items-center gap-1.5 mb-1.5 flex-wrap">
            {/* Plan mode selector */}
            {onPlanModeChange !== undefined && (
              <div className="flex items-center gap-0.5 bg-gray-800 rounded-lg p-0.5 border border-gray-700/50">
                {(['off', 'auto', 'on'] as const).map((m) => (
                  <button
                    key={m}
                    onClick={() => onPlanModeChange(m)}
                    disabled={disabled || isStreaming}
                    className={`px-2 py-0.5 text-[11px] font-medium rounded transition-colors ${
                      planMode === m
                        ? m === 'on' ? 'bg-violet-600 text-white'
                        : m === 'auto' ? 'bg-blue-600 text-white'
                        : 'bg-gray-600 text-white'
                        : 'text-gray-400 hover:text-gray-200'
                    }`}
                    title={
                      m === 'off' ? 'Plan: off (fastest)'
                      : m === 'auto' ? 'Plan: auto (complex tasks only)'
                      : 'Plan: always (extra LLM call)'
                    }
                  >
                    {m === 'off' ? 'Plan Off' : m === 'auto' ? 'Auto' : 'Plan On'}
                  </button>
                ))}
              </div>
            )}

            {/* Separator */}
            {onPlanModeChange !== undefined && onToolPermissionChange !== undefined && (
              <div className="w-px h-4 bg-gray-700" />
            )}

            {/* Tool permission selector */}
            {onToolPermissionChange !== undefined && (
              <div className="flex items-center gap-0.5 bg-gray-800 rounded-lg p-0.5 border border-gray-700/50">
                {(['auto', 'ask-each', 'read-only'] as const).map((m) => (
                  <button
                    key={m}
                    onClick={() => onToolPermissionChange(m)}
                    disabled={disabled || isStreaming}
                    className={`px-2 py-0.5 text-[11px] font-medium rounded transition-colors ${
                      toolPermission === m
                        ? m === 'auto' ? 'bg-green-600 text-white shadow-sm'
                        : m === 'ask-each' ? 'bg-amber-600 text-white shadow-sm'
                        : 'bg-red-600 text-white shadow-sm'
                        : 'text-gray-400 hover:text-gray-200 hover:bg-gray-700'
                    }`}
                    title={
                      m === 'auto' ? 'Auto: run tools and shell commands without asking'
                      : m === 'ask-each' ? 'Ask: confirm each tool before executing'
                      : 'Read-only: blocks workspace file changes, shell commands, and browser interactions'
                    }
                  >
                    {m === 'auto' ? <><Zap size={11}/> Auto</> : m === 'ask-each' ? <><HelpCircle size={11}/> Ask</> : <><Lock size={11}/> Read-only</>}
                  </button>
                ))}
              </div>
            )}
            <button
              ref={advancedButton}
              type="button"
              aria-expanded={advancedOpen}
              aria-controls="koding-advanced-settings"
              onClick={() => setAdvancedOpen(!advancedOpen)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-gray-700/50 bg-gray-800 px-2 py-1 text-[11px] font-medium text-gray-300 hover:bg-gray-700"
            >
              <SlidersHorizontal size={12} /> Advanced
            </button>
          </div>
        )}

        {hasToolbar && advancedOpen && (
          <div id="koding-advanced-settings" className="mb-2 rounded-lg border border-gray-700 bg-gray-800 p-3">
            <div className="grid grid-cols-2 gap-3">
              <label className="flex min-w-0 flex-col gap-1.5 text-xs font-medium text-gray-200">
                Model idle timeout
                <select
                  value={actionSettings.modelIdleTimeoutSeconds ?? ''}
                  onChange={(e) => changeActionSetting('modelIdleTimeoutSeconds', e.target.value)}
                  className="min-w-0 rounded border border-gray-600 bg-gray-900 p-1.5 text-xs text-gray-200"
                >
                  <option value="">Workspace default</option>
                  <option value="0">Off</option>
                  <option value="60">1 minute</option>
                  <option value="180">3 minutes</option>
                  <option value="300">5 minutes</option>
                  <option value="600">10 minutes</option>
                  <option value="900">15 minutes</option>
                  <option value="1800">30 minutes</option>
                </select>
              </label>
              <label className="flex min-w-0 flex-col gap-1.5 text-xs font-medium text-gray-200">
                Action retries
                <select
                  value={actionSettings.actionRetryLimit ?? ''}
                  onChange={(e) => changeActionSetting('actionRetryLimit', e.target.value)}
                  className="min-w-0 rounded border border-gray-600 bg-gray-900 p-1.5 text-xs text-gray-200"
                >
                  <option value="">Workspace default</option>
                  {[0, 1, 2, 3, 4].map((retries) => <option key={retries} value={retries}>{retries}</option>)}
                </select>
              </label>
            </div>
            <p className="mt-2 text-[11px] text-gray-400">The timer resets as the model streams. Changes apply to the next run.</p>
            <p className="mt-1 text-[11px] text-gray-400">Defaults are 3 minutes and 2 retries unless the workspace sets its own.</p>
          </div>
        )}

        {onToolPermissionChange !== undefined && toolPermission === 'auto' && (
          <p className="px-1 pb-1 text-[10px] text-gray-500">Commands and automatic checks run with the server user's permissions and are not sandboxed.</p>
        )}

        {/* Input row */}
        <div className="relative flex items-end gap-1.5 bg-gray-800 border border-gray-700 rounded-lg p-1.5 focus-within:border-gray-600 transition-colors">
          <input
            ref={fileRef}
            type="file"
            accept="image/*"
            onChange={handleFile}
            className="hidden"
          />
          <button
            onClick={() => fileRef.current?.click()}
            disabled={disabled}
            className="flex-shrink-0 p-1.5 hover:bg-gray-700 disabled:opacity-50 rounded-lg text-gray-400"
            title="Attach image (or paste one with Ctrl+V)"
          >
            <Paperclip size={16} />
          </button>

          <textarea
            ref={ref}
            value={value}
            onChange={(e) => { setValue(e.target.value); adjust(); }}
            onKeyDown={onKey}
            onPaste={handlePaste}
            onFocus={() => {
              setTimeout(() => {
                ref.current?.scrollIntoView({ behavior: 'smooth', block: 'center' });
              }, 300);
            }}
            placeholder={disabled ? 'Select a model first...' : 'Send a message, attach or paste an image...'}
            rows={1}
            disabled={disabled}
            className="flex-1 min-w-0 bg-transparent text-white placeholder-gray-500 resize-none outline-none px-1.5 py-1.5 max-h-[200px] overflow-y-auto text-sm md:text-base"
          />

          <button
            onClick={toggleRecording}
            disabled={disabled || isStreaming}
            className={`flex-shrink-0 p-1.5 rounded-lg transition-colors ${
              isRecording
                ? 'bg-red-600 text-white hover:bg-red-700 animate-pulse'
                : 'text-gray-400 hover:bg-gray-700'
            }`}
            title={isRecording ? 'Stop recording' : 'Voice input'}
          >
            <Mic size={16} />
          </button>

          {isStreaming ? (
            <button
              onClick={onStop}
              className="flex-shrink-0 p-1.5 bg-red-600 hover:bg-red-700 text-white rounded-lg"
            >
              <Square size={16} fill="currentColor"/>
            </button>
          ) : (
            <button
              onClick={submit}
              disabled={(!value.trim() && !image) || disabled}
              className="flex-shrink-0 p-1.5 bg-[#2a3a52] hover:bg-blue-700 disabled:bg-gray-700 text-white rounded-lg"
            >
              <Send size={16} />
            </button>
          )}
        </div>

        <p className="mt-1.5 text-center text-[11px] text-gray-500 select-none">
          You are talking to AI — AI can make mistakes.
        </p>
      </div>
    </div>
  );
}
