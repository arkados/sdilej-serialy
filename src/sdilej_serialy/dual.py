"""One immutable ranked queue, two fixed owners, at most two workers per owner."""
from __future__ import annotations


import json
import math
import os
import re
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

import requests
from sdilej_serialy.media import prehrajto
from sdilej_serialy.media.sdilej import SdilejError
from sdilej_serialy.media.models import Candidate

from .auth import TargetLoginUnavailable, source_login_deadline, source_retry_after
from .catalog import load_jsonl
from .continuous import SourceUnavailable, upload_continuously, uploaded_identities
from .episodes import EpisodeSourceProvider
from .fastshare_source import FASTSHARE, SDILEJ, FastShareEpisodeProvider, separate_accounts, source_kind
from .fastshare_source import credentials as fastshare_credentials
from .git_state import GitCheckpointPersister, CheckpointError
from .manifest import SourceManifest
from .models import Episode
from .pipeline import EpisodeState, atomic_json, now_iso, target_session
from .quality import ANY_LANGUAGE_POLICY, NON_CZECH_POLICIES, SUBTITLE_POLICIES, QUALITY_POLICY, rank_candidates, upload_eligible, SUBTITLE_POLICY, SLOVAK_POLICY
from .recovery import digest
from .target import episode_key, episode_search_params, listing_rows, target_episode_key
from .resilience import error_evidence, receipt_matches, transient_http

ACCOUNTS = ('a', 'b')


def upload_workers_per_account():
    """Concurrent Prehraj.to uploads per target account (DUAL_WORKERS_PER_ACCOUNT, default 1, max 2)."""
    try:
        value = int(os.environ.get('DUAL_WORKERS_PER_ACCOUNT', '1'))
    except ValueError:
        return 1
    return min(2, max(1, value))


def batch_retry_delay(accounts, minimum=60):
    """Give source checkpoints a quiet window when reconciliation makes no progress."""
    for result in accounts.values():
        if result.get('uploaded_or_reconciled', 0):
            return minimum
        before, after = result.get('target_video_count_before'), result.get('target_video_count_after')
        # Accepted uploads still processing are useful progress too.
        if isinstance(before, int) and isinstance(after, int) and after > before:
            return minimum
    return max(minimum, 300)


def account_batch(rows, state, blocked, alias, limit, fresh_sources=frozenset()):
    from .source_repair import needs_search
    sdilej_only = os.environ.get('SDILEJ_ONLY') == '1'
    eligible = [r for r in rows if r['target_account'] == alias and r['identity'] not in blocked
                and (not sdilej_only or (source_kind(r) == SDILEJ and not needs_search(r)) or r['identity'] in fresh_sources
                     or state.data['episodes'].get(r['identity'], {}).get('prepared_target'))
                and (r.get('source_policy') != SLOVAK_POLICY or r['identity'] in fresh_sources
                     or state.data['episodes'].get(r['identity'], {}).get('prepared_target'))]
    def unavailable_retry(row):
        record = state.data['episodes'].get(row['identity'], {})
        attempts = record.get('attempts', [])
        return (row['identity'] not in fresh_sources and not record.get('prepared_target') and bool(attempts)
                and attempts[-1]['error'] == 'SourceUnavailable')
    # In Sdilej-only mode the discovery lane must confirm a live listing
    # before a failed source is eligible again. Keep pending receipts eligible.
    if sdilej_only:
        eligible = [r for r in eligible if not unavailable_retry(r)]
    retries = [r for r in eligible if unavailable_retry(r)]
    ready = [r for r in eligible if not unavailable_retry(r)]
    if limit <= 2:
        return eligible[:limit]
    allocated = [r for r in ready if state.data['episodes'].get(r['identity'], {}).get('prepared_target')]
    fresh = [r for r in ready if not state.data['episodes'].get(r['identity'], {}).get('prepared_target')]
    if fresh and allocated:
        # A large processing backlog can otherwise fill every batch forever.
        # Reserve one reconciliation per owner while admitting fresh episodes.
        retry_rows = retries[:min(2, limit - 2)]
        chosen = retry_rows + allocated[:1] + fresh[:limit - len(retry_rows) - 1]
        identities = {r['identity'] for r in chosen}
        if len(chosen) < limit:
            chosen.extend(r for r in eligible if r['identity'] not in identities)
            identities = {r['identity'] for r in chosen[:limit]}
        return [r for r in eligible if r['identity'] in identities]
    # Repeated missing sources must not occupy every slot while fresh uploads
    # or receipted targets await processing. Keep owners and relative ranks.
    selected = {r['identity'] for r in retries[:2] + ready[:limit - min(2, len(retries))]}
    return [r for r in eligible if r['identity'] in selected]


