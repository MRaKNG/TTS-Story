const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const manuscriptSource = fs.readFileSync('static/js/manuscript-view.js', 'utf8');
const mainSource = fs.readFileSync('static/js/main.js', 'utf8');
const prepSource = mainSource.slice(mainSource.indexOf('function _geminiPrepHash('), mainSource.indexOf('async function _savePrepProgress('))
    + '\n' + mainSource.slice(mainSource.indexOf('function _bookPrepChapters('),
    mainSource.indexOf('function updateGeminiProgress('));

function manuscriptContext(overrides = {}) {
    const context = vm.createContext({ window: {}, document: { addEventListener() {} }, ...overrides });
    vm.runInContext(manuscriptSource, context);
    return context;
}

test('batch role replacement preserves directions and uses original offsets for distinct speaker blocks', () => {
    const view = manuscriptContext();
    const text = '[direction]Quiet[/direction][a]First.\n\nSecond.[/a]\n[b]Keep.[/b]\n[a]Last.[/a]';
    const [first, , last] = view.manuscriptParseSegments(text).segments;
    assert.equal(view.manuscriptReplaceRoles(text, [last, first, first], 'longer_role'),
        '[direction]Quiet[/direction][longer_role]First.\n\nSecond.[/longer_role]\n[b]Keep.[/b]\n[longer_role]Last.[/longer_role]');
});

test('nonadjacent Russian chapters can be replaced when a directed speaker block spans chapter boundaries', () => {
    const view = manuscriptContext();
    const text = 'Предисловие\n\n[direction]Тихо[/direction][narrator]Глава 1\nУтро.\n\nГлава 2\nДень.\n\nГлава 3\nВечер.[/narrator]';
    const chapters = view.manuscriptPrepChapters(view.manuscriptGetScript(text));
    assert.equal(chapters.length, 3);
    assert.equal(chapters[1].content, '[direction]Тихо[/direction][narrator]Глава 2\nДень.[/narrator]');
    const result = view.manuscriptApplyPreparedChapters(text, [chapters[0], chapters[2]],
        [{ chapter_index: 0 }, { chapter_index: 0 }, { chapter_index: 1 }],
        ['[reader]Глава 1[/reader]', '[reader]Утро.[/reader]', '[reader]Глава 3\nВечер.[/reader]']);
    assert.ok(result.startsWith('Предисловие\n\n'));
    assert.ok(result.includes('[direction]Тихо[/direction][narrator]Глава 2\nДень.\n\n[/narrator]'));
    assert.equal(view.manuscriptChapterWords(result), view.manuscriptChapterWords(text));
    assert.equal(view.manuscriptGetScript(result).chapters.length, 4);
});

test('selected prep uses the preset and existing cast, and applies the batch only after validation', async () => {
    const original = 'Chapter 1\nFirst.\n\nChapter 2\nSecond.\n\n[alex]Chapter 3\nThird.[/alex]';
    const input = { value: original, dispatchEvent() {} };
    const fullButton = { disabled: false };
    const chapterButton = { disabled: false, textContent: 'Prep chapters…' };
    const requests = [];
    const resumePanels = [];
    let cached = null;
    let response = '[narrator]Chapter 2[/narrator]';
    const view = manuscriptContext({
        document: {
            addEventListener() {},
            getElementById: id => ({ 'input-text': input, 'gemini-process-btn': fullButton,
                'gemini-prep-chapters-btn': chapterButton })[id]
        },
        activeProjectId: 'book', Event, console: { error() {} },
        updateGeminiProgress() {}, _hidePrepResumePanel() {}, showNotification() {},
        _showSavedPrep: (...args) => resumePanels.push(args),
        getEnabledSectionHeadings: () => ['chapter'], getSpeakerTagIssues: () => [], _TAG_EXPRESSIONS: new Set(),
        _savePrepProgress: async (_key, sections, outputs, known) => {
            cached = { sections, outputs: [...outputs], known_speakers: [...known] };
        },
        _loadPrepProgress: async () => cached, _clearPrepProgress: async () => { cached = null; },
        fetch: async (url, options) => {
            const body = JSON.parse(options.body);
            requests.push({ url, body });
            assert.equal(input.value, original);
            assert.equal(fullButton.disabled, true);
            if (url.endsWith('/sections')) {
                return { json: async () => ({ success: true, sections: body.selected_chapters.map(
                    ({ content }, chapter_index) => ({ content, chapter_index })) }) };
            }
            return { json: async () => ({ success: true, speakers: ['narrator'],
                result_text: body.content.startsWith('Chapter 1') ? '[narrator]Chapter 1\nFirst.[/narrator]' : response }) };
        }
    });
    vm.runInContext('let _geminiPrepPauseRequested = false, _geminiPrepAbortRequested = false;', view);
    vm.runInContext(prepSource, view);
    const chapters = view.manuscriptPrepChapters(view.manuscriptGetScript(original)).slice(0, 2);
    const selection = { chapters, projectId: 'book', roles: ['alex'], promptOverride: 'Selected preset',
        bookTitle: 'The book', speakerDescriptions: { alex: 'The protagonist' } };

    await view._runGeminiPrep(chapterButton, original, 'chapters_test', null, selection);
    assert.equal(input.value, original);
    assert.equal(resumePanels.length, 1);
    assert.match(resumePanels[0][5].message, /Chapter 2.*source line 2/);
    assert.equal(cached.outputs.length, 1);
    assert.deepEqual(requests[1].body.known_speakers, ['alex']);
    assert.equal(requests[1].body.prompt_override, 'Selected preset');
    assert.equal(requests[1].body.chapter_context.speaker_descriptions.alex, 'The protagonist');

    response = '[narrator]Chapter 2\nSecond.[/narrator]';
    await view._runGeminiPrep(chapterButton, original, 'chapters_test', cached, selection);
    assert.equal(requests.length, 4);
    assert.deepEqual(requests[3].body.known_speakers, ['alex', 'narrator']);
    assert.equal(input.value, '[narrator]Chapter 1\nFirst.[/narrator]\n\n[narrator]Chapter 2\nSecond.[/narrator]\n\n[alex]Chapter 3\nThird.[/alex]');
    assert.equal(fullButton.disabled, false);
    assert.equal(cached, null);
});
