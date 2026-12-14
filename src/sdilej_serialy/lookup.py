"""Series-wide FastShare lookup for episodes the per-episode search missed.

The per-episode search asks for "<series> SxxEyy" and the bare series title.
Many uploads use other names, and the bare title of a long series returns
more pages than one episode may read. This module adds a bounded lookup:

* every search result page is shared by all episodes of the same series,
  within a run (single-flight memo in the provider) and across runs (the
  sanitized rows kept in the lookup state);
* the bare-title pages are read further with a persistent cursor, a few
  pages per missed episode, so a long series is read over several runs
  without blocking the reserve;
* each miss is classified: the search was not read to the end, a file names
  the episode but under another identity, files of the series exist but not
  for this number, the series has no file at all, or the search failed;
* the coordinator alone writes the lookup state. Workers return their
  observations in the result record and never touch files.

Rows hold only public data: the FastShare file id, the stable detail URL,
the file name, its size, duration and resolution. Session hashes and
download links are never stored.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from .episodes import (EPISODE_CODE_RE, SEASONLESS_CODE_RE, episode_match, normalize,
                       runtime_acceptable, series_aliases)
from .media.models import MatchTier
from .models import Episode
from .source_registry import SourceRegistry, assert_public

# Bump when the lookup can find names an older lookup could not. Every
# older empty search ("no_matches") is re-evaluated once, whatever the
# number of seasons, without waiting for its daily backoff.
# 1: series-wide rows, deeper bare-title pages, approved lookup rules.
# 2: every page of the bare titles at once, per-series naming patterns.
LOOKUP_REVISION = 2
LOOKUP_STATE = 'state/fastshare-lookup.json'
SCHEMA_VERSION = 1
# The first miss of a series reads every page of its bare titles (Czech,
# original, shortened), as a person would; later misses reuse the rows.
# A larger result is read over further runs with the series cursor.
RESCUE_PAGES_PER_EPISODE = 25
MAX_TERM_PAGES = 25
MAX_SERIES_ROWS = 600
MAX_TITLE_LENGTH = 200
ROW_FIELDS = ('source_id', 'url', 'title', 'size_bytes', 'duration_sec', 'width', 'height')
# An identity collision: a file names this episode number, but the words
# before it are not this series (e.g. "Arabela se vraci E14" for Arabela).
# pattern_found: no file this run, but a verified series pattern now names
# the episode; the next run matches it. true_zero: every bare title was read
# to the end and no file names the series at all.
OUTCOMES = ('found', 'incomplete_search', 'identity_collision', 'numbering_gap', 'true_zero',
            'pattern_found', 'search_error')
QUEUE_OUTCOMES = ('identity_collision', 'numbering_gap', 'true_zero')


def sanitize_row(candidate) -> dict | None:
    """The public part of one search result; None for anything unexpected."""
    title = (candidate.title or '')[:MAX_TITLE_LENGTH]
    url = candidate.url or ''
    if (not str(candidate.source_id).startswith('fs-') or '://' in title
            or not url.startswith('https://fastshare.cloud/') or '?' in url or '#' in url):
        return None
    return dict(source_id=candidate.source_id, url=url, title=title,
                size_bytes=candidate.size_bytes, duration_sec=candidate.duration_sec,
                width=candidate.width or 0, height=candidate.height or 0)


def safe_row(row) -> bool:
    return (isinstance(row, dict) and set(row) == set(ROW_FIELDS)
            and isinstance(row['source_id'], str) and re.fullmatch(r'fs-\d+', row['source_id']) is not None
            and isinstance(row['url'], str) and row['url'].startswith('https://fastshare.cloud/')
            and '?' not in row['url'] and '#' not in row['url']
            and isinstance(row['title'], str) and '://' not in row['title']
            and len(row['title']) <= MAX_TITLE_LENGTH)


def _words(value):
    return f' {normalize(value)} '


def series_row(episode: Episode, title: str) -> bool:
    """A result whose name contains one of the series' titles as words."""
    value = _words(title)
    return any(alias and f' {alias} ' in value for alias in {normalize(a) for a in series_aliases(episode)})


def numbers_named(episode: Episode, title: str) -> set[tuple[int | None, int]]:
    """(season, episode) pairs a file name states; season None when absent."""
    found = set()
    for match in EPISODE_CODE_RE.finditer(title):
        found.add((int(match['season'] or match['sx']), int(match['episode'] or match['ex'])))
    if not found:
        for match in SEASONLESS_CODE_RE.finditer(title):
            found.add((None, int(match['number'])))
    return found