def account_digest(email):
    return digest(email.strip().casefold().encode())


def directory_for(root, generation):
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', generation):
        raise ValueError('Invalid dual generation')
    return root / 'dual' / generation


def ranked_sources(sources, catalog):
    """No old upload state or remote discovery participates in this selection."""
    ratings = {int(r['series_id']): r for r in catalog}
    groups = defaultdict(list)
    for row in sources:
        SourceManifest._validate(row)
        if not upload_eligible(row):
            continue
        selected = row['selected']
        if ((row.get('source_policy') not in NON_CZECH_POLICIES and selected.get('audio_language') != 'cs')
                or ((selected.get('language_probability') or 0) < .65 and row.get('source_policy') != ANY_LANGUAGE_POLICY)):
            continue
        key = episode_key(row['display_name'])
        if not key or row['identity'] != Episode.from_dict(row['episode']).identity:
            raise ValueError('Invalid source episode identity')
        groups[key].append(row)
    chosen = []
    for group in groups.values():
        ranked = rank_candidates([Candidate.from_dict(r['selected']) for r in group])
        if not ranked:
            continue
        row = min((r for r in group if r['selected']['source_id'] == ranked[0].source_id),
                  key=lambda r: r['identity'])
        metadata = ratings.get(int(row['episode']['series_id']), {})
        raw_rating = metadata.get('imdb_rating')
        rating = float(raw_rating) if raw_rating is not None else None
        if rating is not None and not 0 <= rating <= 10:
            raise ValueError('Invalid IMDb rating')
        chosen.append(dict(row, imdb_rating=rating, imdb_votes=int(metadata.get('imdb_votes') or 0)))
    chosen.sort(key=lambda r: (r['imdb_rating'] is None, -(r['imdb_rating'] or 0),
                               -r['imdb_votes'], int(r['episode']['series_id']),
                               int(r['episode']['season']), int(r['episode']['episode'])))
    for index, row in enumerate(chosen):
        row['queue_rank'] = index + 1
        row['target_account'] = ACCOUNTS[index % 2]
    if len({r['selected']['source_id'] for r in chosen}) != len(chosen):
        raise ValueError('One source is assigned to multiple episodes')
    return chosen


def prepare(root, generation, manifest, catalog, emails):
    directory = directory_for(root, generation)
    if directory.exists():
        raise ValueError('Dual generation already exists; never reset progress')
    if len(emails) != 2 or len({account_digest(e) for e in emails}) != 2:
        raise ValueError('Two distinct target accounts are required')
    rows = ranked_sources(load_jsonl(manifest), load_jsonl(catalog))
    if len(rows) < 4:
        raise ValueError('At least four verified sources are required')
    payload = ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows).encode()
    plan = dict(schema_version=1, generation=generation, created_at=now_iso(),
                quality_policy=QUALITY_POLICY, selected_count=len(rows),
                manifest_sha256=digest(payload), source_manifest_sha256=digest(manifest.read_bytes()),
                catalog_sha256=digest(catalog.read_bytes()), order='imdb_desc_votes_desc_series_season_episode',
                account_hashes=dict(zip(ACCOUNTS, map(account_digest, emails))),
                workers_per_account=upload_workers_per_account(),
                total_workers=2 * upload_workers_per_account())
    directory.mkdir(parents=True)
    (directory / 'manifest.jsonl').write_bytes(payload)
    atomic_json(directory / 'plan.json', plan)
    atomic_json(directory / 'state.json', dict(schema_version=1, generation=generation,
                account_hashes=plan['account_hashes'],
                manifest_sha256=plan['manifest_sha256'], episodes={}))
    return plan


