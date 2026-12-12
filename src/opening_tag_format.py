"""Convert the explicit experimental opening-tag format to ordinary bookends.

Only line-start speaker tags are structural. Expression cues remain content;
paired direction tags keep their existing meaning. Conversion inserts bookends
without changing source characters and refuses ambiguous malformed controls.
"""
import re

from src.tag_validation import CONTROL_TAGS, EXPRESSION_TAGS, tag_errors

FORMAT_MARKER = 'TTS_STORY_OPENING_TAG_FORMAT_V1'
OUTPUT_MARKER = '[[TTS-STORY-OPENING-TAGS-V1]]'
LINE_TAG = re.compile(r'(?m)^[ \t]*\[([^\W\d_][\w-]*)\]')
CONTROL_CLOSE = re.compile(r'\[/(direction|emotion)\]', re.IGNORECASE)
CLOSING = re.compile(r'\[/[^\[\]]+\]')
BRACKET_TAG = re.compile(r'\[[^\[\]\r\n]+\]')


class OpeningTagError(ValueError):
    """An invalid response with a short excerpt around the offending tag."""

    def __init__(self, message: str, body: str, position: int, anchor_start: int | None = None):
        super().__init__(message)
        line = body.count('\n', 0, position) + 1
        excerpt = ' '.join(body[max(0, position - 25):position + 130].split())
        anchor = ''
        if anchor_start is not None:
            passage = body[anchor_start:anchor_start + 220].lstrip()
            next_tag = LINE_TAG.search(passage)
            if next_tag:
                passage = passage[:next_tag.start()]
            anchor = ' '.join(BRACKET_TAG.sub('', passage).split())[:65].strip()
            if len(anchor) < 12:
                anchor = ''
        self.details = {'line': line, 'responseText': excerpt, 'anchor': anchor}


def convert_opening_tags(text: str) -> str:
    """Normalize one opted-in LLM response; raise rather than guess on ambiguity."""
    body = (text or '').lstrip('\ufeff \t\r\n')
    if not body.startswith(OUTPUT_MARKER):
        raise OpeningTagError('Opening-tag output is missing its required format marker.', body, 0)
    body = body[len(OUTPUT_MARKER):]
    def invalid(message, position, anchor_start=None):
        return OpeningTagError(message, body, position, anchor_start)

    first = LINE_TAG.search(body)
    if not first or body[:first.start()].strip():
        raise invalid('Opening-tag output must start with a direction or speaker tag.', 0)
    insertions = []
    current = None
    pending_direction = None
    cursor = first.start()
    count = 0
    while True:
        match = LINE_TAG.search(body, cursor)
        if not match:
            break
        name = match.group(1)
        lower = name.lower()
        if not name.isascii():
            raise invalid(f'Speaker tag [{name}] must use ASCII letters, numbers, hyphens or underscores.', match.start(), match.end())
        if lower in EXPRESSION_TAGS:
            if pending_direction is not None or current is None:
                raise invalid('An expression cue must belong to a speaker passage.', match.start(), match.end())
            closing = CLOSING.search(body, cursor, match.start())
            if closing:
                raise invalid('Opening-tag output contains an unexpected closing tag.', closing.start(), closing.end())
            cursor = match.end()
            continue
        follows_direction = pending_direction is not None
        if follows_direction and (body[cursor:match.start()].strip() or lower in CONTROL_TAGS):
            raise invalid('A direction must be followed immediately by a speaker passage.', pending_direction, cursor)
        pending_direction = None
        if current is not None:
            closing = CLOSING.search(body, cursor, match.start())
            if closing:
                raise invalid('Opening-tag output contains an unexpected closing tag.', closing.start(), closing.end())
            insertions.append((match.start(), f'[/{current}]'))
            current = None
        if lower in CONTROL_TAGS:
            close = CONTROL_CLOSE.search(body, match.end())
            if not close or close.group(1).lower() != lower:
                raise invalid(f'Unclosed or mismatched [{name}] direction.', match.start())
            nested = LINE_TAG.search(body, match.end(), close.start())
            if nested or CLOSING.search(body, match.end(), close.start()):
                raise invalid('Nested tags in a direction require manual review.', match.start())
            cursor = close.end()
            pending_direction = match.start()
        else:
            if not follows_direction:
                raise invalid(f'Speaker [{name}] has no preceding direction.', match.start(), match.end())
            current = name
            count += 1
            cursor = match.end()
    if pending_direction is not None:
        raise invalid('A direction must be followed immediately by a speaker passage.', pending_direction, cursor)
    if current:
        closing = CLOSING.search(body, cursor)
        if closing:
            raise invalid('Opening-tag output contains an unexpected closing tag.', closing.start(), closing.end())
        insertions.append((len(body), f'[/{current}]'))
    elif body[cursor:].strip():
        raise invalid('Unassigned text after a direction requires manual review.', cursor, cursor)
    if not count:
        raise invalid('Opening-tag output contains no speaker passages.', 0)
    parts = []
    start = 0
    for pos, closer in insertions:
        parts.extend((body[start:pos], closer))
        start = pos
    parts.append(body[start:])
    body = ''.join(parts)
    problems = tag_errors(body)
    if problems:
        raise ValueError('Opening-tag conversion requires review: ' + '; '.join(problems[:3]))
    return body.strip()


def normalize_opening_tag_response(prompt: str, response: str) -> str:
    return convert_opening_tags(response) if FORMAT_MARKER in (prompt or '') else response
