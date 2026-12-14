"""Durable registry of every FastShare file checked for an episode.

A preparation run used to keep only the source it selected (the reserve
manifest) and forget every other file it had inspected. The next upload of
the same episode, for another account or in a better quality, had to search
again. The registry keeps, per catalog episode:

* every file that matched the episode by name, with its FastShare file id,
  public detail page, file name, size, duration and resolution, the search
  query and the public search page it came from;
* the verdict of the checks: ``verified`` (Czech audio, the best one is
  ``best``), ``matched`` (name, length and quality fit, audio not checked
  yet), ``rejected`` with the reason (other audio language, other episode,
  length, quality, no video), ``unreadable`` or ``gone`` (the file is no
  longer on FastShare);
* the series naming pattern the file was found under.

It lives in the lookup state file next to the per-series rows, the patterns
and the analysis queue: one store, written only by the preparation
coordinator. Workers return their verdicts in the result record.

Before a stored source is used again, the provider finds it by file name in
the FastShare search (the same check a transfer makes). A vanished file is
marked ``gone`` and a new search starts.

Entries hold public data only. Session hashes, download and sample URLs are
never stored; ``assert_public`` refuses a payload that contains one.

Keys are catalog identities: ``<series_id>:<season>:<episode>`` for series
episodes. Film uploaders use ``film:<catalog id>`` in the same format.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from urllib.parse import urlsplit

from .media import fastshare
from .quality import resolution_label, resolution_rank

REGISTRY_REVISION = 1
MAX_CANDIDATES = 16
SEARCH_PAGE = 'https://fastshare.cloud/{slug}/s'
STATUSES = ('verified', 'matched', 'rejected', 'unreadable', 'gone')
USABLE = ('verified', 'matched')
# Rejections that stay true for the same file under the same matcher and audio
# rules; discovery does not inspect such a file again.
FINAL_REJECTIONS = ('non_czech_audio', 'name_mismatch', 'runtime_mismatch', 'low_quality', 'no_video')
CANDIDATE_FIELDS = ('source_id', 'url', 'title', 'size_bytes', 'duration_sec', 'width', 'height')
_SECRET_RE = re.compile(r'download\.php|[?&]hash=|sample_url|download_url', re.IGNORECASE)


def search_page(query: str | None) -> str | None:
    """The public FastShare search page for a query (fastshare.cloud/<slug>/s)."""
    slug = re.sub(r'[^a-z0-9]+', '-', fastshare.search_term(query or '').casefold()).strip('-')
    return SEARCH_PAGE.format(slug=slug) if slug else None


def _public_url(url) -> bool:
    parts = urlsplit(str(url or ''))
    return fastshare.stable_detail_url(url) or (
        parts.scheme == 'https' and parts.netloc == 'sdilej.cz' and not parts.query and not parts.fragment)


def verdict(candidate, status: str, reason: str) -> dict:
    """A worker's public record of one checked file; never its media URLs."""
    data = candidate if isinstance(candidate, dict) else candidate.to_dict()
    row = {k: data.get(k) for k in CANDIDATE_FIELDS}
    row.update(status=status, reason=reason, query=data.get('query'))
    if status in ('verified', 'rejected') and data.get('audio_language'):
        row.update(audio_language=data['audio_language'],
                   language_probability=round(float(data.get('language_probability') or 0), 4))
    evidence = data.get('match_evidence') or {}
    if evidence:
        row['naming'] = ('season_episode' if evidence.get('episode_code_match')
                         else 'numbering_alias' if evidence.get('numbering_alias')
                         else 'episode_title' if evidence.get('episode_title_match') else 'other')
    return row


def assert_public(payload) -> None:
    text = json.dumps(payload, ensure_ascii=False)
    if _SECRET_RE.search(text):
        raise ValueError('Source registry payload carries a media link or session hash')


