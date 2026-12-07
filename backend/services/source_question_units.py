"""Conservative textual question boundaries shared by source consumers."""
from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace


# Bare numbered lines are often solution steps. These are deliberately not
# structural boundaries. Semantic extraction remains the consumer's job.
QUESTION_HEADING = re.compile(
    r"(?im)^\s*(?:(?:#{1,6}\s+)(?:(?:question|problem|q|题目?|第)\s*)?"
    r"|(?:(?:question|problem|q)\s*|第\s*))"
    r"(?P<number>\d+(?:\.\d+)*)\s*(?:题)?(?:\s*[.、):：-]\s*|\s+|(?=[（(])|$)"
    r"(?P<title>[^\n]*)$"
)

# The teacher's organized-question mode also permits ordinary exercise labels.
# Keep this opt-in: a numbered proof in a student's answer is not a question list.
NUMBERED_QUESTION_HEADING = re.compile(
    r"(?im)^[ \t]*(?:\*\*)?(?P<number>\d+(?:\.\d+)*)(?:[.、):：]|\*\*[.、):：])"
    r"(?:\*\*)?[ \t]+(?P<title>\S[^\n]*)$"
)

# A full exercise label such as 1.1.20 can bound a submission answer.
# Single integers and ordinary decimals are not section-qualified labels.
QUALIFIED_QUESTION_HEADING = re.compile(
    r"(?m)^[ \t]*(?P<number>\d+(?:\.\d+){2,})"
    r"(?:[ \t]*[:：、][ \t]*|\.(?:[ \t]+|$)|[ \t]+|(?=[（(])|$)(?P<title>[^\n]*)$"
)


# The outer standalone question label anchors a code answer. A Python comment
# such as "# Q4" within its fenced listing is part of the submitted source.
_PROGRAM_LABEL = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}[ \t]+)?(?P<bold>\*\*)?(?:question|problem|q|第)[ \t]*"
    r"(?P<number>\d+(?:\.\d+)*)(?:题)?(?(bold)\*\*)[ \t]*(?:[:：][ \t]*(?:programming(?: question)?|编程题)?)?[ \t]*(?P<title>)\r?$"
)
_FENCED_LISTING = re.compile(
    r"\r?\n(?:[ \t]*\r?\n)*[ \t]{0,3}(?P<fence>(?P<mark>[`~])(?P=mark){2,})[^`~\n\r]*\r?\n"
    r"[\s\S]*?^[ \t]{0,3}(?P=fence)(?P=mark)*[ \t]*\r?$", re.M,
)


def question_headings(text: str, *, numbered=False, qualified=False, programming_numbers=()):
    matches = list(QUESTION_HEADING.finditer(text))
    if numbered or qualified:
        starts = {match.start() for match in matches}
        pattern = NUMBERED_QUESTION_HEADING if numbered else QUALIFIED_QUESTION_HEADING
        matches.extend(match for match in pattern.finditer(text) if match.start() not in starts)
    if programming_numbers:
        labels, ends = [], []
        for label in _PROGRAM_LABEL.finditer(text):
            if label["number"] not in programming_numbers or ends and label.start() < ends[-1]:
                continue
            listing = _FENCED_LISTING.match(text, label.end())
            if listing:
                labels.append(label)
                ends.append(listing.end())
        if labels:
            # Drop headings in a verified listing and replace its outer label
            # with the exact original span, including optional Markdown bold.
            starts = [m.start() for m in labels]
            def outside_listing(match):
                at = match.start("number")
                index = bisect_right(starts, at) - 1
                return index < 0 or at >= ends[index]
            matches = [m for m in matches if outside_listing(m)] + labels
    return sorted(matches, key=lambda match: match.start())


@dataclass(frozen=True)
class SourceQuestionUnit:
    number: str
    text: str
    pages: tuple[int, ...]
    complete: bool
    closure: str
    previous_gap_page: int | None = None


