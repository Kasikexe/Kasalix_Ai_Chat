import { useState, useCallback, useEffect, useMemo, useRef, memo, type ReactNode } from 'react';
import { useToast } from '../hooks/useToast';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeHighlight from 'rehype-highlight';
import 'highlight.js/styles/github-dark.css';
import { Check, Copy, Download, User, Bot, FileCode, RefreshCw, Pencil, X, Save, FilePlus2, Trash2, GitBranch, Code2, FileText, Layers, Loader2, ImageIcon, ZoomIn, Brain, ChevronDown, MessageSquare, Timer, Palette, Sparkles, Wrench, Hourglass, CheckCircle2, Globe, BookOpen, ClipboardList, FolderOpen, Settings2, Scissors, PenLine, Play, FileDiff, FolderPlus, Link2, Ruler, Eye, HelpCircle, Cloud, CloudOff, Search, Gauge, Terminal, Gamepad2, type LucideIcon } from 'lucide-react';
import type { Message as MessageType, TimelineEvent } from '../types';
import { openExternal } from '../utils/openExternal';
import { OPEN_KODING_ADVANCED } from '../utils/kodingActionSettings';
import { api } from '../services/api';
import { ImageLightbox } from './ImageLightbox';
import { useImageSrc } from '../hooks/useImageSrc';
import { attachedImageRefs, attachmentFilename, stripImageMarkers } from '../utils/attachedImages';

/** What the shared image viewer is currently showing. */
type LightboxImage = { src: string; alt?: string; filename?: string; downloadHref?: string };

/**
 * Labels for the web-search source chips: the domain, which is what actually
 * identifies a site. When one domain appears more than once the first path
 * segment is added, so two pages on the same site are tellable apart instead of
 * rendering as what looks like the same link twice.
 */
function sourceChips(sources: { title: string; url: string }[]): { label: string; url: string }[] {
 const parsed = sources.map((source) => {
 try {
 const url = new URL(source.url);
 return {
 label: url.hostname.replace(/^www\./, ''),
 segment: url.pathname.split('/').filter(Boolean)[0] || '',
 url: source.url,
 };
 } catch {
 return { label: source.title || source.url, segment: '', url: source.url };
 }
 });
 const seen = new Map<string, number>();
 parsed.forEach((p) => seen.set(p.label, (seen.get(p.label) || 0) + 1));
 return parsed.map((p) => ({
 label: (seen.get(p.label) || 0) > 1 && p.segment ? `${p.label}/${p.segment}` : p.label,
 url: p.url,
 }));
}

const languageExtensions: Record<string, string> = {
 javascript: '.js',
 js: '.js',
 typescript: '.ts',
 ts: '.ts',
 jsx: '.jsx',
 tsx: '.tsx',
 python: '.py',
 py: '.py',
 html: '.html',
 css: '.css',
 scss: '.scss',
 json: '.json',
 yaml: '.yml',
 yml: '.yml',
 markdown: '.md',
 md: '.md',
 bash: '.sh',
 shell: '.sh',
 sh: '.sh',
 sql: '.sql',
 go: '.go',
 rust: '.rs',
 rs: '.rs',
 c: '.c',
 cpp: '.cpp',
 'c++': '.cpp',
 java: '.java',
 php: '.php',
 ruby: '.rb',
 rb: '.rb',
 dockerfile: '.Dockerfile',
 xml: '.xml',
 svg: '.svg',
 powershell: '.ps1',
 pgsql: '.sql',
 postgresql: '.sql',
 graphql: '.graphql',
 gql: '.graphql',
 solidity: '.sol',
 kotlin: '.kt',
 swift: '.swift',
};