class SourceRegistry:
    """The ``sources`` section of the lookup state."""

    def __init__(self, entries: dict | None = None):
        self.entries = {k: v for k, v in (entries or {}).items() if isinstance(v, dict)}

    # -- writes (coordinator only) -------------------------------------------------
    def _entry(self, episode) -> dict:
        entry = dict(self.entries.get(episode.identity) or {})
        entry.update(series_id=episode.series_id, season=episode.season, episode=episode.number,
                     series_title=episode.series_title)
        entry.setdefault('candidates', {})
        return entry

    def observe(self, episode, verdicts, now: datetime, *, rules: str) -> int:
        """Merge the verdicts of one preparation attempt; returns the rows stored."""
        if not verdicts:
            return 0
        entry = self._entry(episode)
        candidates = dict(entry['candidates'])
        stored = 0
        for row in verdicts:
            source_id = str(row.get('source_id') or '')
            if (not source_id or row.get('status') not in STATUSES or not _public_url(row.get('url'))
                    or '://' in str(row.get('title') or '')):
                continue
            old = candidates.get(source_id, {})
            new = {k: row.get(k) if row.get(k) is not None else old.get(k) for k in CANDIDATE_FIELDS}
            new.update(status=row['status'], reason=row.get('reason'), checked_at=now.isoformat(),
                       first_seen=old.get('first_seen') or now.isoformat(), rules=rules,
                       quality=resolution_label(new.get('width') or 0, new.get('height') or 0))
            if row['status'] == 'matched' and old.get('status') in ('verified', 'rejected') \
                    and old.get('size_bytes') == new.get('size_bytes') and old.get('rules') == rules:
                # An unchecked sighting never erases an earlier verdict on the same file.
                new.update(status=old['status'], reason=old.get('reason'), checked_at=old.get('checked_at'))
            for key in ('audio_language', 'language_probability'):
                if row.get(key) is not None:
                    new[key] = row[key]
                elif old.get(key) is not None and new['status'] == old.get('status'):
                    new[key] = old[key]
            query = row.get('query') or old.get('query')
            if query:
                new.update(query=query, search_page=search_page(query))
            if row.get('naming') or old.get('naming'):
                new['naming'] = row.get('naming') or old.get('naming')
            candidates[source_id] = new
            stored += 1
        entry['candidates'] = candidates
        self._finish(episode.identity, entry, now)
        return stored

    def select(self, episode, selected: dict, now: datetime, *, rules: str) -> None:
        """The source a preparation published becomes the entry's best one."""
        row = verdict(selected, 'verified', 'czech_audio')
        self.observe(episode, [row], now, rules=rules)
        entry = dict(self.entries[episode.identity])
        if row['source_id'] in entry['candidates']:
            entry['best'] = row['source_id']
            self._finish(episode.identity, entry, now)

    def note_pattern(self, episode, row: dict, template: str, now: datetime, *, rules: str) -> None:
        """A file that a verified series pattern assigns to this episode."""
        found = dict(row, naming=template)
        self.observe(episode, [dict(verdict(found, 'matched', 'series_pattern'), naming=template)], now, rules=rules)

    def _finish(self, identity: str, entry: dict, now: datetime) -> None:
        candidates = entry['candidates']
        best = entry.get('best')
        if best not in candidates or candidates[best]['status'] != 'verified':
            verified = [c for c in candidates.values() if c['status'] == 'verified']
            best = max(verified, key=_quality_key)['source_id'] if verified else None
        entry['best'] = best
        if len(candidates) > MAX_CANDIDATES:
            keep = sorted(candidates.values(), key=lambda c: (
                c['source_id'] != best, c['status'] not in USABLE, c['status'] == 'gone',
                -_quality_key(c)[0], c.get('checked_at') or ''))[:MAX_CANDIDATES]
            candidates = {c['source_id']: c for c in keep}
        entry['candidates'] = dict(sorted(candidates.items()))
        entry['updated_at'] = now.isoformat()
        entry['revision'] = REGISTRY_REVISION
        self.entries[identity] = entry

    def seed(self, rows, now: datetime, *, rules: str, episode_from) -> int:
        """Import published FastShare reserve rows that the registry lacks."""
        added = 0
        for row in rows:
            selected = row.get('selected') or {}
            if not fastshare.is_fastshare(selected) or selected.get('language_tier') != 'czech_audio':
                continue
            episode = episode_from(row['episode'])
            entry = self.entries.get(episode.identity) or {}
            if entry.get('candidates', {}).get(selected['source_id'], {}).get('status') == 'verified':
                continue
            self.select(episode, selected, now, rules=rules)
            added += 1
        return added

    # -- reads ---------------------------------------------------------------------
    def usable(self, identity: str) -> list[dict]:
        """Stored files to re-check before a new search, the best first."""
        entry = self.entries.get(identity) or {}
        best = entry.get('best')
        rows = [c for c in entry.get('candidates', {}).values() if c['status'] in USABLE]
        rows.sort(key=lambda c: (c['source_id'] != best, c['status'] != 'verified',
                                 tuple(-v for v in _quality_key(c))))
        return [dict({k: c.get(k) for k in CANDIDATE_FIELDS}, query=c.get('query'), filename=c.get('title'))
                for c in rows]

    def rejections(self, identity: str, rules: str) -> dict[str, tuple[int | None, str]]:
        """Files rejected for good under the current rules: id -> (size, reason)."""
        entry = self.entries.get(identity) or {}
        return {c['source_id']: (c.get('size_bytes'), c['reason'])
                for c in entry.get('candidates', {}).values()
                if c['status'] == 'rejected' and c.get('reason') in FINAL_REJECTIONS and c.get('rules') == rules}

    def summary(self) -> dict:
        statuses = {s: 0 for s in STATUSES}
        for entry in self.entries.values():
            for row in entry.get('candidates', {}).values():
                statuses[row['status']] = statuses.get(row['status'], 0) + 1
        return dict(revision=REGISTRY_REVISION, episodes=len(self.entries),
                    with_best=sum(1 for e in self.entries.values() if e.get('best')),
                    files=sum(statuses.values()), by_status=statuses)


