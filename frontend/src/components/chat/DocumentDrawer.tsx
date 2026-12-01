import { FileText, Search, X } from 'lucide-react';
import { AnimatePresence, m } from 'motion/react';
import { API_URL } from '../../api/client';
import type { DocumentSource } from '../../types';
import { lazy, Suspense } from 'react';
import { LoadingState } from '../feedback/LoadingState';
import { AsyncBoundary } from '../feedback/AsyncBoundary';
import type { Translation } from '../../translations';
const SmartPdfViewer = lazy(() => import('../SmartPdfViewer'));

// Document Drawer Props (provides the selected source and close action)
interface DocumentDrawerProps {
    source: DocumentSource | null;
    t: Translation;
    onClose: () => void;
}

// Document Drawer (shows retrieved evidence beside an inline document preview)
export function DocumentDrawer({ source, onClose, t }: DocumentDrawerProps) {
    const pageHeader = /^Source page: ([1-9]\d*)\r?\n/.exec(source?.content ?? '');
    const page = pageHeader ? Number(pageHeader[1]) : null;
    const isPdf = source?.file_path.toLowerCase().endsWith('.pdf');
    const fileUrl = source ? `${API_URL}/api/files/${source.file_path}` : '';
    const excerpts = source?.excerpts;
    return (
        <AnimatePresence>
            {source && (
                <m.div
                    className="fixed inset-0 z-50 flex justify-end"
                    initial={{ opacity: 0 }}
                    animate={{ opacity: 1 }}
                    exit={{ opacity: 0 }}
                    transition={{ duration: 0.22 }}
                >
                    {/* Drawer Backdrop (closes the preview when the shaded page area is selected) */}
                    <m.button
                        className="absolute inset-0 bg-slate-900/40 dark:bg-black/60 backdrop-blur-sm cursor-default"
                        onClick={onClose}
                        aria-label="Close document preview"
                        type="button"
                    />
                    {/* Preview Panel (contains source identity, matched text, and file rendering) */}
                    <m.aside
                        className="glass-panel relative flex h-full w-full flex-col border-l border-slate-200 bg-white shadow-2xl dark:border-white/10 dark:bg-[#0a0a0a] sm:w-[92vw] sm:max-w-xl lg:max-w-3xl"
                        initial={{ x: '100%' }}
                        animate={{ x: 0 }}
                        exit={{ x: '100%' }}
                        transition={{ type: 'spring', stiffness: 320, damping: 34 }}
                    >
                        <div className="flex shrink-0 items-center justify-between border-b border-slate-200 bg-slate-50 px-3 pb-3 pt-[max(0.75rem,env(safe-area-inset-top))] dark:border-white/10 dark:bg-slate-900 sm:p-4 md:p-6">
                            <div className="flex min-w-0 items-center gap-3 sm:gap-4">
                                <div className="shrink-0 rounded-xl bg-amber-100 p-2.5 text-amber-600 dark:bg-amber-500/20 dark:text-amber-500 sm:p-3">
                                    <FileText size={22} />
                                </div>
                                <div className="overflow-hidden">
                                    <h3 className="truncate text-base font-semibold tracking-tight text-slate-800 dark:text-white sm:text-lg">{source.title}</h3>
                                    <p className="text-[10px] text-slate-500 dark:text-slate-400 font-bold tracking-wide mt-1">{source.category}</p>
                                </div>
                            </div>
                            <button onClick={onClose} className="p-2 text-slate-400 hover:text-slate-700 dark:hover:text-white bg-slate-200 dark:bg-white/10 hover:bg-slate-300 dark:hover:bg-white/20 rounded-full transition-colors shrink-0" type="button" aria-label="Close document preview">
                                <X size={20} />
                            </button>
                        </div>

                        <div className="shrink-0 border-b border-amber-200 bg-amber-50/80 p-4 dark:border-amber-900/30 dark:bg-amber-900/10 sm:p-5">
                            <div className="flex items-center gap-2 text-amber-700 dark:text-amber-400">
                                <Search size={14} />
                                {excerpts?.length ? <span className="text-xs font-semibold">{t.source_excerpt}</span> : null}
                                {page && <span className="text-xs">{t.source_page.replace('{page}', String(page))}</span>}
                                {isPdf && <a className="ml-auto text-xs font-semibold underline" href={fileUrl} target="_blank" rel="noreferrer">{t.open_full_pdf}</a>}
                            </div>
                            {excerpts?.length ? (
                                <div className="mt-3 max-h-32 space-y-2 overflow-y-auto custom-scrollbar">
                                    {excerpts.map(quote => <blockquote key={quote} className="border-l-[3px] border-amber-400 pl-3 text-sm leading-relaxed text-slate-700 dark:text-slate-300">{quote}</blockquote>)}
                                </div>
                            ) : (
                                <div className="mt-3 space-y-2 text-xs text-slate-700 dark:text-slate-300">
                                    <p>{t.source_excerpt_unavailable}</p>
                                    <details>
                                        <summary className="cursor-pointer font-semibold">{t.retrieved_passage}</summary>
                                        <p className="mt-2 max-h-32 overflow-y-auto whitespace-pre-line leading-relaxed custom-scrollbar">{source.content.slice(pageHeader?.[0].length ?? 0)}</p>
                                    </details>
                                </div>
                            )}
                        </div>

                        {isPdf && page && (
                            <div className="relative min-h-0 flex-1 overflow-hidden bg-slate-200 dark:bg-slate-950">
                                <AsyncBoundary key={`${fileUrl}#${page}`} t={t}>
                                    <Suspense fallback={<LoadingState compact label={t.preview_loading} />}>
                                        <SmartPdfViewer t={t} fileUrl={fileUrl} pageNumber={page} excerpts={excerpts} />
                                    </Suspense>
                                </AsyncBoundary>
                            </div>
                        )}
                    </m.aside>
                </m.div>
            )}
        </AnimatePresence>
    );
}
