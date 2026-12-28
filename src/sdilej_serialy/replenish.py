"""Prepare new Czech originals from the cached catalog and append a queue reserve."""
from __future__ import annotations


import json
import os
import time
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sdilej_serialy.media.models import Candidate, LanguageTier, MatchTier

from .auth import source_login_with_retry
from .catalog import load_jsonl
from .dual import ACCOUNTS, load
from .episodes import display_name, episode_match, runtime_acceptable
from .git_state import GitCheckpointPersister, persist_source_checkpoint
from .manifest import SourceManifest
from . import series_probe
from .lookup import LOOKUP_REVISION, LOOKUP_STATE, LookupState, miss_class, needs_lookup
from .lookup_rules import LookupRules
from . import series_patterns
from .models import Episode
from .media.fastshare import is_fastshare
from .pipeline import atomic_json, now_iso
from .quality import (NON_CZECH_POLICIES, SUBTITLE_POLICIES, QUALITY_POLICY, quality_acceptable, SUBTITLE_POLICY,
                      subtitle_request, subtitled_eligible, upload_eligible,
                      SLOVAK_POLICY, slovak_eligible, audio_policy_fields, any_language_eligible, ANY_LANGUAGE_POLICY)
from .subtitle_policy import discover_subtitled
from .source_access import check, verified_fastshare, verified_source
from .fastshare_source import (FASTSHARE, SDILEJ, FastShareEpisodeProvider, configured_source,
                               login_with_retry as fastshare_login, preparation_path)
from .fastshare_source import credentials as fastshare_credentials
from .source_audit import AuditProvider, low_resolution
from .media.sdilej import login
from .target import episode_key
from .resilience import error_evidence
from .reserve import LOW_WATER, TARGET_STOCK, should_prepare, stock
from .source_cache import RequestGate, SourceCache
from .search_health import SearchCircuit, SearchUnavailable
from .source_workers import inspected_results, DISPATCH_WAIT
from .requested_series import RequestedSeries, PROBE_REVISION, HINT_PROBE_REVISION
from .source_repair import (REPAIR_SEARCH_REVISION, SourceRepairFeed, fingerprint,
                            repairable, repair_entry, repaired_row)
from .discovery_index import (CandidateIndex, indexed_order, paused_series as saved_pauses,
                              record_series_result, release_expired_pauses, series_probe_allowed)

PREPARATION_REVISION = 5
SAVED_REVIEW_REVISION = 1
AUDIO_POLICY_REVISION = 1
SEARCH_RECOVERY_REVISION = 2
AUDIO_SAMPLING_REVISION = 1
AUDIO_CONSENSUS_REVISION = 3
# Bump when the episode matcher accepts names it used to reject, so earlier
# empty searches of the affected episodes are retried once without waiting for
# their daily backoff. Each revision names the series it can newly match.
# 1: single-season releases named without a season.
# 2: "Arabela e14" queries, "04dil", the season in words ("1. rada E05"), the
#    episode name before its code and the main title before "aneb".
MATCHER_REVISION = 2
# The source registry trusts a stored rejection only under the same matcher
# and audio rules; a bump of either re-checks every stored file.
REGISTRY_RULES = f'm{MATCHER_REVISION}.a{AUDIO_CONSENSUS_REVISION}'
# Revision 2 sends new FastShare queries, so it retries FastShare misses only.
FASTSHARE_SEARCH_PATH = '/api/api_kodi.php'
MATCHER_SCOPES = {
    1: lambda record, metadata: metadata.get('season_count') == 1,
    2: lambda record, metadata: any(step.get('path') == FASTSHARE_SEARCH_PATH
                                    for step in record.get('search_evidence') or ()),
}
MAX_SERIES_MISSES = 3


def pipeline_health(metrics, target, preparation, now):
    """Report account progress separately from a running/green producer job."""
    records = list(target.get('episodes', {}).values())
    # Retrying unavailable originals holds a claim before target allocation.
    # Such preflights must not hide a prolonged absence of uploadable sources.
    active = {r.get('target_account') for r in records
              if r.get('claim') and r.get('prepared_target')}
    ages = {}
    for account in ACCOUNTS:
        latest = max((r['upload']['uploaded_at'] for r in records
                      if r.get('target_account') == account and r.get('upload', {}).get('uploaded_at')),
                     default=None)
        ages[account] = max(0, int((now - datetime.fromisoformat(latest)).total_seconds())) if latest else None
    starved = [a for a in ACCOUNTS if not metrics['ready_by_account'].get(a)
               and a not in active and ages[a] is not None and ages[a] >= 1800]
    cutoff = (now - timedelta(hours=1)).isoformat()
    outcomes = Counter(r.get('reason', r['status'])
        for lane in ('episodes', 'repairs') for r in preparation.get(lane, {}).values()
        if r.get('at', '') >= cutoff)
    return dict(status='starved' if starved else 'waiting_for_sources' if not metrics['ready'] else 'buffered',
                starved_accounts=starved, seconds_since_upload=ages,
                preparation_outcomes_last_hour=dict(outcomes))


def needs_short_audio_review(record, metadata):
    runtime = (metadata or {}).get('runtime_min') or (metadata or {}).get('runtime')
    return (record.get('reason') == 'inconclusive_audio' and record.get('preparation_revision', 1) < 4
            and runtime is not None and 0 < runtime < 15)


def needs_search_recovery(record, *, source_hint=False):
    return (source_hint and record.get('reason') == 'no_matches'
            and record.get('search_recovery_revision', 0) < SEARCH_RECOVERY_REVISION)


def needs_rematch(record, metadata=None):
    """An empty search under an older matcher is no evidence for the current one."""
    if record.get('reason') != 'no_matches':
        return False
    return any(MATCHER_SCOPES[revision](record, metadata or {})
               for revision in range(record.get('matcher_revision', 0) + 1, MATCHER_REVISION + 1))


def repaired_preparation(record, metadata=None, *, filename_recovery=False, source_hint=False):
    if ((metadata or {}).get('_fallback_policy_revision') == 1
            and record.get('czech_fallback_revision') != 1):
        return True
    revision = record.get('preparation_revision', 1)
    return ((record.get('reason') == 'TypeError' and revision < 2)
            or (record.get('reason') == 'no_verified_czech_match' and revision < 3)
            or needs_short_audio_review(record, metadata)
            or (source_hint and record.get('reason') == 'inconclusive_audio'
                and (record.get('audio_sampling_revision', 0) < AUDIO_SAMPLING_REVISION
                     or record.get('audio_consensus_revision', 0) < AUDIO_CONSENSUS_REVISION))
            or ((metadata or {}).get('requested_audio_policy') == SLOVAK_POLICY
                and record.get('audio_policy_revision', 0) < AUDIO_POLICY_REVISION
                and record.get('reason') in ('verified_non_czech', 'no_verified_czech_match'))
            or needs_search_recovery(record, source_hint=source_hint)
            or needs_rematch(record, metadata)
            or needs_lookup(record, metadata)
            or (subtitle_request(metadata or {}) and record.get('reason') == 'transient_original'
                and record.get('subtitle_verification_revision', 0) < 1)
            or (subtitle_request(metadata or {}) and record.get('reason') in ('inconclusive_audio', 'inconclusive_subtitles')
                and record.get('subtitle_verification_revision', 0) < 2)
            or (filename_recovery and revision < 5 and record.get('status') == 'deferred'))


