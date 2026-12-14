"""One cheap FastShare title search per series orders source discovery.

The probe is a scheduling hint only. Every episode still needs an exact
filename match and speech verification of its original before publication.
Series with Czech-looking files are explored first; foreign series without
any are deferred instead of spending several searches on every episode.
"""
import re
from datetime import datetime, timedelta

from .episodes import normalize, series_aliases
from .language_hints import audio_language_hint, search_hint_rank
from .models import Episode
from .search_health import SearchUnavailable

PROBE_REVISION = 1
# Each probe is one search page per distinct title; keep a run's startup short.
PROBE_BUDGET = 80
CZECH_TTL = timedelta(days=14)
DEFER_TTL = timedelta(days=7)
DOMESTIC_LANGUAGES = ('cs', 'sk')


# Any episode marker after the series title: S01E02, 1x02, E02, "dil 2", 02.
EPISODE_MARKER = re.compile(r'\b(?:s\d{1,2} ?e\d{1,3}|\d{1,2}x\d{1,3}|ep? ?\d{1,3}|dil \d{1,3}|\d{1,3})\b')


def _episode_of(alias, value):
    """The name starts with the series title and then names an episode."""
    found = alias and re.match(rf'^(?:(?P<lead>\d{{1,3}}) )?{re.escape(alias)}(?: (?P<rest>.*))?$', value)
    return bool(found) and bool(found['lead'] or EPISODE_MARKER.search(found['rest'] or ''))


def _contains(alias, title):
    return bool(alias) and re.search(rf'(?:^| ){re.escape(alias)}(?: |$)', title) is not None


def czech_file(metadata, title):
    """A file of the series whose name suggests Czech audio.

    A translated Czech series title is evidence too: such files are mostly
    dubbed releases. Subtitle or foreign-language labels are not.
    """
    episode = Episode.from_dict(metadata)
    value = normalize(title)
    czech_title = normalize(episode.series_title)
    original = normalize(episode.series_original_title or '')
    aliases = [normalize(alias) for alias in series_aliases(episode)]
    if not any(_episode_of(alias, value) for alias in aliases):
        return None
    if audio_language_hint(title) == 'cs':
        return True
    translated = czech_title != original and _contains(czech_title, value)
    return translated and search_hint_rank(title) != 2


def probe_series(provider, metadata, now):
    """Search each distinct title once and count Czech-looking series files."""
    episode = Episode.from_dict(metadata)
    terms = dict.fromkeys(normalize(t) for t in (episode.series_title, episode.series_original_title) if t)
    matched = czech = 0
    for term in terms:
        candidates, _, _ = provider._api_search(term, 1)
        for candidate in candidates:
            found = czech_file(metadata, candidate.title)
            matched += found is not None
            czech += bool(found)
    return dict(revision=PROBE_REVISION, at=now.isoformat(), matched=matched, czech=czech)


def fresh(record, now):
    if not record or record.get('revision') != PROBE_REVISION:
        return False
    ttl = CZECH_TTL if record.get('czech') else DEFER_TTL
    return datetime.fromisoformat(record['at']) + ttl > now


def schedule(provider, records, catalog, now, *, budget=PROBE_BUDGET, proven=frozenset()):
    """Probe unprobed series in catalog order; return (czech, deferred) ids.

    A domestic series, a requested one or one that already produced a
    verified source is never deferred by a missing search result.
    """
    first = {}
    for metadata in catalog:
        first.setdefault(metadata['series_id'], metadata)
    probed = 0
    for series_id, metadata in first.items():
        if probed >= budget:
            break
        if fresh(records.get(str(series_id)), now):
            continue
        try:
            records[str(series_id)] = probe_series(provider, metadata, now)
        except SearchUnavailable:
            break
        except Exception as error:  # noqa: BLE001 - a hint must not stop discovery
            print(f'series_probe_failed series={series_id} error={type(error).__name__}', flush=True)
            break
        probed += 1
    czech, deferred = set(), set()
    for series_id, metadata in first.items():
        record = records.get(str(series_id))
        if not fresh(record, now):
            continue
        if record['czech']:
            czech.add(series_id)
        elif (metadata.get('original_language') or '') not in ('', *DOMESTIC_LANGUAGES) \
                and series_id not in proven:
            deferred.add(series_id)
    if probed:
        print(f'series_probe probed={probed} czech={len(czech)} deferred={len(deferred)}', flush=True)
    return czech, deferred
