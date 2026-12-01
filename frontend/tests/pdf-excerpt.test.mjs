import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';

const code = ts.transpileModule(await readFile(new URL('../src/utils/pdfExcerpt.ts', import.meta.url), 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.ESNext },
}).outputText;
const { findPdfExcerptRanges } = await import(`data:text/javascript;base64,${Buffer.from(code).toString('base64')}`);

test('source quotes span PDF text items and preserve non-text item positions', () => {
    assert.deepEqual(findPdfExcerptRanges(['Policy: 16', null, 'working days.', 'Other text'], ['16 working days.']), [
        [{ start: 8, end: 10 }], [], [{ start: 0, end: 13 }], [],
    ]);
});

test('overlapping quotes merge without duplicating or losing PDF text', () => {
    assert.deepEqual(findPdfExcerptRanges(['Annual leave is 16 days.'], ['leave is 16', '16 days.']), [
        [{ start: 7, end: 24 }],
    ]);
});

test('quotes are matched literally, including product punctuation and Chinese text', () => {
    assert.deepEqual(findPdfExcerptRanges(['Price (RM49.00) [1]. 年假16天。'], ['(RM49.00) [1]', '年假16天。']), [
        [{ start: 6, end: 19 }, { start: 21, end: 27 }],
    ]);
});

test('missing quotes and an empty selection leave the PDF unhighlighted', () => {
    assert.deepEqual(findPdfExcerptRanges(['Available passage'], ['Not in this page', '  ']), [[]]);
    assert.deepEqual(findPdfExcerptRanges(['Available passage'], []), [[]]);
});
