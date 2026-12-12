const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

test('Prep text shows the final profile stage until the profile request completes', async () => {
    const source = fs.readFileSync('static/js/main.js', 'utf8');
    const run = source.slice(source.indexOf('function _bookPrepChapters('), source.indexOf('function updateGeminiProgress('));
    const progress = [];
    let finishProfiles;
    const profiles = new Promise(resolve => { finishProfiles = resolve; });
    const input = {value: '[narrator]Chapter 1\nHello.[/narrator]'}, pause = {}, abort = {style: {}};
    const button = {textContent: 'Prep text', disabled: false};
    const context = {
        document: {getElementById: id => ({'input-text': input, 'gemini-pause-btn': pause, 'gemini-abort-btn': abort})[id] || null},
        getEnabledSectionHeadings: () => ['chapter'], activeProjectId: null, getSelectedGeminiPromptOverride: () => '',
        updateGeminiProgress: state => progress.push(state), _hidePrepResumePanel() {},
        showNotification() {}, resolveBookTitleFromSections: () => '', latestGeminiBookTitle: '',
        _clearPrepProgress: async () => {}, analyzeText: async () => true,
        fetchSpeakerProfiles: () => profiles, console,
        _geminiPrepPauseRequested: false, _geminiPrepAbortRequested: false, lastAnalyzedText: '',
    };
    loadBookPrep(run, context);
    const completion = context._runGeminiPrep(button, input.value, 'hash', {
        sections: [{title: 'Chapter 1', content: input.value}], outputs: [input.value], known_speakers: []
    });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(progress.at(-1).label, 'Preparing character profiles and voice types…');
    assert.equal(progress.at(-1).count, 'Final step');
    assert.equal(progress.at(-1).indeterminate, true);
    assert.equal(button.disabled, true);
    assert.equal(pause.disabled, true);
    finishProfiles();
    await completion;
    assert.equal(progress.at(-1).visible, false);
    assert.equal(button.disabled, false);
});


function loadBookPrep(run, context) {
    context.window = {};
    context.document.addEventListener = () => {};
    context._TAG_EXPRESSIONS = new Set(['laugh']);
    context.getSpeakerTagIssues = () => [];
    context.CustomEvent = class {};
    context.speakerProfiles ||= {};
    context.projectRoleTags ||= new Set();
    const source = fs.readFileSync('static/js/main.js', 'utf8');
    const roleContext = source.slice(source.indexOf('function castRoleTag('), source.indexOf('function getCastTransferRoles('));
    const normalize = source.slice(source.indexOf('function normalizeSpeakerLabel('), source.indexOf('function inferVoiceAgeCategory('));
    const hash = source.slice(source.indexOf('function _geminiPrepHash('), source.indexOf('async function _savePrepProgress('));
    vm.runInNewContext(fs.readFileSync('static/js/manuscript-view.js', 'utf8') + '\n' + normalize + roleContext + hash + run, context);
}

test('book Prep applies checked cached chapters, retries damaged text, and keeps edits to other chapters', async () => {
    const source = fs.readFileSync('static/js/main.js', 'utf8');
    const run = source.slice(source.indexOf('function _bookPrepChapters('), source.indexOf('function updateGeminiProgress('));
    const parts = ['Chapter 1\nHello.', 'Chapter 2\nTwo words.', 'Chapter 3\nOriginal text.'];
    const prepared = (index, prose) => `[direction]Ровно.[/direction][narrator]Chapter ${index}\n${prose}[/narrator]`;
    const original = parts.join('\n\n');
    const input = {
        value: original,
        setRangeText(value, start, end) { this.value = this.value.slice(0, start) + value + this.value.slice(end); },
        dispatchEvent() {},
    };
    const button = {textContent: 'Prep text', disabled: false};
    const requests = [], notices = [], labels = [];
    const context = {
        document: {getElementById: id => ({'input-text': input, 'gemini-process-btn': button})[id] || null},
        activeProjectId: 'project', getEnabledSectionHeadings: () => ['chapter'],
        projectRoleTags: new Set(['guide-female']),
        speakerProfiles: {
            guidefemale: {name: 'guide-female', description: 'Проводница Анна, известная как Проводник.'},
            obsolete: {name: 'old-role', description: 'A discarded role'}
        },
        getSelectedGeminiPromptOverride: () => 'Preset', _hidePrepResumePanel() {},
        updateGeminiProgress: update => labels.push(update.label), showNotification: message => notices.push(message),
        resolveBookTitleFromSections: () => '', latestGeminiBookTitle: '', lastAnalyzedText: '',
        _savePrepProgress: async () => true, _clearPrepProgress: async () => {}, analyzeText: async () => false,
        _geminiPrepPauseRequested: false, _geminiPrepAbortRequested: false,
        console: {error: error => { throw error; }},
        fetch: async (_url, options) => {
            const body = JSON.parse(options.body);
            requests.push(body);
            assert.ok(input.value.includes(prepared(1, 'Hello.')));
            if (body.content === parts[1]) {
                assert.ok(input.value.includes(parts[1]));
                const result_text = requests.length === 1 ? prepared(2, 'Two.') : prepared(2, 'Two words.');
                return {json: async () => ({success: true, result_text})};
            }
            assert.ok(input.value.includes(prepared(2, 'Two words.')));
            input.value = input.value.replace('Original text.', 'My edit stays.');
            return {json: async () => ({success: true, result_text: prepared(3, 'Original text.')})};
        },
    };
    loadBookPrep(run, context);
    await context._runGeminiPrep(button, original, 'book_test', {
        sections: parts.map((content, index) => ({title: `Chapter ${index + 1}`, content})),
        outputs: [prepared(1, 'Hello.'), prepared(2, 'Two.')], known_speakers: ['old-role'],
    });
    assert.deepEqual(requests.map(request => request.content), [parts[1], parts[1], parts[2]]);
    assert.ok(requests.every(request => request.known_speakers.includes('guide-female')));
    assert.ok(requests.every(request => request.known_speakers.includes('narrator') && !request.known_speakers.includes('old-role')));
    assert.equal(requests[0].speaker_descriptions['guide-female'], 'Проводница Анна, известная как Проводник.');
    assert.equal(requests[0].chapter_context, undefined);
    assert.match(requests[1].prompt_override, /previous attempt was rejected/);
    assert.ok(labels.some(label => label?.includes('Preparing Chapter 2')));
    assert.ok(notices.some(message => message.includes('Chapter 3 changed during Prep')));
    assert.ok(input.value.includes('My edit stays.'));
    assert.ok(!input.value.includes(prepared(3, 'Original text.')));
    const breaks = 'Before.\n\n***\n\n* * *\n\nAfter.';
    const missingPause = '[narrator]Before.\n\n***\n\nAfter.[/narrator]';
    const normalizedPauses = '[narrator]Before.[/narrator]\n[narrator]***[/narrator]\n[narrator]******[/narrator]\n[narrator]After.[/narrator]';
    assert.match(context._bookPrepIssue(missingPause, breaks, ['chapter'], 'decorative line'), /omitted source/);
    assert.equal(context._bookPrepIssue(normalizedPauses, breaks, ['chapter'], 'decorative line'), '');
});

