/* manuscript-view.js — Generate screen manuscript (Script / Raw tags) view.
   Owned by the generate screen agent of the "Estudio" redesign. Classic script, loaded last; no top-level DOM access.

   The textarea #input-text stays the single source of truth:
   - "Raw tags" is the textarea itself.
   - "Script" groups passages by heading and edits speaker tags in the textarea.
     Passages are parsed like src/text_processor.py
     (speaker blocks with an optional [direction] prefix) and app.py's section
     heading detector, so what you read is what gets narrated.
   This file also wires the rest of the manuscript chrome: the view toggle, the
   Insert tag menu, the tag status chip, the header save status, and the aside's
   sticky footer (pending-ready notice, queue line, View queue). */

const MANUSCRIPT_VIEW_STORAGE_KEY = 'tts-story:manuscript-view';
const MANUSCRIPT_RESERVED_TAGS = ['emotion', 'direction'];
const MANUSCRIPT_DEFAULT_HEADINGS = ['book', 'chapter', 'section', 'letter', 'part', 'prologue', 'epilogue'];

const manuscriptViewState = {
    initialized: false,
    view: 'raw',
    renderedKey: null,
    renderedFilterKey: null,
    renderTimer: null,
    parseCacheText: null,
    parseCacheResult: null,
    script: null,
    chapter: '',
    role: '',
    selecting: false,
    selectedSegments: new Map(),
    context: null,
    lastTextEmpty: true,
    savedAt: null,
    savedText: null,
    dirty: false,
    uploadTimer: null,
    castEventSeen: false,
    castDirty: false,
    castSpeakers: []
};

/* --------------------------------------------------------------------------
   Parsing (pure functions; no DOM)
   -------------------------------------------------------------------------- */

/** Mirrors app.py _build_section_heading_pattern for one line of text. */
function manuscriptHeadingPattern(headings) {
    const aliases = {
        chapter: String.raw`глава(?=[ \t]*(?:[:№]|\d)|[ \t]+(?:[IVXLCDM]+\b|(?:первая|вторая|третья|четв[её]ртая|пятая|шестая|седьмая|восьмая|девятая|десятая)(?!\p{L})))`,
        part: String.raw`часть(?=[ \t]*(?:[:№]|\d)|[ \t]+[IVXLCDM]+\b)`,
        prologue: String.raw`пролог(?!\p{L})`,
        epilogue: String.raw`эпилог(?!\p{L})`,
    };
    const keywords = [];
    (Array.isArray(headings) ? headings : []).forEach(heading => {
        const word = String(heading || '').trim().toLowerCase();
        if (word && !keywords.includes(word)) keywords.push(word);
    });
    const parts = keywords.map(word => {
        const escaped = word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&').replace(/ /g, '\\s+');
        const last = word[word.length - 1];
        if (/[a-z]/i.test(last)) {
            const keyword = `${escaped}(?!\\p{L})`;
            return Object.hasOwn(aliases, word) ? `(?:${keyword}|${aliases[word]})` : keyword;
        }
        if (/[0-9_]/.test(last)) return `${escaped}\\b`;
        return escaped;
    }).filter(Boolean);
    if (!parts.length) return null;
    return new RegExp(`^[ \\t]*(?:\\[[^\\]\\r\\n]+\\]\\s*)*(?:#{1,6}[ \\t]+)?((?:${parts.join('|')})[^\\n\\r]*)$`, 'iu');
}

/**
 * Finds speaker blocks exactly like TextProcessor.parse_speaker_segments:
 * optional [direction]…[/direction] (or legacy [emotion]) prefix, then
 * [name]…[/name] with a case-sensitive closer. Linear-ish (binary search per
 * opener) so unclosed cues in long books cannot trigger regex backtracking.
 */
function manuscriptParseSegments(text) {
    const source = String(text || '');
    const tags = [];
    const tagRe = /\[(\/?)([a-zA-Z0-9_\-]+)\]/g;
    let match;
    while ((match = tagRe.exec(source)) !== null) {
        tags.push({ pos: match.index, end: match.index + match[0].length, name: match[2], closing: match[1] === '/' });
    }
    const closers = new Map();
    tags.forEach((tag, index) => {
        if (!tag.closing) return;
        if (!closers.has(tag.name)) closers.set(tag.name, []);
        closers.get(tag.name).push(index);
    });
    const firstCloserAfter = (name, pos) => {
        const list = closers.get(name);
        if (!list || !list.length) return -1;
        let lo = 0;
        let hi = list.length;
        while (lo < hi) {
            const mid = (lo + hi) >> 1;
            if (tags[list[mid]].pos < pos) lo = mid + 1; else hi = mid;
        }
        return lo < list.length ? list[lo] : -1;
    };
    const controlCloserAfter = pos => {
        const a = firstCloserAfter('emotion', pos);
        const b = firstCloserAfter('direction', pos);
        if (a < 0) return b;
        if (b < 0) return a;
        return tags[a].pos < tags[b].pos ? a : b;
    };

    const segments = [];
    let cursor = 0;
    for (let i = 0; i < tags.length; i += 1) {
        const tag = tags[i];
        if (tag.closing || tag.pos < cursor) continue;
        let opener = tag;
        let closeIndex = -1;
        let direction = null;
        if (tag.name === 'emotion' || tag.name === 'direction') {
            const controlClose = controlCloserAfter(tag.end);
            if (controlClose >= 0) {
                let next = tags[controlClose].end;
                while (next < source.length && /\s/.test(source[next])) next += 1;
                const candidate = tags[controlClose + 1];
                if (candidate && !candidate.closing && candidate.pos === next) {
                    const speakerClose = firstCloserAfter(candidate.name, candidate.end);
                    if (speakerClose >= 0) {
                        opener = candidate;
                        closeIndex = speakerClose;
                        direction = source.slice(tag.end, tags[controlClose].pos);
                    }
                }
            }
        }
        if (closeIndex < 0) {
            opener = tag;
            direction = null;
            closeIndex = firstCloserAfter(tag.name, tag.end);
        }
        if (closeIndex < 0) continue;
        const close = tags[closeIndex];
        const speaker = opener.name.trim().toLowerCase();
        const content = source.slice(opener.end, close.pos);
        segments.push({
            start: tag.pos,
            speakerStart: opener.pos,
            end: close.end,
            contentStart: opener.end,
            contentEnd: close.pos,
            speaker,
            direction: direction !== null ? direction.trim() : '',
            narrated: Boolean(content.trim()) && !MANUSCRIPT_RESERVED_TAGS.includes(speaker)
        });
        cursor = close.end;
    }
    return { segments, hasSpeakerTags: segments.some(segment => segment.narrated) };
}

function manuscriptParseCached(text) {
    if (manuscriptViewState.parseCacheText !== text) {
        manuscriptViewState.parseCacheText = text;
        manuscriptViewState.parseCacheResult = manuscriptParseSegments(text);
    }
    return manuscriptViewState.parseCacheResult;
}

function manuscriptCleanHeading(value) {
    return String(value || '')
        .replace(/\[[^\]]+\]/g, '')
        .replace(/^\s*#{1,6}\s+/, '')
        .replace(/\s*\*{3}(?:\*{3})*\s*$/, '')
        .replace(/\s+/g, ' ')
        .trim();
}

/** "Chapter 1: The Hidden Path" → kicker "Chapter 1", title "The Hidden Path". */
function manuscriptSplitHeading(heading) {
    const clean = manuscriptCleanHeading(heading);
    const split = clean.match(/^(.{1,40}?)\s*(?::|\s[-–—]\s|\.\s)\s*(.+)$/);
    if (split) return { kicker: split[1], title: split[2] };
    return { kicker: '', title: clean };
}

/**
 * Splits a slice of the manuscript into headings and paragraphs (blank lines end
 * a paragraph). Offsets are absolute positions in the textarea value.
 */
function manuscriptSplitParagraphs(text, base, headingRe) {
    const items = [];
    let para = null;
    const flush = () => {
        if (para) items.push(para);
        para = null;
    };
    let lineStart = 0;
    while (lineStart <= text.length) {
        let lineEnd = text.indexOf('\n', lineStart);
        if (lineEnd < 0) lineEnd = text.length;
        const line = text.slice(lineStart, lineEnd).replace(/\r$/, '');
        if (!line.trim()) {
            flush();
        } else if (headingRe && headingRe.test(line)) {
            flush();
            items.push({ kind: 'heading', text: line, start: base + lineStart, end: base + lineEnd });
        } else if (para) {
            para.text += `\n${line}`;
            para.end = base + lineEnd;
        } else {
            const lead = line.length - line.trimStart().length;
            para = { kind: 'para', text: line, start: base + lineStart + lead, end: base + lineEnd };
        }
        if (lineEnd >= text.length) break;
        lineStart = lineEnd + 1;
    }
    flush();
    return items;
}

