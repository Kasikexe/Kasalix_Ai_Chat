import { useCallback, useMemo, useRef, useState } from 'react';
import { useChat } from '../hooks/useChat';
import type { ModelReasoningChoice } from '../hooks/useModelReasoning';
import { ChatWindow } from './ChatWindow';
import { InputBar, moveInputDraft } from './InputBar';
import { ModelReasoningControl } from './ModelReasoningControl';
import { PluginMemory } from './PluginMemory';
import { WorkFiles } from './WorkFiles';
import { api } from '../services/api';
import { useToast } from '../hooks/useToast';
import type { LiveConversationRun, Message, OllamaModel, PluginMode, PromptCache, WorkFile } from '../types';

interface Props {
 pluginMode?: PluginMode | null;
 pluginSelection?: { id: string; label: string; memory?: 'none' | 'per-item' };
 initialMessages: Message[];
 conversationId?: string;
 revision?: number;
 liveRun?: LiveConversationRun | null;
 sessionPromptCache?: PromptCache;
 model: string;
 isKasalix: boolean;
 chatModel: OllamaModel;
 reasoning: ModelReasoningChoice;
 userId: string;
 onMessageSent: () => void;
 onConversationCreated: (id: string) => void;
 searchQuery?: string;
 onSearchChange?: (query: string) => void;
 onSearchNext?: () => void;
 onSearchPrev?: () => void;
 onForkConversation?: (messages: Message[]) => void;
 onConversationUpdate?: (id: string, updates: Partial<{ title: string }>) => void;
 /** Fired the moment a new chat's stream starts and the backend assigns its id. */
 onConversationStarted?: (id: string) => void;
 onCreateWorkSession?: () => Promise<string>;
}