test('Prep reports the first changed punctuation and jumps to its current manuscript offset', () => {
    const source = fs.readFileSync('static/js/main.js', 'utf8');
    const run = source.slice(source.indexOf('function _bookPrepChapters('), source.indexOf('function updateGeminiProgress('));
    const content = 'Глава 2\nСначала всё тихо.\n\n«Привет!»';
    const input = {value: `[a]Глава 1\nПредыдущий текст.[/a]\n\n${content}`};
    const range = [];
    const context = {document: {getElementById: () => input}, activeProjectId: 'book',
        getEnabledSectionHeadings: () => ['chapter'], showNotification() {}};
    loadBookPrep(run, context);
    context.manuscriptRevealRange = (...args) => range.push(args);
    const output = '[direction]Ровно.[/direction][narrator]' + content.replace('!', '?') + '[/narrator]';
    const issue = context._bookPrepIssue(output, content, ['chapter'], '', true);
    assert.match(issue.message, /source line 4/);
    assert.match(issue.sourceText, /⟦!⟧/);
    assert.match(issue.responseText, /⟦\?⟧/);
    context._prepFailureDetails({...issue, title: 'Глава 2', chapterIndex: 1}, {content}, 'book').reveal();
    assert.deepEqual(range, [[input.value.indexOf('!'), input.value.indexOf('!') + 1]]);
});

test('Resume rebuilds an edited chapter while keeping validated output for other chapters', async () => {
    const source = fs.readFileSync('static/js/main.js', 'utf8');
    const run = source.slice(source.indexOf('function _bookPrepChapters('), source.indexOf('function updateGeminiProgress('));
    const saved = ['Chapter 1\nHello.', 'Chapter 2\nBefore.', 'Chapter 3\nLater.'];
    const manuallyEdited = '[reader]Chapter 1\nHello.[/reader]';
    const text = manuallyEdited + '\n\nChapter 2\nAfter.\n\n' + saved[2];
    const input = {value: text, setRangeText(value, start, end) {
        this.value = this.value.slice(0, start) + value + this.value.slice(end);
    }, dispatchEvent() {}};
    const sections = saved.map((content, chapter_index) => ({title: `Chapter ${chapter_index + 1}`, chapter_index, content}));
    const outputs = ['[narrator]Chapter 1\nHello.[/narrator]', null, null];
    const submitted = [], checked = [];
    const context = {
        document: {getElementById: id => id === 'input-text' ? input : null},
        activeProjectId: 'book', getEnabledSectionHeadings: () => ['chapter'],
        getSelectedGeminiPromptOverride: () => '', _hidePrepResumePanel() {}, updateGeminiProgress() {},
        showNotification() {}, resolveBookTitleFromSections: () => '', latestGeminiBookTitle: '', lastAnalyzedText: '',
        _savePrepProgress: async () => true, _clearPrepProgress: async () => {}, analyzeText: async () => false,
        _geminiPrepPauseRequested: false, _geminiPrepAbortRequested: false,
        console: {error: (_label, error) => { throw error; }},
        fetch: async (url, options) => {
            const body = JSON.parse(options.body);
            if (url.endsWith('/sections')) {
                checked.push(...body.selected_chapters);
                return {json: async () => ({success: true,
                    sections: body.selected_chapters.map(chapter => ({...chapter, chapter_index: 0}))})};
            }
            submitted.push(body.content);
            return {json: async () => ({success: true, result_text: `[narrator]${body.content}[/narrator]`})};
        },
    };
    loadBookPrep(run, context);
    await context._runGeminiPrep(null, text, 'book_test', {sections, outputs});
    assert.deepEqual(checked, [{title: 'Chapter 2', content: 'Chapter 2\nAfter.'}]);
    assert.deepEqual(submitted, ['Chapter 2\nAfter.', saved[2]]);
    assert.ok(input.value.startsWith(manuallyEdited));
    assert.ok(input.value.includes('[narrator]Chapter 2\nAfter.[/narrator]'));
});