/** Turns the textarea value into render blocks (headings, speaker paragraphs, pauses, unvoiced text). */
function manuscriptBuildBlocks(text, parsed, headingRe) {
    const blocks = [];
    const hasTags = parsed.hasSpeakerTags;
    let untaggedRunLabelled = false;
    const isPauseOnly = value => /^\s*(?:\*{3}(?:\*{3})*\s*)+$/.test(value);
    const pushGap = (start, end) => {
        if (end <= start) return;
        const slice = text.slice(start, end);
        if (!slice.trim()) return;
        manuscriptSplitParagraphs(slice, start, headingRe).forEach(item => {
            if (item.kind === 'heading') {
                blocks.push({ type: 'heading', start: item.start, end: item.end, heading: item.text });
                untaggedRunLabelled = false;
            } else if (isPauseOnly(item.text)) {
                blocks.push({ type: 'pause', start: item.start, end: item.end, marker: item.text.trim() });
            } else if (hasTags) {
                blocks.push({ type: 'unvoiced', start: item.start, end: item.end, text: item.text });
            } else {
                blocks.push({ type: 'para', start: item.start, end: item.end, text: item.text, speaker: 'Speaker 1', label: !untaggedRunLabelled });
                untaggedRunLabelled = true;
            }
        });
    };
    let cursor = 0;
    parsed.segments.forEach(segment => {
        pushGap(cursor, segment.start);
        cursor = segment.end;
        if (!segment.narrated) {
            const raw = text.slice(segment.start, segment.end);
            if (raw.trim()) blocks.push({ type: 'unvoiced', start: segment.start, end: segment.end, text: raw });
            return;
        }
        const content = text.slice(segment.contentStart, segment.contentEnd);
        let labelled = false;
        manuscriptSplitParagraphs(content, segment.contentStart, headingRe).forEach(item => {
            if (item.kind === 'heading') {
                blocks.push({ type: 'heading', start: item.start, end: item.end, heading: item.text, headingSegment: segment });
                return;
            }
            if (isPauseOnly(item.text)) {
                blocks.push({ type: 'pause', start: item.start, end: item.end, marker: item.text.trim() });
                return;
            }
            blocks.push({
                type: 'para',
                start: item.start,
                end: item.end,
                text: item.text,
                speaker: segment.speaker,
                segment,
                direction: labelled ? '' : segment.direction,
                label: !labelled
            });
            labelled = true;
        });
    });
    pushGap(cursor, text.length);
    return blocks;
}

function manuscriptBuildChapters(blocks) {
    const chapters = [];
    let chapter;
    for (const block of blocks) {
        if (!chapter || block.type === 'heading') {
            chapter = { title: block.heading ? manuscriptCleanHeading(block.heading) : '', blocks: [], replies: [] };
            chapters.push(chapter);
        }
        if (block.segment) chapter.replies.push(chapter.blocks.length);
        chapter.blocks.push(block);
    }
    if (chapters.length > 1 && !chapters[0].title) chapters[0].title = 'Before the first heading';
    return chapters;
}

function manuscriptReplaceRoles(text, segments, role) {
    const parts = [];
    let cursor = 0;
    for (const segment of [...new Set(segments)].sort((a, b) => a.speakerStart - b.speakerStart)) {
        if (segment.speaker === role) continue;
        const content = text.slice(segment.contentStart, segment.contentEnd);
        // A closing tag in the passage would shorten the reassigned speaker block.
        if (content.includes(`[/${role}]`)) return null;
        parts.push(text.slice(cursor, segment.speakerStart), `[${role}]`, content, `[/${role}]`);
        cursor = segment.end;
    }
    return parts.join('') + text.slice(cursor);
}

function manuscriptPrepChapters(script, includeFront = false) {
    const { text } = script;
    const boundaries = script.chapters.filter(chapter => chapter.blocks[0].type === 'heading').map(chapter => {
        const heading = chapter.blocks[0];
        const segment = heading.headingSegment;
        if (!segment) return { position: heading.start, opening: '', closing: '', title: chapter.title };
        if (!text.slice(segment.contentStart, heading.start).trim()) {
            return { position: segment.start, opening: '', closing: '', title: chapter.title };
        }
        // A narrator tag can span more than one chapter. At a cut inside it,
        // use the original opening, closing and direction on the retained side.
        return {
            position: heading.start,
            opening: text.slice(segment.start, segment.contentStart),
            closing: text.slice(segment.contentEnd, segment.end),
            title: chapter.title
        };
    });
    if (includeFront && text.slice(0, boundaries[0]?.position ?? text.length).trim()) {
        boundaries.unshift({position: 0, opening: '', closing: '', title: boundaries.length ? 'Title' : 'Full Story'});
    }
    return boundaries.map((start, index) => {
        const end = boundaries[index + 1] || { position: text.length, opening: '', closing: '' };
        return {
            title: start.title,
            start,
            end,
            content: start.opening + text.slice(start.position, end.position).trim() + end.closing
        };
    });
}

function manuscriptApplyPreparedChapters(text, chapters, sections, outputs) {
    const byChapter = chapters.map(() => []);
    sections.forEach((section, index) => byChapter[section.chapter_index].push(outputs[index]));
    const parts = [];
    let previousEnd = { position: 0, opening: '' };
    chapters.forEach(({ start, end }, index) => {
        if (start.position !== previousEnd.position) {
            parts.push(previousEnd.opening, text.slice(previousEnd.position, start.position), start.closing, '\n\n');
        } else if (index > 0) {
            parts.push('\n\n');
        }
        parts.push(byChapter[index].join('\n\n').trim());
        previousEnd = end;
    });
    if (previousEnd.position < text.length) {
        parts.push('\n\n', previousEnd.opening, text.slice(previousEnd.position));
    }
    return parts.join('');
}

function manuscriptChapterWords(text) {
    const prose = text.replace(/\[(direction|emotion)\][\s\S]*?\[\/\1\]/gi, ' ')
        .replace(/\[\/?[a-z0-9_-]+\]/gi, ' ');
    return (prose.normalize('NFKC').toLowerCase().match(/[\p{L}\p{M}\p{N}]+/gu) || []).join(' ');
}

function manuscriptPauseSeconds(marker) {
    const groups = Math.floor(String(marker || '').replace(/\s+/g, '').length / 3);
    const seconds = Math.floor(groups / 2) * 0.5 + (groups % 2) * 0.25;
    return `${seconds % 1 === 0 ? seconds.toFixed(0) : String(seconds)} s`;
}

/* --------------------------------------------------------------------------
   Rendering
   -------------------------------------------------------------------------- */

function manuscriptGetTextarea() {
    return document.getElementById('input-text');
}

function manuscriptSpeakerOrder(parsed) {
    const stats = typeof currentStats !== 'undefined' ? currentStats : null;
    if (stats && Array.isArray(stats.speakers) && stats.speakers.length) return stats.speakers.slice();
    const order = [];
    parsed.segments.forEach(segment => {
        if (segment.narrated && !order.includes(segment.speaker)) order.push(segment.speaker);
    });
    return order.length ? order : ['Speaker 1'];
}

function manuscriptSpeakerColor(name, order) {
    if (typeof window.studioSpeakerColor === 'function') return window.studioSpeakerColor(name, order);
    return '#c4b8a5';
}

/** Appends prose with inline cues ([sigh]) and pause markers (***) as mono chips. */
function manuscriptAppendProse(target, value) {
    const text = String(value || '').replace(/\s+/g, ' ').trim();
    const tokenRe = /\[\/?[^\[\]\n]{1,60}\]|\*{3,}/g;
    let last = 0;
    let match;
    while ((match = tokenRe.exec(text)) !== null) {
        const token = match[0];
        if (token[0] === '*' && token.length % 3 !== 0) continue;
        if (match.index > last) target.appendChild(document.createTextNode(text.slice(last, match.index)));
        const chip = document.createElement('span');
        chip.className = token[0] === '*' ? 'mv-cue mv-cue-pause' : 'mv-cue';
        chip.textContent = token;
        if (token[0] === '*') chip.title = `${manuscriptPauseSeconds(token)} pause`;
        target.appendChild(chip);
        last = match.index + token.length;
    }
    if (last < text.length) target.appendChild(document.createTextNode(text.slice(last)));
}