def load(root, generation, *, additions_payload=None):
    directory = directory_for(root, generation)
    plan = json.loads((directory / 'plan.json').read_text())
    state = json.loads((directory / 'state.json').read_text())
    payload = (directory / 'manifest.jsonl').read_bytes()
    if (plan.get('generation') != generation or state.get('generation') != generation
            or plan.get('schema_version') != 1 or plan.get('quality_policy') != QUALITY_POLICY
            or plan.get('workers_per_account') not in (1, 2)
            or plan.get('total_workers') != 2 * plan.get('workers_per_account')
            or plan.get('account_hashes') != state.get('account_hashes')
            or plan.get('manifest_sha256') != digest(payload)
            or state.get('manifest_sha256') != plan['manifest_sha256']):
        raise ValueError('Dual generation or snapshot mismatch')
    rows = [json.loads(line) for line in payload.splitlines() if line.strip()]
    if len(rows) != plan['selected_count']:
        raise ValueError('Frozen queue length changed')
    additions_path = directory / 'additions.jsonl'
    if additions_payload is not None or additions_path.exists():
        additions = ([json.loads(line) for line in additions_payload.splitlines() if line.strip()]
                     if additions_payload is not None else load_jsonl(additions_path))
        for row in additions:
            SourceManifest._validate(row)
            if (row.get('generation') != generation
                    or row.get('base_manifest_sha256') != plan['manifest_sha256']
                    or row['identity'] != Episode.from_dict(row['episode']).identity
                    or (row.get('source_policy') not in NON_CZECH_POLICIES and row['selected'].get('audio_language') != 'cs')
                    or ((row['selected'].get('language_probability') or 0) < .65
                        and row.get('source_policy') != ANY_LANGUAGE_POLICY)):
                raise ValueError('Invalid prepared addition')
        rows.extend(additions)
    mapping = {r['identity']: r for r in rows}
    if (len(mapping) != len(rows)
            or len({episode_key(r['display_name']) for r in rows}) != len(rows)
            or len({r['selected']['source_id'] for r in rows}) != len(rows)
            or any(not upload_eligible(r) or r['target_account'] != ACCOUNTS[i % 2]
                   or r['queue_rank'] != i + 1 for i, r in enumerate(rows))
            or not set(state['episodes']).issubset(mapping)):
        raise ValueError('Invalid dual queue')
    for identity, record in state['episodes'].items():
        # A record without an owner was only touched (state.row() creates an empty
        # one on a read) and never claimed, so it cannot contradict the queue.
        if record.get('target_account', mapping[identity]['target_account']) != mapping[identity]['target_account']:
            raise ValueError('Persisted episode account changed')
    return directory, plan, rows


