import { useEffect, useRef, useState } from 'react';
import { registerPlugin } from '@capacitor/core';
import { ArrowLeft, ChevronLeft, ChevronRight, Download, FileSpreadsheet, FileText, Files, Presentation, X } from 'lucide-react';
import { api, isInCapacitor } from '../services/api';
import type { WorkFile, WorkFilePreview, WorkPreviewCell, WorkSheetPreview } from '../types';

const WorkFileExport = registerPlugin<{
  save(options: { name: string; format: WorkFile['format']; data: string }): Promise<{ saved: boolean }>;
}>('WorkFileExport');
const icons = { pptx: Presentation, docx: FileText, xlsx: FileSpreadsheet };
const descriptions = { pptx: 'PowerPoint deck', docx: 'Word document', xlsx: 'Excel workbook' };

function message(error: unknown) {
  return error instanceof Error ? error.message : 'Something went wrong.';
}

async function saveDownload(file: WorkFile, conversationId: string): Promise<boolean> {
  const blob = await api.downloadWorkFile(conversationId, file.id);
  if (isInCapacitor()) {
    const data = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(',', 2)[1]);
      reader.onerror = () => reject(new Error('Could not read the file download.'));
      reader.readAsDataURL(blob);
    });
    return (await WorkFileExport.save({ name: file.name, format: file.format, data })).saved;
  }
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = file.name;
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  return true;
}

function SheetTable({ rows }: { rows: WorkPreviewCell[][] }) {
  const columns = Array.from(new Set(rows.flatMap(row => row.map(cell => cell.cell?.match(/^[A-Z]+/)?.[0] ?? ''))))
    .filter(Boolean).sort((a, b) => a.length - b.length || a.localeCompare(b));
  if (!columns.length) return <p className="text-sm text-slate-400">This sheet is empty.</p>;
  return (
    <div className="overflow-auto rounded-lg border border-slate-700">
      <table className="w-full border-collapse text-left text-xs">
        <thead className="bg-slate-800 text-slate-300">
          <tr><th scope="col" className="px-2 py-1"><span className="sr-only">Row</span></th>
            {columns.map(column => <th scope="col" key={column} className="border-l border-slate-700 px-3 py-1">{column}</th>)}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, index) => {
            const number = row[0]?.cell?.match(/[0-9]+$/)?.[0];
            const values = new Map(row.map(cell => [cell.cell, cell.text]));
            return <tr key={number || index} className="border-t border-slate-700">
              <th scope="row" className="px-2 py-1 text-slate-500">{number}</th>
              {columns.map(column => <td key={column} className="max-w-60 min-w-14 break-words border-l border-slate-700 px-3 py-1 text-slate-200">{values.get(`${column}${number}`)}</td>)}
            </tr>;
          })}
        </tbody>
      </table>
    </div>
  );
}