function manuscriptBlockElement(block, order, { context = false } = {}) {
    const row = document.createElement('div');
    row.className = 'mv-row';
    row.dataset.start = String(block.start);
    row.dataset.end = String(block.end);

    if (block.type === 'heading') {
        row.classList.add('mv-heading');
        const gutter = document.createElement('span');
        gutter.className = 'mv-gutter';
        const body = document.createElement('h2');
        body.className = 'mv-heading-text';
        const { kicker, title } = manuscriptSplitHeading(block.heading);
        if (kicker) {
            const kickerEl = document.createElement('span');
            kickerEl.className = 'mv-heading-kicker';
            kickerEl.textContent = kicker;
            body.appendChild(kickerEl);
        }
        const titleEl = document.createElement('span');
        titleEl.className = 'mv-heading-title';
        if (title.length > 60) titleEl.classList.add('is-long');
        titleEl.textContent = title || kicker;
        body.appendChild(titleEl);
        row.append(gutter, body);
        if (!context) row.title = 'Section heading · click to edit in Raw tags';
        return row;
    }

    if (block.type === 'pause') {
        row.classList.add('mv-pause');
        const gutter = document.createElement('span');
        gutter.className = 'mv-gutter';
        const body = document.createElement('div');
        body.className = 'mv-body';
        const chip = document.createElement('span');
        chip.className = 'mv-cue mv-cue-pause';
        chip.textContent = block.marker;
        const note = document.createElement('span');
        note.className = 'mv-pause-note';
        note.textContent = `${manuscriptPauseSeconds(block.marker)} pause`;
        body.append(chip, note);
        row.append(gutter, body);
        return row;
    }

    const body = document.createElement('div');
    body.className = 'mv-body';
    if (block.type === 'unvoiced') {
        row.classList.add('mv-para', 'is-unvoiced');
        row.title = 'Text outside speaker tags is skipped when the manuscript uses speaker tags.';
        const note = document.createElement('span');
        note.className = 'mv-gutter mv-gutter-note';
        note.textContent = 'Not narrated';
        const prose = document.createElement('p');
        prose.className = 'mv-prose';
        manuscriptAppendProse(prose, block.text);
        body.appendChild(prose);
        row.append(note, body);
        return row;
    }

    row.classList.add('mv-para');
    row.style.setProperty('--mv-spk', manuscriptSpeakerColor(block.speaker, order));
    let gutter;
    if (block.label) {
        gutter = document.createElement(context ? 'span' : 'button');
        gutter.className = 'mv-gutter';
        gutter.textContent = block.speaker;
        if (!context) {
            gutter.type = 'button';
            gutter.classList.add('mv-speaker');
            gutter.dataset.speaker = block.speaker;
            gutter.title = `${block.speaker} · open in Cast`;
        }
    } else {
        row.classList.add('is-continued');
        gutter = document.createElement('span');
        gutter.className = 'mv-gutter';
    }
    const passage = block.segment ? document.createElement('button') : body;
    if (block.segment) {
        passage.type = 'button';
        passage.className = 'mv-reply';
        if (!context) passage.title = 'Open chapter context and change role';
        body.appendChild(passage);
    }
    if (block.direction) {
        const direction = document.createElement('span');
        direction.className = 'mv-direction';
        direction.textContent = block.direction.replace(/\s+/g, ' ');
        passage.appendChild(direction);
    }
    const prose = document.createElement(block.segment ? 'span' : 'p');
    prose.className = 'mv-prose';
    manuscriptAppendProse(prose, block.text);
    passage.appendChild(prose);
    row.append(gutter, body);
    return row;
}

function manuscriptSetOptions(select, options, value) {
    if (options.length !== select.options.length || options.some(([key, label], index) => {
        const option = select.options[index];
        return option.value !== key || option.text !== label;
    })) {
        select.replaceChildren(...options.map(([key, label]) => new Option(label, key)));
    }
    select.value = value;
}

function manuscriptGetScript(text) {
    const headings = typeof getEnabledSectionHeadings === 'function'
        ? getEnabledSectionHeadings()
        : MANUSCRIPT_DEFAULT_HEADINGS;
    const headingKey = JSON.stringify(headings);
    const previous = manuscriptViewState.script;
    if (previous?.text === text && previous.headingKey === headingKey) return previous;

    const parsed = manuscriptParseCached(text);
    const roles = [...new Set(parsed.segments.filter(segment => segment.narrated).map(segment => segment.speaker))];
    const chapters = manuscriptBuildChapters(manuscriptBuildBlocks(text, parsed, manuscriptHeadingPattern(headings)));
    const script = { text, headingKey, roles, chapters, parsed };
    manuscriptViewState.script = script;
    return script;
}

function manuscriptKnownRoles(script) {
    const copied = typeof projectRoleTags !== 'undefined' ? projectRoleTags : [];
    return [...new Set([...script.roles, ...copied])];
}

function manuscriptUpdateRoleSelection(script) {
    const state = manuscriptViewState;
    const roles = manuscriptKnownRoles(script);
    const toggle = document.getElementById('manuscript-select-passages');
    toggle.hidden = !script.roles.length || roles.length < 2;
    if (toggle.hidden) {
        state.selecting = false;
        state.selectedSegments.clear();
    }
    toggle.setAttribute('aria-pressed', String(state.selecting));
    toggle.textContent = state.selecting ? 'Done selecting' : 'Select passages';
    document.getElementById('manuscript-bulk-role-form').hidden = !state.selecting;
    const count = state.selectedSegments.size;
    document.getElementById('manuscript-selection-count').textContent = `${count} selected`;
    document.getElementById('manuscript-clear-selection').disabled = count === 0;
    const role = document.getElementById('manuscript-bulk-role');
    manuscriptSetOptions(role, [['', 'Choose role'], ...roles.map(name => [name, name])], role.value);
    if (role.selectedIndex < 0) role.value = '';
    document.getElementById('manuscript-bulk-apply').disabled = !role.value ||
        ![...state.selectedSegments.values()].some(segment => segment.speaker !== role.value);
}

function manuscriptSyncRows(container, column, nextRows) {
    const { rows, first, visible } = manuscriptVisibleRows(container);
    const retained = new Set(nextRows);
    const previousAnchor = visible.find(row => retained.has(row)) || visible[0];
    const anchor = retained.has(previousAnchor) ? previousAnchor : previousAnchor && nextRows.find(row =>
        row.dataset.chapter === previousAnchor.dataset.chapter && row.dataset.block === previousAnchor.dataset.block
    );
    const viewportTop = container.getBoundingClientRect().top;
    const anchorTop = anchor ? previousAnchor.getBoundingClientRect().top : viewportTop;
    const chapter = visible[0]?.dataset.chapter;
    const fallback = !anchor && (
        nextRows.find(row => row.dataset.chapter === chapter && row.classList.contains('mv-heading'))
        || Array.from(rows).slice(first).find(row => retained.has(row))
        || nextRows.at(-1)
    );

    // Keep surviving rows connected so content-visibility retains their measured heights.
    for (const row of Array.from(column.children)) {
        if (!retained.has(row)) row.remove();
    }
    let child = column.firstElementChild;
    for (const row of nextRows) {
        if (row === child) child = child.nextElementSibling;
        else column.insertBefore(row, child);
    }
    const target = anchor || fallback;
    if (target) container.scrollTop += target.getBoundingClientRect().top - anchorTop;
}

