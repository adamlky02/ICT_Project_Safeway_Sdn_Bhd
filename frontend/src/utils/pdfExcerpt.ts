export type TextRange = { start: number; end: number };

// Map a verbatim source excerpt back onto the individual PDF.js text items.
export function findPdfExcerptRanges(items: readonly (string | null)[], excerpts: readonly string[]) {
    let pageText = '';
    const starts = items.map(text => {
        const start = pageText.length;
        if (text) pageText += `${text} `;
        return start;
    });

    const matches = excerpts.flatMap(excerpt => {
        const text = excerpt.trim();
        if (!text) return [];
        const pattern = text.split(/\s+/).map(word => word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('\\s+');
        const match = new RegExp(pattern, 'u').exec(pageText);
        return match ? [{ start: match.index, end: match.index + match[0].length }] : [];
    }).sort((left, right) => left.start - right.start);

    const combined: TextRange[] = [];
    for (const match of matches) {
        const last = combined[combined.length - 1];
        if (last && match.start <= last.end) last.end = Math.max(last.end, match.end);
        else combined.push(match);
    }

    return items.map((text, index) => {
        if (!text) return [];
        const start = starts[index];
        return combined.flatMap(match => {
            const from = Math.max(0, match.start - start);
            const to = Math.min(text.length, match.end - start);
            return from < to ? [{ start: from, end: to }] : [];
        });
    });
}