class LiveReserve:
    """Admit newly published rows without changing owners or the batch budget."""
    def __init__(self, root, generation, rows, state, batches, limit, persister=None):
        self.root, self.generation, self.rows, self.state = root, generation, rows, state
        self.limit, self.persister = limit, persister
        self.delivered = {a: {r['identity'] for r in batches[a]} for a in ACCOUNTS}
        self.versions = {a: {(r['identity'], state.source_revision(r['identity']))
                             for r in batches[a]} for a in ACCOUNTS}
        self.dispatched = {a: len(batches[a]) for a in ACCOUNTS}
        self.lock = threading.Lock()
        self.last_read = float('-inf')

    def take(self, alias):
        with self.lock:
            if self.dispatched[alias] >= self.limit:
                return None
            if time.monotonic() - self.last_read >= (10 if os.environ.get('SDILEJ_ONLY') == '1' else 15):
                path = directory_for(self.root, self.generation) / 'additions.jsonl'
                relative = str(path.relative_to(self.root))
                payload = (self.persister.read_remote_file(relative, missing_ok=True) if self.persister
                           else path.read_text() if path.exists() else '')
                _, _, latest = load(self.root, self.generation, additions_payload=payload)
                if latest[:len(self.rows)] != self.rows:
                    raise ValueError('Live reserve changed existing queue rows')
                with self.state._lock:
                    self.state.assignments.update({r['identity']: r['target_account'] for r in latest})
                    self.rows[:] = latest
                if getattr(self.state, 'source_repairs', None):
                    self.state.source_repairs.refresh(force=True)
                self.last_read = time.monotonic()
            with self.state._lock:
                return self._take_validated(alias)

    def _take_validated(self, alias):
        # Caller holds the reserve and state locks. Remote fetches above do
        # not hold the state lock, so receipts and claims can be persisted.
        tokens = (self.state.source_repairs.ready_tokens(self.state.data)
                  if getattr(self.state, 'source_repairs', None) else {})
        fresh = set(tokens)
        renewed = {identity for identity, token in tokens.items()
                   if (identity, token) not in self.versions[alias]}
        blocked = (uploaded_identities(self.state) | self.state.retry_deferred_identities()
                   | (self.delivered[alias] - renewed))
        # Retain uncertain allocations, and do not open a new retry lane
        # beyond the two SourceUnavailable retries selected at batch start.
        blocked.update(identity for identity, record in self.state.data['episodes'].items()
                       if (record.get('prepared_target') and not receipt_matches(record))
                       or (identity not in fresh and not record.get('prepared_target') and record.get('attempts')
                           and record['attempts'][-1]['error'] == 'SourceUnavailable'))
        chosen = account_batch(self.rows, self.state, blocked, alias,
                               self.limit - self.dispatched[alias], fresh)
        self.delivered[alias].update(r['identity'] for r in chosen)
        self.versions[alias].update((r['identity'], tokens.get(r['identity'])) for r in chosen)
        self.dispatched[alias] += len(chosen)
        # A dispatch token permits one retry of a newly verified source,
        # not replay of an allocated/uploaded episode. Select the actual
        # replacement only after the global claim, as for initial rows.
        return [dict(r, _dispatch_repair_checksum=tokens[r['identity']])
                if r['identity'] in tokens else r for r in chosen]


class SharedState(EpisodeState):
    def __init__(self, path, assignments, **kwargs):
        super().__init__(path, **kwargs)
        self.assignments = assignments
        self.source_repairs = None

    def source_revision(self, identity):
        with self._lock:
            return self.source_repairs.ready_tokens(self.data).get(identity) if self.source_repairs else None

    def other_account_active(self, alias):
        with self._lock:
            return any(r.get('claim') and r.get('target_account') != alias
                       for r in self.data['episodes'].values())

    def retry_deferred_identities(self):
        with self._lock:
            fresh = self.source_repairs.ready(self.data) if self.source_repairs else set()
            return super().retry_deferred_identities() - fresh

    def claim(self, episode, worker_id, **kwargs):
        with self._lock:
            row = self.row(episode)
            owner = self.assignments[episode.identity]
            if row.get('target_account', owner) != owner:
                raise RuntimeError('Episode account changed')
            row['target_account'] = owner
            return super().claim(episode, worker_id, **kwargs)


def confirmed_uploads(data, alias):
    # Ownerless records are empty read artifacts of state.row() and hold no upload.
    return sum(bool(r.get('upload')) for r in data['episodes'].values() if r.get('target_account') == alias)


def credentials(plan, accounts=ACCOUNTS):
    result = {}
    for alias in accounts:
        email = os.environ.get(f'PREHRAJTO_{alias.upper()}_EMAIL', '')
        password = os.environ.get(f'PREHRAJTO_{alias.upper()}_PASSWORD', '')
        if not password or account_digest(email) != plan['account_hashes'][alias]:
            raise RuntimeError(f'Target {alias} credentials do not match frozen plan')
        result[alias] = (email, password)
    return result