def source_question_units(pages: dict[int, str], *, source_complete=False,
                          known_numbers: set[str] | None = None,
                          allow_repeated_numbers=False, numbered=False,
                          qualified=False, source_end_page: int | None = None,
                          check_opening=False, programming_numbers=(),
                          number_key: Callable[[str], str | None] = str) -> list[SourceQuestionUnit]:
    """Identify bounded source text, without inferring content or inventing IDs.

    Only a next explicit heading in contiguous saved pages closes a question.
    The final unit requires a confirmed end of the source. Adjacent same-number
    headings across pages continue that unit; a number returning after another
    question, gaps and unfinished tails stay incomplete. Callers may persist fragments,
    but must not generate/grade from an incomplete unit. An optional number_key
    identifies equivalent labels; None means no reliable boundary identity.
    """
    known_keys = {number_key(number) for number in known_numbers} - {None} if known_numbers is not None else None
    groups: list[list[int]] = []
    for page in sorted(pages):
        if not groups or groups[-1][-1] + 1 != page:
            groups.append([])
        groups[-1].append(page)
    records = []
    for group in groups:
        parts, offsets, offset = [], [], 0
        for page in group:
            text = pages[page]
            parts.append(text)
            offsets.append((page, offset, offset + len(text)))
            offset += len(text) + 2
        text = "\n\n".join(parts)
        matches, previous = [], None
        for match in question_headings(text, numbered=numbered, qualified=qualified, programming_numbers=programming_numbers):
            page = next(page for page, start, stop in offsets if start <= match.start("number") < stop)
            # Repeating a running question label on its continuation page is
            # not a new question. Keep the heading and body in the same span.
            key = number_key(match.group("number"))
            continuation = (key is not None and previous is not None and previous[0] == key
                            and previous[1] != page)
            if not continuation:
                matches.append((match, page))
            previous = (key, page)
        for index, (match, heading_page) in enumerate(matches):
            number = match.group("number")
            key = number_key(number)
            if known_keys is not None and key not in known_keys:
                continue
            following = matches[index + 1][0] if index + 1 < len(matches) else None
            end = following.start() if following else len(text)
            # An unknown numbered heading is still a boundary, but cannot
            # assert completeness against a known question set.
            next_key = number_key(following.group("number")) if following else None
            next_known = next_key is not None and (known_keys is None or next_key in known_keys)
            final = following is None and ((source_complete and len(groups) == 1)
                                           or group[-1] == source_end_page)
            closure = "next_heading" if next_known else "source_end" if final else "open"
            if check_opening and group[0] > 1 and closure != "open":
                # A label delimits text. After a gap it cannot certify a new
                # opening, regardless of how many other labels preceded it.
                closure = "unverified_opening"
            body = text[match.start():end].strip()
            unit_pages = tuple(page for page, start, stop in offsets if stop > match.start() and start < end)
            previous_gap_page = (group[0] - 1 if check_opening and index == 0
                                 and heading_page == group[0] and not text[:match.start()].strip() else None)
            records.append(SourceQuestionUnit(number, body, unit_pages,
                closure in {"next_heading", "source_end"}, closure, previous_gap_page))
    # Test material may list independent case groups under the same question
    # number. Keep the normal gap/end-of-source checks for each group.
    if allow_repeated_numbers:
        return records
    counts = Counter(number_key(unit.number) for unit in records)
    return [unit if counts[number_key(unit.number)] == 1 else
            replace(unit, complete=False, closure="repeated_heading") for unit in records]


@dataclass(frozen=True)
class SourcePageGroup:
    pages: tuple[int, ...]
    text: str
    complete: bool


def source_page_groups(pages: dict[int, str], *, source_complete=False, source_end_page=None,
                       numbered=True, check_opening=False, programming_numbers=(),
                       number_key: Callable[[str], str | None] = str) -> list[SourcePageGroup]:
    """Batch the questions on a page; retain adjoining continuation pages.

    Heading candidates only determine request boundaries, never question IDs
    or a required question count. The semantic extractor may return no questions
    from exposition, section headings or numbered proof steps. One-page
    lookahead closes the trailing candidate without a separate model request.
    """
    numbers = sorted(pages)
    if not numbers:
        return []
    end_page = source_end_page if source_end_page is not None else numbers[-1] if source_complete else None
    spans = []
    for number in numbers:
        if not spans or spans[-1][-1] + 1 != number:
            spans.append([])
        spans[-1].append(number)
    units = [unit for span in spans for unit in source_question_units(
        {number: pages[number] for number in span}, source_complete=span[-1] == end_page,
        allow_repeated_numbers=True, numbered=numbered, check_opening=check_opening,
        programming_numbers=programming_numbers, number_key=number_key)]
    parent = {number: number for number in numbers}

    def root(number):
        while parent[number] != number:
            number = parent[number]
        return number

    for unit in units:
        for left, right in zip(unit.pages, unit.pages[1:]):
            parent[root(right)] = root(left)
    for left, right in zip(numbers, numbers[1:]):
        if right != left + 1:
            continue
        heading = next(iter(question_headings(pages[right], numbered=numbered, programming_numbers=programming_numbers)), None)
        if heading is None or pages[right][:heading.start()].strip():
            # Unnumbered rubrics, answers and test cases also cross pages.
            # No new question boundary means the following text may continue
            # the previous page, even when neither page has a heading.
            parent[root(right)] = root(left)
    groups = {}
    for number in numbers:
        groups.setdefault(root(number), []).append(number)
    result = []
    for group in groups.values():
        members = set(group)
        touching = [unit for unit in units if members.intersection(unit.pages)]
        # A gap or unfinished tail is retained for manual review, not permission
        # to generate an answer from a potentially truncated question.
        closed = all(unit.complete for unit in touching) if touching else (
            group[-1] + 1 in pages or group[-1] == end_page)
        first = group[0]
        heading = next(iter(question_headings(pages[first], numbered=numbered, programming_numbers=programming_numbers)), None)
        if (first > 1 and first - 1 not in pages
                and (heading is None or pages[first][:heading.start()].strip())):
            # Parallel OCR may finish the continuation before its opening page.
            # Do not publish a group whose left boundary can still move.
            closed = False
        result.append(SourcePageGroup(tuple(group), "\n\n".join(pages[n] for n in group), closed))
    return result
