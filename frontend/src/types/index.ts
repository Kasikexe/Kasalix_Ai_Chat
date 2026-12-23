export type Role = 'user' | 'assistant' | 'system' | 'activity';
export type ConversationMode = 'chat' | 'agent' | 'work';

export interface PluginMode {
  id: string;
  pluginId: string;
  name: string;
  baseMode: Exclude<ConversationMode, 'work'>;
  memory?: 'none' | 'per-item';
  theme: { accent?: string; background?: string; surface?: string; text?: string };
  welcome: { type: 'card-list'; title: string; description: string; items: { id: string; label: string; description: string; message: string; instructions?: string; backendAction?: string | null; payload?: Record<string, unknown> }[] };
}

/** A single event in the agent's execution timeline (thinking, tool call, etc.) */
export type TimelineEvent =
  | { type: 'thinking'; content: string; live?: boolean }
  | { type: 'narration'; content: string }
  | { type: 'notice'; content: string }
  | { type: 'tool'; tool: string; args: string; status?: 'running' | 'done' | 'error'; result?: string; ok?: boolean };

/** A page a web search actually used, shown under the answer as a link. */
export interface SearchSource {
  title: string;
  url: string;
}

export interface PromptCache {
  cachedTokens: number;
  uncachedTokens: number;
  hitRate: number;
}

export interface EngineUsage {
  contextUsage: { usedTokens: number; limitTokens: number; promptTokens: number; generatedTokens: number };
  promptCache?: PromptCache;
  sessionPromptCache?: PromptCache;
}

export interface WorkFile {
  id: string;
  name: string;
  format: 'pptx' | 'docx' | 'xlsx';
  source: 'upload' | 'created' | 'revised';
  parentId: string | null;
  size: number;
  createdAt: number;
}

export interface WorkPreviewCell {
  cell: string;
  text: string;
}

export interface WorkFilePreview {
  format: WorkFile['format'];
  offset: number;
  total: number;
  items: { index: number; label: string; text?: string; rows?: WorkPreviewCell[][]; rowCount?: number }[];
}

export interface WorkSheetPreview {
  sheet: string;
  offset: number;
  total: number;
  rows: WorkPreviewCell[][];
}

export interface Message {
  role: Role;
  content: string;
  timestamp?: number;
  durationMs?: number;
  /** Reasoning/thinking text from models like qwen3, deepseek-r1 (collapsible in UI) */
  thinking?: string;
  thinkingActive?: boolean;
  /** Ordered timeline of thinking + tool events during agent execution */
  timeline?: TimelineEvent[];
  /** Real generation stats from Ollama (tokens/s) for the meta line */
  tokensPerSecond?: number;
  /** Tokens generated for this reply (from Ollama's eval_count) */
  evalCount?: number;
  /** Which model generated this response */
  generatedBy?: string;
  /** Whether the model is local or cloud */
  modelSource?: 'local' | 'cloud';
  /** For activity messages: tool name */
  activityTool?: string;
  /** For activity messages: tool args summary */
  activityArgs?: string;
  /** For activity messages: success/error status */
  activityStatus?: 'running' | 'done' | 'error';
  /** For activity messages: elapsed time */
  activityMs?: number;
  /** Pages the web search used for this reply (source links under the answer) */
  sources?: SearchSource[];
  engineUsage?: EngineUsage;
  workFiles?: WorkFile[];
}

export interface Conversation {
  id: string;
  fileChanges?: ModifiedFile[];
  title: string;
  messages: Message[];
  model: string;
  mode: ConversationMode;
  pluginModeId?: string;
  pluginSelection?: { id: string; label: string; instructions: string; memory?: 'none' | 'per-item' };
  workspacePath?: string;
  ownerId: string;
  remoteRuns?: Record<string, { status: RemoteKodingStatus; startedAt: number; finishedAt?: number; error?: string }>;
  pendingPlan?: boolean;
  sessionPromptCache?: PromptCache;
  createdAt: number;
  updatedAt: number;
}

export type RemoteKodingStatus = 'running' | 'completed' | 'failed' | 'stopped' | 'interrupted';

export interface LiveConversationRun {
  conversationId: string;
  startedAt: number;
  elapsedMs: number;
  receivedAt?: number;
  userTimestamp?: number;
  stage: string;
  content: string;
  thinking?: string;
  thinkingActive?: boolean;
  timeline?: TimelineEvent[];
  engineUsage?: EngineUsage;
  approval?: ToolApproval | null;
  workFiles?: WorkFile[];
}

export interface ToolApproval {
  key: string;
  tool: string;
  args: Record<string, unknown>;
}

export type KodingPlanMode = 'off' | 'on' | 'auto';
export type KodingToolPermission = 'auto' | 'read-only' | 'ask-each' | 'suggest' | 'auto-edit';
export interface ReasoningPreferences {
  models: Record<string, string | boolean>;
  revision: number;
}

export interface ConversationTurn {
  messageCount: number;
  lastTimestamp: number | null;
  replaceFrom?: number;
}

export interface OllamaModel {
  name: string;
  label?: string;
  provider?: 'kasalix';
  supportsImages?: boolean;
  size?: number;
  modified_at?: string;
  digest?: string;
  /** Provider-reported thinking support. Null means the capability is unknown. */
  supportsThinking?: boolean | null;
  reasoningEfforts?: string[];
  reasoningEffortLabels?: Record<string, string>;
  details?: {
    format?: string;
    family?: string;
    parameter_size?: string;
    quantization_level?: string;
  };
}

export type ReasoningSelection = { model: string } & ({ effort: string } | { enabled: boolean });

export interface FileEntry {
  name: string;
  path: string;
  type: 'file' | 'directory';
  size?: number;
}

export interface ModifiedFile {
  filePath: string;
  fileName: string;
  changeType: 'created' | 'edited' | 'deleted';
  originalContent?: string | null;
  originalAvailable?: boolean;
  expectedContent?: string | null;
  snapshotAvailable?: boolean;
  timestamp?: number;
}

export interface UserProfile {
  id: string;
  name: string;
  color: string;
}

export interface MemoryData {
  enabled: boolean;
  categories: Record<string, Record<string, string>>;
  updatedAt: number;
}

export interface ModelAssignments {
  [key: string]: string;
  chat: string;
  code: string;
  vision: string;
  extraction: string;
  search: string;
}