def legacy_czech(row):
    selected = (row or {}).get('selected', {})
    return (bool(row) and row.get('quality_policy') != QUALITY_POLICY
            and selected.get('language_tier') == 'czech_audio'
            and selected.get('audio_language') == 'cs'
            and (selected.get('language_probability') or 0) >= .65)


def needs_saved_review(row, record):
    return legacy_czech(row) and record.get('saved_review_revision') != SAVED_REVIEW_REVISION


def preparation_retry_minutes(reason, failures, *, repairing_source=False):
    """Keep early retries quick without polling a persistent failure hourly."""
    exponent = min(max(failures - 1, 0), 7)
    if reason in ('source_search_unavailable', 'uploader_upgrade_pending', 'incomplete_listing'):
        return 1
    if reason == 'episode_active_or_completed':
        return 15
    if reason == 'no_english_czech_subtitles':
        return min(30 * 2 ** exponent, 24 * 60)
    if reason in ('inconclusive_audio', 'inconclusive_subtitles'):
        return min(60 * 2 ** exponent, 24 * 60)
    if repairing_source and reason == 'no_matches':
        return min(15 * 2 ** exponent, 24 * 60)
    if reason in ('transient_search', 'transient_original', 'SdilejError',
                  'Timeout', 'ConnectionError', 'HTTPError'):
        return min(15 * 2 ** exponent, 6 * 60)
    return 24 * 60


def preparation_retry_due(record, now, *, repairing_source=False):
    if record.get('reason') == AUDIO_DEFERRED:
        # Parked by the (now disabled) fast lane; nothing else will pick it up.
        return True
    retry = record.get('retry_after')
    if retry and datetime.fromisoformat(retry) > now:
        return False
    # Apply the bounded policy to existing repeated failures too. Otherwise a
    # rollout would spend another full pass on old hourly retries before any
    # capacity becomes available. No history or saved source is rewritten.
    failures = record.get('consecutive_failures', 0)
    if failures >= 3 and record.get('at'):
        finished = datetime.fromisoformat(record['at']) + timedelta(seconds=record.get('elapsed_seconds', 0))
        minutes = preparation_retry_minutes(record.get('reason'), failures, repairing_source=repairing_source)
        if finished + timedelta(minutes=minutes) > now:
            return False
    return True


def preparation_due(record, metadata, saved, now, *, filename_recovery=False, source_hint=False):
    """Evaluate episode backoff at dispatch, not only at producer startup."""
    return (bool(metadata.get('requested_probe') and record.get('request_probe_revision') != PROBE_REVISION)
            or repaired_preparation(record, metadata, filename_recovery=filename_recovery, source_hint=source_hint)
            or needs_saved_review(saved, record)
            or preparation_retry_due(record, now))


def reserve_order(catalog, records, saved, paused, productive_seasons=None, *, index=None, refresh=None,
                  progress=None, available=None, requested=None, urgent=False):
    """Drain the known-source backlog before broad discovery, HD originals first."""
    dispatched_requests = set()
    if urgent and index is not None:
        from .discovery_index import hinted_transport_retry
        warmed, seen_series = set(), set()
        # Refill empty accounts first from seasons that actually produced a
        # verified original. A filename hint alone is weaker scheduling evidence.
        warm_order = sorted(catalog, key=lambda m: (
            not hinted_transport_retry(Episode.from_dict(m).identity, index, records),
            records.get(Episode.from_dict(m).identity, {}).get('consecutive_failures', 0) > 0,
            (m['series_id'], m['season']) not in (productive_seasons or set()),
            index.rank(Episode.from_dict(m).identity)))
        for metadata in warm_order:
            identity = Episode.from_dict(metadata).identity
            # Startup slots are for likely immediate supply. Repeatedly failed
            # sources keep their bounded retry lane instead of taking both
            # warmup slots again on every short-lived producer restart.
            record = records.get(identity, {})
            if record.get('reason') in ('inconclusive_audio', 'verified_non_czech', 'no_acceptable_original'):
                continue
            if (record.get('consecutive_failures', 0) >= 3
                    and not hinted_transport_retry(identity, index, records)):
                continue
            proven_season = (metadata['series_id'], metadata['season']) in (productive_seasons or set())
            # An exact unlabelled source is a useful fresh probe too. Language
            # is still verified from the original before anything is published.
            known_source = index.rank(identity) < 2
            if (known_source and (metadata['series_id'] not in seen_series or proven_season)
                    and series_probe_allowed(metadata, paused, index, records, urgent=urgent)
                    and (available is None or available(metadata))):
                warmed.add(identity)
                seen_series.add(metadata['series_id'])
                yield metadata
                if len(warmed) == 2:
                    break
        catalog = [m for m in catalog if Episode.from_dict(m).identity not in warmed]
    for metadata in catalog:
        if subtitle_request(metadata) and (available is None or available(metadata)):
            dispatched_requests.add(Episode.from_dict(metadata).identity)
            yield metadata
    catalog = [metadata for metadata in catalog if Episode.from_dict(metadata).identity not in dispatched_requests]
    if requested and requested.series:
        pending = {Episode.from_dict(m).identity: m for m in catalog if m['series_id'] in requested.series}
        prioritized = 0
        while pending and (not urgent or prioritized < 4):
            emitted = False
            seen_series = set()
            for identity, metadata in list(pending.items()):
                if urgent and records.get(identity, {}).get('consecutive_failures', 0) >= 3:
                    continue
                if metadata['series_id'] not in seen_series and (available is None or available(metadata)):
                    seen_series.add(metadata['series_id'])
                    del pending[identity]
                    emitted = True
                    yield metadata
                    prioritized += 1
                    if urgent and prioritized >= 4:
                        break
            if not emitted:
                break
        catalog = [m for m in catalog if m['series_id'] not in requested.series
                   or Episode.from_dict(m).identity in pending]
    fast, low, ordinary = [], [], []
    for metadata in catalog:
        identity = Episode.from_dict(metadata).identity
        row = saved.get(identity)
        if not metadata.get('requested_audio_policy') and needs_saved_review(row, records.get(identity, {})):
            (low if low_resolution(row) else fast).append(metadata)
        else:
            ordinary.append(metadata)
    for metadata in fast + low:
        if (series_probe_allowed(metadata, paused, index, records, urgent=urgent)
                and (available is None or available(metadata))):
            yield metadata
    if index is None:
        yield from preparation_order(ordinary, records, paused, productive_seasons, available=available)
    else:
        fresh = {Episode.from_dict(m).identity for m in ordinary
                 if not records.get(Episode.from_dict(m).identity)
                 or repaired_preparation(records[Episode.from_dict(m).identity], m,
                      filename_recovery=Episode.from_dict(m).identity in index.recovered_hints)}
        recoverable = {Episode.from_dict(m).identity for m in ordinary
                       if needs_search_recovery(records.get(Episode.from_dict(m).identity, {}),
                                                source_hint=True)}
        def refresh_recovered():
            if refresh:
                refresh()
            # Exact positive evidence contradicts these legacy empty searches.
            # Admit their one versioned review to the fresh lane, including
            # evidence found by peers after startup. Audio failures stay retries.
            fresh.update(identity for identity in recoverable if index.rank(identity) < 2)
        fresh.update(identity for identity in recoverable if index.rank(identity) < 2)
        yield from indexed_order(ordinary, fresh, paused, index, refresh_recovered, progress,
                                 productive_seasons=productive_seasons, records=records, available=available,
                                 wait_for_changes=bool(requested and requested.series), urgent=urgent)