function manuscriptRender({ force = false, keepRolePosition = false } = {}) {
    const container = document.getElementById('manuscript-script-view');
    const textarea = manuscriptGetTextarea();
    if (!container || !textarea) return;
    const previous = manuscriptViewState.renderedScript;
    const script = manuscriptGetScript(textarea.value);
    if (script !== previous) manuscriptViewState.selectedSegments.clear();
    manuscriptUpdateRoleSelection(script);
    const { chapters, roles } = script;
    const role = manuscriptViewState.role;
    if ((!role && manuscriptViewState.chapter === '') || Number(manuscriptViewState.chapter) >= chapters.length) {
        manuscriptViewState.chapter = '0';
    }
    const chapter = manuscriptViewState.chapter;
    const order = manuscriptSpeakerOrder(script.parsed);
    const filterKey = JSON.stringify([role, chapter]);
    const selecting = manuscriptViewState.selecting;
    const key = JSON.stringify([filterKey, order, selecting]);
    if (!force && script === previous && key === manuscriptViewState.renderedKey) return;
    const reuseRows = (keepRolePosition || script === previous) && filterKey === manuscriptViewState.renderedFilterKey;
    manuscriptViewState.renderedFilterKey = filterKey;
    manuscriptViewState.renderedKey = key;
    manuscriptViewState.renderedScript = script;

    const roleSelect = document.getElementById('manuscript-role-filter');
    const chapterSelect = document.getElementById('manuscript-chapter-filter');
    const filterRoles = role && !roles.includes(role) ? [...roles, role] : roles;
    manuscriptSetOptions(roleSelect, [['', 'All roles'], ...filterRoles.map(name => [name, name])], role);
    roleSelect.disabled = !filterRoles.length;
    const options = chapters.map((section, index) => [String(index), section.title || 'Manuscript']);
    if (role && chapters.length > 1) options.unshift(['', 'All chapters']);
    if (chapter === '' && chapters.length === 1) options[0][0] = '';
    manuscriptSetOptions(chapterSelect, options, chapter);
    chapterSelect.disabled = options.length < 2;

    const scrollTop = container.scrollTop;
    const existingColumn = reuseRows ? container.firstElementChild : null;
    const column = existingColumn || document.createElement('div');
    column.className = 'mv-column';
    const oldRows = new Map(Array.from(existingColumn?.children || [], row => [
        `${row.dataset.chapter}:${row.dataset.block}`, row
    ]));
    const nextRows = [];
    let matches = 0;
    chapters.forEach((section, chapterIndex) => {
        if (chapter !== '' && Number(chapter) !== chapterIndex) return;
        const entries = role
            ? section.replies.filter(index => section.blocks[index].speaker === role)
            : section.blocks.map((_, index) => index);
        if (!entries.length) return;
        if (role && section.blocks[0].heading) entries.unshift(0);
        else if (role && !section.blocks[0].heading && chapters.length > 1) {
            const heading = oldRows.get(`${chapterIndex}:-1`) || document.createElement('h2');
            heading.className = 'mv-filter-heading';
            heading.dataset.chapter = chapterIndex;
            heading.dataset.block = -1;
            heading.textContent = section.title;
            nextRows.push(heading);
        }
        for (const index of entries) {
            const block = section.blocks[index];
            const oldRow = oldRows.get(`${chapterIndex}:${index}`);
            const oldBlock = previous?.chapters[chapterIndex]?.blocks[index];
            const unchanged = oldRow && oldBlock && (block === oldBlock
                || (block.type === oldBlock.type && block.speaker === oldBlock.speaker
                    && block.text === oldBlock.text && block.direction === oldBlock.direction
                    && block.heading === oldBlock.heading && block.marker === oldBlock.marker
                    && block.label === oldBlock.label && Boolean(block.segment) === Boolean(oldBlock.segment)));
            const row = unchanged ? oldRow : manuscriptBlockElement(block, order);
            row.dataset.chapter = chapterIndex;
            row.dataset.block = index;
            if (unchanged) {
                row.dataset.start = block.start;
                row.dataset.end = block.end;
                if (block.speaker) row.style.setProperty('--mv-spk', manuscriptSpeakerColor(block.speaker, order));
            }
            if (block.segment) {
                matches += 1;
                const firstChild = row.firstElementChild;
                let checkbox = firstChild.classList.contains('mv-passage-checkbox') ? firstChild : null;
                if (selecting) {
                    if (!checkbox) {
                        checkbox = document.createElement('input');
                        checkbox.type = 'checkbox';
                        checkbox.className = 'mv-passage-checkbox';
                        row.classList.add('mv-selectable');
                        row.prepend(checkbox);
                    }
                    checkbox.dataset.selectPassage = block.segment.speakerStart;
                    checkbox.checked = manuscriptViewState.selectedSegments.has(block.segment.speakerStart);
                    checkbox.setAttribute('aria-label', `Select ${block.speaker} block: ${block.text.slice(0, 60)}`);
                } else if (checkbox) {
                    checkbox.remove();
                    row.classList.remove('mv-selectable');
                }
            }
            nextRows.push(row);
        }
    });
    document.getElementById('manuscript-filter-status').textContent = role
        ? (matches ? `${matches} ${matches === 1 ? 'passage' : 'passages'}` : 'No passages for this role')
        : '';
    if (existingColumn) {
        manuscriptSyncRows(container, column, nextRows);
    } else {
        nextRows.forEach(row => column.appendChild(row));
        container.replaceChildren(column);
        container.scrollTop = scrollTop;
    }
    document.getElementById('manuscript-select-visible').disabled = !matches;
}

function manuscriptInitRoleSelection(container, textarea) {
    const state = manuscriptViewState;
    const role = document.getElementById('manuscript-bulk-role');
    const setSelected = (checkbox, selected) => {
        const { chapter, block } = checkbox.closest('.mv-row').dataset;
        const segment = state.renderedScript.chapters[chapter].blocks[block].segment;
        if (selected) state.selectedSegments.set(segment.speakerStart, segment);
        else state.selectedSegments.delete(segment.speakerStart);
    };
    document.getElementById('manuscript-select-passages').addEventListener('click', () => {
        state.selecting = !state.selecting;
        if (!state.selecting) state.selectedSegments.clear();
        manuscriptRender({ force: true });
    });
    container.addEventListener('change', event => {
        const checkbox = event.target;
        if (!checkbox.matches('.mv-passage-checkbox') || state.renderedScript.text !== textarea.value) return;
        setSelected(checkbox, checkbox.checked);
        container.querySelectorAll(`[data-select-passage="${checkbox.dataset.selectPassage}"]`).forEach(input => {
            input.checked = checkbox.checked;
        });
        manuscriptUpdateRoleSelection(state.renderedScript);
    });
    document.getElementById('manuscript-select-visible').addEventListener('click', () => {
        if (state.renderedScript.text !== textarea.value) return;
        container.querySelectorAll('.mv-passage-checkbox').forEach(checkbox => {
            checkbox.checked = true;
            setSelected(checkbox, true);
        });
        manuscriptUpdateRoleSelection(state.renderedScript);
    });
    document.getElementById('manuscript-clear-selection').addEventListener('click', () => {
        state.selectedSegments.clear();
        manuscriptRender({ force: true });
    });
    role.addEventListener('change', () => manuscriptUpdateRoleSelection(state.renderedScript));
    document.getElementById('manuscript-bulk-role-form').addEventListener('submit', event => {
        event.preventDefault();
        const script = state.renderedScript;
        const speaker = role.value;
        if (script.text !== textarea.value || !manuscriptKnownRoles(script).includes(speaker)) return;
        const segments = [...state.selectedSegments.values()].filter(segment => segment.speaker !== speaker);
        if (!segments.length) return;
        const text = manuscriptReplaceRoles(script.text, segments, speaker);
        if (text === null) {
            showNotification('A selected passage contains a closing tag for this role. Review its tags in Raw tags.', 'error');
            return;
        }
        textarea.value = text;
        if (typeof dropReassignedProjectRoles === 'function') {
            dropReassignedProjectRoles(segments.map(segment => segment.speaker), text);
        }
        state.selectedSegments.clear();
        textarea.dispatchEvent(new Event('input', { bubbles: true }));
        manuscriptRender({ keepRolePosition: true });
        showNotification(`Changed ${segments.length} ${segments.length === 1 ? 'block' : 'blocks'} to ${speaker}.`, 'success');
    });
}

function manuscriptInitChapterPrep(textarea) {
    const button = document.getElementById('gemini-prep-chapters-btn');
    const dialog = document.getElementById('manuscript-prep-chapters');
    const list = document.getElementById('manuscript-prep-list');
    const search = document.getElementById('manuscript-prep-search');
    const count = document.getElementById('manuscript-prep-count');
    const submit = document.getElementById('manuscript-prep-submit');
    let script;
    let chapters = [];
    const updateCount = () => {
        const selected = list.querySelectorAll('input:checked').length;
        submit.disabled = selected === 0;
        count.textContent = `${selected} selected`;
    };
    button.addEventListener('click', () => {
        script = manuscriptGetScript(textarea.value);
        chapters = manuscriptPrepChapters(script);
        if (!chapters.length) {
            showNotification('Enable a chapter heading or add a heading such as “Chapter 1” to the manuscript.', 'warning');
            return;
        }
        const preset = document.getElementById('gemini-preset-select');
        document.getElementById('manuscript-prep-prompt').textContent = `Prompt · ${preset.selectedOptions[0]?.text || 'Default prompt'}`;
        list.replaceChildren(...chapters.map((chapter, index) => {
            const label = document.createElement('label');
            const checkbox = document.createElement('input');
            checkbox.type = 'checkbox';
            checkbox.value = index;
            label.append(checkbox, chapter.title);
            return label;
        }));
        search.value = '';
        list.scrollTop = 0;
        updateCount();
        dialog.showModal();
        search.focus();
    });
    dialog.querySelector('.modal-close').addEventListener('click', () => dialog.close());
    search.addEventListener('input', () => {
        const query = search.value.trim().toLowerCase();
        for (const label of list.children) label.hidden = !label.textContent.toLowerCase().includes(query);
    });
    list.addEventListener('change', updateCount);
    document.getElementById('manuscript-prep-form').addEventListener('submit', event => {
        event.preventDefault();
        if (submit.disabled) return;
        dialog.close();
        if (manuscriptGetScript(textarea.value) !== script) {
            showNotification('The manuscript or headings changed. Choose the chapters again.', 'warning');
            return;
        }
        const selected = [...list.querySelectorAll('input:checked')].map(input => chapters[Number(input.value)]);
        processWithGemini(button, { chapters: selected, roles: manuscriptKnownRoles(script) });
    });
}

function manuscriptScheduleRender(delay = 150) {
    if (manuscriptViewState.renderTimer) clearTimeout(manuscriptViewState.renderTimer);
    manuscriptViewState.renderTimer = null;
    if (manuscriptViewState.view !== 'script') {
        manuscriptViewState.renderedKey = null;
        return;
    }
    manuscriptViewState.renderTimer = setTimeout(() => {
        manuscriptViewState.renderTimer = null;
        manuscriptRender();
    }, delay);
}