def _quality_key(row) -> tuple[int, int]:
    return resolution_rank(row.get('width') or 0, row.get('height') or 0), int(row.get('size_bytes') or 0)


def episode_sources(payload: dict, identity: str) -> dict | None:
    """Read helper for other uploaders: one identity's entry from a lookup state payload."""
    return (payload.get('sources') or {}).get(identity)


SDILEJ_MANIFEST = 'manifests/selected-episodes.jsonl'


def stored_sources(root, identities=None) -> dict[str, dict]:
    """Every stored source of the given episodes, for any uploader.

    FastShare files come from the registry; Sdílej sources prepared earlier
    come from the reserve manifest, which already keeps them durably. Both are
    read, nothing is copied between the two stores.
    """
    from pathlib import Path
    from .lookup import LOOKUP_STATE
    root = Path(root)
    wanted = set(identities) if identities else None
    result: dict[str, dict] = {}
    path = root / LOOKUP_STATE
    payload = json.loads(path.read_text()) if path.exists() else {}
    for identity, entry in (payload.get('sources') or {}).items():
        if wanted is None or identity in wanted:
            result.setdefault(identity, {})['fastshare'] = entry
    manifest = root / SDILEJ_MANIFEST
    if manifest.exists():
        for line in manifest.read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            identity = row.get('identity')
            selected = row.get('selected') or {}
            if (wanted is not None and identity not in wanted) or fastshare.is_fastshare(selected):
                continue
            result.setdefault(identity, {})['sdilej'] = {
                k: selected.get(k) for k in (*CANDIDATE_FIELDS, 'audio_language', 'language_tier')}
    return result


def main(argv=None) -> int:
    """Print the stored sources of episodes: ``python -m sdilej_serialy.source_registry 195:1:1``."""
    import argparse
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument('identities', nargs='*', help='<series_id>:<season>:<episode>; none prints a summary')
    parser.add_argument('--root', default='.')
    args = parser.parse_args(argv)
    found = stored_sources(args.root, args.identities or None)
    if not args.identities:
        fastshare_entries = {k: v['fastshare'] for k, v in found.items() if 'fastshare' in v}
        print(json.dumps(dict(fastshare=SourceRegistry(fastshare_entries).summary(),
                              sdilej_episodes=sum('sdilej' in v for v in found.values())), indent=2))
    else:
        print(json.dumps(found, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