def verify_pilot(rows, state, sessions):
    for row in rows[:4]:
        saved = state.data['episodes'].get(row['identity'], {})
        upload = saved.get('upload')
        if not upload or saved.get('prepared_target') or saved.get('claim'):
            raise RuntimeError('Pilot transfer not confirmed')
        params = episode_search_params(row['display_name'])
        wanted = target_episode_key(episode_key(row['display_name']))
        for alias, session in sessions.items():
            response = session.get(prehrajto.BASE_URL + '/profil/nahrana-videa',
                                   params=params, timeout=30)
            response.raise_for_status()
            if 'uploadedVideoListing' not in response.text:
                raise RuntimeError('Pilot listing unavailable')
            matches = [r for r in listing_rows(response.text) if target_episode_key(r['key']) == wanted]
            expected = [upload['target_video_id']] if alias == row['target_account'] else []
            if [r['id'] for r in matches] != expected:
                raise RuntimeError('Pilot target missing, duplicated or on wrong account')
    counts = {a: prehrajto.uploaded_video_count(s) for a, s in sessions.items()}
    if any(count is None or count < 2 for count in counts.values()):
        raise RuntimeError('Both accounts must confirm pilot statistics')
    state.data['pilot_verified_at'] = now_iso()
    state.data['pilot_counts'] = counts
    state.save()