function manuscriptSelectContextPassage(index, { center = true } = {}) {
    const context = manuscriptViewState.context;
    const chapter = context.script.chapters[context.chapter];
    const segment = chapter.blocks[index].segment;
    const position = chapter.replies.indexOf(index);
    const scroll = document.getElementById('manuscript-context-scroll');
    context.index = index;
    scroll.querySelector('.mv-reply[aria-current]')?.removeAttribute('aria-current');
    const passage = scroll.querySelector(`[data-block="${index}"] .mv-reply`);
    passage.setAttribute('aria-current', 'true');
    if (center) passage.scrollIntoView({ block: 'center' });

    document.getElementById('manuscript-context-prev').disabled = position === 0;
    document.getElementById('manuscript-context-next').disabled = position === chapter.replies.length - 1;
    document.getElementById('manuscript-context-position').textContent = `${position + 1} of ${chapter.replies.length}`;
    const role = document.getElementById('manuscript-edit-role');
    manuscriptSetOptions(role, manuscriptKnownRoles(context.script).map(name => [name, name]), segment.speaker);
    role.disabled = context.script.roles.length < 2;
    document.getElementById('manuscript-save-role').disabled = true;
    document.getElementById('manuscript-role-status').textContent = role.disabled
        ? 'Add another role to the manuscript to reassign this passage.'
        : '';
}

function manuscriptRenderContext(script, chapterIndex) {
    const chapter = script.chapters[chapterIndex];
    const order = manuscriptSpeakerOrder(script.parsed);
    const scroll = document.getElementById('manuscript-context-scroll');
    const column = document.createElement('div');
    column.className = 'mv-column';
    chapter.blocks.forEach((block, index) => {
        if (block.type === 'heading') return;
        const row = manuscriptBlockElement(block, order, { context: true });
        if (block.segment) row.dataset.block = index;
        column.appendChild(row);
    });
    document.getElementById('manuscript-context-title').textContent = chapter.title || 'Manuscript context';
    scroll.replaceChildren(column);
}

function manuscriptOpenContext(row) {
    const dialog = document.getElementById('manuscript-context');
    const textarea = manuscriptGetTextarea();
    const script = manuscriptViewState.renderedScript;
    if (script?.text !== textarea.value) return;
    const chapter = Number(row.dataset.chapter);
    const index = Number(row.dataset.block);
    manuscriptViewState.context = { script, chapter, index, returnIndex: index };
    manuscriptRenderContext(script, chapter);
    dialog.showModal();
    manuscriptSelectContextPassage(index);
}

function manuscriptInitContext(container) {
    const dialog = document.getElementById('manuscript-context');
    const role = document.getElementById('manuscript-edit-role');
    const save = document.getElementById('manuscript-save-role');
    const textarea = manuscriptGetTextarea();
    const move = step => {
        const { script, chapter, index } = manuscriptViewState.context;
        const { replies } = script.chapters[chapter];
        const next = replies[replies.indexOf(index) + step];
        if (next !== undefined) manuscriptSelectContextPassage(next);
    };
    dialog.querySelector('.modal-close').addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => {
        const context = manuscriptViewState.context;
        if (!context || dialog.open) return;
        manuscriptViewState.context = null;
        if (manuscriptViewState.view !== 'script') return;
        const row = container.querySelector(`[data-chapter="${context.chapter}"][data-block="${context.returnIndex}"] .mv-reply`);
        (row || document.getElementById('manuscript-role-filter')).focus({ preventScroll: true });
    });
    document.getElementById('manuscript-context-prev').addEventListener('click', () => move(-1));
    document.getElementById('manuscript-context-next').addEventListener('click', () => move(1));
    document.getElementById('manuscript-context-scroll').addEventListener('click', event => {
        const reply = event.target.closest('.mv-reply');
        if (reply && window.getSelection()?.isCollapsed !== false) {
            manuscriptSelectContextPassage(Number(reply.closest('[data-block]').dataset.block), { center: false });
        }
    });
    document.getElementById('manuscript-context-raw').addEventListener('click', () => {
        const { script, chapter, index } = manuscriptViewState.context;
        const block = script.chapters[chapter].blocks[index];
        dialog.close();
        manuscriptRevealRange(block.start, block.end);
    });
    role.addEventListener('change', () => {
        const { script, chapter, index } = manuscriptViewState.context;
        save.disabled = role.value === script.chapters[chapter].blocks[index].speaker;
    });
    document.getElementById('manuscript-role-form').addEventListener('submit', event => {
        event.preventDefault();
        if (save.disabled) return;
        const { script, chapter, index } = manuscriptViewState.context;
        if (script.text !== textarea.value || !manuscriptKnownRoles(script).includes(role.value)) return;
        const speaker = role.value;
        const { segment } = script.chapters[chapter].blocks[index];
        const text = manuscriptReplaceRoles(script.text, [segment], speaker);
        const status = document.getElementById('manuscript-role-status');
        if (text === null) {
            status.textContent = 'This passage already contains the closing tag for that role. Edit the tags in Raw tags.';
            return;
        }

        const scroll = document.getElementById('manuscript-context-scroll');
        const scrollTop = scroll.scrollTop;
        textarea.value = text;
        if (typeof dropReassignedProjectRoles === 'function') dropReassignedProjectRoles([segment.speaker], text);
        const updated = manuscriptGetScript(text);
        manuscriptViewState.context.script = updated;
        textarea.dispatchEvent(new Event('input', { bubbles: true }));
        manuscriptRender({ keepRolePosition: true });
        manuscriptRenderContext(updated, chapter);
        manuscriptSelectContextPassage(index, { center: false });
        scroll.scrollTop = scrollTop;
        role.focus({ preventScroll: true });
        status.textContent = `Role changed to ${speaker}.`;
    });
}

/* --------------------------------------------------------------------------
   Script / Raw view switching
   -------------------------------------------------------------------------- */

function manuscriptReadPreference() {
    try {
        const value = window.localStorage?.getItem(MANUSCRIPT_VIEW_STORAGE_KEY);
        return value === 'script' || value === 'raw' ? value : null;
    } catch (error) {
        return null;
    }
}

function manuscriptWritePreference(view) {
    try {
        window.localStorage?.setItem(MANUSCRIPT_VIEW_STORAGE_KEY, view);
    } catch (error) {
        // Storage can be unavailable (private mode); the choice then lasts for this page only.
    }
}

/** Script when the text has speaker tags (unless the user prefers Raw), otherwise Raw. */
function manuscriptDefaultView(text) {
    if (!String(text || '').trim()) return 'raw';
    if (!manuscriptParseCached(text).hasSpeakerTags) return 'raw';
    return manuscriptReadPreference() || 'script';
}

function manuscriptSyncToggle() {
    const textarea = manuscriptGetTextarea();
    const empty = !textarea || !textarea.value.trim();
    document.querySelectorAll('[data-manuscript-view]').forEach(button => {
        const active = button.dataset.manuscriptView === manuscriptViewState.view;
        button.setAttribute('aria-pressed', active ? 'true' : 'false');
        button.classList.toggle('is-active', active);
        if (button.dataset.manuscriptView === 'script') {
            button.setAttribute('aria-disabled', empty ? 'true' : 'false');
            button.title = empty
                ? 'Add some text to read it as a script'
                : 'Browse chapters, view passages in context and change roles';
        }
    });
}

function manuscriptRowAtTop(container) {
    const rect = container.getBoundingClientRect();
    const probe = document.elementFromPoint(rect.left + rect.width / 2, rect.top + 12);
    const row = probe?.closest?.('.mv-row[data-start]');
    if (row && container.contains(row)) return row;
    return container.querySelector('.mv-row[data-start]');
}

function manuscriptRowForOffset(container, offset) {
    const rows = container.querySelectorAll('.mv-row[data-start]');
    let lo = 0;
    let hi = rows.length - 1;
    let found = null;
    while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        const start = Number(rows[mid].dataset.start);
        if (start <= offset) {
            found = rows[mid];
            lo = mid + 1;
        } else {
            hi = mid - 1;
        }
    }
    return found || rows[0] || null;
}

function manuscriptIsSpokenRow(row) {
    return row.classList.contains('mv-para') && !row.classList.contains('is-unvoiced');
}

/** Rows of the Script view that are on screen (binary search, so long books stay cheap). */
function manuscriptVisibleRows(container) {
    const rows = container.querySelectorAll('.mv-row[data-start]');
    const view = container.getBoundingClientRect();
    let lo = 0;
    let hi = rows.length;
    while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (rows[mid].getBoundingClientRect().bottom <= view.top) lo = mid + 1; else hi = mid;
    }
    const visible = [];
    for (let i = lo; i < rows.length; i += 1) {
        if (rows[i].getBoundingClientRect().top >= view.bottom) break;
        visible.push(rows[i]);
    }
    return { rows, first: lo, visible };
}

/**
 * Where a tag inserted from Script view goes. Script view has no caret, and after a
 * load the textarea caret sits at the very end (outside every speaker tag, so the
 * cue would never be narrated). Keep the caret only when it is inside a narrated
 * paragraph that is on screen (e.g. the paragraph last clicked); otherwise use the
 * end of the first narrated paragraph on screen, which is inside its speaker block.
 */
