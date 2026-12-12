
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const source = fs.readFileSync(process.env.WORKSPACE_SOURCE || path.join(__dirname, '../static/js/workspace-recovery.js'), 'utf8');

function fake({ persisted = new Map(), idb = new Map(), quota = Infinity, control = Promise.resolve() } = {}) {
    const listeners = new Map();
    const browser = new Map();
    const on = (map, type, fn) => map.set(type, [...(map.get(type) || []), fn]);
    const fire = (map, type, event = {}) => (map.get(type) || []).forEach(fn => fn(event));
    const input = {
        id: 'input-text', value: '', selectionStart: 0, selectionEnd: 0, selectionDirection: 'none', scrollTop: 0,
        setSelectionRange(start, end, direction) { Object.assign(this, { selectionStart: start, selectionEnd: end, selectionDirection: direction }); }
    };
    const select = { value: 'v3' };
    const script = { scrollTop: 0 };
    const wrapper = { dataset: { view: 'raw' } };
    const status = { dataset: { state: 'dirty' } };
    const role = { value: '' };
    const chapter = { value: '' };
    const session = new Map();
    let tab = 'generate', applied, checked = 0, dirty = 0, alerts = 0;
    const tabs = ['generate', 'queue'].map(x => ({ dataset: { tab: x }, click: () => { tab = x; } }));
    const nodes = { 'input-text': input, 'manuscript-script-view': script, 'text-input-wrapper': wrapper,
        'project-status': status, 'manuscript-role-filter': role, 'manuscript-chapter-filter': chapter,
        'project-current-name': { textContent: 'Book' } };
    const connection = { transaction: () => ({ objectStore: () => ({
        get: k => { const r = {}; queueMicrotask(() => { r.result = idb.get(k); r.onsuccess?.(); }); return r; },
        put: (v,k) => { idb.set(k, structuredClone(v)); }
    }), commit() {} }) };
    const document = {
        getElementById: id => nodes[id], querySelector: sel => sel.includes(':not') && tab === 'generate' ? null : tabs.find(x => x.dataset.tab === tab),
        querySelectorAll: () => tabs, addEventListener: (type, fn) => on(listeners, type, fn)
    };
    const window = { addEventListener: (type, fn) => on(browser, type, fn), scrollY: 0,
        scrollTo: (_, y) => { window.scrollY = y; }, studioProjectStatus: { markCastDirty() { dirty++; } } };
    const context = {
        window, document, console, clearTimeout, setTimeout, queueMicrotask,
        localStorage: { getItem: k => persisted.get(k), setItem: (k,v) => { if (v.length > quota) throw Error('quota'); persisted.set(k,v); } },
        sessionStorage: { getItem: k => session.get(k), setItem: (k,v) => session.set(k,v) },
        indexedDB: { open: () => { const r = { result: connection }; queueMicrotask(() => r.onsuccess()); return r; } },
        pendingProjectLoad: null, activeProjectId: null, manuscriptViewState: { savedAt: '2026-12-11T00:00:00Z' },
        getProjectState: () => ({ text: input.value, gemini_preset: select.value, assignments: { sunny: 'voice' } }),
        applyProjectState: async (project, opts) => { assert.equal(opts.workspaceRecovery, true); applied = project; input.value = project.text; checked++; },
        _checkAndShowPrepResume: async () => { checked++; },
        manuscriptSetView: v => { wrapper.dataset.view = v; },
        manuscriptRender() {}, showNotification() { alerts++; }
    };
    vm.runInNewContext(source, context);
    const start = () => window.TTSStoryWorkspace.init(control);
    const close = () => fire(browser, 'pagehide');
    const edit = text => { input.value = text; fire(listeners, 'input', {target: input}); };
    const change = () => window.TTSStoryWorkspace.changed();
    return { start, close, edit, change, persisted, session, idb, context, input, script, role, chapter, tabs,
        setMode: mode => { wrapper.dataset.view = mode; },
        state: () => ({ applied, checked, dirty, alerts, tab, mode: wrapper.dataset.view }) };
}

test('reopen named project with last edit, preset, voices and editor position', async () => {
    const a = fake(); await a.start(); a.context.activeProjectId = 42;
    a.setMode('script'); a.role.value = 'sunny'; a.chapter.value = '17';
    a.tabs[1].click(); a.script.scrollTop = 850; a.input.setSelectionRange(2, 4, 'forward');
    a.edit('Несохранённая глава'); a.close();
    const b = fake({ persisted: a.persisted }); await b.start();
    const s = b.state();
    assert.equal(s.applied.id, 42); assert.equal(s.applied.text, 'Несохранённая глава');
    assert.equal(s.applied.gemini_preset, 'v3'); assert.equal(s.applied.assignments.sunny, 'voice');
    assert.equal(s.checked, 1); assert.equal(s.dirty, 1); assert.equal(s.tab, 'queue'); assert.equal(s.mode, 'script');
    assert.equal(b.input.selectionEnd, 4); assert.equal(b.script.scrollTop, 850);
    assert.equal(b.context.manuscriptViewState.chapter, '17'); assert.equal(b.context.manuscriptViewState.role, 'sunny');
});
test('new browser page recovers oversized draft and Prep session key via IndexedDB', async () => {
    const a = fake({ quota: 150 }); await a.start();
    a.session.set('tts-story:book-prep-draft','draft_12_34');
    a.edit('г'.repeat(1000)); a.close();
    assert.equal(a.persisted.size, 0); assert.equal(a.idb.size, 1);
    const b = fake({ idb: a.idb }); await b.start();
    assert.equal(b.input.value.length, 1000); assert.equal(b.session.get('tts-story:book-prep-draft'), 'draft_12_34');
    assert.equal(b.state().alerts, 0);
});
test('typing during startup wins over stale recovery, and closing an untouched new page writes nothing', async () => {
    const a = fake(); await a.start(); a.edit('old'); a.close();
    let allow; const control = new Promise(resolve => { allow = resolve; });
    const b = fake({ persisted: a.persisted, control }); const startup = b.start();
    b.edit('new'); allow(); await startup; assert.equal(b.input.value, 'new');
    b.close(); const c = fake({ persisted: a.persisted }); await c.start(); assert.equal(c.input.value, 'new');
    const empty = fake(); await empty.start(); empty.close(); assert.equal(empty.persisted.size, 0);
});