export function ChatView({
 initialMessages, conversationId, revision, liveRun, sessionPromptCache, model, isKasalix, chatModel, reasoning, userId, onMessageSent, onConversationCreated,
 searchQuery, onSearchChange, onSearchNext, onSearchPrev, onForkConversation, onConversationUpdate, onConversationStarted, pluginMode, pluginSelection, onCreateWorkSession,
}: Props) {
 const isWork = Boolean(onCreateWorkSession);
 const { selection, select } = reasoning;
 const { messages, isStreaming, isSettling, error, sendMessage, regenerate, editMessage, deleteMessage, stopGeneration, conversationId: convId, currentStage, liveDuration, liveTps, engineUsage } = useChat(
 model, userId, initialMessages, conversationId, isWork ? 'work' : 'chat', undefined, onConversationUpdate, false, false, undefined, undefined, undefined, undefined, onConversationStarted, undefined, undefined, undefined, undefined, pluginMode?.id, selection, isKasalix, { revision, liveRun }
 );
 const [openedFile, setOpenedFile] = useState<WorkFile>();
 const [uploads, setUploads] = useState<WorkFile[]>([]);
 const [uploading, setUploading] = useState(false);
 const uploadInProgress = useRef(false);
 const toast = useToast();
 const availableWorkFiles = useMemo(() => [...uploads, ...messages.flatMap(message => message.workFiles ?? [])], [uploads, messages]);
 const draftKey = conversationId ?? (isWork ? 'new-work' : pluginMode?.id ?? 'new');

 const uploadOfficeFiles = async (files: File[]) => {
   if (!onCreateWorkSession || !files.length || uploadInProgress.current || isStreaming) return;
   const valid = files.filter(file => /\.(pptx|docx|xlsx)$/i.test(file.name) && file.size > 0 && file.size <= 20 * 1024 * 1024);
   if (valid.length !== files.length) toast.warning('Choose Office files up to 20 MB each.');
   if (!valid.length) return;
   uploadInProgress.current = true;
   setUploading(true);
   let sessionId = convId;
   try {
     sessionId ??= await onCreateWorkSession();
     for (const input of valid) {
       try {
         const file = await api.uploadWorkFile(sessionId, input);
         setUploads(previous => [...previous.filter(item => item.id !== file.id), file]);
       } catch (error) {
         toast.error(error instanceof Error ? error.message : `Could not attach ${input.name}.`);
       }
     }
   } catch (error) {
     toast.error(error instanceof Error ? error.message : 'Could not open a Work session.');
   } finally {
     if (sessionId && !convId) {
       moveInputDraft(draftKey, sessionId);
       onConversationStarted?.(sessionId);
     }
     uploadInProgress.current = false;
     setUploading(false);
   }
 };

 // Multi-message selection state
 const [selectedIndices, setSelectedIndices] = useState<number[]>([]);
 const [selectMode, setSelectMode] = useState(false);

 const handleToggleSelect = useCallback((index: number) => {
 setSelectedIndices((prev) =>
 prev.includes(index) ? prev.filter((i) => i !== index) : [...prev, index]
 );
 }, []);

 const handleToggleSelectMode = useCallback(() => {
 setSelectMode((prev) => {
 if (prev) setSelectedIndices([]);
 return !prev;
 });
 }, []);

 const handleSend = async (content: string, itemId?: string) => {
 const newId = await sendMessage(content, itemId);
 if (newId) onConversationCreated(newId);
 onMessageSent();
 };

 const handleRegenerate = async () => {
 const newId = await regenerate();
 if (newId) onConversationCreated(newId);
 onMessageSent();
 };

 const handleEdit = async (index: number, newContent: string) => {
 const newId = await editMessage(index, newContent);
 if (newId) onConversationCreated(newId);
 onMessageSent();
 };

 // Track active search match index for navigation
 const [searchMatchIndex, setSearchMatchIndex] = useState(0);

 // Compute search matches across messages
 const searchState = useMemo(() => {
 if (!searchQuery) return { matches: [], activeMatch: 0 };
 const q = searchQuery.toLowerCase();
 const matches: number[] = [];
 messages.forEach((msg, i) => {
 if (msg.role !== 'system' && msg.content.toLowerCase().includes(q)) {
 matches.push(i);
 }
 });
 // Clamp searchMatchIndex to valid range (handles query/messages changes)
 const clampedIndex = Math.min(searchMatchIndex, Math.max(0, matches.length - 1));
 return { matches, activeMatch: clampedIndex };
 }, [searchQuery, messages, searchMatchIndex]);

 const handleSearchNext = useCallback(() => {
 if (searchState.matches.length === 0) return;
 setSearchMatchIndex((prev) => (prev + 1) % searchState.matches.length);
 }, [searchState.matches.length]);

 const handleSearchPrev = useCallback(() => {
 if (searchState.matches.length === 0) return;
 setSearchMatchIndex((prev) => (prev - 1 + searchState.matches.length) % searchState.matches.length);
 }, [searchState.matches.length]);

 const handleFork = useCallback((index: number) => {
 const forkMessages = messages.slice(0, index + 1);
 onForkConversation?.(forkMessages);
 }, [messages, onForkConversation]);

 return (
 <>
 {isWork && <WorkFiles conversationId={convId} revision={revision} recent={availableWorkFiles}
 opened={openedFile} onOpen={setOpenedFile} onClose={() => setOpenedFile(undefined)} />}
 {/* Select mode toggle button */}
 {!isStreaming && messages.length > 0 && (
 <div className="flex items-center justify-end px-4 pt-1 pb-0 gap-2">
 {conversationId && pluginSelection?.memory === 'per-item' && <PluginMemory conversationId={conversationId} label={pluginSelection.label} />}
 <button
 onClick={handleToggleSelectMode}
 className={`text-xs px-2 py-1 rounded-lg transition-colors ${
 selectMode
 ? 'bg-[#2a3a52]/20 text-[#9bb8d6] border border-blue-700/40'
 : 'text-gray-500 hover:text-gray-300 hover:bg-gray-800'
 }`}
 >
 {selectMode ? 'Done selecting' : 'Select messages'}
 </button>
 </div>
 )}
 <ChatWindow
 pluginMode={pluginMode}
 onPluginSend={handleSend}
 messages={messages}
 isStreaming={isStreaming}
 currentStage={currentStage}
 liveDuration={liveDuration}
 liveTps={liveTps}
 onEdit={handleEdit}
 onDelete={deleteMessage}
 onRegenerate={handleRegenerate}
 searchQuery={searchQuery}
 onSearchQueryChange={onSearchChange}
 searchMatches={searchState.matches}
 activeSearchMatch={searchState.activeMatch}
 onSearchNext={handleSearchNext}
 onSearchPrev={handleSearchPrev}
 selectedIndices={selectMode ? selectedIndices : undefined}
 onToggleSelect={selectMode ? handleToggleSelect : undefined}
 selectable={selectMode}
 onFork={selectMode || !onForkConversation ? undefined : handleFork}
 onOpenWorkFile={isWork ? setOpenedFile : undefined}
 />
 {error && <p role="status" className="px-4 py-2 text-xs text-amber-300">{error}</p>}
 <InputBar
 onSend={handleSend} onStop={stopGeneration} isStreaming={isStreaming} disabled={isSettling || uploading || (isWork && !model)}
 draftKey={draftKey}
 onAttachOfficeFiles={isWork ? uploadOfficeFiles : undefined}
 placeholder={isWork ? uploading ? 'Attaching files…' : !model ? 'Assign a local Chat model in the Server App' : 'Describe what you want to create or revise…' : undefined}
 toolbarEnd={chatModel.name && <ModelReasoningControl key={chatModel.name} model={chatModel} selection={selection} contextUsage={engineUsage?.contextUsage} usagePending={isKasalix && isStreaming} onChange={select} />}
 promptCache={isStreaming || isSettling ? engineUsage?.sessionPromptCache ?? sessionPromptCache : sessionPromptCache}
 usagePending={isKasalix && isStreaming}
 />
 </>
 );
}