function manuscriptScriptInsertOffset(container, textarea) {
    manuscriptRender(); // no-op unless a debounced re-render is still pending (offsets must match the text)
    const caretStart = textarea.selectionStart || 0;
    const caretEnd = Math.max(caretStart, textarea.selectionEnd || 0);
    const { rows, first, visible } = manuscriptVisibleRows(container);
    const holding = visible.find(row => manuscriptIsSpokenRow(row)
        && Number(row.dataset.start) <= caretStart
        && caretEnd <= Number(row.dataset.end));
    // A selection is invisible from Script view, so never replace it: insert after it.
    if (holding) return caretEnd;
    let target = visible.find(manuscriptIsSpokenRow) || null;
    for (let i = first + visible.length; !target && i < rows.length; i += 1) {
        if (manuscriptIsSpokenRow(rows[i])) target = rows[i];
    }
    for (let i = first - 1; !target && i >= 0; i -= 1) {
        if (manuscriptIsSpokenRow(rows[i])) target = rows[i];
    }
    return target ? Number(target.dataset.end) : caretEnd;
}

function manuscriptScrollTextareaTo(textarea, offset, context = 0.25) {
    if (typeof _computeScrollTopForChar !== 'function') return;
    const top = _computeScrollTopForChar(textarea, offset);
    const target = Math.max(0, top - textarea.clientHeight * context);
    requestAnimationFrame(() => requestAnimationFrame(() => {
        textarea.scrollTop = target;
    }));
}

/**
 * Switches between "script" and "raw". `persist` stores an explicit user choice;
 * forced switches (insert tag, issue navigation, empty text) never do.
 */
function manuscriptSetView(view, { persist = false, syncScroll = true } = {}) {
    const wrapper = document.getElementById('text-input-wrapper');
    const textarea = manuscriptGetTextarea();
    const container = document.getElementById('manuscript-script-view');
    if (!wrapper || !textarea || !container) return;
    let next = view === 'script' ? 'script' : 'raw';
    if (next === 'script' && !textarea.value.trim()) next = 'raw';
    if (persist) manuscriptWritePreference(next);
    const previous = manuscriptViewState.view;
    if (previous === next && wrapper.dataset.view === next) {
        manuscriptSyncToggle();
        return;
    }

    if (next === 'script') {
        const rawFocused = document.activeElement === textarea;
        const caret = textarea.selectionStart || 0;
        const ratio = textarea.scrollTop / Math.max(1, textarea.scrollHeight - textarea.clientHeight);
        if (rawFocused && !manuscriptViewState.role) {
            const { chapters } = manuscriptGetScript(textarea.value);
            const index = chapters.findLastIndex(chapter => chapter.blocks[0].start <= caret);
            manuscriptViewState.chapter = String(Math.max(0, index));
        }
        manuscriptViewState.view = 'script';
        wrapper.dataset.view = 'script';
        manuscriptRender();
        if (rawFocused && caret > 0) {
            manuscriptRowForOffset(container, caret)?.scrollIntoView({ block: 'center' });
        } else {
            container.scrollTop = ratio * Math.max(0, container.scrollHeight - container.clientHeight);
        }
    } else {
        const topRow = previous === 'script' && syncScroll ? manuscriptRowAtTop(container) : null;
        manuscriptViewState.view = 'raw';
        wrapper.dataset.view = 'raw';
        if (topRow) {
            manuscriptScrollTextareaTo(textarea, Number(topRow.dataset.start) || 0, 0);
        }
    }
    manuscriptSyncToggle();
}

/** Raw view with the given passage selected and scrolled into view. */
function manuscriptRevealRange(start, end) {
    const textarea = manuscriptGetTextarea();
    if (!textarea) return;
    manuscriptSetView('raw', { syncScroll: false });
    textarea.focus({ preventScroll: true });
    textarea.setSelectionRange(start, end);
    manuscriptScrollTextareaTo(textarea, start);
}

