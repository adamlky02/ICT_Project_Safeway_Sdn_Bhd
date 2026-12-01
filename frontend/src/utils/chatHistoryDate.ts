import type { Language } from '../types';

const timeZone = 'UTC';
const millisecondsPerDay = 86_400_000;

export function formatChatHistoryDate(timestamp: string | undefined, language: Language, now = new Date()) {
    if (!timestamp) return '';
    // Older timestamps may arrive without an offset. The API stores them in UTC.
    const iso = timestamp.trim().replace(' ', 'T');
    const date = new Date(/T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(iso) ? `${iso}Z` : iso);
    if (Number.isNaN(date.getTime())) return '';

    const daysAgo = Math.floor(now.getTime() / millisecondsPerDay)
        - Math.floor(date.getTime() / millisecondsPerDay);
    if (daysAgo === 0) {
        return new Intl.DateTimeFormat(language, { timeZone, hour: '2-digit', minute: '2-digit' }).format(date);
    }
    if (daysAgo > 0 && daysAgo < 7) {
        const label = new Intl.RelativeTimeFormat(language, { numeric: 'auto', style: 'narrow' }).format(-daysAgo, 'day');
        return label.charAt(0).toLocaleUpperCase(language) + label.slice(1);
    }
    return new Intl.DateTimeFormat(language, { timeZone, month: 'short', day: 'numeric' }).format(date);
}
