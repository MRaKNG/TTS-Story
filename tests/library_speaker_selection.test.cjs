const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../static/js/library.js'), 'utf8');
test('speaker defaults use chunk assignments and distinguish mixed recordings', () => {
    const context = vm.createContext({});
    vm.runInContext(source.slice(source.indexOf('function reviewSpeakerSelections('), source.indexOf('function bindLibrarySpeakerPreview(')), context);
    const records = context.reviewSpeakerSelections([
        {speaker: 'actor', engine: 'gemini_tts', voice_assignment: {voice: 'voice_a'}, voice_label: 'Actor A'},
        {speaker: 'actor', engine: 'gemini_tts', voice_assignment: {voice: 'voice_a'}},
        {speaker: 'mixed', engine: 'breeze_tts_2', voice_assignment: {audio_prompt_path: 'actor.wav'}},
        {speaker: 'mixed', engine: 'gemini_tts', voice_assignment: {voice: 'voice_b'}},
    ], 'kokoro');
    assert.equal(records.get('actor').engines.size, 1);
    assert.equal(records.get('actor').voices.size, 1);
    assert.equal(records.get('mixed').engines.size, 2);
    assert.equal(records.get('mixed').voices.size, 2);
    assert.equal(records.get('mixed').voices.get('actor.wav').isPrompt, true);
});

test('recording speakers include every chapter while chapter review stays scoped', () => {
    const body = { dataset: {} };
    let activeChunks;
    const context = vm.createContext({
        document: {
            addEventListener() {},
            getElementById: id => id === 'chunk-review-modal-body' ? body : null,
        },
    });
    vm.runInContext(source, context);
    Object.assign(context, {
        wireChunkReviewEvents() {},
        wireChapterRebuildEvents() {},
        wireChapterReviewRebuildEvent() {},
        wireChapterToggleEvents() {},
        wireBatchRebuildEvents(_jobId, chunks) { activeChunks = chunks; },
        renderLibraryChunkRow: (_jobId, chunk) => `Chunk ${chunk.id}`,
    });
    const chapters = [{ index: 0, title: 'Chapter A' }, { index: 1, title: 'Chapter B' }];
    const chunks = [
        { id: 'a', speaker: 'Narrator', chapter_index: 0 },
        { id: 'b', speaker: 'Narrator', chapter_index: 1 },
        { id: 'c', speaker: 'Reader', chapter_index: 1 },
    ];
    const recording = { job_id: 'book', has_chapters: true, chapters, chunks };
    context.renderChunkReviewModal(recording, { speakersOnly: true });
    assert.equal(activeChunks, chunks);
    assert.match(body.innerHTML, /Narrator<\/span>[^\n]*2 chunks/);
    assert.match(body.innerHTML, /Reader<\/span>[^\n]*1 chunk/);
    assert.doesNotMatch(body.innerHTML, /chunk-review-table/);

    context.renderChunkReviewModal(context.filterChapterReviewData(recording, chapters[0]));
    assert.equal(activeChunks.length, 1);
    assert.match(body.innerHTML, /Narrator<\/span>[^\n]*1 chunk/);
    assert.doesNotMatch(body.innerHTML, /Reader/);
    assert.match(body.innerHTML, /chunk-review-table/);
});