const FILE_PATH_RE = /^(?:\/\/|#|;|%|--|\/\*|<!--)\s*([^\s]+?\.[a-zA-Z]\w*)\s*(?:\*\/|-->)?$/;
const DELETE_PATH_RE = /^(?:\/\/|#|--)\s*DELETE:\s*([^\s]+)/i;
const EDIT_PATH_RE = /^(?:\/\/|#|--|;|%|<!--)\s*EDIT:\s*([^\s]+?)(?:\s*-->)?$/i;
const CODE_BLOCK_RE = /```(?:\w*)\s*\n([\s\S]*?)```/g;

/**
 * Parse an EDIT code block: first line"// EDIT: path", then OLD: lines,
 * then a --- separator, then NEW: lines. Returns the old/new snippets.
 */
function parseEditBlock(block: string): { path: string; oldString: string; newString: string } | null {
 const lines = block.split('\n');
 const first = lines[0]?.trim() || '';
 const m = first.match(EDIT_PATH_RE);
 if (!m) return null;
 const path = m[1];

 // Find the OLD:/NEW: sections
 let oldStart = -1;
 let sep = -1;
 let newStart = -1;
 for (let i = 1; i < lines.length; i++) {
 const t = lines[i].trim();
 if (oldStart === -1 && /^OLD:$/i.test(t)) { oldStart = i; continue; }
 if (oldStart !== -1 && sep === -1 && /^-{3,}$/.test(t)) { sep = i; continue; }
 if (sep !== -1 && /^NEW:$/i.test(t)) { newStart = i; break; }
 }
 if (oldStart === -1 || sep === -1 || newStart === -1) return null;

 const oldString = lines.slice(oldStart + 1, sep).join('\n').trim();
 const newString = lines.slice(newStart + 1).join('\n').trim();
 if (!oldString) return null;
 return { path, oldString, newString };
}

// Extract all code blocks with detected file paths (or EDIT blocks) from markdown
function extractApplicableFiles(content: string): { filePath: string; content: string; oldString?: string; newString?: string }[] {
 const result: { filePath: string; content: string; oldString?: string; newString?: string }[] = [];
 let match;
 while ((match = CODE_BLOCK_RE.exec(content)) !== null) {
 const block = match[1];
 const lines = block.split('\n');
 const firstLine = lines[0]?.trim() || '';

 // EDIT block
 const edit = parseEditBlock(block);
 if (edit) {
 result.push({ filePath: edit.path, content: edit.newString, oldString: edit.oldString, newString: edit.newString });
 continue;
 }

 const pathMatch = firstLine.match(FILE_PATH_RE);
 if (pathMatch) {
 const filePath = pathMatch[1];
 const codeContent = lines.slice(1).join('\n').trimStart();
 result.push({ filePath, content: codeContent });
 }
 }
 return result;
}

const CodeBlock = memo(function CodeBlock({ children, className, onApplyCode, onApplyEdit, onDeleteFile }: { children: string; className?: string; onApplyCode?: (filePath: string, content: string) => void; onApplyEdit?: (filePath: string, oldString: string, newString: string) => void; onDeleteFile?: (filePath: string) => void }) {
 const [copied, setCopied] = useState(false);
 const [downloaded, setDownloaded] = useState(false);
 const [manualPath, setManualPath] = useState('');
 const [showPathInput, setShowPathInput] = useState(false);
 const pathInputRef = useRef<HTMLInputElement>(null);
 const { toast } = useToast();
 // Extract text content from React nodes (handles rehypeHighlight <span> elements after streaming)
 const extractText = (node: ReactNode): string => {
 if (typeof node === 'string') return node;
 if (typeof node === 'number') return String(node);
 if (Array.isArray(node)) return node.map(extractText).join('');
 if (node && typeof node === 'object' && 'props' in node) {
 return extractText((node as any).props.children);
 }
 return '';
 };
 const safeChildren = extractText(children);
 // rehype-highlight sets classes like"hljs language-cpp"(hljs first) — grab
 // the real language token so the label/extension are correct (previously the
 // header showed"hljs"because split()[0] picked the highlighter's class).
 const rawLanguage =
 (className || '').match(/(?:^|\s)language-([A-Za-z0-9_-]+)/)?.[1]?.toLowerCase() || '';
 // Non-code fences (plaintext/text/hljs) are descriptions, not files.
 const language = ['plaintext', 'text', 'txt', 'text/plain', 'hljs'].includes(rawLanguage) ? '' : rawLanguage;
 const extension = language ? languageExtensions[language] || `.${language}` : '.txt';
 // Sensible default filename when the model didn't emit a"# path"first line.
 const suggestedPath = language ? `main${extension}` : '';

 // Detect file path, delete directive, or EDIT block in first line
 const { detectedPath, codeContent, isDelete, editInfo } = useMemo(() => {
 const lines = safeChildren.split('\n');
 const firstLine = lines[0]?.trim() || '';

 // EDIT block (surgical change):"// EDIT: path"+ OLD:/---/NEW:
 const edit = parseEditBlock(safeChildren);
 if (edit && onApplyEdit) {
 return { detectedPath: edit.path, codeContent: edit.newString, isDelete: false, editInfo: edit };
 }
 
 // Check for DELETE directive first
 const deleteMatch = firstLine.match(DELETE_PATH_RE);
 if (deleteMatch) {
 return {
 detectedPath: deleteMatch[1],
 codeContent: lines.slice(1).join('\n').trimStart(),
 isDelete: true,
 editInfo: null,
 };
 }
 
 // Normal file path detection
 const match = firstLine.match(FILE_PATH_RE);
 if (match) {
 return {
 detectedPath: match[1],
 codeContent: lines.slice(1).join('\n').trimStart(),
 isDelete: false,
 editInfo: null,
 };
 }
 return { detectedPath: null, codeContent: safeChildren, isDelete: false, editInfo: null };
 }, [safeChildren, onApplyEdit]);

 const displayContent = detectedPath && !isDelete && !editInfo ? codeContent : safeChildren;

 const handleCopy = useCallback(async () => {
 await navigator.clipboard.writeText(displayContent);
 setCopied(true);
 setTimeout(() => setCopied(false), 2000);
 }, [displayContent]);

 const handleDownload = useCallback(() => {
 const blob = new Blob([displayContent], { type: 'text/plain' });
 const url = URL.createObjectURL(blob);
 const a = document.createElement('a');
 a.href = url;
 a.download = `code${extension}`;
 document.body.appendChild(a);
 a.click();
 document.body.removeChild(a);
 URL.revokeObjectURL(url);
 setDownloaded(true);
 setTimeout(() => setDownloaded(false), 1500);
 }, [displayContent, extension]);

 return (
 <div className="group relative not-prose">
 <div className="flex items-center justify-between px-4 py-1.5 bg-gray-800/80 text-xs text-gray-400 rounded-t-lg border-b border-gray-700/50">
 <div className="flex items-center gap-1.5">
 {editInfo ? <FileCode size={12} className="text-[#b8966a]"/> : <FileCode size={12} />}
 <span>{detectedPath || suggestedPath || language || 'code'}</span>
 {editInfo && (
 <span className="text-[9px] font-medium bg-amber-900/40 text-[#b8966a] px-1.5 py-0.5 rounded-full">EDIT</span>
 )}
 </div>
 <div className="flex items-center gap-1">
 {/* EDIT Apply button — surgical change to an existing file */}
 {editInfo && onApplyEdit && (
 <button
 onClick={() => onApplyEdit(editInfo.path, editInfo.oldString, editInfo.newString)}
 className="flex items-center gap-1 px-2 py-0.5 rounded text-xs transition-all duration-150 hover:bg-amber-900/40 hover:text-[#d4b68a] text-[#b8966a] active:scale-95"
 title={`Apply edit to ${editInfo.path}`}
 >
 <FilePlus2 size={12} />
 Apply Edit
 </button>
 )}
 {/* Delete button when isDelete is detected */}
 {isDelete && detectedPath && onDeleteFile && (
 <button
 onClick={() => onDeleteFile(detectedPath!)}
 className="flex items-center gap-1 px-2 py-0.5 rounded text-xs transition-all duration-150 hover:bg-red-900/40 hover:text-[#d66] text-[#c44] active:scale-95"
 title={`Delete ${detectedPath}`}
 >
 <Trash2 size={12} />
 Delete
 </button>
 )}
 {/* Always show Apply/Save button when onApplyCode is available (unless it's a delete or edit) */}
 {!isDelete && !editInfo && onApplyCode && (
 detectedPath ? (
 <button
 onClick={() => onApplyCode(detectedPath!, displayContent)}
 className="flex items-center gap-1 px-2 py-0.5 rounded text-xs transition-all duration-150 hover:bg-purple-900/40 hover:text-[#9bb8d6] text-[#7b9fc6] active:scale-95"
 title={`Apply to ${detectedPath}`}
 >
 <FilePlus2 size={12} />
 Apply
 </button>
 ) : (
 <>
 {/* No"# path"line, but the language is known — one-click Apply
 with a sensible default filename (main.<ext>). */}
 {suggestedPath && (
 <button
 onClick={() => onApplyCode(suggestedPath, displayContent)}
 className="flex items-center gap-1 px-2 py-0.5 rounded text-xs transition-all duration-150 hover:bg-purple-900/40 hover:text-[#9bb8d6] text-[#7b9fc6] active:scale-95"
 title={`Apply as ${suggestedPath} (in the workspace root)`}
 >
 <FilePlus2 size={12} />
 Apply
 </button>
 )}
 {showPathInput ? (
 <div className="flex items-center gap-1">
 <input
 ref={pathInputRef}
 type="text"
 value={manualPath}
 onChange={(e) => setManualPath(e.target.value)}
 placeholder={suggestedPath || 'path/to/file.ext'}
 className="w-28 px-1.5 py-0.5 text-[10px] bg-gray-800 border border-gray-600 rounded text-white placeholder-gray-500 outline-none focus:border-blue-500"
 onKeyDown={(e) => {
 if (e.key === 'Enter') {
 const path = manualPath.trim() || suggestedPath;
 if (path) {
 onApplyCode(path, safeChildren);
 setShowPathInput(false);
 setManualPath('');
 }
 }
 if (e.key === 'Escape') {
 setShowPathInput(false);
 setManualPath('');
 }
 }}
 onBlur={() => {
 if (!manualPath.trim()) {
 setShowPathInput(false);
 }
 }}
 autoFocus
 onClick={(e) => e.stopPropagation()}
 />
 <button
 onClick={() => {
 const path = manualPath.trim() || suggestedPath;
 if (path) {
 onApplyCode(path, safeChildren);
 setShowPathInput(false);
 setManualPath('');
 }
 }}
 className="p-0.5 hover:bg-gray-700 rounded text-gray-400 hover:text-[#7b9fc6] transition-colors"
 disabled={!manualPath.trim() && !suggestedPath}
 >
 <Check size={10} />
 </button>
 <button
 onClick={() => { setShowPathInput(false); setManualPath(''); }}
 className="p-0.5 hover:bg-gray-700 rounded text-gray-400 hover:text-[#c44] transition-colors"
 >
 <X size={10} />
 </button>
 </div>
 ) : (
 <button
 onClick={() => {
 setManualPath(suggestedPath);
 setShowPathInput(true);
 setTimeout(() => {
 pathInputRef.current?.focus();
 pathInputRef.current?.select();
 }, 50);
 }}
 className="flex items-center gap-1 px-2 py-0.5 rounded text-xs transition-all duration-150 hover:bg-purple-900/40 hover:text-[#9bb8d6] text-[#7b9fc6] active:scale-95"
 title="Specify file path to save this code"
 >
 <FilePlus2 size={12} />
 {suggestedPath ? 'Path...' : 'Save as...'}
 </button>
 )}
 </>
 )
 )}
 <button
 onClick={handleDownload}
 className="flex items-center gap-1 px-2 py-0.5 rounded text-xs transition-all duration-150 opacity-0 group-hover:opacity-100 hover:bg-gray-700/50 active:scale-95"
 title={downloaded ? 'Downloaded!' : 'Download code'}
 >
 {downloaded ? <Check size={12} className="text-[#4a9988]"/> : <Download size={12} />}
 </button>
 <button
 onClick={handleCopy}
 className="flex items-center gap-1 px-2 py-0.5 rounded text-xs transition-all duration-150 opacity-0 group-hover:opacity-100 hover:bg-gray-700/50 active:scale-95"
 >
 {copied ? (
 <>
 <Check size={12} className="text-[#4a9988]"/>
 <span className="text-[#4a9988]">Copied!</span>
 </>
 ) : (
 <>
 <Copy size={12} />
 <span>Copy</span>
 </>
 )}
 </button>
 </div>
 </div>
 {editInfo ? (
 <div className="text-[11px] font-mono !mt-0 !rounded-t-none border-t border-gray-800">
 <div className="px-3 py-1.5 bg-red-950/30 border-b border-gray-800/60">
 <span className="text-[9px] text-[#c44] font-sans font-medium uppercase tracking-wider">Old — {editInfo.oldString.split('\n').length} line{editInfo.oldString.split('\n').length !== 1 ? 's' : ''}</span>
 <pre className="whitespace-pre-wrap text-[#d66]/80 mt-1">{editInfo.oldString}</pre>
 </div>
 <div className="px-3 py-1.5 bg-green-950/30">
 <span className="text-[9px] text-green-400 font-sans font-medium uppercase tracking-wider">New — {editInfo.newString.split('\n').length} line{editInfo.newString.split('\n').length !== 1 ? 's' : ''}</span>
 <pre className="whitespace-pre-wrap text-green-300/90 mt-1">{editInfo.newString}</pre>
 </div>
 </div>
 ) : (
 <pre className="!mt-0 !rounded-t-none">
 <code className={className}>{displayContent}</code>
 </pre>
 )}
 </div>
 );
});

interface Props {
 message: MessageType;  isStreaming?: boolean;
  stage?: string;
  liveDuration?: number;
  liveTps?: number | null;
 index?: number;
 onEdit?: (index: number, newContent: string) => void;
 onDelete?: (index: number) => void;
 onRegenerate?: () => void;
 isLastAssistant?: boolean;
 onApplyCode?: (filePath: string, codeContent: string) => void;
 onApplyEdit?: (filePath: string, oldString: string, newString: string) => void;
 onDeleteFile?: (filePath: string) => void;
 onApplyAll?: (files: { filePath: string; content: string; oldString?: string; newString?: string }[]) => void;
 selected?: boolean;
 onToggleSelect?: (index: number) => void;
 selectable?: boolean;
 onFork?: (index: number) => void;
}

const stageIcons: Record<string, LucideIcon> = {
 'agent:thinking': Bot, 'agent:plan': ClipboardList, 'agent:reading': FolderOpen, 'agent:tool': Wrench,
 'agent:verify': CheckCircle2, 'agent:working': Bot, 'agent:waiting': Hourglass, 'agent:done': Sparkles,
 'agent:preparing': Wrench, 'agent:retry': RefreshCw,
 'reading:workspace': FolderOpen, 'search:web': Globe, 'search:docs': BookOpen, 'tool:executing': Wrench,
 'chat:thinking': MessageSquare, 'vision:analyzing': Eye, 'planning:create': ClipboardList,
 'planning:evaluating': ClipboardList, 'image:generating': Palette, 'code:generating': Code2,
 'writing:files': PenLine, 'summary:writing': Sparkles, 'cloud:warming': Cloud, 'cloud:unavailable': CloudOff,
 'agent': Bot, 'reading': FolderOpen, 'writing': PenLine, 'code': Code2, 'editing': PenLine,
 'summary': Sparkles, 'chat': MessageSquare, 'search': Globe, 'planning': ClipboardList, 'vision': Eye,
};

const stageLabels: Record<string, string> = {
 'work:thinking': 'Thinking',
 'work:reading': 'Reading an Office file',
 'work:writing': 'Preparing an Office file',
 'work:complete': 'Finishing',
 // Agent loop (auto-apply mode)
 'agent:thinking': 'Thinking',
 'agent:plan': 'Creating a plan',
 'agent:reading': 'Reading workspace files',
 'agent:tool': 'Using tools',
 'agent:verify': 'Verifying changes',
 'agent:working': 'Working through it',
 'agent:preparing': 'Preparing a tool call or answer',
 'agent:retry': 'Retrying tool call',
 'agent:waiting': 'Waiting for approval',
 'agent:done': 'Finishing up',
 // Regular pipeline stages (approval / chat / image modes)
 'reading:workspace': 'Reading workspace',
 'search:web': 'Searching the web',
 'search:docs': 'Searching docs',
 'tool:executing': 'Running a tool',
 'chat:thinking': 'Thinking',
 'vision:analyzing': 'Analyzing image',
 'planning:create': 'Creating a plan',
 'planning:evaluating': 'Evaluating the plan',
 'image:generating': 'Generating image',
 'code:generating': 'Writing code',
 'writing:files': 'Writing files', 'summary:writing': 'Polishing response',
  'cloud:warming': 'Cloud model warming up (this may take a few minutes)...',
  'cloud:unavailable': 'Cloud unavailable — using local model',
 // Fallbacks for legacy / unknown namespaced stages
 'agent': 'Working',
 'reading': 'Reading workspace',
 'writing': 'Writing files',
 'code': 'Writing code',
 'editing': 'Editing files',
 'summary': 'Polishing response',
 'chat': 'Thinking',
 'search': 'Searching the web',
 'planning': 'Creating a plan',
 'vision': 'Analyzing image',
};

// Longest-prefix match so namespaced stages (e.g. 'search:docs') resolve to
// their specific label instead of the short generic one ('search').
interface StageInfo { label: string | null; Icon: LucideIcon | null; }
function getStageInfo(stage?: string): StageInfo {
 if (!stage) return { label: null, Icon: null };
 let best: string | null = null;
 for (const key of Object.keys(stageLabels)) {
 if (stage.startsWith(key) && (best === null || key.length > best.length)) {
 best = key;
 }
 }
 if (!best) return { label: 'Processing', Icon: Settings2 };
 return { label: stageLabels[best], Icon: stageIcons[best] || null };
}

/** Compact inline row for a single timeline event (thinking or tool call) */
function TimelineRow({ event, isStreaming, isLast }: { event: TimelineEvent; isStreaming?: boolean; isLast: boolean }) {
 const [expanded, setExpanded] = useState(false);
 const hasResult = event.type === 'tool' && typeof event.result === 'string' && event.result.trim().length > 0;  // edit tools carry a ±diff — render it colored
  const resultIsDiff = hasResult && event.type === 'tool' && (event.tool === 'edit_file' || event.tool === 'edit_lines' || event.tool === 'edit_section' || event.tool === 'multi_edit' || event.tool === 'write_file') && /^[+-] /m.test(event.result!);
 const [open, setOpen] = useState<boolean | null>(null);
 const thinking = event.type === 'thinking' ? event.content : undefined;
 const isLive = !!(isStreaming && isLast && event.type === 'thinking' && event.live);
 const showThinking = open ?? isLive;
 const thinkingPanel = useRef<HTMLDivElement>(null);
 const followThinking = useRef(true);
 useEffect(() => {
   const panel = thinkingPanel.current;
   if (panel && isLive && showThinking && followThinking.current) panel.scrollTop = panel.scrollHeight;
 }, [thinking, isLive, showThinking]);

 if (event.type === 'thinking') {
   // Collapsible thinking section — live while streaming (pulsing, expanded
   // preview), collapsed after the event finalizes.
   return (
     <div className="rounded-md border border-gray-800/60 bg-gray-950/40 overflow-hidden">
       <button
         onClick={() => setOpen(!showThinking)}
         aria-expanded={showThinking}
         className="w-full flex items-center gap-2 px-2.5 py-1.5 text-left hover:bg-gray-900/40 transition-colors"
       >
         {isLive && <span className="w-1.5 h-1.5 bg-[#7b9fc6] rounded-full animate-pulse flex-shrink-0"/>}
         <Brain size={10} className="text-[#7b9fc6] flex-shrink-0"/>
         <span className="text-[10px] font-medium text-gray-500 uppercase tracking-wider">Thinking</span>
         {isLive && <span className="text-[10px] text-gray-600">streaming…</span>}
         <ChevronDown size={10} className={`ml-auto text-gray-600 transition-transform duration-200 ${showThinking ? 'rotate-180' : ''}`}/>
       </button>
       {showThinking && (
         <div ref={thinkingPanel} onScroll={event => {
           const panel = event.currentTarget;
           followThinking.current = panel.scrollHeight - panel.clientHeight - panel.scrollTop < 16;
         }} className="px-2.5 pb-2 text-[11px] text-gray-400 leading-relaxed whitespace-pre-wrap border-t border-gray-800/40 pt-1.5 font-mono max-h-40 overflow-y-auto">
           {event.content}
         </div>
       )}
     </div>
   );
 }

 if (event.type === 'notice') {
   return (
     <div className="flex items-start gap-2 rounded-md border border-blue-400/20 bg-blue-400/[0.07] px-3 py-2 text-xs leading-relaxed text-blue-100">
       <Settings2 size={14} className="mt-0.5 flex-shrink-0 text-blue-300" />
       <span><span className="font-semibold text-blue-200">Koding status: </span>{event.content}</span>
     </div>
   );
 }

 if (event.type === 'narration') {
   // The model's own words between tool calls ("Now let me write the
   // movement function") — styled as the model speaking.
   return (
     <div className="flex items-start gap-2 px-2.5 py-1 text-[11px] italic text-gray-400">
       <Sparkles size={10} className="text-[#9b8cc6] flex-shrink-0 mt-0.5"/>
       <span className="min-w-0">{event.content}</span>
     </div>
   );
 }

 // Tool call row — compact inline with icon + tool name + args
 const toolIcons: Record<string, LucideIcon> = {
   read_file: FileText, write_file: PenLine, edit_file: Scissors, delete_file: Trash2,
   run_command: Play, run_python: Terminal, play_game: Gamepad2, list_files: FolderOpen, search_files: Search, web_search: Globe,
   read_rules: ClipboardList, update_memory: Brain, git_status: GitBranch, git_diff: FileDiff,
   git_commit: GitBranch, ask_user: HelpCircle, rename_file: PenLine, create_directory: FolderPlus,
   file_exists: FileText, read_url: Link2, diff_files: FileDiff, replace_in_file: Scissors,
   count_lines: Ruler, glob: Search, multi_edit: Scissors, edit_lines: Scissors, edit_section: Scissors,
   delegate_to_subagent: Bot, browser: Globe,
   read_image: Eye, find_references: Search, refactor_rename: PenLine, gen_image: ImageIcon, draw_image: Palette,
   inspect_work_file: FileText, create_work_file: FilePlus2, edit_work_file: PenLine,
 };
 const workToolLabels: Record<string, string> = {
   inspect_work_file: 'Read Office file', create_work_file: 'Create Office file', edit_work_file: 'Revise Office file',
 };
 const ToolIcon = toolIcons[event.tool] || Wrench;
 const clickable = hasResult && event.type === 'tool';
 const Header = (
   <div
     className={`flex items-center gap-2 px-2.5 py-1 rounded-md text-[11px] font-mono ${clickable ? 'cursor-pointer hover:bg-gray-800/30' : ''} transition-colors`}
     onClick={clickable ? () => setExpanded((v) => !v) : undefined}
   >
     <span className="text-gray-600 flex-shrink-0 flex"><ToolIcon size={10} /></span>
     <span className="text-[#4a9988] flex-shrink-0 font-medium">{workToolLabels[event.tool] || event.tool}</span>
     {event.type === 'tool' && event.args && <span className="truncate text-gray-500 min-w-0">{event.args}</span>}
     {!clickable && event.type === 'tool' && event.status === 'error' && <span className="ml-auto text-[#c44] text-[10px] flex-shrink-0">failed</span>}
     {clickable && (
       <span className="ml-auto flex items-center gap-1 text-[10px] text-gray-600 flex-shrink-0">
         {event.ok === false && <span className="text-[#c44]">failed</span>}
         <ChevronDown size={10} className={`transition-transform duration-200 ${expanded ? 'rotate-180' : ''}`} />
       </span>
     )}
   </div>
 );
 if (!clickable) return <div className="transition-colors">{Header}</div>;
 return (
   <div className="rounded-md transition-colors">
     {Header}
     {expanded && event.type === 'tool' && (
       <div className="mx-2.5 mb-1 rounded border border-gray-800 bg-[#0d1117] max-h-56 overflow-y-auto">
         {event.args && <div className="px-2 py-1 text-[10px] font-mono text-gray-400 whitespace-pre-wrap break-words border-b border-gray-800/60">{event.args}</div>}
         <div className="px-2 py-1 border-b border-gray-800/60 text-[9px] uppercase tracking-wider text-gray-600 font-sans">
           {resultIsDiff ? 'Changes' : event.tool === 'run_command' || event.tool === 'run_python' || event.tool === 'play_game' ? 'Output' : 'Result'}
         </div>
         <pre className="px-2 py-1.5 text-[10px] leading-relaxed font-mono whitespace-pre-wrap break-words">
           {resultIsDiff
             ? event.result!.split('\n').map((line, li) => {
                 if (line.startsWith('+ ')) return <span key={li} className="block text-emerald-400">{line}</span>;
                 if (line.startsWith('- ')) return <span key={li} className="block text-rose-400">{line}</span>;
                 return <span key={li} className="block text-gray-500">{line}</span>;
               })
             : event.result}
         </pre>
       </div>
     )}
   </div>
 );
}

function formatGenerationDuration(durationMs: number): string {
 if (durationMs < 1000) return `${durationMs}ms`;
 if (durationMs < 60_000) return `${Math.min(durationMs / 1000, 59.9).toFixed(1)}s`;

 const totalSeconds = Math.floor(durationMs / 1000);
 const hours = Math.floor(totalSeconds / 3600);
 const minutes = Math.floor(totalSeconds / 60) % 60;
 const seconds = totalSeconds % 60;
 return `${hours ? `${hours}h ` : ''}${minutes}min ${seconds}s`;
}

/** Keep the agent's activity together while leaving its answer easy to find. */
function ActivityTimeline({ events, isStreaming, stage, liveDuration }: { events: TimelineEvent[]; isStreaming?: boolean; stage?: string; liveDuration?: number }) {
 const [expanded, setExpanded] = useState<boolean | null>(null);
 const toolCount = events.filter((event) => event.type === 'tool').length;
 // A protocol explanation can follow a notice immediately; keep the notice
 // visible while collapsed until the next thinking or tool event starts.
 const currentEvent = [...events].reverse().find((event) => event.type !== 'narration');
 const open = expanded ?? !!(isStreaming && currentEvent?.type === 'thinking' && currentEvent.live);
 const activeTool = [...events].reverse().find((event) => event.type === 'tool' && event.status === 'running');
 const waiting = stage === 'agent:waiting';
 const label = !isStreaming ? 'Activity history'
   : waiting ? 'Waiting for approval'
   : activeTool?.type === 'tool' ? (activeTool.tool === 'run_command' ? 'Running command' : `Running ${activeTool.tool}`)
   : stage === 'agent:working' || stage === 'agent:thinking' ? 'Thinking'
   : getStageInfo(stage).label || 'Working';

 return (
   <div className="mb-3 rounded-lg border border-gray-800/80 bg-gray-950/30">
     <button
       type="button"
       onClick={() => setExpanded(!open)}
       aria-expanded={open}
       className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-left text-xs text-gray-300 transition-colors hover:bg-gray-800/40 focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-400"
     >
       {isStreaming ? <Loader2 size={13} className="flex-shrink-0 animate-spin text-[#7b9fc6]" /> : <Wrench size={13} className="flex-shrink-0 text-[#7b9fc6]" />}
       <span className="flex-shrink-0 font-medium">{label}</span>
       {isStreaming && !waiting && activeTool?.type === 'tool' && activeTool.args && (
         <span className="min-w-0 truncate text-gray-400" title={activeTool.args}>{activeTool.args}</span>
       )}
       {!isStreaming && toolCount > 0 && <span className="text-gray-400">{toolCount} tool call{toolCount === 1 ? '' : 's'}</span>}
       {isStreaming && liveDuration !== undefined && <span className="flex-shrink-0 whitespace-nowrap tabular-nums text-gray-500">{formatGenerationDuration(liveDuration)}</span>}
       <ChevronDown size={14} className={`ml-auto flex-shrink-0 text-gray-400 transition-transform duration-200 ${open ? 'rotate-180' : ''}`} />
     </button>
     {!open && isStreaming && currentEvent?.type === 'notice' && (
       <div className="px-3 pb-2 text-xs leading-relaxed text-blue-200">{currentEvent.content}</div>
     )}
     <div hidden={!open} className="space-y-0.5 border-t border-gray-800/80 px-1 py-1">
       {events.map((event, index) => (
         <TimelineRow key={index} event={event} isStreaming={isStreaming} isLast={index === events.length - 1} />
       ))}
     </div>
   </div>
 );
}

export const Message = memo(function Message({ message, isStreaming, stage, liveDuration, liveTps, index, onEdit, onDelete, onRegenerate, isLastAssistant, onApplyCode, onApplyEdit, onDeleteFile, onApplyAll, selected, onToggleSelect, selectable, onFork }: Props) {
 const [copied, setCopied] = useState(false);
 const [editing, setEditing] = useState(false);
 const [editValue, setEditValue] = useState('');
 const [showRaw, setShowRaw] = useState(false);
 const [lightbox, setLightbox] = useState<LightboxImage | null>(null);
 const isUser = message.role === 'user';
 const timeline: TimelineEvent[] = message.thinking && !message.timeline?.some(event => event.type === 'thinking')
   ? [...(message.timeline ?? []), { type: 'thinking', content: message.thinking, live: message.thinkingActive }]
   : message.timeline ?? [];
 const stageInfo = getStageInfo(stage);
 const StageIcon = stageInfo.Icon;
 const stageLabel = stageInfo.label;
 // Dedicated ChatGPT-style "Generating Image" box while an image is being drawn.
 const generatingImage = isStreaming && !!stage && (stage === 'image:generating' || stage.startsWith('image:'));
 const { toast } = useToast();

 const copy = async () => {
 await navigator.clipboard.writeText(message.content);
 setCopied(true);
 setTimeout(() => setCopied(false), 2000);
 };

 const startEdit = () => {
 setEditValue(stripImageMarkers(message.content));
 setEditing(true);
 };

 const cancelEdit = () => {
 setEditing(false);
 setEditValue('');
 };

 const saveEdit = () => {
 if (editValue.trim() && index !== undefined && onEdit) {
 onEdit(index, editValue.trim());
 }
 setEditing(false);
 };

 // Strip the image markers from display — the pictures render as thumbnails
 // (and in the viewer) instead of as raw base64 in the text.
 const displayContent = stripImageMarkers(message.content);

 // Extract applicable files for"Apply All"button
 const applicableFiles = useMemo(
 () => (onApplyAll && !isUser && displayContent && !isStreaming ? extractApplicableFiles(displayContent) : []),
 [onApplyAll, isUser, displayContent, isStreaming]
 );

 // Skip expensive rehypeHighlight during streaming — only syntax-highlight after completion
 const rehypePlugins = useMemo(
 () => (isStreaming ? [] : [rehypeHighlight]),
 [isStreaming]
 );

 // Memoize the components object so inline functions don't break memoization
 const markdownComponents = useMemo(() => ({
 pre: ({ children }: { children?: ReactNode }) => {
 if (children && typeof children === 'object' && 'type' in children && (children as any).type === 'code') {
 const codeChild = children as any;
 return <CodeBlock className={codeChild.props?.className} onApplyCode={onApplyCode} onApplyEdit={onApplyEdit} onDeleteFile={onDeleteFile}>{codeChild.props?.children}</CodeBlock>;
 }
 return <pre>{children}</pre>;
 },
 // Links must NEVER navigate the app window away (in Electron that
 // replaces the whole Kasalix UI). Preview URLs (loopback) are handed to
 // the desktop shell which opens them in the preview window; everything
 // else opens in the system browser.
 a: ({ href, children }: { href?: string; children?: ReactNode }) => {
 const safeHref = typeof href === 'string' ? href : '';
 const handleClick = (e: React.MouseEvent) => {
 if (!safeHref) return;
 e.preventDefault();
 if (safeHref === '#koding-advanced') {
 window.dispatchEvent(new Event(OPEN_KODING_ADVANCED));
 } else {
 openExternal(safeHref);
 }
 };
 return <a href={safeHref} onClick={handleClick} className="underline text-blue-400 hover:text-blue-300">{children}</a>;
 },
 img: ({ src, alt }: { src?: string; alt?: string }) => {
 if (!src) return null;
 const isGenerated = src.startsWith('/api/generated/');
 const filename = isGenerated ? src.split('/').pop() || '' : '';

 const handleDownload = (e: React.MouseEvent) => {
 e.stopPropagation();
 if (filename) {
 const a = document.createElement('a');
 a.href = `/api/generated/${filename}/download`;
 a.download = filename;
 document.body.appendChild(a);
 a.click();
 document.body.removeChild(a);
 }
 };

 return (
 <div className="relative group my-3">
 <button
 onClick={() => setLightbox({
 src,
 alt,
 filename: filename || undefined,
 downloadHref: isGenerated && filename ? api.getGeneratedImageDownloadUrl(filename) : undefined,
 })}
 className="block w-full"
 title={alt || 'View full size'}
 >
 <div className="relative overflow-hidden rounded-xl border border-gray-700/50 bg-gray-900/50">
 <img
 src={src}
 alt={alt || 'Generated image'}
 className="w-full max-h-[300px] object-contain cursor-pointer transition-all duration-200 group-hover:scale-[1.02] group-hover:brightness-110"
 loading="lazy"
 />
 {/* Hover overlay */}
 <div className="absolute inset-0 bg-black/0 group-hover:bg-black/10 transition-all duration-200 flex items-center justify-center">
 <div className="opacity-0 group-hover:opacity-100 transition-opacity duration-200 bg-black/50 px-3 py-1.5 rounded-lg flex items-center gap-2 text-white text-sm">
 <ZoomIn size={16} />
 <span>View full size</span>
 </div>
 </div>
 {/* Badge for generated images */}
 {isGenerated && (
 <div className="absolute top-2 left-2 px-2 py-0.5 bg-purple-600/80 rounded-full text-[10px] font-medium text-white flex items-center gap-1">
 <ImageIcon size={10} />
 Generated
 </div>
 )}
 {/* Download button on thumbnail */}
 {isGenerated && filename && (
 <button
 onClick={handleDownload}
 className="absolute top-2 right-2 p-1.5 bg-gray-900/70 hover:bg-gray-800 rounded-lg opacity-0 group-hover:opacity-100 transition-all duration-200 text-white hover:text-[#4a9988] active:scale-90"
 title="Download image"
 >
 <Download size={14} />
 </button>
 )}
 </div>
 </button>
 </div>
 );
 },
 }), [onApplyCode, onApplyEdit]);

 // Activity messages — compact inline tool call indicators
 if (message.role === 'activity') {
   const tool = message.activityTool || '';
   const args = message.activityArgs || '';
   return (
     <div className="flex items-center gap-2 px-4 py-1 text-[11px] font-mono text-gray-500 animate-fade-in">
       <span className="w-1.5 h-1.5 rounded-full bg-gray-600 flex-shrink-0"/>
       <span className="text-[#4a9988] flex-shrink-0">{tool}</span>
       {args && <span className="truncate text-gray-500">{args}</span>}
     </div>
   );
 }

 return (
 <div className={`group relative flex gap-3 px-4 py-6 animate-fade-in transition-colors duration-200 ${isUser ? '' : 'bg-gray-900/40'} ${selected ? 'bg-[#0e1a28]' : ''}`}>
 <div className="flex items-start gap-3">
 {/* Selection checkbox - always visible on mobile, on hover on desktop */}
 {selectable && !isStreaming && (
 <div className="flex-shrink-0 pt-2 opacity-60 md:opacity-0 md:group-hover:opacity-100 transition-opacity duration-150">
 <button
 onClick={() => onToggleSelect?.(index!)}
 className={`w-5 h-5 rounded border-2 flex items-center justify-center transition-all ${
 selected
 ? 'bg-blue-500 border-blue-500'
 : 'border-gray-600 hover:border-gray-400 bg-gray-800'
 }`}
 >
 {selected && <Check size={12} className="text-white"/>}
 </button>
 </div>
 )}

 <div className="flex-shrink-0 w-8 h-8 rounded-lg flex items-center justify-center">
 {isUser ? (
 <div className="w-8 h-8 rounded-lg bg-[#2a3a52] flex items-center justify-center">
 <User size={16} className="text-white"/>
 </div>
 ) : (
 <div className="w-8 h-8 rounded-lg bg-[#1a3a33] flex items-center justify-center">
 <Bot size={16} className="text-white"/>
 </div>
 )}
 </div>

 <div className="flex-1 min-w-0 overflow-hidden">
 <div className="font-semibold text-sm mb-1 text-gray-200 flex items-center gap-2">
 <span>{isUser ? 'You' : 'Assistant'}</span>
 {!editing && index !== undefined && !isStreaming && (
 <span className="flex items-center gap-0.5 ml-1">
 {isUser && onEdit && (
 <button
 onClick={startEdit}
 className="p-1 hover:bg-gray-700 rounded text-gray-500 hover:text-gray-300 transition-all"
 title="Edit message"
 >
 <Pencil size={12} />
 </button>
 )}
 {onDelete && (
 <button
 onClick={(e) => {
 e.stopPropagation();
 onDelete(index!);
 toast('success', 'Message deleted');
 }}
 className="p-1 hover:bg-gray-700 rounded text-gray-500 hover:text-[#c44] transition-all"
 title="Delete message"
 >
 <Trash2 size={12} />
 </button>
 )}
 {/* Fork button */}
 {onFork && !isStreaming && (
 <button
 onClick={() => onFork(index!)}
 className="p-1 hover:bg-gray-700 rounded text-gray-500 hover:text-[#b8966a] transition-all"
 title="Fork conversation from here"
 >
 <GitBranch size={12} />
 </button>
 )}
 {/* Apply All button */}
 {applicableFiles.length >= 2 && (
 <button
 onClick={() => onApplyAll?.(applicableFiles)}
 className="flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] font-medium bg-emerald-700/30 text-[#4a9988] hover:bg-emerald-700/50 transition-all active:scale-95"
 title={`Apply all ${applicableFiles.length} files`}
 >
 <Layers size={11} />
 Apply All ({applicableFiles.length})
 </button>
 )}
 {/* Markdown/Raw toggle */}
 {!isUser && displayContent && !isStreaming && (
 <button
 onClick={() => setShowRaw(!showRaw)}
 className={`p-1 rounded transition-all ${showRaw ? 'bg-gray-700 text-[#b8966a]' : 'text-gray-500 hover:text-gray-300'}`}
 title={showRaw ? 'Show rendered' : 'Show raw markdown'}
 >
 {showRaw ? <FileText size={12} /> : <Code2 size={12} />}
 </button>
 )}
 </span>
 )}
 </div>

 {isStreaming && stageLabel && !generatingImage && !timeline.length && (
 <div className="mb-2 inline-flex items-center gap-2 text-xs text-gray-400">
 {StageIcon ? <StageIcon size={12} className="text-gray-500" /> : <span className="w-1.5 h-1.5 bg-blue-400 rounded-full animate-pulse"/>}
 <span>{stageLabel}</span>
 {liveDuration !== undefined && (
 <span className="whitespace-nowrap tabular-nums text-gray-500 inline-flex items-center gap-1">
 <Timer size={11} /> {formatGenerationDuration(liveDuration)}
 </span>
 )}
 </div>
 )}

 {/* Live generation speed — its own row so it stays visible during the
 whole reply, independent of the stage label. */}
 {isStreaming && liveTps != null && (
 <div className="mb-2 inline-flex items-center gap-1.5 text-xs text-gray-400" title="Live generation speed (estimated while streaming)">
 <Gauge size={11} className="text-[#7b9fc6]" />
 <span className="tabular-nums">~{liveTps} tok/s</span>
 </div>
 )}

 {/* Interleaved Koding activity, collapsed into one section. */}
 {!isUser && timeline.length > 0 && (
 <ActivityTimeline events={timeline} isStreaming={isStreaming} stage={stage} liveDuration={liveDuration} />
 )}

 {/* Images attached to this message — the pictures themselves, not a badge.
 Only user messages: an assistant reply that *mentions* the marker syntax
 (documentation, code samples) must not be rendered as a broken picture. */}
 {isUser && <MessageAttachments content={message.content} onOpen={setLightbox} />}

 {editing ? (
 <div className="space-y-2">
 <textarea
 value={editValue}
 onChange={(e) => setEditValue(e.target.value)}
 onKeyDown={(e) => {
 if (e.key === 'Enter' && !e.shiftKey) {
 e.preventDefault();
 saveEdit();
 }
 if (e.key === 'Escape') cancelEdit();
 }}
 className="w-full bg-gray-800 border border-gray-700 rounded-lg text-sm text-white placeholder-gray-500 p-3 outline-none focus:border-gray-600 resize-none min-h-[80px]"
 autoFocus
 />
 <div className="flex gap-2">
 <button
 onClick={saveEdit}
 className="flex items-center gap-1.5 px-3 py-1.5 bg-[#2a3a52] hover:bg-blue-700 text-white text-xs font-medium rounded-lg transition-colors"
 >
 <Save size={14} />
 Save & re-send
 </button>
 <button
 onClick={cancelEdit}
 className="flex items-center gap-1.5 px-3 py-1.5 bg-gray-800 hover:bg-gray-700 text-gray-300 text-xs font-medium rounded-lg transition-colors border border-gray-700"
 >
 <X size={14} />
 Cancel
 </button>
 </div>
 </div>
 ) : generatingImage ? (
 <div className="relative overflow-hidden rounded-2xl border border-white/10 bg-white/[0.04] backdrop-blur-xl px-5 py-6">
 <div className="flex items-center gap-4">
 <Loader2 size={22} className="text-[#4a9988] animate-spin flex-shrink-0" />
 <span className="text-sm font-medium text-gray-200">Generating Image</span>
 </div>
 </div>
 ) : (
 <div className="prose prose-invert prose-sm max-w-none break-words">
 {displayContent ? (
 showRaw ? (
 <pre className="text-sm text-gray-300 font-mono whitespace-pre-wrap overflow-x-auto bg-gray-950/50 rounded-lg p-3 border border-gray-800">{displayContent}</pre>
 ) : (
 <ReactMarkdown
 remarkPlugins={[remarkGfm]}
 rehypePlugins={rehypePlugins}
 components={markdownComponents}
 >
 {displayContent}
 </ReactMarkdown>
 )
 ) : isStreaming ? (
 <span className="inline-flex gap-1 items-center text-gray-400">
 <span className="w-1.5 h-1.5 bg-gray-400 rounded-full animate-pulse-soft"/>
 <span className="w-1.5 h-1.5 bg-gray-400 rounded-full animate-pulse-soft"style={{ animationDelay: '0.2s' }} />
 <span className="w-1.5 h-1.5 bg-gray-400 rounded-full animate-pulse-soft"style={{ animationDelay: '0.4s' }} />
 </span>
 ) : null}
 </div>
 )}

 {/* Pages the web search actually used, so the answer can be checked.
 Only the model's replies — a user message has no search behind it. */}
 {!isUser && !editing && message.sources && message.sources.length > 0 && (
 <div className="mt-3 flex flex-wrap items-center gap-x-2 gap-y-1.5 border-t border-white/5 pt-2">
 <span className="inline-flex items-center gap-1 text-[11px] uppercase tracking-wide text-gray-500">
 <Globe size={11} className="text-[#7b9fc6]" />
 Sources
 </span>
 {sourceChips(message.sources).map((source) => (
 <button
 key={source.url}
 onClick={() => openExternal(source.url)}
 title={source.url}
 className="inline-flex max-w-[16rem] items-center gap-1 rounded-md border border-white/5 bg-white/[0.04] px-2 py-0.5 text-[11px] text-gray-400 hover:border-white/10 hover:text-gray-200 transition-colors"
 >
 <Link2 size={10} className="flex-shrink-0 opacity-60" />
 <span className="truncate">{source.label}</span>
 </button>
 ))}
 </div>
 )}

 {!editing && (
 <div className="flex items-center gap-1 mt-2">
 {!isUser && message.durationMs && !isStreaming && (
 <span className="whitespace-nowrap text-xs text-gray-500 mr-1 inline-flex items-center gap-1" title="Response time">
 <Timer size={12} /> {formatGenerationDuration(message.durationMs)}
 </span>
 )}
 {!isUser && message.tokensPerSecond && !isStreaming && (
 <span className="text-xs text-gray-500 inline-flex items-center gap-1" title={`${message.evalCount ?? '?'} tokens generated (Ollama stats)`}>
 <Gauge size={12} /> {message.tokensPerSecond.toFixed(1)} tok/s
 </span>
 )}
 {!isUser && message.generatedBy && !isStreaming && (
 <span className="text-xs text-gray-500"title={`Generated by ${message.generatedBy} (${message.modelSource || 'local'})`}>
 <Bot size={12} /> {message.generatedBy.split('/').pop() || message.generatedBy}{message.modelSource === 'cloud' ? ' (cloud)' : ''}
 </span>
 )}
 {!isUser && displayContent && !isStreaming && (
 <button
 onClick={copy}
 className="flex items-center gap-1 text-xs text-gray-500 hover:text-gray-300 transition-colors px-1 py-0.5 rounded hover:bg-gray-800"
 >
 {copied ? <Check size={12} /> : <Copy size={12} />}
 {copied ? 'Copied' : 'Copy'}
 </button>
 )}
 {!isUser && isLastAssistant && !isStreaming && displayContent && onRegenerate && (
 <button
 onClick={onRegenerate}
 className="flex items-center gap-1 text-xs text-gray-500 hover:text-gray-300 transition-colors px-1 py-0.5 rounded hover:bg-gray-800"
 title="Regenerate response"
 >
 <RefreshCw size={12} />
 Regenerate
 </button>
 )}
 </div>
 )}
 </div>
 </div>

 {/* Shared full-screen image viewer (zoom + download) */}
 {lightbox && (
 <ImageLightbox
 src={lightbox.src}
 alt={lightbox.alt}
 filename={lightbox.filename}
 downloadHref={lightbox.downloadHref}
 onClose={() => setLightbox(null)}
 />
 )}
 </div>
 );
});

/** Inline thumbnails for the pictures attached to a message. */
function MessageAttachments({ content, onOpen }: { content: string; onOpen: (image: LightboxImage) => void }) {
 const refs = useMemo(() => attachedImageRefs(content), [content]);
 if (refs.length === 0) return null;
 return (
 <div className="mb-3 flex flex-wrap gap-2">
 {refs.map((imageRef, index) => (
 <AttachmentThumb key={`${index}-${imageRef.slice(0, 32)}`} imageRef={imageRef} onOpen={onOpen} />
 ))}
 </div>
 );
}

/** One attached picture: photo, loading skeleton, or an "unavailable" chip. */
function AttachmentThumb({ imageRef, onOpen }: { imageRef: string; onOpen: (image: LightboxImage) => void }) {
 const { src, loading, error } = useImageSrc(imageRef);
 const filename = attachmentFilename(imageRef) || undefined;

 if (loading) {
 return (
 <div className="w-28 h-28 rounded-lg border border-gray-700 bg-gray-800/60 flex items-center justify-center animate-pulse">
 <ImageIcon size={18} className="text-gray-600" />
 </div>
 );
 }

 if (!src) {
 return (
 <div
 className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-gray-700 bg-gray-800/60 text-xs text-gray-500"
 title={error || 'Image unavailable'}
 >
 <ImageIcon size={13} /> Image unavailable
 </div>
 );
 }

 return (
 <button
 onClick={() => onOpen({ src, filename, alt: filename || 'Attached image' })}
 className="group relative block overflow-hidden rounded-lg border border-gray-700 hover:border-gray-500 transition-colors cursor-zoom-in"
 title="Click to view full size"
 >
 <img src={src} alt={filename || 'Attached image'} className="max-h-56 max-w-[280px] object-contain" loading="lazy" />
 <span className="absolute inset-0 bg-black/0 group-hover:bg-black/15 flex items-center justify-center transition-colors">
 <span className="opacity-0 group-hover:opacity-100 transition-opacity bg-black/60 px-2 py-1 rounded-lg text-white text-[11px] flex items-center gap-1">
 <ZoomIn size={12} /> View
 </span>
 </span>
 {filename && (
 <span className="absolute bottom-0 left-0 right-0 px-1.5 py-0.5 bg-black/55 text-[10px] text-gray-300 font-mono truncate">
 {filename}
 </span>
 )}
 </button>
 );
}