def valid_czech(episode, candidate):
    tier, _ = episode_match(episode, candidate.title)
    return (candidate.language_tier == LanguageTier.CZECH_AUDIO and candidate.audio_language == 'cs'
            and (candidate.language_probability or 0) >= .65
            and candidate.match_tier in (MatchTier.STRONG, MatchTier.SOLID)
            and tier in (MatchTier.STRONG, MatchTier.SOLID)
            and runtime_acceptable(episode, candidate.duration_sec) and quality_acceptable(candidate))


def valid_dubbed(episode, candidate):
    if valid_czech(episode, candidate):
        return True
    row = dict(identity=episode.identity, episode=episode.to_dict(),
               selected=candidate.to_dict(), **audio_policy_fields(candidate))
    return slovak_eligible(row) or any_language_eligible(row)


def with_catalog_layout(catalog):
    """Record each series' seasons and each season's size on its episodes.

    Releases of a single-season series often omit the season ("E06", "06")
    or count the episode of the total ("S01E06-12"); matching needs the layout
    to accept them without guessing for longer series.
    """
    seasons, sizes = defaultdict(set), Counter()
    for row in catalog:
        seasons[row['series_id']].add(row['season'])
        key = (row['series_id'], row['season'])
        sizes[key] = max(sizes[key], row['episode'])
    return [dict(row, season_count=len(seasons[row['series_id']]),
                 season_size=sizes[(row['series_id'], row['season'])]) for row in catalog]


def catalog_order(row):
    return (row.get('imdb_rating') is None, -(row.get('imdb_rating') or 0),
            -(row.get('imdb_votes') or 0), row['series_id'], row['season'], row['episode'])


def recent_productive_seasons(state, now):
    """Scheduling hints only; every neighboring episode still needs full checks."""
    cutoff = (now - timedelta(days=2)).isoformat()
    return {tuple(map(int, identity.split(':')[:2]))
            for lane in ('episodes', 'repairs') for identity, record in state.get(lane, {}).items()
            if record.get('status') == 'prepared' and record.get('at', '') >= cutoff}


def preparation_order(catalog, records, paused_series=None, productive_seasons=None, *, available=None):
    """Reserve search time for unseen episodes without abandoning due retries."""
    productive, fresh, retries = deque(), deque(), deque()
    productive_seasons = productive_seasons or set()
    paused_series = paused_series if paused_series is not None else set()
    for metadata in catalog:
        record = records.get(Episode.from_dict(metadata).identity, {})
        repaired_error = repaired_preparation(record, metadata)
        lane = (productive if (metadata['series_id'], metadata['season']) in productive_seasons else fresh)
        (lane if not record or repaired_error else retries).append(metadata)
    # Inputs retain IMDb/season order within each lane. A daily retry of a long
    # unavailable series must not consume every run before new series are seen.
    while productive or fresh or retries:
        fresh_emitted = 0
        # Half the unseen budget explores neighbors of recently verified Czech
        # episodes. The other half still explores the IMDb catalog, so neither
        # productive long series nor due retries can starve new discoveries.
        for lane, budget in ((productive, 4), (fresh, 8), (productive, 8), (retries, 2)):
            emitted = 0
            while lane and emitted < budget and (lane is retries or fresh_emitted < 8):
                metadata = lane.popleft()
                if (metadata['series_id'] in paused_series
                        or (available is not None and not available(metadata))):
                    continue
                emitted += 1
                if lane is not retries:
                    fresh_emitted += 1
                yield metadata


SLOW_LANE = 'slow'
AUDIO_DEFERRED = 'audio_deferred'


def slow_lane_order(eligible, records):
    """Episodes parked by the fast lane for audio sampling, oldest first."""
    parked = [(records[Episode.from_dict(m).identity].get('at', ''), index, m)
              for index, m in enumerate(eligible)
              if records.get(Episode.from_dict(m).identity, {}).get('reason') == AUDIO_DEFERRED]
    for _, _, metadata in sorted(parked, key=lambda item: item[:2]):
        yield metadata