function WorkFileDialog({ conversationId, file, onClose }: { conversationId: string; file: WorkFile; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [offset, setOffset] = useState(0);
  const [sheet, setSheet] = useState<string>();
  const [preview, setPreview] = useState<WorkFilePreview | WorkSheetPreview>();
  const [error, setError] = useState('');
  const [downloadStatus, setDownloadStatus] = useState('');
  const [downloading, setDownloading] = useState(false);
  const Icon = icons[file.format];

  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => element?.close();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setPreview(undefined);
    setError('');
    api.previewWorkFile(conversationId, file.id, offset, controller.signal, sheet)
      .then(setPreview).catch(error => { if (!controller.signal.aborted) setError(message(error)); });
    return () => controller.abort();
  }, [conversationId, file.id, offset, sheet]);

  async function download() {
    setDownloading(true);
    setDownloadStatus('');
    try {
      if (await saveDownload(file, conversationId)) setDownloadStatus('Download ready.');
    } catch (error) {
      setDownloadStatus(message(error));
    } finally {
      setDownloading(false);
    }
  }

  const pageSize = 8;
  return (
    <dialog ref={dialog} onCancel={event => { event.preventDefault(); onClose(); }}
      aria-labelledby="work-preview-title" className="m-auto max-h-[85dvh] w-[min(94vw,800px)] overflow-hidden rounded-xl border border-slate-700 bg-slate-950 p-0 text-slate-100 shadow-2xl backdrop:bg-black/65">
      <div className="flex max-h-[85dvh] flex-col">
        <header className="flex items-center gap-3 border-b border-slate-800 px-4 py-3">
          <Icon size={20} className="shrink-0 text-teal-300" />
          <div className="min-w-0 flex-1">
            <h2 id="work-preview-title" className="truncate text-sm font-semibold" title={file.name}>{file.name}</h2>
            <p className="text-xs text-slate-400">{descriptions[file.format]} · Content preview</p>
          </div>
          <button type="button" onClick={download} disabled={downloading} className="inline-flex items-center gap-1.5 rounded-md bg-teal-800 px-2.5 py-1.5 text-xs hover:bg-teal-700 disabled:opacity-50">
            <Download size={14} /> {downloading ? 'Saving…' : 'Download'}
          </button>
          <button type="button" onClick={onClose} className="rounded-md p-1.5 hover:bg-slate-800" aria-label="Close preview"><X size={17} /></button>
        </header>
        <div className="min-h-28 flex-1 space-y-3 overflow-auto p-4">
          {sheet && <button type="button" className="flex items-center gap-1.5 text-sm text-teal-300" onClick={() => { setSheet(undefined); setOffset(0); }}>
            <ArrowLeft size={14} /> All worksheets
          </button>}
          {error ? <p role="alert" className="text-sm text-amber-300">{error}</p> : !preview
            ? <p role="status" className="text-sm text-slate-400">Loading preview…</p>
            : 'rows' in preview ? <section className="space-y-2"><h3 className="font-medium">{preview.sheet}</h3><SheetTable rows={preview.rows} /></section>
            : preview.items.map(item => (
              <section key={item.index} className="space-y-2 rounded-lg border border-slate-800 bg-slate-900 p-3">
                <h3 className="text-sm font-medium text-teal-200">{item.label}</h3>
                {item.rows && <SheetTable rows={item.rows} />}
                {item.text !== undefined && <p className="whitespace-pre-wrap break-words text-sm text-slate-200">{item.text || 'Empty'}</p>}
                {item.rows && Boolean(item.rowCount && item.rowCount > item.rows.length) && <button type="button"
                  className="text-xs text-teal-300 underline underline-offset-2" onClick={() => { setSheet(item.label); setOffset(0); }}>
                  View all rows
                </button>}
              </section>
            ))}
        </div>
        {(downloadStatus || (preview && preview.total > pageSize)) && <footer className="flex items-center gap-2 border-t border-slate-800 px-4 py-2">
          <span role="status" className="mr-auto text-xs text-slate-300">{downloadStatus}</span>
          {preview && preview.total > pageSize && <>
            <span className="text-xs tabular-nums text-slate-400">{offset + 1}–{Math.min(offset + pageSize, preview.total)} of {preview.total}</span>
            <button type="button" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - pageSize))}
              className="rounded-md p-1.5 hover:bg-slate-800 disabled:opacity-35" aria-label="Previous page"><ChevronLeft size={16} /></button>
            <button type="button" disabled={offset + pageSize >= preview.total} onClick={() => setOffset(offset + pageSize)}
              className="rounded-md p-1.5 hover:bg-slate-800 disabled:opacity-35" aria-label="Next page"><ChevronRight size={16} /></button>
          </>}
        </footer>}
      </div>
    </dialog>
  );
}

export function WorkFiles({ conversationId, revision, recent, opened, onOpen, onClose }: {
  conversationId?: string;
  revision?: number;
  recent: WorkFile[];
  opened?: WorkFile;
  onOpen: (file: WorkFile) => void;
  onClose: () => void;
}) {
  const [saved, setSaved] = useState<WorkFile[]>([]);
  const [error, setError] = useState('');
  useEffect(() => {
    if (!conversationId) return;
    const controller = new AbortController();
    setError('');
    api.listWorkFiles(conversationId, controller.signal).then(setSaved)
      .catch(error => { if (!controller.signal.aborted) setError(message(error)); });
    return () => controller.abort();
  }, [conversationId, revision]);

  const files = Array.from(new Map([...saved, ...recent].map(file => [file.id, file])).values());
  return (
    <>
      <details className="mx-3 mt-2 rounded-lg border border-slate-800 bg-slate-900/70 md:mx-5">
        <summary className="flex cursor-pointer items-center gap-2 px-3 py-2 text-sm text-slate-200">
          <Files size={15} className="text-teal-300" />
          <span>Files</span>
          <span className="ml-auto text-xs text-slate-400 tabular-nums">{files.length}</span>
        </summary>
        <div className="max-h-44 overflow-y-auto border-t border-slate-800 px-2 py-1">
          {error && <p role="status" className="p-2 text-xs text-amber-300">{error}</p>}
          {!files.length && <p className="p-2 text-xs text-slate-400">Attach a PowerPoint, Word, or Excel file using the paperclip.</p>}
          {[...files].reverse().map(file => {
            const Icon = icons[file.format];
            const detail = file.source === 'revised' ? 'Revision' : file.source === 'upload' ? 'Attachment' : 'Created';
            return <button key={file.id} type="button" onClick={() => onOpen(file)} title={file.name}
              className="flex w-full items-center gap-2 rounded-md p-2 text-left text-xs hover:bg-slate-800">
              <Icon size={15} className="shrink-0 text-teal-300" />
              <span className="min-w-0 flex-1 truncate text-slate-200">{file.name}</span>
              <span className="text-slate-400">{detail}</span>
            </button>;
          })}
        </div>
      </details>
      {conversationId && opened && <WorkFileDialog key={opened.id} conversationId={conversationId} file={opened} onClose={onClose} />}
    </>
  );
}
