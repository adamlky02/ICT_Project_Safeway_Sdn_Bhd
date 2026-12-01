import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';

const { outputText } = ts.transpileModule(await readFile(new URL('../src/utils/pdfExcerpt.ts', import.meta.url), 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.ESNext },
});
const { findPdfExcerptRanges } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);

test('highlights only the verified quote across PDF text lines', () => {
    const items = ['Annual leave limits and dates', 'Up to 7 unused days', null, 'carry forward with approval. Apply by email.'];
    const ranges = findPdfExcerptRanges(items, ['Up to 7 unused days carry forward with approval.']);
    assert.deepEqual(ranges.map((parts, index) => parts.map(({ start, end }) => items[index].slice(start, end))), [
        [], ['Up to 7 unused days'], [], ['carry forward with approval.'],
    ]);
});

test('leaves similar or unverified passages unhighlighted', () => {
    const items = ['Up to 7 unused days carry forward with approval.'];
    assert.deepEqual(findPdfExcerptRanges(items, ['Up to 9 unused days carry forward with approval.']), [[]]);
    assert.deepEqual(findPdfExcerptRanges(items, []), [[]]);
});
