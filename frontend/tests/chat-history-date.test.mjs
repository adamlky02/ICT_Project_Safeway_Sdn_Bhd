import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';

const { outputText } = ts.transpileModule(await readFile(new URL('../src/utils/chatHistoryDate.ts', import.meta.url), 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.ESNext },
});
const { formatChatHistoryDate } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);

const now = new Date('2026-12-01T00:15:00Z');

test('uses UTC midnight for relative day labels', () => {
    assert.equal(formatChatHistoryDate('2026-11-30T23:59:00Z', 'en', now), 'Yesterday');
    assert.equal(formatChatHistoryDate('2026-12-01T00:05:00Z', 'en', now), '12:05 AM');
});

test('uses UTC for legacy timestamps and preserves explicit offsets', () => {
    const expected = '12:05 AM';
    assert.equal(formatChatHistoryDate('2026-12-01T00:05:00', 'en', now), expected);
    assert.equal(formatChatHistoryDate('2026-12-01T08:05:00+08:00', 'en', now), expected);
});

test('shows a time or date for future timestamps instead of negative days ago', () => {
    assert.equal(formatChatHistoryDate('2026-12-01T00:16:00Z', 'en', now), '12:16 AM');
    assert.equal(formatChatHistoryDate('2026-12-02T00:00:00Z', 'en', now), 'Dec 2');
    assert.equal(formatChatHistoryDate('invalid', 'en', now), '');
});