def inspect_preparation(provider, task):
    """Read-only worker result; no worker may assign ranks, owners or write files."""
    if getattr(provider, 'czech_subtitle_fallback', False):
        from .czech_fallback import inspect_episode
        return inspect_episode(provider, task)
    metadata, saved, old_record, known = task
    if getattr(provider, 'fast_slow_lanes', False):
        # The fast lane never samples audio itself; an episode needing it is
        # parked as ``audio_deferred`` and the slow lane checks it later.
        provider.audio_cache_only = metadata.get('_lane') != SLOW_LANE
    episode = Episode.from_dict(metadata)
    subtitled = subtitle_request(metadata)
    started = time.monotonic()
    record = {'at': now_iso(), 'status': 'deferred', 'preparation_revision': PREPARATION_REVISION,
              'audio_policy_revision': AUDIO_POLICY_REVISION, 'search_recovery_revision': SEARCH_RECOVERY_REVISION,
              'audio_sampling_revision': AUDIO_SAMPLING_REVISION,
              'audio_consensus_revision': AUDIO_CONSENSUS_REVISION, 'matcher_revision': MATCHER_REVISION}
    if subtitled:
        record['subtitle_verification_revision'] = 2
    repairing_source = bool(old_record.get('repair_fingerprint'))
    requested_probe = bool(metadata.get('requested_probe'))
    if requested_probe:
        record['request_probe_revision'] = PROBE_REVISION
    if metadata.get('requested_hint_probe'):
        record['request_hint_probe_revision'] = HINT_PROBE_REVISION
    checked_probe = bool(saved and saved.get('requested_audio_check', {}).get('revision') == PROBE_REVISION)
    fresh_probe = requested_probe and not checked_probe
    direct_review = not fresh_probe and not subtitled and not repairing_source and needs_saved_review(saved, old_record) and not low_resolution(saved)
    if legacy_czech(saved):
        record['saved_review_revision'] = SAVED_REVIEW_REVISION
    record['method'] = 'source_repair' if repairing_source else 'saved_original' if direct_review else 'discovery'
    if repairing_source:
        record['source_repair_revision'] = REPAIR_SEARCH_REVISION
    replacement, fatal_error = None, False
    registry_verdicts = []
    try:
        candidate = None
        if metadata.get('source_policy') not in (None, 'czech_audio', SLOVAK_POLICY, ANY_LANGUAGE_POLICY) and not subtitled:
            raise ValueError('Unapproved episode language policy')
        if subtitled and not repairing_source and saved and subtitled_eligible(saved):
            candidate = Candidate.from_dict(saved['selected'])
            candidate._subtitle_evidence = saved['subtitles']
            candidate._source_exclusions = saved.get('source_exclusions', [])
            record['method'] = 'current_saved'
        elif not fresh_probe and not subtitled and not repairing_source and saved and saved.get('quality_policy') == QUALITY_POLICY:
            existing = Candidate.from_dict(saved['selected'])
            if valid_czech(episode, existing):
                candidate = existing
                record['method'] = 'current_saved'
            elif (slovak_eligible(saved)
                  and 0 <= (datetime.now(UTC) - datetime.fromisoformat(saved['language_selection']['checked_at'])).total_seconds() < 3600):
                candidate = existing
                candidate._language_selection = saved['language_selection']
                record['method'] = 'current_saved'
            if candidate:
                candidate._source_exclusions = saved.get('source_exclusions', [])
        if direct_review:
            candidate = provider.revalidate_saved(episode, [Candidate.from_dict(r['selected']) for r in known])
            if candidate and candidate.language_tier == LanguageTier.SLOVAK_AUDIO:
                candidate = getattr(provider, 'discover_fresh', provider.discover)(episode)
                record['method'] = 'saved_original_then_discovery'
        elif candidate is None and subtitled:
            candidate = discover_subtitled(provider, episode)
        elif candidate is None:
            fresh = repairing_source or fresh_probe or (saved or {}).get('source_policy') == SLOVAK_POLICY
            discover = getattr(provider, 'discover_fresh', provider.discover) if fresh else provider.discover
            if (metadata.get('_registry_sources') and known and not fresh
                    and callable(getattr(provider, 'recheck_stored', None))):
                # Files found earlier: confirm they are still on FastShare and
                # re-check them before any new search. A vanished or rejected
                # file falls through to discovery.
                candidate = provider.recheck_stored(episode, [Candidate.from_dict(r['selected']) for r in known])
                registry_verdicts = list(getattr(provider, 'last_verdicts', []))
                record['method'] = 'registry'
                if candidate is None or candidate.language_tier != LanguageTier.CZECH_AUDIO:
                    candidate = discover(episode)
                    record['method'] = 'registry_then_discovery'
            else:
                candidate = discover(episode)
        if candidate is not None and (subtitled or valid_dubbed(episode, candidate)):
            replacement = dict(identity=episode.identity, episode=episode.to_dict(),
                selected=candidate.to_dict(), display_name=display_name(episode, candidate),
                quality_policy=QUALITY_POLICY, imdb_rating=metadata.get('imdb_rating'),
                imdb_votes=int(metadata.get('imdb_votes') or 0))
            if not subtitled:
                replacement.update(audio_policy_fields(candidate))
                if requested_probe or (checked_probe and saved.get('requested_audio_check', {}).get('source_id') == candidate.source_id):
                    replacement['requested_audio_check'] = dict(revision=PROBE_REVISION,
                        identity=episode.identity, source_id=candidate.source_id,
                        audio_language=candidate.audio_language, checked_at=now_iso())
                if getattr(candidate, '_source_exclusions', None):
                    replacement['source_exclusions'] = candidate._source_exclusions
            if subtitled:
                evidence = getattr(candidate, '_subtitle_evidence', None)
                replacement.update(source_policy=SUBTITLE_POLICY, subtitles=evidence or {})
                if getattr(candidate, '_source_exclusions', None):
                    replacement['source_exclusions'] = candidate._source_exclusions
                if not upload_eligible(replacement):
                    raise ValueError('English episode lacks verified original Czech subtitles')
                replacement['display_name'] += ' (titulky čekají)'
            if direct_review:
                replacement['source_review'] = dict(policy='saved-original-revalidation-v1', reviewed_at=now_iso(),
                    previous_policy=saved.get('quality_policy'), previous_source_id=saved['selected']['source_id'])
            SourceManifest._validate(replacement)
        else:
            record['reason'] = (getattr(provider, 'last_outcome', None)
                                or ('saved_original_unverified' if direct_review else 'no_verified_czech_match'))
            if candidate:
                record.update(observed_audio_language=candidate.audio_language,
                              observed_language_probability=candidate.language_probability,
                              observed_source_id=candidate.source_id)
    except Exception as error:
        record['reason'] = ('source_search_unavailable' if isinstance(error, SearchUnavailable)
                            else type(error).__name__)
        record['error'] = error_evidence(error)
        fatal_error = isinstance(error, (TypeError, AttributeError, ImportError))
    record['elapsed_seconds'] = round(time.monotonic() - started, 2)
    verdicts = registry_verdicts + [v for v in getattr(provider, 'last_verdicts', None) or []
                                    if v not in registry_verdicts]
    if verdicts and metadata.get('_lookup_revision') is not None:
        # The coordinator stores them in the source registry and drops them.
        record['source_verdicts'] = verdicts
    if getattr(provider, 'last_registry_skipped', 0):
        record['registry_skipped'] = provider.last_registry_skipped
    if metadata.get('_lookup_revision') is not None:
        record['lookup_revision'] = metadata['_lookup_revision']
        if metadata.get('lookup_rules_revision'):
            record['lookup_rules_revision'] = metadata['lookup_rules_revision']
        # The coordinator merges and then drops the worker's observations.
        if getattr(provider, 'last_lookup', None):
            record['lookup'] = provider.last_lookup
        record['miss_class'] = miss_class(record)
        if record['miss_class'] is None:
            del record['miss_class']
    if record.get('reason') in ('no_matches', 'transient_search'):
        record['search_evidence'] = list(getattr(provider, 'last_search_evidence', []))[-12:]
    return record, replacement, fatal_error


