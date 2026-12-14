"""Per-series naming patterns read from a series' own FastShare uploads.

A person looking for a missing episode searches the bare series title, reads
the file names and sees how that uploader numbers the episodes ("Zapadakov
105", "Heartland 3 serie 7 dil", running numbers across seasons). This module
does the same, deterministically:

1. ``read_title`` splits one file name into the series title, the numbers and
   their markers. Words between the series title and the numbers mean another
   identity ("Arabela se vraci E14" for Arabela) and are never read further.
2. ``derive`` groups the readings of one series by naming shape and tries the
   templates below on each group. A template is accepted for a group only
   when every file of the group fits it, its numbers form a near-contiguous
   run inside the catalog layout, durations fit the catalog runtimes, catalog
   episode titles found in names agree, and no other template fits the same
   group differently. Anything else is kept as an ambiguous group with its
   candidates.
3. ``pattern_episode_title`` applies a stored pattern to a file name for one
   episode. The ordinary matcher then checks the result as "<series> SxxEyy",
   so quality, transfer and repair accept exactly the same files.

Templates (never a guessed season):

* ``season_episode``: a stated season and episode ("serie 2 dil 5", "S2 E5").
* ``hundreds``: "105" is season 1 episode 5, "213" season 2 episode 13.
* ``running``: numbers run across seasons in catalog order. Proven only when
  the group has numbers beyond the first season.
* ``fixed_season``: bare numbers of one stated season. Only from an approved
  rule (``rules/fastshare-lookup.json``), never derived on its own.

A pattern decides only which episode a file names. Czech audio is verified by
the ordinary audio checks afterwards.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from .episodes import EPISODE_CODE_RE, normalize, runtime_acceptable, series_aliases

PATTERN_REVISION = 1
TEMPLATES = ('season_episode', 'hundreds', 'running', 'fixed_season')
DERIVED_TEMPLATES = ('season_episode', 'hundreds', 'running')
EPISODE_WORDS = frozenset({'e', 'ep', 'epizoda', 'epizody', 'episode', 'dil', 'dily', 'cast', 'part', 'pt'})
SEASON_WORDS = frozenset({'s', 'serie', 'series', 'seria', 'season', 'sezona', 'rada', 'rocnik'})
FILLER = frozenset({'avi', 'wmv', 'm4v', 'mpg', 'ts', 'hd', 'sd', 'dvdrip', 'tvrip', 'pal', 'www', 'a'})
YEAR_RE = re.compile(r'\b(?:19|20)\d{2}\b')
MIN_COVERAGE = 0.5
MIN_RUNTIME_FIT = 0.8
MAX_AMBIGUOUS_TITLES = 12


@dataclass(frozen=True)
class Reading:
    """What one file name states, after the series title."""
    shape: str               # e.g. "S E", "N", "E", "N|lead"
    season: int | None
    numbers: tuple[int, ...]
    tail: str                # words after the numbers (often the episode name)


def _tokens(value):
    for token in value.split():
        match = re.fullmatch(r'(e|ep|s|r)(\d{1,4})', token)
        if match:
            yield ('marker', 'e' if match[1] in ('e', 'ep') else 's')
            yield ('number', int(match[2]))
        elif token.isdigit() and len(token) <= 4:
            yield ('number', int(token))
        else:
            yield ('word', token)


def _alias_split(aliases, value):
    for alias in aliases:
        found = re.search(rf'(?:^| ){re.escape(alias)}(?: |$)', value)
        if found:
            return value[:found.start()].strip(), value[found.end():].strip()
    return None


def read_title(aliases, title: str) -> Reading | None:
    """The numbering a file name states after one of the series titles.

    ``aliases`` are normalized series titles, longest first. None when the
    name has no series title, carries an SxxEyy code (the ordinary matcher
    reads those), states no number, or has other words before the numbers.
    """
    if EPISODE_CODE_RE.search(title):
        return None
    value = ' '.join(t for t in YEAR_RE.sub(' ', normalize(title)).split() if t not in FILLER)
    split = _alias_split(aliases, value)
    if split is None:
        return None
    lead, rest = split
    lead_number = None
    if lead:
        if not re.fullmatch(r'\d{1,3}', lead):
            return None
        lead_number = int(lead)
    season, numbers, shape, pending, tail = None, [], [], None, []
    tokens = list(_tokens(rest))
    index = 0
    while index < len(tokens):
        kind, value = tokens[index]
        if kind == 'word' and value in EPISODE_WORDS | SEASON_WORDS and not tail:
            role = 's' if value in SEASON_WORDS else 'e'
            following = tokens[index + 1] if index + 1 < len(tokens) else None
            if shape and shape[-1] == 'N' and tokens[index - 1][0] == 'number' and pending is None:
                # "5 dil", "2 serie": the marker follows its number.
                if role == 's':
                    if season is not None:
                        return None
                    season = numbers.pop()
                shape[-1] = 'E' if role == 'e' else 'S'
            elif following and following[0] == 'number':
                pending = role
            index += 1
            continue
        if kind == 'marker' and not tail:
            pending = value
            index += 1
            continue
        if kind == 'number' and not tail:
            if pending == 's':
                if season is not None:
                    return None
                season = value
                shape.append('S')
            else:
                numbers.append(value)
                shape.append('E' if pending == 'e' else 'N')
            pending = None
            index += 1
            continue
        if kind == 'word' and not numbers and season is None:
            return None  # another identity: words between the title and the numbers
        tail.append(str(value))
        index += 1
    if lead_number is not None:
        if numbers:
            return None
        numbers.append(lead_number)
        shape.append('N|lead')
    if not numbers:
        return None
    return Reading(' '.join(shape), season, tuple(numbers), ' '.join(tail))


def layout_of(catalog_rows) -> dict[int, int]:
    """Season -> number of episodes, from the catalog rows of one series."""
    sizes = {}
    for row in catalog_rows:
        sizes[int(row['season'])] = max(sizes.get(int(row['season']), 0), int(row['episode']))
    return dict(sorted(sizes.items()))


def interpret(template: str, reading: Reading, sizes: dict[int, int], season: int | None = None):
    """(season, episode) a reading names under one template, or None."""
    if template == 'season_episode':
        if reading.season is None or len(reading.numbers) != 1:
            return None
        number = reading.numbers[0]
        return (reading.season, number) if 1 <= number <= sizes.get(reading.season, 0) else None
    if reading.season is not None or len(reading.numbers) != 1:
        return None
    number = reading.numbers[0]
    if template == 'hundreds':
        if number < 101:
            return None
        found, episode = divmod(number, 100)
        return (found, episode) if 1 <= episode <= sizes.get(found, 0) else None
    if template == 'running':
        for found, size in sizes.items():
            if number <= size:
                return (found, number) if number >= 1 else None
            number -= size
        return None
    if template == 'fixed_season':
        return (season, number) if season in sizes and 1 <= number <= sizes[season] else None
    return None


def _catalog_titles(catalog_rows):
    titles = {}
    for row in catalog_rows:
        title = normalize(row.get('episode_title') or row.get('episode_name') or '')
        if len(title) >= 6 and title != normalize(row.get('series_title') or ''):
            titles[(int(row['season']), int(row['episode']))] = title
    return titles


def _title_check(tail, assigned, titles):
    """+1 when the name carries the assigned episode's title, -1 for another's."""
    if not tail:
        return 0
    padded = f' {tail} '
    named = {key for key, title in titles.items() if f' {title} ' in padded}
    if not named:
        return 0
    return 1 if assigned in named else -1


def derive(catalog_rows, rows) -> dict:
    """Verified patterns and ambiguous groups for one series.

    ``rows`` are sanitized search rows (source_id, title, duration_sec, ...).
    The result holds only templates, shapes and source ids; no URLs.
    """
    if not catalog_rows:
        return dict(revision=PATTERN_REVISION, patterns=[], ambiguous=[], unread=0)
    from .models import Episode
    sizes = layout_of(catalog_rows)
    episodes = {(int(r['season']), int(r['episode'])): Episode.from_dict(r) for r in catalog_rows}
    first = next(iter(episodes.values()))
    aliases = sorted({normalize(a) for a in series_aliases(first) if normalize(a)}, key=len, reverse=True)
    titles = _catalog_titles(catalog_rows)
    groups = defaultdict(list)
    unread = fixed = 0
    for row in rows:
        reading = read_title(aliases, row['title'])
        if reading is None:
            unread += 1
            continue
        if len(sizes) == 1 and reading.season is None:
            # A bare number in a single-season catalog: the fixed layout rule
            # (layout_episode_title) already decides it, with its own checks.
            fixed += 1
            continue
        groups[reading.shape].append((row, reading))
    patterns, ambiguous = [], []
    for shape, members in sorted(groups.items()):
        verdicts = {}
        reasons = {}
        for template in DERIVED_TEMPLATES:
            verdict, reason = _verify(template, members, sizes, episodes, titles)
            if verdict:
                verdicts[template] = verdict
            else:
                reasons[template] = reason
        distinct = {tuple(sorted(v['assigned'].items())) for v in verdicts.values()}
        if len(verdicts) == 1 or (verdicts and len(distinct) == 1):
            template = min(verdicts, key=DERIVED_TEMPLATES.index)
            verdict = verdicts[template]
            patterns.append(dict(shape=shape, template=template, files=len(members),
                                 episodes=len(set(verdict['assigned'].values())),
                                 title_confirmations=verdict['confirmed'],
                                 examples=[dict(source_id=s, identity=i) for s, i in
                                           sorted(verdict['assigned'].items(), key=lambda x: x[1])[:20]]))
        elif members:
            ambiguous.append(dict(shape=shape, files=len(members),
                                  reasons=reasons if not verdicts else dict(conflict=sorted(verdicts)),
                                  titles=[m[0]['title'] for m in members[:MAX_AMBIGUOUS_TITLES]],
                                  source_ids=[m[0]['source_id'] for m in members[:MAX_AMBIGUOUS_TITLES]]))
    patterns = _drop_conflicts(patterns, ambiguous)
    return dict(revision=PATTERN_REVISION, season_sizes={str(k): v for k, v in sizes.items()},
                patterns=patterns, ambiguous=ambiguous, unread=unread, fixed_rule=fixed)


def _verify(template, members, sizes, episodes, titles):
    assigned, numbers, fits, confirmed = {}, [], 0, 0
    for row, reading in members:
        key = interpret(template, reading, sizes)
        if key is None:
            return None, 'outside_layout'
        if key not in episodes:
            # A gap in the catalog: the file cannot be checked, so it never fits.
            numbers.append(reading.numbers[0])
            continue
        if _title_check(reading.tail, key, titles) < 0:
            return None, 'episode_title_conflict'
        confirmed += _title_check(reading.tail, key, titles) > 0
        if runtime_acceptable(episodes[key], row.get('duration_sec')):
            fits += 1
            assigned[row['source_id']] = f'{episodes[key].series_id}:{key[0]}:{key[1]}'
        numbers.append(reading.numbers[0])
    distinct = sorted(set(numbers))
    if len(set(assigned.values())) < 2 and not confirmed:
        return None, 'single_episode'
    if fits < MIN_RUNTIME_FIT * len(members):
        return None, 'runtime'
    if template == 'running':
        # Numbers beyond the first season prove running numbering; inside it,
        # only catalog episode titles in the names can tell season 1 apart.
        if len(sizes) < 2 or (max(distinct) <= next(iter(sizes.values())) and confirmed < 2):
            return None, 'running_unproven'
        span = max(distinct) - min(distinct) + 1
    elif template == 'hundreds':
        keys = sorted(interpret(template, r, sizes) for _, r in members)
        span = sum(max(e for s, e in keys if s == season) - min(e for s, e in keys if s == season) + 1
                   for season in {s for s, _ in keys})
        distinct = sorted(set(keys))
    else:
        keys = sorted({interpret(template, r, sizes) for _, r in members})
        span = sum(max(e for s, e in keys if s == season) - min(e for s, e in keys if s == season) + 1
                   for season in {s for s, _ in keys})
        distinct = keys
    if len(distinct) / span < MIN_COVERAGE:
        return None, 'not_contiguous'
    return dict(assigned=assigned, confirmed=confirmed), None


def _drop_conflicts(patterns, ambiguous):
    """One file names one episode: patterns that disagree on a file are dropped."""
    owners = defaultdict(set)
    for index, pattern in enumerate(patterns):
        for example in pattern['examples']:
            owners[example['source_id']].add(index)
    clash = {i for ids in owners.values() if len(ids) > 1 for i in ids}
    for index in sorted(clash):
        ambiguous.append(dict(shape=patterns[index]['shape'], files=patterns[index]['files'],
                              reasons=dict(conflict=['file_claimed_twice']), titles=[], source_ids=[]))
    return [p for i, p in enumerate(patterns) if i not in clash]


def signature(attached) -> str:
    """A short stable id of the patterns an episode carries."""
    return hashlib.sha256(json.dumps(sorted(attached)).encode()).hexdigest()[:12]


def attachable(entry) -> list:
    """The patterns an Episode carries, as plain lists for catalog metadata."""
    sizes = [[int(k), int(v)] for k, v in sorted((entry.get('season_sizes') or {}).items(), key=lambda x: int(x[0]))]
    return [[p['shape'], p['template'], int(p.get('season') or 0), sizes]
            for p in entry.get('patterns', ()) if p.get('template') in TEMPLATES]


def pattern_episode_title(episode, title: str) -> str | None:
    """'<series> SxxEyy' when a stored pattern reads ``title`` as this episode."""
    patterns = getattr(episode, 'lookup_patterns', ())
    if not patterns:
        return None
    aliases = sorted({normalize(a) for a in series_aliases(episode) if normalize(a)}, key=len, reverse=True)
    reading = read_title(aliases, title)
    if reading is None:
        return None
    for shape, template, season, sizes in patterns:
        if shape == reading.shape and interpret(template, reading, dict(sizes), season or None) == (
                episode.season, episode.number):
            return f'{episode.series_title} {episode.code}'
    return None


def coverage(entries) -> dict:
    """Per template: series and episodes its verified patterns cover."""
    series, episodes = Counter(), Counter()
    for entry in entries:
        for pattern in entry.get('patterns', ()):
            series[pattern['template']] += 1
            episodes[pattern['template']] += pattern.get('episodes', 0)
    return {t: dict(series=series[t], episodes=episodes[t]) for t in sorted(series)}