def _run(root, generation, mode, limit_per_account=25, persist=False, idle_refill_seconds=0,
         stop_claiming_at=None, account=None):
    if os.environ.get('DUAL_ENABLED') != 'true':
        raise RuntimeError('Dual upload is disabled')
    if (mode not in ('pilot', 'full') or not 1 <= limit_per_account <= 25
            or mode == 'pilot' and limit_per_account < 2 or not 0 <= idle_refill_seconds <= 300):
        raise ValueError('Invalid dual run mode or batch limit')
    if account is not None and (account not in ACCOUNTS or mode != 'full'):
        raise ValueError('An individual account requires full mode')
    active_accounts = (account,) if account else ACCOUNTS
    if stop_claiming_at is not None and (not math.isfinite(stop_claiming_at) or stop_claiming_at <= 0):
        raise ValueError('Invalid workflow claim deadline')
    # One absolute job deadline survives batch restarts. Convert it once so a
    # wall-clock adjustment cannot extend either account's admission window.
    claim_deadline = (time.monotonic() + max(0, stop_claiming_at - time.time())
                      if stop_claiming_at is not None else None)
    directory, plan, rows = load(root, generation)
    report_path = directory / 'report.json'
    persister = GitCheckpointPersister(root, (report_path,)) if persist else None
    if persister:
        # Publish only after this process has imported the policy-aware loader.
        # An older, still-running uploader must never receive foreign rows.
        capability_path = directory / 'uploader-capabilities.json'
        atomic_json(capability_path, dict(schema_version=1, subtitle_queue_version=2, audio_queue_version=1, generation=generation,
                    source_policies=list(NON_CZECH_POLICIES), updated_at=now_iso(),
                    run_id=os.environ.get('GITHUB_RUN_ID')))
        persister(capability_path)
    state = SharedState(directory / 'state.json', {r['identity']: r['target_account'] for r in rows},
                        on_save=persister)
    from .source_audit import UpgradeFeed, UPGRADES_PATH
    upgrade_path = root / UPGRADES_PATH
    read_upgrades = (lambda: persister.read_remote_file(UPGRADES_PATH)) if persister else (
        lambda: upgrade_path.read_text() if upgrade_path.exists() else '')
    upgrade_feed = UpgradeFeed(read_upgrades)
    from .source_repair import SourceRepairFeed
    repairs_path = directory / 'source-repairs.jsonl'
    repairs_relative = str(repairs_path.relative_to(root))
    read_repairs = (lambda: persister.read_remote_file(repairs_relative, missing_ok=True)) if persister else (
        lambda: repairs_path.read_text() if repairs_path.exists() else '')
    repair_feed = SourceRepairFeed(plan, rows, read_repairs)
    repair_feed.refresh()
    state.source_repairs = repair_feed
    if state.data.get('halted_at'):
        raise RuntimeError('Dual queue halted after an error; manual review is required')
    if mode == 'full' and not state.data.get('pilot_verified_at'):
        raise RuntimeError('A verified four-episode pilot is required')
    creds = credentials(plan, active_accounts)
    metadata_path = root / 'state/series-metadata.json'
    series_metadata = json.loads(metadata_path.read_text()) if metadata_path.exists() else {}
    shared_credentials = os.environ.get('SDILEJ_EMAIL'), os.environ.get('SDILEJ_PASSWORD')
    source_credentials = {None: shared_credentials}
    source_for = {}
    for alias in active_accounts:
        prefix = f'SDILEJ_{alias.upper()}'
        dedicated = os.environ.get(prefix + '_EMAIL'), os.environ.get(prefix + '_PASSWORD')
        if any(dedicated) and not all(dedicated):
            raise RuntimeError(f'Incomplete dedicated source credentials for target {alias}')
        if all(dedicated):
            source_credentials[alias] = dedicated
        else:
            if account is not None or os.environ.get('SDILEJ_ONLY') == '1':
                raise RuntimeError(f'Dedicated source credentials are required for target {alias}')
            if not all(shared_credentials):
                raise RuntimeError('Source credentials are required')
        source_for[alias] = alias if all(dedicated) else None
    sessions = {}
    source_sessions = ExitStack()
    source_lock = threading.Lock()
    source_masters, source_errors = {}, {}
    source_login_slots = set()
    now = datetime.now(UTC)
    source_deadlines = {slot: source_login_deadline(root, generation, now, slot)
                        for slot in (None, *ACCOUNTS)}

    def source_provider(slot):
        # Workers for the same source account share one authentication attempt.
        with source_lock:
            if slot in source_errors:
                raise SourceUnavailable('Source login unavailable') from source_errors[slot]
            deadline = source_deadlines[slot]
            if deadline and datetime.now(UTC) < deadline:
                raise SourceUnavailable('Source login is in its cooldown window')
            if slot not in source_masters:
                source_login_slots.add(slot)
                try:
                    master = EpisodeSourceProvider.authenticated(*source_credentials[slot])
                except (SdilejError, requests.RequestException) as error:
                    source_errors[slot] = error
                    source_deadlines[slot] = source_retry_after(error, datetime.now(UTC))
                    raise SourceUnavailable('Source login unavailable') from error
                source_masters[slot] = master
                source_sessions.callback(master.session.close)
            worker = source_masters[slot].fork_worker()
            source_sessions.callback(worker.session.close)
            return worker

    def fastshare_provider(alias):
        auth = fastshare_credentials(account=alias)
        key = f'{FASTSHARE}-{alias}' if separate_accounts(os.environ) else FASTSHARE
        with source_lock:
            if key in source_errors:
                raise SourceUnavailable('FastShare login unavailable') from source_errors[key]
            if key not in source_masters:
                source_login_slots.add(key)
                try:
                    master = FastShareEpisodeProvider.authenticated(*auth)
                except (SdilejError, requests.RequestException) as error:
                    source_errors[key] = error
                    raise SourceUnavailable('FastShare login unavailable') from error
                source_masters[key] = master
                source_sessions.callback(master.session.close)
            worker = source_masters[key].fork_worker()
            source_sessions.callback(worker.session.close)
            return worker

    stop = threading.Event()
    transient_pause = threading.Event()
    target_login_unavailable = False
    retry_delay_seconds = 60
    results = {}
    try:
        for alias, (email, password) in creds.items():
            sessions[alias] = target_session(email, password, expected_email=email)
        counts = {a: prehrajto.uploaded_video_count(s) for a, s in sessions.items()}
        if any(c is None for c in counts.values()):
            raise RuntimeError('Cannot verify selected account statistics')
        if not state.data.get('initialized_at'):
            if account is not None or any(counts.values()) or state.data['episodes']:
                raise RuntimeError('New generation requires two empty accounts')
            state.data['initialized_at'] = now_iso()
            state.save()
        else:
            for alias, count in counts.items():
                confirmed = confirmed_uploads(state.data, alias)
                if count < confirmed:
                    raise RuntimeError('Target lost confirmed videos; refusing automatic replay')
        if mode == 'full':
            from .pending_reconcile import reconcile_pending
            outcome = reconcile_pending(state, rows, sessions)
            if any(outcome.values()):
                print(f'pending_reconcile {json.dumps(outcome)}', flush=True)
        blocked = uploaded_identities(state) | state.retry_deferred_identities()
        # These allocations require manual evidence, not another upload attempt.
        # Reclaiming them every batch cannot resolve anything and can consume all
        # 25 slots ahead of fresh episodes. Keep them reserved and reported;
        # valid complete-transfer receipts still enter automatic reconciliation.
        blocked.update(identity for identity, record in state.data['episodes'].items()
                       if record.get('prepared_target') and not receipt_matches(record))
        selected = rows[:4] if mode == 'pilot' else rows
        fresh = repair_feed.ready(state.data)
        batches = {a: account_batch(selected, state, blocked, a, limit_per_account, fresh) for a in ACCOUNTS}
        reserve = LiveReserve(root, generation, rows, state, batches, limit_per_account, persister)

        def select_source(row):
            from .episodes import native_czech_name
            repaired = repair_feed.select(row)
            if os.environ.get('SDILEJ_ONLY') == '1':
                from .source_repair import needs_search
                selected = row if needs_search(repaired) else repaired
                if needs_search(selected):
                    raise SourceUnavailable('Current Sdilej search required')
            else:
                selected = repaired if repaired.get('source_repair') else upgrade_feed.select(row)
            return native_czech_name(selected, series_metadata)

        def account_worker(alias):
            email, password = creds[alias]
            slot = source_for[alias]
            source_email, source_password = source_credentials[slot]

            def worker_login():
                client = target_session(email, password, expected_email=email)
                if mode == 'full':
                    from .managed_target import ManagedTargetSession
                    return ManagedTargetSession(client, state, alias)
                return client
            try:
                return upload_continuously(batches[alias], state, workers=upload_workers_per_account(),
                    source_email=source_email, source_password=source_password,
                    target_email=email, target_password=password, require_original_size=True,
                    target_login=worker_login, stop_event=stop,
                    source_provider=lambda kind=SDILEJ: (fastshare_provider(alias)
                                                         if kind == FASTSHARE else source_provider(slot)),
                    select_source=select_source, recover_source_errors=True,
                    recover_target_errors=True, transient_pause=transient_pause,
                    claim_deadline=claim_deadline,
                    **({'refill_rows': lambda: reserve.take(alias), 'idle_refill_seconds': idle_refill_seconds,
                         'refill_interval_seconds': 10 if os.environ.get('SDILEJ_ONLY') == '1' else 15,
                        'keep_waiting': lambda: state.other_account_active(alias)}
                       if mode == 'full' else {}))
            except SourceUnavailable as error:
                # No target was allocated in this account worker. The other
                # account may continue; the next batch retries source login.
                return {'source_unavailable': True, 'source_error': error_evidence(error.__cause__ or error)}
            except Exception as error:
                if transient_http(error):
                    transient_pause.set()
                else:
                    stop.set()
                raise

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = {a: executor.submit(account_worker, a) for a in active_accounts
                       if batches[a] or mode == 'full' and idle_refill_seconds > 0}
            for alias, future in futures.items():
                results[alias] = future.result()
        if stop.is_set():
            raise RuntimeError('A transfer failed; both account queues have been stopped')
        if mode == 'pilot' and all(state.uploaded(Episode.from_dict(r['episode'])) for r in rows[:4]):
            verify_pilot(rows, state, sessions)
    except Exception as error:
        if isinstance(error, CheckpointError):
            # Every claim/allocation intent remains in this shared state.
            # A successful durable retry permits a later batch; a repeated
            # storage failure propagates without turning a network outage
            # into a permanent account/integrity halt.
            transient_pause.set()
            state.data['last_checkpoint_error'] = dict(at=now_iso(), **error_evidence(error))
            state.save()
            print('checkpoint_batch_deferred', flush=True)
        elif transient_http(error) and not stop.is_set():
            transient_pause.set()
            target_login_unavailable = isinstance(error, TargetLoginUnavailable)
            if target_login_unavailable:
                retry_delay_seconds = 300
            state.data['last_transient_error'] = dict(at=now_iso(), **error_evidence(error))
            state.save()
            print(f'target_batch_deferred error={error_evidence(error)}', flush=True)
        else:
            # Credential/account, integrity and checkpoint failures remain fatal.
            state.data['halted_at'] = now_iso()
            state.data['halt_reason'] = type(error).__name__
            state.data['halt_evidence'] = error_evidence(error)
            state.save()
            raise
    finally:
        source_sessions.close()
        completed = Counter(r['target_account'] for r in state.data['episodes'].values() if r.get('upload'))
        report = dict(generation=generation, run_id=os.environ.get('GITHUB_RUN_ID'),
                      total=len(rows), completed=sum(completed.values()),
                      completed_by_account={a: completed[a] for a in ACCOUNTS},
                      remaining=len(rows) - sum(completed.values()), accounts=results,
                      halted=bool(state.data.get('halted_at')), updated_at=now_iso())
        if source_deadlines[None]:
            report['source_login_resume_at'] = source_deadlines[None].isoformat()
        dedicated_deadlines = {alias: source_deadlines[alias].isoformat() for alias in ACCOUNTS
                               if source_deadlines[alias]}
        if dedicated_deadlines:
            report['dedicated_source_resume_at'] = dedicated_deadlines
        report['source_login_started'] = sorted(slot or 'shared' for slot in source_login_slots)
        report['fastshare_login_verified'] = any((s or '').startswith(FASTSHARE) for s in source_masters)
        report['source_login_verified'] = [alias for alias in active_accounts
                                           if source_for[alias] in source_masters]
        report['source_session_restored'] = [alias for alias in report['source_login_verified']
                                             if getattr(source_masters[source_for[alias]].session,
                                                        'source_session_restored', False)]
        if account:
            report['selected_account'] = account
        report['retry_deferred'] = len(state.retry_deferred_identities())
        report['transient_pause'] = transient_pause.is_set()
        report['target_login_unavailable'] = target_login_unavailable
        report['retry_delay_seconds'] = retry_delay_seconds
        report['stop_claiming_at'] = stop_claiming_at
        report['claim_deadline_reached'] = claim_deadline is not None and time.monotonic() >= claim_deadline
        if not report['transient_pause'] and not report['claim_deadline_reached']:
            report['retry_delay_seconds'] = batch_retry_delay(results, retry_delay_seconds)
        report['pending_confirmation'] = sum(bool(r.get('prepared_target')) for r in state.data['episodes'].values())
        atomic_json(report_path, report)
        if persister:
            persister(state.path)
        for session in sessions.values():
            session.close()
    return report