def classify(episode: Episode, rows, *, complete: bool, error: str | None = None) -> dict:
    """Why one episode has no accepted file, from the rows its series showed."""
    if error:
        return dict(outcome='search_error', error=error)
    matched = [r for r in rows if episode_match(episode, r['title'])[0] in (MatchTier.STRONG, MatchTier.SOLID)]
    if matched:
        fitting = [r for r in matched if runtime_acceptable(episode, r.get('duration_sec'))]
        return dict(outcome='found', matched=len(matched), runtime_fit=len(fitting))
    of_series = [r for r in rows if series_row(episode, r['title'])]
    collisions = []
    for row in of_series:
        named = numbers_named(episode, row['title'])
        if (episode.season, episode.number) in named or (None, episode.number) in named:
            collisions.append(row['source_id'])
    if collisions:
        return dict(outcome='identity_collision', series_rows=len(of_series), collisions=collisions[:10])
    if not complete:
        return dict(outcome='incomplete_search', series_rows=len(of_series))
    if of_series:
        return dict(outcome='numbering_gap', series_rows=len(of_series))
    return dict(outcome='true_zero', series_rows=0)


def harvest_terms(episode: Episode) -> list[str]:
    """Bare titles a person would also try: before a colon or dash, no article."""
    terms = []
    for title in (episode.series_title, episode.series_original_title or ''):
        variants = [title]
        for cut in (':', ' - '):
            if cut in title:
                variants.append(title.split(cut)[0])
        words = title.split()
        if len(words) > 1 and words[0].casefold() in ('the', 'a', 'an'):
            variants.append(' '.join(words[1:]))
        for variant in variants[1:]:
            if len(normalize(variant)) >= 4 and variant.strip() not in terms:
                terms.append(variant.strip())
    return terms


def release_group(episode: Episode, title: str) -> str:
    """A deterministic naming-shape key: aliases and numbers abstracted."""
    value = _words(title)
    for alias in sorted({normalize(a) for a in series_aliases(episode)}, key=len, reverse=True):
        if alias:
            value = value.replace(f' {alias} ', ' A ')
    value = re.sub(r'\b(?:19|20)\d{2}\b', ' Y ', value)
    value = re.sub(r'\d+', '#', value)
    tokens = value.split()
    # Keep the shape up to the last number; trailing episode names vary.
    last = max((i for i, t in enumerate(tokens) if '#' in t), default=len(tokens) - 1)
    return ' '.join(tokens[:last + 1])[:60] or 'bare'


