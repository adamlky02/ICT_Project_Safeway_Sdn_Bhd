import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ComponentProps } from 'react';
import type { PDFDocumentProxy } from 'pdfjs-dist';
import { Document, Page, pdfjs } from 'react-pdf';
import { LoadingState } from './feedback/LoadingState';
import { FeedbackBanner } from './feedback/FeedbackBanner';
import type { Translation } from '../translations';
import { findPdfExcerptRanges } from '../utils/pdfExcerpt';
import 'react-pdf/dist/Page/AnnotationLayer.css';
import 'react-pdf/dist/Page/TextLayer.css';

// PDF Worker (loads PDF.js parsing in a separate Vite-compatible worker)
pdfjs.GlobalWorkerOptions.workerSrc = new URL(
    'pdfjs-dist/build/pdf.worker.mjs',
    import.meta.url,
).toString();

// PDF Viewer Types (describe component inputs and the text-layer items being rendered)
interface SmartPdfViewerProps {
    fileUrl: string;
    t: Translation;
    pageNumber: number;
    excerpts?: string[];
}

type PageProps = ComponentProps<typeof Page>;

// Highlight Escaping (prevents PDF text from injecting markup into highlighted output)
function escapeHtml(value: string): string {
    return value
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

const SmartPdfViewer = ({ fileUrl, pageNumber, excerpts, t }: SmartPdfViewerProps) => {
    const file = useMemo(() => ({
        url: fileUrl,
        withCredentials: true,
    }), [fileUrl]);
    const [numPages, setNumPages] = useState<number | null>(null);
    const [loading, setLoading] = useState(true);
    const [attempt, setAttempt] = useState(0);
    const [pageWidth, setPageWidth] = useState(700);
    const [textItems, setTextItems] = useState<(string | null)[]>([]);
    const viewerRef = useRef<HTMLDivElement>(null);
    const scrolledExcerpts = useRef<string[] | undefined>(undefined);

    // Responsive Page Sizing (fits each PDF page to the drawer while preserving a sharp desktop cap)
    useEffect(() => {
        const viewer = viewerRef.current;
        if (!viewer) return;

        const updatePageWidth = () => {
            setPageWidth(Math.min(700, Math.max(260, viewer.clientWidth - 16)));
        };
        updatePageWidth();

        const resizeObserver = new ResizeObserver(updatePageWidth);
        resizeObserver.observe(viewer);
        return () => resizeObserver.disconnect();
    }, []);

    // Document Load Handler (records page count and dismisses the loading state)
    function onDocumentLoadSuccess(document: PDFDocumentProxy) {
        setNumPages(document.numPages);
        setLoading(false);
    }

    const onGetTextSuccess = useCallback<NonNullable<PageProps['onGetTextSuccess']>>(({ items }) => {
        setTextItems(items.map(item => 'str' in item ? item.str : null));
    }, []);
    const ranges = useMemo(() => findPdfExcerptRanges(textItems, excerpts ?? []), [textItems, excerpts]);
    const customTextRenderer = useCallback<NonNullable<PageProps['customTextRenderer']>>(({ str, itemIndex }) => {
        let cursor = 0;
        let html = '';
        for (const { start, end } of ranges[itemIndex] ?? []) {
            html += escapeHtml(str.slice(cursor, start));
            html += `<mark style="background-color: rgba(255, 165, 0, 0.4); color: inherit">${escapeHtml(str.slice(start, end))}</mark>`;
            cursor = end;
        }
        return html + escapeHtml(str.slice(cursor));
    }, [ranges]);
    const onRenderTextLayerSuccess = useCallback(() => {
        const viewer = viewerRef.current;
        if (!viewer || !excerpts?.length || scrolledExcerpts.current === excerpts) return;
        const highlight = viewer.querySelector('mark');
        if (!highlight) return;
        scrolledExcerpts.current = excerpts;
        viewer.scrollTop += highlight.getBoundingClientRect().top - viewer.getBoundingClientRect().top - 24;
    }, [excerpts]);

    return (
        // Viewer Canvas (allows two-axis scrolling so wide PDF pages are never clipped)
        <div ref={viewerRef} className="h-full w-full overflow-auto bg-slate-200 p-2 custom-scrollbar dark:bg-[#050505] sm:p-4">

            {/* Safe Page Centering (centers documents without preventing horizontal mobile scrolling) */}
            <div className="mx-auto flex min-h-full w-full min-w-0 flex-col items-center">

                {/* Loading State (reports PDF parsing progress until page metadata is available) */}
                {loading && (
                    <div className="w-full"><LoadingState compact label={t.preview_loading} /></div>
                )}

                <Document
                    key={attempt}
                    file={file}
                    onLoadSuccess={onDocumentLoadSuccess}
                    onLoadError={() => setLoading(false)}
                    error={<FeedbackBanner tone="error" message={t.preview_failed} actionLabel={t.retry} onAction={() => { setLoading(true); setNumPages(null); setAttempt(value => value + 1); }} />}
                    className="flex flex-col items-center w-full"
                    loading={null}
                >
                    {numPages !== null && (pageNumber <= numPages ? (
                        <div className="relative z-10 mb-4 w-fit max-w-full overflow-hidden rounded-lg border border-slate-200 bg-white shadow-xl dark:border-slate-800 sm:mb-6">
                            <Page
                                pageNumber={pageNumber}
                                width={pageWidth}
                                renderTextLayer={true}
                                renderAnnotationLayer={false}
                                onGetTextSuccess={onGetTextSuccess}
                                onRenderTextLayerSuccess={onRenderTextLayerSuccess}
                                customTextRenderer={excerpts?.length ? customTextRenderer : undefined}
                                className="dark:opacity-90"
                            />
                        </div>
                    ) : <FeedbackBanner tone="error" message={t.preview_failed} />)}
                </Document>
            </div>
        </div>
    );
};

export default SmartPdfViewer;