def run(root, generation, mode, limit_per_account=25, persist=False, idle_refill_seconds=0,
        stop_claiming_at=None, account=None):
    # Actions concurrency serializes runners; this lock also rejects two local
    # processes using the same working tree. Never lock a file replaced by save.
    import fcntl
    directory = directory_for(root, generation)
    with (directory / '.run.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another process owns this dual queue') from None
        return _run(root, generation, mode, limit_per_account, persist, idle_refill_seconds,
                    stop_claiming_at, account)


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=('prepare', 'run'))
    parser.add_argument('--generation', required=True)
    parser.add_argument('--mode', choices=('pilot', 'full'), default='pilot')
    parser.add_argument('--limit-per-account', type=int, default=25)
    parser.add_argument('--account', choices=ACCOUNTS)
    parser.add_argument('--persist-git-state', action='store_true')
    parser.add_argument('--idle-refill-seconds', type=float, default=300)
    parser.add_argument('--stop-claiming-at', type=float,
                        help='Unix timestamp after which no new transfers start; active transfers drain')
    args = parser.parse_args()
    root = Path(os.environ.get('GITHUB_WORKSPACE', Path(__file__).resolve().parents[2])).resolve()
    if args.command == 'prepare':
        result = prepare(root, args.generation, root / 'manifests/selected-episodes.jsonl',
                         root / 'backlog/series-episodes.jsonl.gz',
                         [os.environ[f'PREHRAJTO_{a.upper()}_EMAIL'] for a in ACCOUNTS])
    else:
        result = run(root, args.generation, args.mode, args.limit_per_account, args.persist_git_state,
                     args.idle_refill_seconds, args.stop_claiming_at, args.account)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