function manuscriptOpenSpeaker(name) {
    if (!name) return;
    const escaped = typeof CSS !== 'undefined' && CSS.escape ? CSS.escape(name) : String(name).replace(/"/g, '\\"');
    const chip = document.querySelector(`#speakers-list .speaker-tag[data-speaker="${escaped}"]`);
    if (chip) {
        chip.click();
    } else if (typeof showNotification === 'function') {
        showNotification(`"${name}" isn't in the cast yet. The analysis may still be running.`, 'info');
    }
}

/* --------------------------------------------------------------------------
   Toolbar: Insert tag menu and tag status chip
   -------------------------------------------------------------------------- */

function manuscriptSetTagMenuOpen(open) {
    const menu = document.getElementById('manuscript-tag-menu');
    const trigger = document.getElementById('manuscript-insert-trigger');
    if (!menu || !trigger) return;
    menu.hidden = !open;
    trigger.setAttribute('aria-expanded', open ? 'true' : 'false');
    trigger.classList.toggle('is-open', open);
}

function manuscriptSyncTagMenuAvailability() {
    const wrapper = document.getElementById('manuscript-insert-tag');
    const bar = document.getElementById('paralinguistic-tags-bar');
    const label = document.getElementById('manuscript-tag-menu-label');
    if (!wrapper || !bar) return;
    const available = bar.style.display !== 'none';
    wrapper.hidden = !available;
    if (!available) manuscriptSetTagMenuOpen(false);
    const kokoro = document.getElementById('paralinguistic-tags-kokoro');
    const omni = document.getElementById('paralinguistic-tags-omnivoice');
    let engine = '';
    if (kokoro && kokoro.style.display !== 'none') engine = 'Kokoro';
    else if (omni && omni.style.display !== 'none') engine = 'OmniVoice';
    if (label) label.textContent = engine ? `Paralinguistic tags · ${engine}` : 'Paralinguistic tags';
}

function manuscriptUpdateTagStatus() {
    const chip = document.getElementById('manuscript-tag-status');
    const textarea = manuscriptGetTextarea();
    if (!chip || !textarea) return;
    const text = textarea.value || '';
    if (!text.trim()) {
        chip.hidden = true;
        chip.dataset.state = 'empty';
        return;
    }
    const issues = typeof _tagIssues !== 'undefined' && Array.isArray(_tagIssues) ? _tagIssues.length : 0;
    const icon = chip.querySelector('.ms');
    const label = chip.querySelector('.manuscript-tag-status-label');
    let state;
    let iconName;
    let labelText;
    let title;
    if (issues > 0) {
        state = 'issues';
        iconName = 'error';
        labelText = `${issues} tag issue${issues === 1 ? '' : 's'}`;
        title = 'Show the first tag issue in Raw tags';
    } else if (manuscriptParseCached(text).hasSpeakerTags) {
        state = 'valid';
        iconName = 'check_circle';
        labelText = 'Speaker tags valid';
        title = 'Every speaker tag is opened and closed correctly';
    } else {
        state = 'none';
        iconName = 'info';
        labelText = 'No speaker tags';
        title = 'Plain text is read by a single voice. Wrap lines in [name]…[/name] tags for several voices.';
    }
    chip.dataset.state = state;
    chip.title = title;
    chip.setAttribute('aria-disabled', state === 'issues' ? 'false' : 'true');
    if (icon) icon.textContent = iconName;
    if (label) label.textContent = labelText;
    chip.hidden = false;
}

/* --------------------------------------------------------------------------
   Header: project save status and upload status
   -------------------------------------------------------------------------- */

function manuscriptHasActiveProject() {
    return typeof activeProjectId !== 'undefined' && activeProjectId !== null && activeProjectId !== '';
}

function manuscriptRenderProjectStatus() {
    const status = document.getElementById('project-status');
    if (!status) return;
    let text;
    let state;
    let title = '';
    if (!manuscriptHasActiveProject()) {
        text = 'Not saved';
        state = 'none';
        title = 'Save this manuscript as a project from the project menu in the sidebar.';
    } else if (manuscriptViewState.dirty || manuscriptViewState.castDirty) {
        text = 'Unsaved changes';
        state = 'dirty';
        title = 'Save the project again to keep your latest changes.';
    } else if (manuscriptViewState.savedAt) {
        const relative = typeof window.studioRelativeTime === 'function'
            ? window.studioRelativeTime(manuscriptViewState.savedAt)
            : '';
        const lowered = relative === 'Just now' || relative === 'Yesterday' ? relative.toLowerCase() : relative;
        text = lowered ? `Saved ${lowered}` : 'Saved';
        state = 'saved';
        const savedDate = new Date(manuscriptViewState.savedAt);
        if (!Number.isNaN(savedDate.getTime())) title = `Saved ${savedDate.toLocaleString()}`;
    } else {
        text = 'Saved';
        state = 'saved';
    }
    status.textContent = text;
    status.dataset.state = state;
    status.title = title;
}

/**
 * `savedText` is the text that was actually written (saves are async, so the
 * user may have typed meanwhile); without it the current textarea is the snapshot.
 */
function manuscriptMarkSaved(savedAt, savedText) {
    const textarea = manuscriptGetTextarea();
    manuscriptViewState.savedAt = savedAt || new Date().toISOString();
    manuscriptViewState.castDirty = false;
    manuscriptViewState.savedText = typeof savedText === 'string' ? savedText : (textarea ? textarea.value : null);
    manuscriptViewState.dirty = Boolean(textarea) && manuscriptViewState.savedText !== null
        && textarea.value !== manuscriptViewState.savedText;
    manuscriptRenderProjectStatus();
}

function manuscriptMarkDirtyFromText() {
    if (!manuscriptHasActiveProject()) return;
    const textarea = manuscriptGetTextarea();
    const dirty = !textarea || manuscriptViewState.savedText === null || textarea.value !== manuscriptViewState.savedText;
    if (dirty !== manuscriptViewState.dirty) {
        manuscriptViewState.dirty = dirty;
        manuscriptRenderProjectStatus();
    }
}

window.studioProjectStatus = {
    markCastDirty() {
        manuscriptViewState.castDirty = true;
        manuscriptRenderProjectStatus();
        if (manuscriptViewState.initialized) manuscriptRender();
    },
    markSaved(savedAt, savedText) {
        manuscriptMarkSaved(savedAt, savedText);
    },
    markLoaded(savedAt) {
        manuscriptMarkSaved(savedAt);
        const textarea = manuscriptGetTextarea();
        if (textarea && manuscriptViewState.initialized) {
            manuscriptViewState.lastTextEmpty = !textarea.value.trim();
            manuscriptSetView(manuscriptDefaultView(textarea.value));
        }
    },
    refresh() {
        manuscriptRenderProjectStatus();
    }
};

function manuscriptWatchUploadStatus() {
    const statusEl = document.getElementById('document-upload-status');
    const subtitle = statusEl?.closest('.manuscript-subtitle');
    if (!statusEl || !subtitle || typeof MutationObserver !== 'function') return;
    const sync = () => {
        const text = (statusEl.textContent || '').trim();
        subtitle.classList.toggle('is-uploading', Boolean(text));
        if (manuscriptViewState.uploadTimer) clearTimeout(manuscriptViewState.uploadTimer);
        manuscriptViewState.uploadTimer = null;
        if (!text || statusEl.classList.contains('loading')) return;
        // Finished uploads give the subtitle back to the save status after a moment.
        const delay = statusEl.classList.contains('error') ? 10000 : 6000;
        manuscriptViewState.uploadTimer = setTimeout(() => {
            manuscriptViewState.uploadTimer = null;
            if ((statusEl.textContent || '').trim() === text) {
                statusEl.textContent = '';
                statusEl.className = 'upload-status';
            }
        }, delay);
    };
    new MutationObserver(sync).observe(statusEl, {
        childList: true,
        characterData: true,
        subtree: true,
        attributes: true,
        attributeFilter: ['class']
    });
    sync();
}

/* --------------------------------------------------------------------------
   Aside sticky footer: pending-ready notice and queue line
   -------------------------------------------------------------------------- */

function manuscriptRenderPending(speakers) {
    const notice = document.getElementById('generate-pending-review');
    const label = notice?.querySelector('.generate-pending-text');
    const textarea = manuscriptGetTextarea();
    if (!notice || !label) return;
    const pending = (Array.isArray(speakers) ? speakers : [])
        .filter(speaker => speaker && speaker.name && !speaker.ready)
        .map(speaker => String(speaker.name));
    if (!pending.length || !textarea || !textarea.value.trim()) {
        notice.hidden = true;
        notice.dataset.speaker = '';
        return;
    }
    const shown = pending.length > 3
        ? `${pending.slice(0, 2).join(', ')} and ${pending.length - 2} more`
        : pending.join(', ');
    label.textContent = `${shown} ${pending.length === 1 ? 'is' : 'are'} not marked ready`;
    notice.dataset.speaker = pending[0];
    notice.title = `Not marked ready: ${pending.join(', ')}. Click to open ${pending[0]} in the cast.`;
    notice.hidden = false;
}

/** Until the Cast list announces itself (cast:changed), derive readiness from main.js state. */
function manuscriptFallbackPending() {
    if (manuscriptViewState.castEventSeen) return;
    const stats = typeof currentStats !== 'undefined' ? currentStats : null;
    const readyState = typeof speakerReadyState !== 'undefined' ? speakerReadyState : {};
    if (!stats) {
        manuscriptRenderPending([]);
        return;
    }
    const names = stats.has_speaker_tags && Array.isArray(stats.speakers) && stats.speakers.length
        ? stats.speakers
        : ['Speaker 1'];
    manuscriptRenderPending(names.map(name => ({ name, ready: Boolean(readyState[name]) })));
}

function manuscriptRefreshPending() {
    if (manuscriptViewState.castEventSeen) {
        manuscriptRenderPending(manuscriptViewState.castSpeakers);
    } else {
        manuscriptFallbackPending();
    }
}

function manuscriptSyncQueueLine(detail) {
    const line = document.querySelector('#generate-tab .generate-queue-line');
    if (!line || !detail) return;
    const running = Number(detail.running) || 0;
    const queued = Number(detail.queued) || 0;
    line.dataset.state = running > 0 ? 'running' : (queued > 0 ? 'queued' : 'idle');
}

function manuscriptFormatClock(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return '';
    const whole = Math.floor(seconds);
    const hours = Math.floor(whole / 3600);
    const minutes = Math.floor((whole % 3600) / 60);
    const rest = String(whole % 60).padStart(2, '0');
    return hours > 0 ? `${hours}:${String(minutes).padStart(2, '0')}:${rest}` : `${minutes}:${rest}`;
}

/** Compact player for #latest-audio-player (main.js sets its src from the queue). */
function manuscriptInitLatestAudio() {
    const audio = document.getElementById('latest-audio-player');
    const play = document.getElementById('latest-audio-play-btn');
    const seek = document.getElementById('latest-audio-seek');
    const time = document.getElementById('latest-audio-time');
    if (!audio || !play || !seek || !time) return;
    const icon = play.querySelector('.ms');
    const sync = () => {
        const duration = audio.duration;
        const hasDuration = Number.isFinite(duration) && duration > 0;
        const playing = !audio.paused && !audio.ended;
        if (icon) icon.textContent = playing ? 'pause' : 'play_arrow';
        play.setAttribute('aria-label', playing ? 'Pause the latest audio' : 'Play the latest audio');
        const ratio = hasDuration ? Math.min(1, audio.currentTime / duration) : 0;
        if (document.activeElement !== seek) seek.value = String(Math.round(ratio * 1000));
        seek.style.setProperty('--seek', `${(ratio * 100).toFixed(2)}%`);
        seek.disabled = !hasDuration;
        time.textContent = hasDuration
            ? (audio.currentTime > 0 ? `${manuscriptFormatClock(audio.currentTime)} / ${manuscriptFormatClock(duration)}` : manuscriptFormatClock(duration))
            : '';
    };
    ['play', 'pause', 'ended', 'timeupdate', 'loadedmetadata', 'durationchange', 'emptied'].forEach(type => {
        audio.addEventListener(type, sync);
    });
    play.addEventListener('click', () => {
        if (audio.paused || audio.ended) {
            const attempt = audio.play();
            if (attempt && typeof attempt.catch === 'function') {
                attempt.catch(() => {
                    if (typeof showNotification === 'function') showNotification('Unable to play the latest audio.', 'warning');
                });
            }
        } else {
            audio.pause();
        }
    });
    seek.addEventListener('input', () => {
        const duration = audio.duration;
        if (!Number.isFinite(duration) || duration <= 0) return;
        audio.currentTime = (Number(seek.value) / 1000) * duration;
        sync();
    });
    sync();
}

/* --------------------------------------------------------------------------
   Wiring
   -------------------------------------------------------------------------- */

/** Wraps a global function declared by another classic script (resolved at call time). */
function manuscriptWrapGlobal(name, { before, after } = {}) {
    const original = window[name];
    if (typeof original !== 'function' || original.manuscriptWrapped) return;
    const wrapped = function manuscriptWrappedGlobal(...args) {
        if (before) before(...args);
        const result = original.apply(this, args);
        if (after) {
            if (result && typeof result.then === 'function') {
                result.then(() => after(...args), () => after(...args));
            } else {
                after(...args);
            }
        }
        return result;
    };
    wrapped.manuscriptWrapped = true;
    window[name] = wrapped;
}

function manuscriptAfterAnalysis() {
    manuscriptScheduleRender(0);
    manuscriptUpdateTagStatus();
    manuscriptSyncToggle();
    manuscriptRefreshPending();
}

function manuscriptInitHeadingForm() {
    const addChip = document.getElementById('heading-chip-add-btn');
    const form = document.getElementById('custom-heading-form');
    const input = document.getElementById('custom-heading-input');
    if (!addChip || !form || !input) return;
    const setOpen = open => {
        form.hidden = !open;
        addChip.setAttribute('aria-expanded', open ? 'true' : 'false');
        addChip.classList.toggle('is-open', open);
    };
    addChip.addEventListener('click', () => {
        const open = form.hidden;
        setOpen(open);
        if (open) input.focus();
    });
    input.addEventListener('keydown', event => {
        if (event.key === 'Escape') {
            input.value = '';
            setOpen(false);
            addChip.focus();
        }
    });
    if (input.value.trim()) setOpen(true);
}

function initManuscriptView() {
    const wrapper = document.getElementById('text-input-wrapper');
    const textarea = manuscriptGetTextarea();
    const container = document.getElementById('manuscript-script-view');
    if (!wrapper || !textarea || !container) return;
    manuscriptViewState.initialized = true;

    // Re-render / re-check after main.js updates the analysis or tag banner.
    manuscriptWrapGlobal('displayStatistics', { after: manuscriptAfterAnalysis });
    manuscriptWrapGlobal('hideAnalysis', { after: manuscriptAfterAnalysis });
    manuscriptWrapGlobal('_updateTagErrorBanner', { after: manuscriptUpdateTagStatus });
    // Actions that need a visible, focusable textarea switch to Raw first.
    manuscriptWrapGlobal('_scrollToTagIssue', { before: () => manuscriptSetView('raw', { syncScroll: false }) });
    // Tags go in at the textarea's caret. From Script view the caret is first moved into the
    // narrated paragraph on screen (see manuscriptScriptInsertOffset); then show where it landed.
    let insertedFromScript = false;
    manuscriptWrapGlobal('insertTextAtCursor', {
        before: target => {
            insertedFromScript = target === textarea && manuscriptViewState.view === 'script';
            const offset = insertedFromScript && textarea.value.trim()
                ? manuscriptScriptInsertOffset(container, textarea)
                : null;
            if (target === textarea) manuscriptSetView('raw', { syncScroll: false });
            if (offset !== null) textarea.setSelectionRange(offset, offset);
        },
        after: target => {
            manuscriptSetTagMenuOpen(false);
            if (insertedFromScript && target === textarea) {
                manuscriptScrollTextareaTo(textarea, textarea.selectionStart || 0, 0.3);
            }
            insertedFromScript = false;
        }
    });
    document.getElementById('tag-error-fix-btn')?.addEventListener('click', () => manuscriptSetView('raw'), true);

    // View toggle
    document.querySelectorAll('[data-manuscript-view]').forEach(button => {
        button.addEventListener('click', () => {
            if (button.getAttribute('aria-disabled') === 'true') return;
            manuscriptSetView(button.dataset.manuscriptView, { persist: true });
        });
    });

    manuscriptInitContext(container);
    manuscriptInitRoleSelection(container, textarea);
    manuscriptInitChapterPrep(textarea);
    document.getElementById('manuscript-role-filter').addEventListener('change', event => {
        manuscriptViewState.role = event.target.value;
        manuscriptViewState.chapter = '';
        manuscriptRender();
        container.scrollTop = 0;
    });
    document.getElementById('manuscript-chapter-filter').addEventListener('change', event => {
        manuscriptViewState.chapter = event.target.value;
        manuscriptRender();
        container.scrollTop = 0;
    });

    container.addEventListener('click', event => {
        const target = event.target instanceof Element ? event.target : null;
        if (!target) return;
        if (target.closest('.mv-passage-checkbox')) return;
        const speakerButton = target.closest('.mv-speaker[data-speaker]');
        if (speakerButton) {
            manuscriptOpenSpeaker(speakerButton.dataset.speaker);
            return;
        }
        const row = target.closest('.mv-row[data-start]');
        if (!row) return;
        const selection = window.getSelection ? window.getSelection() : null;
        if (selection && !selection.isCollapsed && container.contains(selection.anchorNode)) return;
        if (target.closest('.mv-reply')) {
            manuscriptOpenContext(row);
            return;
        }
        manuscriptRevealRange(Number(row.dataset.start) || 0, Number(row.dataset.end) || 0);
    });

    textarea.addEventListener('input', event => {
        const empty = !textarea.value.trim();
        if (manuscriptViewState.renderedScript?.text !== textarea.value) manuscriptViewState.selectedSegments.clear();
        const context = manuscriptViewState.context;
        if (context && context.script.text !== textarea.value) {
            document.getElementById('manuscript-context').close();
        }
        if (empty) {
            manuscriptViewState.role = '';
            manuscriptViewState.chapter = '';
            manuscriptSetView('raw');
        } else if (manuscriptViewState.lastTextEmpty && !event.isTrusted && manuscriptViewState.view === 'raw') {
            // Bulk loads into an empty manuscript (documents, projects) open in their default view;
            // typing never flips the view.
            manuscriptSetView(manuscriptDefaultView(textarea.value));
        }
        if (empty !== manuscriptViewState.lastTextEmpty) manuscriptRefreshPending();
        manuscriptViewState.lastTextEmpty = empty;
        if (empty) manuscriptUpdateTagStatus();
        manuscriptSyncToggle();
        manuscriptScheduleRender(200);
        manuscriptMarkDirtyFromText();
    });

    // Insert tag menu (wraps the unchanged #paralinguistic-tags-bar).
    const tagWrapper = document.getElementById('manuscript-insert-tag');
    const trigger = document.getElementById('manuscript-insert-trigger');
    const menu = document.getElementById('manuscript-tag-menu');
    const bar = document.getElementById('paralinguistic-tags-bar');
    if (trigger && menu) {
        trigger.addEventListener('click', () => manuscriptSetTagMenuOpen(menu.hidden));
        document.addEventListener('click', event => {
            if (menu.hidden) return;
            if (event.target instanceof Node && tagWrapper?.contains(event.target)) return;
            manuscriptSetTagMenuOpen(false);
        });
        document.addEventListener('keydown', event => {
            if (event.key === 'Escape' && !menu.hidden) {
                manuscriptSetTagMenuOpen(false);
                trigger.focus();
            }
        });
    }
    if (bar && typeof MutationObserver === 'function') {
        new MutationObserver(manuscriptSyncTagMenuAvailability).observe(bar, {
            attributes: true,
            attributeFilter: ['style'],
            subtree: true
        });
    }
    manuscriptSyncTagMenuAvailability();

    // Tag status chip → first issue in Raw tags.
    document.getElementById('manuscript-tag-status')?.addEventListener('click', () => {
        const issues = typeof _tagIssues !== 'undefined' && Array.isArray(_tagIssues) ? _tagIssues : [];
        if (!issues.length || typeof _scrollToTagIssue !== 'function') return;
        _tagIssueIndex = 0;
        _scrollToTagIssue(0);
    });

    // Header save status (refreshed every 30 s) and upload status.
    manuscriptRenderProjectStatus();
    setInterval(manuscriptRenderProjectStatus, 30000);
    manuscriptWatchUploadStatus();
    document.addEventListener('change', event => {
        if (!event.isTrusted || !manuscriptHasActiveProject()) return;
        const target = event.target instanceof Element ? event.target : null;
        if (!target || target.id === 'input-text') return;
        if (target.closest('.manuscript-script-controls, #manuscript-context, #manuscript-prep-chapters')) return;
        if (target.closest('#generate-tab, #speaker-edit-modal')) {
            manuscriptViewState.dirty = true;
            manuscriptRenderProjectStatus();
        }
    });

    // Sticky footer
    const pending = document.getElementById('generate-pending-review');
    pending?.addEventListener('click', () => manuscriptOpenSpeaker(pending.dataset.speaker));
    document.addEventListener('cast:changed', event => {
        manuscriptViewState.castEventSeen = true;
        manuscriptViewState.castSpeakers = Array.isArray(event.detail?.speakers) ? event.detail.speakers : [];
        manuscriptRenderPending(manuscriptViewState.castSpeakers);
    });
    document.addEventListener('change', event => {
        if (event.target instanceof Element && event.target.id === 'speaker-ready-checkbox') {
            setTimeout(manuscriptFallbackPending, 0);
        }
    });
    document.addEventListener('queue:status', event => manuscriptSyncQueueLine(event.detail));
    document.getElementById('generate-view-queue-btn')?.addEventListener('click', () => {
        if (typeof window.studioGoToTab === 'function') window.studioGoToTab('queue');
    });

    manuscriptInitHeadingForm();
    manuscriptInitLatestAudio();

    // Initial state (the browser may restore a previous draft into the textarea).
    manuscriptViewState.lastTextEmpty = !textarea.value.trim();
    manuscriptSetView(manuscriptDefaultView(textarea.value));
    manuscriptSyncToggle();
    manuscriptUpdateTagStatus();
    manuscriptRefreshPending();
}

document.addEventListener('DOMContentLoaded', initManuscriptView);
