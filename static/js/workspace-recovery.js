/* Browser-local workspace recovery. It never writes to the project library. */
(() => {
    'use strict';
    const key = 'tts-story:workspace:v1';
    const draftKeyName = 'tts-story:book-prep-draft';
    const database = 'tts-story-workspace';
    const storeName = 'snapshots';
    const el = id => document.getElementById(id);
    let db, opening, ready = false, dirty = false, timer, warn = false, stateGeneration = 0;
    let lastSavedAt = 0;

    function fromLocal() {
        try { return JSON.parse(localStorage.getItem(key)); } catch { return null; }
    }

    function open() {
        if (opening) return opening;
        opening = new Promise(resolve => {
            try {
                const request = indexedDB.open(database, 1);
                request.onupgradeneeded = () => request.result.createObjectStore(storeName);
                request.onsuccess = () => { db = request.result; resolve(db); };
                request.onerror = request.onblocked = () => resolve(null);
            } catch { resolve(null); }
        });
        return opening;
    }

    async function read() {
        const local = fromLocal();
        const connection = await open();
        if (!connection) return local;
        return new Promise(resolve => {
            try {
                const request = connection.transaction(storeName).objectStore(storeName).get(key);
                request.onsuccess = () => resolve((request.result?.at || 0) > (local?.at || 0) ? request.result : local);
                request.onerror = () => resolve(local);
            } catch { resolve(local); }
        });
    }

    function reportFailure() {
        if (warn) return;
        warn = true;
        showNotification('This browser could not save workspace recovery. Save your project before closing.', 'warning');
    }

    function persist(snapshot) {
        try {
            // Synchronous for normal manuscripts, including a final edit followed by closing the page.
            localStorage.setItem(key, JSON.stringify(snapshot));
            return;
        } catch { /* Large books can exceed Web Storage limits. */ }
        const write = connection => {
            if (!connection) return reportFailure();
            try {
                const tx = connection.transaction(storeName, 'readwrite');
                tx.onerror = tx.onabort = reportFailure;
                tx.objectStore(storeName).put(snapshot, key);
                tx.commit?.();
            } catch { reportFailure(); }
        };
        if (db) write(db);
        else open().then(write);
    }

    function save() {
        clearTimeout(timer);
        if (!ready || !dirty || pendingProjectLoad) return;
        const input = el('input-text');
        if (!input) return;
        // A tab with no work should not replace a recoverable draft made in another tab.
        if (!input.value && activeProjectId == null && !lastSavedAt && !document.querySelector('.tab-button.active:not([data-tab="generate"])')) return;
        try {
            const project = getProjectState();
            const status = el('project-status')?.dataset.state;
            const name = el('project-current-name')?.textContent?.trim() || '';
            project.id = activeProjectId;
            project.name = activeProjectId == null || name === 'Untitled project' ? '' : name;
            project.saved_at = manuscriptViewState.savedAt || null;
            let draftKey = null;
            try { draftKey = sessionStorage.getItem(draftKeyName); } catch { /* optional */ }
            const at = Math.max(Date.now(), lastSavedAt + 1, (fromLocal()?.at || 0) + 1);
            const snapshot = {
                version: 1, at, project, draftKey, unsaved: status === 'dirty',
                view: {
                    tab: document.querySelector('.tab-button.active')?.dataset.tab || 'generate',
                    mode: el('text-input-wrapper')?.dataset.view || 'raw',
                    role: el('manuscript-role-filter')?.value || '',
                    chapter: el('manuscript-chapter-filter')?.value || '',
                    caret: [input.selectionStart, input.selectionEnd, input.selectionDirection],
                    rawScroll: input.scrollTop,
                    scriptScroll: el('manuscript-script-view')?.scrollTop || 0,
                    pageScroll: window.scrollY || 0,
                }
            };
            persist(snapshot);
            lastSavedAt = at;
            dirty = false;
        } catch (error) {
            console.warn('Workspace recovery could not capture the editor', error);
            reportFailure();
        }
    }

    function schedule() {
        stateGeneration += 1;
        if (!ready) return;
        dirty = true;
        clearTimeout(timer);
        timer = setTimeout(save, 650);
    }

    function restoreView(view = {}) {
        if (view.mode === 'raw' || view.mode === 'script') {
            manuscriptSetView(view.mode, { syncScroll: false });
        }
        if (typeof view.role === 'string') manuscriptViewState.role = view.role;
        if (typeof view.chapter === 'string') manuscriptViewState.chapter = view.chapter;
        if (view.mode === 'script') manuscriptRender();
        const input = el('input-text');
        const script = el('manuscript-script-view');
        if (input && Array.isArray(view.caret)) input.setSelectionRange(...view.caret);
        if (input && Number.isFinite(view.rawScroll)) input.scrollTop = view.rawScroll;
        if (script && Number.isFinite(view.scriptScroll)) script.scrollTop = view.scriptScroll;
        Array.from(document.querySelectorAll('.tab-button')).find(button => button.dataset.tab === view.tab)?.click();
        if (Number.isFinite(view.pageScroll)) window.scrollTo(0, view.pageScroll);
    }

    async function init(controlsReady) {
        // Register immediately, so a person typing during startup takes priority over an old draft.
        document.addEventListener('input', event => {
            if (event.target?.id === 'input-text' && !pendingProjectLoad) schedule();
        });
        document.addEventListener('change', event => {
            if (event.isTrusted && event.target?.closest?.('#generate-tab, #speaker-edit-modal')) schedule();
        });
        document.addEventListener('click', event => {
            if (event.isTrusted && event.target?.closest?.('.tab-button, [data-manuscript-view], #generate-tab, #speaker-edit-modal')) schedule();
        });
        document.addEventListener('select', event => {
            if (event.target?.id === 'input-text' && document.activeElement === event.target) schedule();
        });
        document.addEventListener('scroll', event => {
            if (ready && (event.target === document || ['input-text', 'manuscript-script-view'].includes(event.target?.id))) schedule();
        }, { capture: true, passive: true });
        document.addEventListener('cast:changed', () => { if (ready && !pendingProjectLoad) schedule(); });
        document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'hidden') save(); });
        window.addEventListener('pagehide', save);

        const startedAt = stateGeneration;
        try {
            const snapshot = await read();
            await controlsReady;
            if (snapshot?.version === 1 && typeof snapshot.project?.text === 'string'
                && stateGeneration === startedAt && activeProjectId == null && !el('input-text')?.value) {
                lastSavedAt = snapshot.at || 0;
                if (typeof snapshot.draftKey === 'string' && /^draft_\d+_\d+$/.test(snapshot.draftKey)) {
                    try { sessionStorage.setItem(draftKeyName, snapshot.draftKey); } catch { /* optional */ }
                }
                if (snapshot.project.text || snapshot.project.id != null) {
                    const { project } = snapshot;
                    await applyProjectState(project, { workspaceRecovery: true });
                    if (snapshot.unsaved) window.studioProjectStatus?.markCastDirty?.();
                }
                restoreView(snapshot.view);
            } else {
                await _checkAndShowPrepResume();
                if (stateGeneration !== startedAt) dirty = true;
            }
        } catch (error) {
            console.warn('Unable to restore the previous workspace', error);
            showNotification('Could not fully restore the previous workspace.', 'warning');
        } finally {
            ready = true;
            if (dirty) schedule();
        }
    }

    window.TTSStoryWorkspace = { init, changed: schedule };
})();