class LookupState:
    """The lookup state file. Only the preparation coordinator writes it."""

    def __init__(self, path: Path):
        self.path = path
        payload = json.loads(path.read_text()) if path.exists() else {}
        if payload.get('schema_version') != SCHEMA_VERSION:
            payload = {}
        self.series = payload.get('series', {})
        self.queue = payload.get('queue', {})
        self.sources = SourceRegistry(payload.get('sources'))

    def view(self, series_id) -> dict:
        """A read-only snapshot for workers; the coordinator replaces entries."""
        return self.series.get(str(series_id), {})

    def merge(self, episode: Episode, lookup: dict, now: datetime) -> None:
        key = str(episode.series_id)
        entry = dict(self.series.get(key, {}))
        rows = {r['source_id']: r for r in entry.get('rows', []) if safe_row(r)}
        for row in lookup.get('rows', []):
            if safe_row(row):
                rows.setdefault(row['source_id'], row)
        entry['rows'] = list(rows.values())[:MAX_SERIES_ROWS]
        cursors = dict(entry.get('cursors', {}))
        for term, cursor in (lookup.get('cursors') or {}).items():
            old = cursors.get(term, {})
            if cursor.get('next', 0) >= old.get('next', 0):
                cursors[term] = dict(next=int(cursor['next']), total=int(cursor['total']))
        entry['cursors'] = cursors
        misses = dict(entry.get('misses', {}))
        outcome = lookup.get('outcome')
        if outcome == 'found':
            misses.pop(episode.identity, None)
        elif outcome:
            misses[episode.identity] = dict(outcome=outcome, at=now.isoformat(),
                                            season=episode.season, episode=episode.number,
                                            queries=lookup.get('queries', [])[-12:])
        entry['misses'] = misses
        entry['updated_at'] = now.isoformat()
        # Replace, never mutate: workers may hold the previous snapshot.
        self.series[key] = entry

    def derive(self, series_id, catalog_rows, *, now: datetime | None = None, rules: str | None = None) -> dict:
        """Re-derive the series' naming patterns from its rows (coordinator).

        With ``rules`` every file a verified pattern assigns to an episode is
        also kept in the source registry, so later runs need no new search.
        """
        from . import series_patterns
        key = str(series_id)
        entry = self.series.get(key)
        if not entry or not catalog_rows:
            return {}
        rows = [r for r in entry.get('rows', []) if safe_row(r)]
        derived = series_patterns.derive(catalog_rows, rows)
        if rules is not None and now is not None:
            by_id = {r['source_id']: r for r in rows}
            by_identity = {f"{m['series_id']}:{m['season']}:{m['episode']}": m for m in catalog_rows}
            for pattern in derived['patterns']:
                for example in pattern['examples']:
                    row, metadata = by_id.get(example['source_id']), by_identity.get(example['identity'])
                    if row and metadata:
                        self.sources.note_pattern(Episode.from_dict(metadata), row, pattern['template'],
                                                  now, rules=rules)
        named = {e['identity'] for p in derived['patterns'] for e in p['examples']}
        misses = {i: (dict(m, outcome='pattern_found') if i in named and m['outcome'] != 'pattern_found' else m)
                  for i, m in entry.get('misses', {}).items()}
        self.series[key] = dict(entry, derived=derived, misses=misses)
        return derived

    def patterns(self, series_id) -> list:
        from . import series_patterns
        derived = self.series.get(str(series_id), {}).get('derived') or {}
        if derived.get('revision') != series_patterns.PATTERN_REVISION:
            return []
        return series_patterns.attachable(derived)

    def decorate(self, metadata: dict) -> dict:
        """Attach the series' verified patterns; a new pattern set re-queues its misses."""
        from . import series_patterns
        attached = self.patterns(metadata['series_id'])
        if not attached:
            return metadata
        revision = f"{metadata.get('lookup_rules_revision') or ''}+p{series_patterns.signature(attached)}"
        return dict(metadata, lookup_patterns=attached, lookup_rules_revision=revision)

    def resolved(self, episode: Episode) -> None:
        key = str(episode.series_id)
        entry = self.series.get(key)
        if entry and episode.identity in entry.get('misses', {}):
            misses = dict(entry['misses'])
            misses.pop(episode.identity)
            self.series[key] = dict(entry, misses=misses)

    def enqueue(self, catalog_by_series, rules_revision: str, now: datetime) -> None:
        """One queue item per series whose rule lookup ended without a file.

        The fingerprint changes when the missing episodes, the observed files
        or the approved rules change; an unchanged item is never analysed again.
        """
        queue = {}
        for key, entry in self.series.items():
            misses = {i: m for i, m in entry.get('misses', {}).items() if m['outcome'] in QUEUE_OUTCOMES}
            rows = catalog_by_series.get(int(key))
            if not misses or not rows:
                continue
            first = Episode.from_dict(rows[0])
            seasons = {}
            for metadata in rows:
                seasons.setdefault(str(metadata['season']), 0)
                seasons[str(metadata['season'])] = max(seasons[str(metadata['season'])], metadata['episode'])
            missing = sorted(misses)
            groups = {}
            for row in entry.get('rows', []):
                groups.setdefault(release_group(first, row['title']), []).append(row['source_id'])
            fingerprint = hashlib.sha256(json.dumps(
                [missing, sorted(r['source_id'] for r in entry.get('rows', [])), rules_revision,
                 (entry.get('derived') or {}).get('patterns', []),
                 first.series_title, first.series_original_title, seasons],
                ensure_ascii=False).encode()).hexdigest()[:20]
            ambiguous = (entry.get('derived') or {}).get('ambiguous', [])[:8]
            previous = self.queue.get(f'fastshare:{key}', {})
            queue[f'fastshare:{key}'] = dict(
                source='fastshare', series_id=int(key), series_title=first.series_title,
                series_original_title=first.series_original_title, season_sizes=seasons,
                missing=[dict(identity=i, outcome=misses[i]['outcome']) for i in missing],
                release_groups={g: ids[:20] for g, ids in sorted(groups.items())},
                ambiguous=ambiguous,
                fingerprint=fingerprint, rules_revision=rules_revision,
                queued_at=(previous.get('queued_at') if previous.get('fingerprint') == fingerprint
                           else now.isoformat()))
        self.queue = queue

    def save(self) -> None:
        payload = dict(schema_version=SCHEMA_VERSION, revision=LOOKUP_REVISION,
                       series=self.series, queue=self.queue, sources=self.sources.entries)
        assert_public(payload)
        temporary = self.path.with_suffix('.json.tmp')
        temporary.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=1) + '\n',
                             encoding='utf-8')
        temporary.replace(self.path)


def needs_lookup(record, metadata=None) -> bool:
    """An empty search is re-evaluated once by a newer lookup or new rules.

    It applies to every series, whatever its number of seasons, and does not
    wait for the daily backoff. The coordinator marks FastShare catalog rows
    with ``_lookup_revision``; other sources never take this path.
    """
    metadata = metadata or {}
    if record.get('reason') != 'no_matches' or metadata.get('_lookup_revision') != LOOKUP_REVISION:
        return False
    return (record.get('lookup_revision', 0) < LOOKUP_REVISION
            or (metadata.get('lookup_rules_revision') is not None
                and record.get('lookup_rules_revision') != metadata['lookup_rules_revision']))


def miss_class(record) -> str | None:
    """The kind of a failed preparation, for reports and the lookup queue."""
    reason = record.get('reason')
    if record.get('status') == 'prepared' or not reason:
        return None
    if reason == 'no_matches':
        return (record.get('lookup') or {}).get('outcome') or 'no_matches'
    if reason in ('source_search_unavailable', 'transient_search'):
        return 'search_error'
    if reason in ('verified_non_czech', 'inconclusive_audio', 'no_acceptable_original', 'no_verified_czech_match'):
        return 'audio'
    return 'other'


