import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { setImmediate } from 'node:timers/promises';
import vm from 'node:vm';
import test from 'node:test';
import ts from 'typescript';

// Exercise the actual page callbacks without a browser or additional test dependencies.
const parse = async path => ts.createSourceFile(path, await readFile(new URL(path, import.meta.url), 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
const page = await parse('../src/pages/ChatPage.tsx');
const sidebar = await parse('../src/components/chat/ChatHistorySidebar.tsx');
const find = (source, predicate) => {
    let result;
    const visit = node => {
        if (predicate(node)) result = node;
        ts.forEachChild(node, visit);
    };
    visit(source);
    assert.ok(result, 'Expected callback was found');
    return result;
};
const callback = (source, name) => find(source, node => ts.isVariableDeclaration(node) && node.name.getText(source) === name).initializer.getText(source);
const run = (expression, context) => vm.runInContext(ts.transpileModule(`(${expression})`, {
    compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.ESNext },
}).outputText, context);

const formatter = now => {
    class FixedDate extends Date {
        constructor(...args) { super(...(args.length ? args : [now])); }
    }
    return run(callback(sidebar, 'formatTime'), vm.createContext({ Date: FixedDate }));
};

test('a future history timestamp never displays a negative number of days', () => {
    const now = Date.parse('2026-12-01T03:00:00Z');
    const label = formatter(now)('2026-12-01T11:00:00Z');
    assert.doesNotMatch(label, /-\d+d ago/);
    assert.notEqual(label, 'Invalid Date');
});

test('history timestamps handle invalid input and local calendar boundaries', () => {
    const now = new Date(2026, 11, 1, 0, 15);
    const format = formatter(now.getTime());
    assert.equal(format('not-a-date'), '');
    assert.equal(format(), '');
    assert.equal(format(new Date(2026, 10, 30, 23, 55).toISOString()), 'Yesterday');
});

test('entering the chat page loads history without opening the previous conversation', async () => {
    const selected = [];
    let sessions = [];
    const context = vm.createContext({
        console,
        t: { history_load_failed: 'History failed' },
        getStoredUser: () => ({ id: 'staff-a' }),
        navigate: () => assert.fail('The authenticated user should stay on the page'),
        authenticatedFetch: async () => ({ ok: true }),
        API_URL: '',
        readJson: async () => ({ id: 'staff-a' }),
        setProfile: () => {},
        fetchUserSessions: async () => [{ id: 'previous-conversation', title: 'Previous chat' }],
        setSessions: value => { sessions = value; },
        setIsLoadingSessions: () => {},
        setHistoryError: () => {},
        currentSessionId: null,
        handleSelectSession: async id => { selected.push(id); },
    });
    context.loadSessions = run(callback(page, 'loadSessions'), context);
    const effect = find(page, node => ts.isCallExpression(node)
        && node.expression.getText(page) === 'useEffect'
        && node.arguments[0]?.getText(page).includes('loadProfileAndHistory'));
    run(effect.arguments[0].getText(page), context)();
    await setImmediate();
    assert.equal(sessions.length, 1, 'Previous conversations stay available in history');
    assert.deepEqual(selected, [], 'No old conversation is opened automatically');
});

test('explicitly selecting history still restores messages and their citations', async () => {
    let active;
    let messages;
    const sources = [{ title: 'Annual Leave', content: 'Source page: 1\n16 working days', file_path: 'leave.pdf' }];
    const context = vm.createContext({
        console,
        window: { innerWidth: 1200 },
        getStoredUser: () => ({ id: 'staff-a' }),
        fetchSessionDetail: async () => ({ messages: [{ sender: 'bot', content: '16 days. [S1]', sources }] }),
        setCurrentSessionId: value => { active = value; },
        setScrollResetKey: () => {},
        setChatNotice: () => {},
        setMessages: value => { messages = value; },
        setDrawerSource: () => {},
        setInput: () => {},
        closeSidebar: () => {},
        t: {},
    });
    await run(callback(page, 'handleSelectSession'), context)('chosen-conversation');
    assert.equal(active, 'chosen-conversation');
    assert.equal(messages[0].text, '16 days. [S1]');
    assert.equal(messages[0].sources, sources);
});