def prepare(root, generation, provider, *, limit=500, runtime_minutes=110, persist=False, identities=None,
            workers=1, checkpoint_batch=1, checkpoint_seconds=60, maintain_reserve=False,
            low_water=LOW_WATER, target_stock=TARGET_STOCK, source=SDILEJ, account_providers=None):
    if account_providers and (workers != 1 or source != SDILEJ):
        raise ValueError('Dedicated discovery requires one Sdilej worker')
    if (limit < 1 or not 0 <= runtime_minutes <= 110 or not 1 <= workers <= 4
            or not 1 <= checkpoint_batch <= 20 or not 1 <= checkpoint_seconds <= 60
            or not 0 < low_water <= target_stock):
        raise ValueError('Invalid preparation limits')
    if workers > 1 and not callable(getattr(provider, 'fork_worker', None)):
        raise ValueError('Parallel preparation requires independent source sessions')
    directory, plan, queue = load(root, generation)
    additions_path = directory / 'additions.jsonl'
    manifest_path = preparation_path(root, 'manifest', source)
    state_path = preparation_path(root, 'state', source)
    report_path = preparation_path(root, 'report', source)
    repairs_path = directory / 'source-repairs.jsonl'
    state = json.loads(state_path.read_text()) if state_path.exists() else {'schema_version': 1, 'episodes': {}}
    if state.get('schema_version') != 1:
        raise ValueError('Unsupported reserve preparation state')
    state.setdefault('repairs', {})
    state.setdefault('series_discovery', {})
    state.setdefault('discovery_progress', {})
    if (getattr(provider, 'czech_subtitle_fallback', False)
            and state.get('czech_fallback_revision') != 1):
        state['series_discovery'] = {}
        state['czech_fallback_revision'] = 1
    repair_feed = SourceRepairFeed(plan, queue, lambda: repairs_path.read_text() if repairs_path.exists() else '')
    repair_feed.refresh()
    target_state = json.loads((directory / 'state.json').read_text())
    initial_stock = stock(queue, target_state, fresh_sources=repair_feed.ready(target_state))
    if maintain_reserve and not identities and not should_prepare(initial_stock, state, low_water, target_stock):
        return dict(attempted_this_run=0, prepared_this_run=0, skipped='healthy_reserve', stock=initial_stock)
    if maintain_reserve:
        state['refilling'] = True
    catalog = sorted(load_jsonl(root / 'backlog/series-episodes.jsonl.gz'), key=catalog_order)
    manifest = SourceManifest(manifest_path)
    requested = RequestedSeries(root / 'backlog/requested-series.json', generation,
                                state['episodes'], manifest.rows)
    # Historical sources can outlive a cached catalog entry. Keep their saved
    # episode metadata instead of silently losing them during queue migration.
    catalog_ids = {Episode.from_dict(r).identity for r in catalog}
    catalog.extend(dict(r['episode'], imdb_rating=r.get('imdb_rating'),
                        imdb_votes=r.get('imdb_votes') or 0)
                   for r in manifest.rows.values()
                   if legacy_czech(r) and r['identity'] not in catalog_ids)
    catalog.sort(key=catalog_order)
    catalog = [requested.decorate(m) for m in catalog]
    metadata_path = root / 'state/series-metadata.json'
    series_metadata = json.loads(metadata_path.read_text()) if metadata_path.exists() else {}
    def enrich(metadata):
        info = series_metadata.get(str(metadata['series_id']), {})
        if getattr(provider, 'czech_subtitle_fallback', False):
            metadata = dict(metadata, _fallback_policy_revision=1)
        return dict(metadata, original_language=info['original_language']) if (
            info.get('status') == 'verified' and info.get('original_language')) else metadata
    # The layout counts the whole catalog, before any selection narrows it.
    catalog = with_catalog_layout([enrich(metadata) for metadata in catalog])
    lookup_state = rules = None
    if source == FASTSHARE and getattr(provider, 'source', None) == FASTSHARE:
        lookup_state = LookupState(root / LOOKUP_STATE)
        rules = LookupRules.load(root, catalog)
        for key in rules.rejected:
            print(f'::warning::FastShare lookup rule {key} no longer validates and is ignored', flush=True)
        catalog = [lookup_state.decorate(dict(rules.decorate(m), _lookup_revision=LOOKUP_REVISION))
                   for m in catalog]
        if hasattr(provider, 'lookup_view'):
            provider.lookup_view = lookup_state.view
        seeded = lookup_state.sources.seed(manifest.rows.values(), datetime.now(UTC), rules=REGISTRY_RULES,
                                           episode_from=Episode.from_dict)
        if seeded:
            print(f'source_registry seeded={seeded}', flush=True)
        if hasattr(provider, 'registry_rejections'):
            provider.registry_rejections = lambda identity: lookup_state.sources.rejections(identity, REGISTRY_RULES)
    # Patterns read the whole series layout, before any selection narrows it.
    lookup_catalog = defaultdict(list)
    if lookup_state:
        for metadata in catalog:
            lookup_catalog[metadata['series_id']].append(metadata)
    selected_ids = set(identities or ())
    if selected_ids:
        if selected_ids - {Episode.from_dict(r).identity for r in catalog}:
            raise ValueError('Requested preparation identity is not in the cached catalog')
        catalog = [r for r in catalog if Episode.from_dict(r).identity in selected_ids]
    identities = {r['identity'] for r in queue}
    keys = {episode_key(r['display_name']) for r in queue}
    source_ids = {r['selected']['source_id'] for r in queue}
    saved_groups = defaultdict(dict)
    for saved in manifest.rows.values():
        if saved['selected'].get('language_tier') == 'czech_audio':
            saved_groups[episode_key(saved['display_name'])][saved['selected']['source_id']] = saved
    additions = load_jsonl(additions_path) if additions_path.exists() else []
    cache = getattr(provider, 'cache', None)
    index = CandidateIndex(catalog) if requested.series or callable(getattr(cache, 'search_candidates', None)) else None

    def refresh_index():
        if index is not None and callable(getattr(cache, 'search_candidates', None)):
            index.observe(cache.search_candidates())
            requested.observe_hints(index.dubbed_hints)

    refresh_index()
    checkpoint_paths = ((manifest_path, additions_path, repairs_path, report_path) + ((cache.path,) if cache else ())
                        + ((lookup_state.path,) if lookup_state else ()))
    persister = GitCheckpointPersister(root, checkpoint_paths, min_interval_seconds=15) if persist else None
    started = time.monotonic()
    deadline = time.monotonic() + runtime_minutes * 60 if runtime_minutes else float('inf')
    attempted = published = 0
    repaired = 0
    saved_reviewed = saved_published = 0
    eligible = []
    for metadata in catalog:
        episode = Episode.from_dict(metadata)
        key = episode_key(f'{episode.series_title} {episode.code}')
        if episode.identity in identities or key in keys:
            continue
        if source == FASTSHARE and subtitle_request(metadata):
            # Subtitle-only episodes need Sdilej's subtitle verification.
            continue
        # Retain cooling-down identities in the scheduler's pending set. Their
        # backoff may expire while other episodes are being inspected.
        eligible.append(metadata)
    series_misses = Counter()
    paused_series = set() if selected_ids else saved_pauses(state['series_discovery'], datetime.now(UTC))
    paused_series.difference_update(requested.series)
    # The old sampler's beyond-end errors are not evidence of an unavailable
    # series. Release that scheduling pause once for affected short episodes.
    paused_series.difference_update(m['series_id'] for m in catalog if any(
        needs_short_audio_review(state[lane].get(Episode.from_dict(m).identity, {}), m)
        for lane in ('episodes', 'repairs')))
    # Release only series with positive, newly recognized single-episode
    # filenames. Do not turn every historical miss into fresh work again.
    if index is not None:
        for metadata in eligible:
            identity = Episode.from_dict(metadata).identity
            record = state['episodes'].get(identity, {})
            if identity in index.recovered_hints and (not record or repaired_preparation(
                    record, metadata, filename_recovery=True)):
                paused_series.discard(metadata['series_id'])
    productive_seasons = recent_productive_seasons(state, datetime.now(UTC))
    czech_series = deferred_series = recovering_series = set()
    if source == FASTSHARE and not selected_ids and callable(getattr(provider, '_api_search', None)):
        # One title search per series: explore Czech-looking series first and
        # defer foreign series without any Czech file on FastShare.
        proven = {int(identity.split(':')[0]) for lane in ('episodes', 'repairs')
                  for identity, record in state[lane].items() if record.get('status') == 'prepared'}
        czech_series, deferred_series = series_probe.schedule(
            provider, state.setdefault('fastshare_series', {}), eligible, datetime.now(UTC),
            proven=proven | set(requested.series))
        productive_seasons |= {(m['series_id'], m['season']) for m in eligible
                               if m['series_id'] in czech_series}
        # The probe orders work; it never withholds a versioned re-evaluation.
        recovering_series = {m['series_id'] for m in eligible if needs_lookup(
            state['episodes'].get(Episode.from_dict(m).identity, {}), m)}
        paused_series |= deferred_series - set(requested.series) - recovering_series

    def refresh_pauses():
        for series_id in release_expired_pauses(state['series_discovery'], paused_series, datetime.now(UTC)):
            # A completed cooldown starts a new probe budget in this same run.
            series_misses.pop(series_id, None)

    def refresh_discovery():
        refresh_pauses()
        refresh_index()

    pending_checkpoint = 0
    last_checkpoint = time.monotonic()
    repaired_entries = {r['identity']: r for r in load_jsonl(repairs_path)} if repairs_path.exists() else {}
    source_owners = {r['selected']['source_id']: r['identity'] for r in queue}
    source_owners.update({r['selected']['source_id']: r['identity'] for r in repaired_entries.values()})
    source_ids.update(source_owners)

    def current_target_state(*, remote=False):
        path = directory / 'state.json'
        return json.loads(persister.read_remote_file(str(path.relative_to(root))) if remote and persister
                          else path.read_text())

    def current_stock(target):
        repair_feed.refresh(force=True)
        return stock(queue, target, fresh_sources=repair_feed.ready(target))

    metrics = initial_stock
    stock_version = (published, repaired)

    def stock_after_publication():
        nonlocal metrics, stock_version
        if stock_version != (published, repaired):
            metrics = current_stock(current_target_state())
            stock_version = published, repaired
        return metrics

    def checkpoint():
        nonlocal pending_checkpoint, last_checkpoint, metrics, stock_version
        manifest.save()
        if additions:
            temporary = additions_path.with_suffix('.jsonl.tmp')
            temporary.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in additions), encoding='utf-8')
            temporary.replace(additions_path)
        if cache:
            cache.save()
        if lookup_state:
            lookup_state.enqueue(lookup_catalog, rules.revision, datetime.now(UTC))
            lookup_state.save()
        target = current_target_state()
        metrics = current_stock(target)
        stock_version = published, repaired
        health = pipeline_health(metrics, target, state, datetime.now(UTC))
        if maintain_reserve and metrics['ready'] >= target_stock:
            state['refilling'] = False
        state['updated_at'] = now_iso()
        atomic_json(state_path, state)
        elapsed = max(time.monotonic() - started, .001)
        report = dict(generation=generation, run_id=os.environ.get('GITHUB_RUN_ID'), source=source,
                      attempted_this_run=attempted, prepared_this_run=published,
                      reserve_total=len(additions), queue_total=len(queue), updated_at=now_iso(),
                      workers=workers, elapsed_seconds=round(elapsed, 2),
                      prepared_per_hour=round(published * 3600 / elapsed, 2),
                      available_this_run=published + repaired,
                      available_per_hour=round((published + repaired) * 3600 / elapsed, 2),
                      low_water=low_water, target_stock=target_stock, stock=metrics,
                      health=health,
                      indexed_candidates_in_scan=sum(index.rank(Episode.from_dict(m).identity) < 2 for m in eligible) if index else 0,
                      discovery_progress=dict(state['discovery_progress']),
                      cache=cache.metrics() if cache else {},
                      audio_pipeline=(provider.detector.metrics()
                          if callable(getattr(getattr(provider, 'detector', None), 'metrics', None)) else {}),
                      productive_seasons=len(productive_seasons),
                      series_paused_this_run=len(paused_series),
                      series_probe=dict(czech=len(czech_series), deferred=len(deferred_series),
                                        recovering=len(recovering_series)),
                      lookup=dict(revision=LOOKUP_REVISION, rules_revision=rules.revision,
                                  rules_active=len(rules.rules), rules_rejected=rules.rejected,
                                  queued_series=len(lookup_state.queue),
                                  miss_classes=dict(Counter(r['miss_class'] for r in state['episodes'].values()
                                                            if r.get('miss_class'))),
                                  patterns=series_patterns.coverage((e.get('derived') or {}) for e in lookup_state.series.values()),
                                  ambiguous_series=sum(bool((e.get('derived') or {}).get('ambiguous'))
                                                       for e in lookup_state.series.values()),
                                  source_registry=lookup_state.sources.summary(),
                                  search_requests=getattr(getattr(provider, 'search_memo', None), 'requests', 0),
                                  shared_pages=getattr(getattr(provider, 'search_memo', None), 'hits', 0))
                           if lookup_state else {},
                      saved_reviewed_this_run=saved_reviewed, saved_prepared_this_run=saved_published,
                      repaired_this_run=repaired, repair_statuses=dict(Counter(
                          r['status'] for r in state['repairs'].values())),
                      statuses=dict(Counter(r['status'] for r in state['episodes'].values())))
        report['requested_series'] = requested.report()
        source_health = getattr(provider, 'search_health', None)
        report['search_health'] = source_health.circuit.snapshot() if source_health else {}
        atomic_json(report_path, report)
        if health['status'] == 'starved':
            print('::warning::An account has no ready source, active transfer or completed upload for 30 minutes; '
                  'source discovery is still active, not evidence of healthy upload throughput.', flush=True)
        if persister:
            persist_source_checkpoint(persister, state_path)
        pending_checkpoint = 0
        last_checkpoint = time.monotonic()

    def tick():
        if time.monotonic() - last_checkpoint >= checkpoint_seconds:
            refresh_pauses()
            checkpoint()
            print(f'source_workers_busy workers={workers} prepared={published} repaired={repaired}', flush=True)

    def available(metadata):
        metadata = requested.decorate(metadata)
        identity = Episode.from_dict(metadata).identity
        return requested.available(metadata) and preparation_due(state['episodes'].get(identity, {}), metadata,
                               manifest.rows.get(identity), datetime.now(UTC),
                               filename_recovery=index is not None and identity in index.recovered_hints,
                               source_hint=index is not None and index.rank(identity) < 2)

    def fast_order():
        return reserve_order(eligible, state['episodes'], manifest.rows, paused_series, productive_seasons,
                index=index, refresh=refresh_discovery, progress=state['discovery_progress'], available=available,
                requested=requested, urgent=initial_stock['ready'] < low_water)

    def slow_order():
        if not getattr(provider, 'fast_slow_lanes', False):
            return
        for metadata in slow_lane_order(eligible, state['episodes']):
            # Backoff does not apply: the fast lane parked it on purpose.
            if requested.available(metadata):
                yield dict(metadata, _lane=SLOW_LANE)

    def new_tasks(ordered=None):
        for metadata in (ordered if ordered is not None else fast_order()):
            if metadata is DISPATCH_WAIT:
                yield DISPATCH_WAIT
                continue
            metadata = requested.decorate(metadata)
            if lookup_state:
                # Patterns verified earlier in this run apply to the series' next tasks.
                metadata = lookup_state.decorate(metadata)
            episode = Episode.from_dict(metadata)
            key = episode_key(f'{episode.series_title} {episode.code}')
            if episode.identity in identities or key in keys:
                continue
            if maintain_reserve and not selected_ids:
                if stock_after_publication()['ready'] >= target_stock:
                    state['refilling'] = False
                    break
            saved = manifest.rows.get(episode.identity)
            known = saved_groups.get(key) or ({saved['selected']['source_id']: saved} if saved else {})
            known = list(known.values())
            if not known and lookup_state:
                stored = lookup_state.sources.usable(episode.identity)
                if stored:
                    known = [dict(selected=row) for row in stored]
                    metadata = dict(metadata, _registry_sources=len(stored))
            yield metadata, saved, dict(state['episodes'].get(episode.identity, {})), known

    def repair_tasks():
        if source == FASTSHARE:
            # Repairs replace a failed queued Sdilej original in place; they
            # stay with Sdilej. FastShare publishes new reserve rows only.
            return
        target = current_target_state()
        already_ready = repair_feed.ready(target)
        ordered = sorted(queue, key=lambda r: (index.rank(r['identity']), r['queue_rank'])) if index else queue
        for row in ordered:
            identity = row['identity']
            if not selected_ids and row['episode']['series_id'] in paused_series:
                continue
            if selected_ids and identity not in selected_ids:
                continue
            if identity in already_ready or not repairable(target.get('episodes', {}).get(identity, {}), row):
                continue
            old = state['repairs'].get(identity, {})
            recover_empty_search = (old.get('reason') == 'no_matches'
                                    and old.get('source_repair_revision', 1) < REPAIR_SEARCH_REVISION)
            if (not recover_empty_search and not needs_short_audio_review(old, row['episode'])
                    and old.get('repair_fingerprint') == fingerprint(row)
                    and not preparation_retry_due(old, datetime.now(UTC), repairing_source=True)):
                continue
            # Saved policy/evidence cannot prove availability. Never take the
            # current_saved shortcut when repairing a failed queued original.
            yield (enrich(dict(row['episode'], imdb_rating=row.get('imdb_rating'), imdb_votes=row.get('imdb_votes'),
                        source_policy=row.get('source_policy'))),
                   None, dict(old, repair_fingerprint=fingerprint(row)), [])

    def tasks():
        lanes = [iter(repair_tasks()), iter(new_tasks()), iter(new_tasks(slow_order()))]
        active = [True, True, True]
        while any(active):
            budgets = ((0, 1), (1, 2), (2, 8)) if index is not None and initial_stock['ready'] < low_water else ((0, 2), (1, 4), (2, 4))
            for lane_index, budget in budgets:
                for _ in range(budget):
                    if not active[lane_index]:
                        break
                    try:
                        yield next(lanes[lane_index])
                    except StopIteration:
                        active[lane_index] = False

    def source_restart_required():
        health = getattr(provider, 'search_health', None)
        return bool(health and health.circuit.restart_required())

    owners = {r['identity']: r['target_account'] for r in queue} if account_providers else {}

    def inspect(worker, task):
        if account_providers:
            # With one worker, queue length changes only after successful publication.
            identity = Episode.from_dict(task[0]).identity
            worker = account_providers[owners.get(identity, ACCOUNTS[len(queue) % 2])]
        return inspect_preparation(worker, task)

    results = inspected_results(tasks(), provider, inspect, workers=workers,
                                limit=limit, deadline=deadline, tick=tick, stop=source_restart_required)
    try:
        for task, (record, replacement, fatal_error) in results:
            episode = Episode.from_dict(task[0])
            key = episode_key(f'{episode.series_title} {episode.code}')
            direct_review = record['method'] == 'saved_original'
            repairing_source = record['method'] == 'source_repair'
            base = next((r for r in queue if r['identity'] == episode.identity), None) if repairing_source else None
            if repairing_source:
                record['repair_fingerprint'] = task[2]['repair_fingerprint']
            saved_reviewed += int(direct_review)
            verdicts = record.pop('source_verdicts', None)
            if verdicts and lookup_state:
                record['registry_files'] = lookup_state.sources.observe(episode, verdicts, datetime.now(UTC),
                                                                        rules=REGISTRY_RULES)
            observed = record.pop('lookup', None)
            if observed and lookup_state:
                lookup_state.merge(episode, observed, datetime.now(UTC))
                record['lookup_summary'] = {k: observed[k] for k in
                                            ('outcome', 'complete', 'pages_read', 'requests')}
                if observed.get('outcome') != 'found':
                    derived = lookup_state.derive(episode.series_id, lookup_catalog.get(episode.series_id),
                                                  now=datetime.now(UTC), rules=REGISTRY_RULES)
                    if any(e['identity'] == episode.identity for p in derived.get('patterns', ())
                           for e in p['examples']):
                        record['miss_class'] = 'pattern_found'
            # Parallel aliases/results are rechecked by the sole publisher. A
            # worker's earlier snapshot is never authority to reserve an episode.
            if replacement is not None:
                if repairing_source:
                    if not repairable(current_target_state(remote=True).get('episodes', {}).get(episode.identity, {}), base):
                        replacement = None
                        record['reason'] = 'episode_active_or_completed'
                    elif source_owners.get(replacement['selected']['source_id'], episode.identity) != episode.identity:
                        replacement = None
                        record['reason'] = 'source_already_assigned'
                elif episode.identity in identities or key in keys:
                    replacement = None
                    record['reason'] = 'episode_already_assigned'
                elif replacement['selected']['source_id'] in source_ids:
                    replacement = None
                    record['reason'] = 'source_already_assigned'
            if replacement is not None and replacement.get('source_policy') in NON_CZECH_POLICIES:
                capability_path = directory / 'uploader-capabilities.json'
                payload = (persister.read_remote_file(str(capability_path.relative_to(root)), missing_ok=True)
                           if persister else capability_path.read_text() if capability_path.exists() else '')
                capability = json.loads(payload) if payload else {}
                policy = replacement['source_policy']
                version_ok = (capability.get('subtitle_queue_version') == 2 if policy in SUBTITLE_POLICIES
                              else capability.get('audio_queue_version') == 1)
                if (capability.get('schema_version') != 1 or not version_ok
                        or capability.get('generation') != generation
                        or policy not in capability.get('source_policies', [])):
                    # Retain verified evidence without exposing a foreign row
                    # to an old process which still admits Czech audio only.
                    manifest.add(replacement)
                    replacement = None
                    record['reason'] = 'uploader_upgrade_pending'
            # Checkpoint errors must stop publishing. Never swallow a failed push.
            if replacement is not None:
                manifest.add(replacement)
                if repairing_source:
                    entry = repair_entry(base, replacement, plan)
                    repaired_row(base, entry, plan)
                    repaired_entries[episode.identity] = entry
                    temporary = repairs_path.with_suffix('.jsonl.tmp')
                    temporary.write_text(''.join(json.dumps(repaired_entries[k], ensure_ascii=False) + '\n'
                                                  for k in sorted(repaired_entries)), encoding='utf-8')
                    temporary.replace(repairs_path)
                    rank = base['queue_rank']
                    repaired += 1
                    record['retry_after'] = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
                else:
                    rank = len(queue) + 1
                    addition = dict(replacement, queue_rank=rank, target_account=ACCOUNTS[(rank - 1) % 2],
                                    generation=generation, base_manifest_sha256=plan['manifest_sha256'])
                    additions.append(addition)
                    queue.append(addition)
                    identities.add(episode.identity)
                    keys.add(key)
                    published += 1
                source_ids.add(replacement['selected']['source_id'])
                source_owners[replacement['selected']['source_id']] = episode.identity
                record.update(status='prepared', source_id=replacement['selected']['source_id'], queue_rank=rank)
                record.pop('miss_class', None)
                if lookup_state:
                    lookup_state.resolved(episode)
                    if is_fastshare(replacement['selected']):
                        lookup_state.sources.select(episode, replacement['selected'], datetime.now(UTC),
                                                    rules=REGISTRY_RULES)
                saved_published += int(direct_review)
                series_misses[episode.series_id] = 0
                paused_series.discard(episode.series_id)
                productive_seasons.add((episode.series_id, episode.season))
            else:
                reason = record.get('reason', '')
                previous = task[2]
                search_outage = reason == 'source_search_unavailable'
                failures = previous.get('consecutive_failures', 0) + int(not search_outage)
                record['consecutive_failures'] = failures
                minutes = preparation_retry_minutes(reason, failures, repairing_source=repairing_source)
                if record.get('miss_class') in ('incomplete_search', 'pattern_found'):
                    # The series cursor has pages left, or a pattern verified in
                    # this run names the episode: continue within the hour.
                    minutes = min(minutes, 60)
                elif record.get('miss_class') == 'true_zero':
                    # Every bare title was read to the end without one file of the series.
                    minutes = max(minutes, 7 * 24 * 60)
                shared_retry = (provider.search_health.circuit.snapshot().get('resume_after')
                                if search_outage and getattr(provider, 'search_health', None) else None)
                record['retry_after'] = shared_retry or (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat()
                if not search_outage:
                    series_misses[episode.series_id] += 1
                if (not search_outage and not selected_ids and episode.series_id not in requested.series
                        and series_misses[episode.series_id] >= MAX_SERIES_MISSES):
                    paused_series.add(episode.series_id)
            state['repairs' if repairing_source else 'episodes'][episode.identity] = record
            record_series_result(state['series_discovery'], episode, record, datetime.now(UTC))
            if (os.environ.get('SDILEJ_ONLY') == '1' and not selected_ids
                    and record.get('reason') in ('no_matches', 'incomplete_listing')):
                paused_series.add(episode.series_id)
                state['series_discovery'][str(episode.series_id)].setdefault(
                    'retry_after', (datetime.now(UTC) + timedelta(minutes=1)).isoformat())
            attempted += 1
            pending_checkpoint += 1
            urgent_publication = (maintain_reserve and replacement is not None
                                  and min(metrics['ready_by_account'].values()) == 0)
            if (urgent_publication or pending_checkpoint >= checkpoint_batch or fatal_error
                    or time.monotonic() - last_checkpoint >= checkpoint_seconds):
                checkpoint()
            print(f"source_reserve identity={episode.identity} status={record['status']}", flush=True)
            if fatal_error:
                print(f"source_preparation_failed error={record['error']}", flush=True)
                raise RuntimeError('Source preparation code or dependency failure; see safe error evidence')
    finally:
        results.close()
    if pending_checkpoint or maintain_reserve:
        checkpoint()
    if source_restart_required():
        print('::warning::Source search failed after a shared recovery pause; '
              'all results are checkpointed and this worker is yielding to the next scheduled run.', flush=True)
    return dict(source=source, attempted_this_run=attempted, prepared_this_run=published, repaired_this_run=repaired, reserve_total=len(additions),
                saved_reviewed_this_run=saved_reviewed, saved_prepared_this_run=saved_published,
                restart_required=source_restart_required())


def main():
    import argparse
    import fcntl
    parser = argparse.ArgumentParser()
    parser.add_argument('--generation', required=True)
    parser.add_argument('--limit', type=int, default=500)
    parser.add_argument('--runtime-minutes', type=int, default=110)
    parser.add_argument('--persist-git-state', action='store_true')
    parser.add_argument('--identity', action='append', help='Optional targeted recovery/acceptance check')
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--checkpoint-batch', type=int, default=5)
    parser.add_argument('--maintain-reserve', action='store_true')
    parser.add_argument('--low-water', type=int, default=LOW_WATER)
    parser.add_argument('--target-stock', type=int, default=TARGET_STOCK)
    args = parser.parse_args()
    if os.environ.get('SOURCE_PREPARATION_ENABLED') != 'true':
        raise SystemExit('Source preparation is disabled')
    root = Path(os.environ.get('GITHUB_WORKSPACE', Path(__file__).resolve().parents[2])).resolve()
    (root / 'state').mkdir(exist_ok=True)
    source = configured_source()
    with (root / 'state/.reserve-preparation.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report_path = preparation_path(root, 'report', source)
        previous = json.loads(report_path.read_text()).get('search_health') if report_path.exists() else None
        circuit = SearchCircuit(restored=previous, max_failed_cycles=2)
        options = dict(limit=args.limit, runtime_minutes=args.runtime_minutes, persist=args.persist_git_state,
                       identities=args.identity, workers=args.workers, checkpoint_batch=args.checkpoint_batch,
                       maintain_reserve=args.maintain_reserve, low_water=args.low_water,
                       target_stock=args.target_stock)
        if source == FASTSHARE:
            def connect_fastshare():
                return fastshare_login(*fastshare_credentials())

            def connect_fastshare_for_preparation():
                circuit.wait()
                return connect_fastshare()

            with verified_fastshare(root, connect_fastshare_for_preparation) as session:
                if session is None:
                    return
                provider = FastShareEpisodeProvider(session, session_factory=connect_fastshare,
                    discovery_timeout_seconds=900, cache=SourceCache(preparation_path(root, 'cache', source)),
                    request_gate=RequestGate(pace=circuit.request_gap), search_circuit=circuit)
                print(json.dumps(prepare(root, args.generation, provider, source=source, **options)))
            return
        def connect():
            return source_login_with_retry(login, os.environ['SDILEJ_EMAIL'], os.environ['SDILEJ_PASSWORD'])

        def connect_for_preparation():
            circuit.wait()
            return connect()

        with verified_source(root, args.generation, connect_for_preparation) as session:
            if session is None:
                return
            provider = AuditProvider(session, session_factory=connect,
                discovery_timeout_seconds=900, cache=SourceCache(root / 'state/source-evidence-cache.json'),
                request_gate=RequestGate(pace=circuit.request_gap), search_circuit=circuit,
                czech_subtitle_fallback=True)
            if os.environ.get('SDILEJ_ONLY') == '1':
                if os.environ['SDILEJ_A_EMAIL'] != os.environ['SDILEJ_EMAIL']:
                    raise ValueError('The primary discovery session must belong to A')

                def connect_b():
                    return source_login_with_retry(login, os.environ['SDILEJ_B_EMAIL'],
                                                   os.environ['SDILEJ_B_PASSWORD'])

                with connect_b() as second:
                    if check(second) != 'active':
                        raise RuntimeError('Second Sdilej account has no confirmed subscription')
                    other = AuditProvider(second, session_factory=connect_b, detector=provider.detector,
                        discovery_timeout_seconds=900, cache=provider.cache, request_gate=provider.request_gate,
                        search_circuit=circuit, czech_subtitle_fallback=True)
                    print(json.dumps(prepare(root, args.generation, provider,
                        account_providers={'a': provider, 'b': other}, **options)))
                return
            print(json.dumps(prepare(root, args.generation, provider, limit=args.limit,
                                    runtime_minutes=args.runtime_minutes, persist=args.persist_git_state,
                                    identities=args.identity, workers=args.workers,
                                    checkpoint_batch=args.checkpoint_batch, maintain_reserve=args.maintain_reserve,
                                    low_water=args.low_water, target_stock=args.target_stock)))



if __name__ == '__main__':
    main()
