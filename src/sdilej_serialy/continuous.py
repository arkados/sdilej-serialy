"""Concurrent, leased upload workers for an already verified source manifest."""

from __future__ import annotations

import concurrent.futures
import collections
import fcntl
import math
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
import threading
import time
import uuid
from collections.abc import Callable

import requests
from sdilej_serialy.media import prehrajto
from sdilej_serialy.media.models import Candidate
from sdilej_serialy.media.sdilej import SdilejError

from .episodes import EpisodeSourceProvider
from .fastshare_source import FASTSHARE, SDILEJ, FastShareEpisodeProvider, source_kind
from .fastshare_source import credentials as fastshare_credentials
from .models import Episode
from .pipeline import EpisodeState, target_session
from .target import existing_episode
from .quality import upload_eligible, current_upload_eligible
from .git_state import CheckpointError
from .source_transfer import FreshSourceSession, SourceUnavailable
from .source_detail import MissingSourceDetail
from .resilience import (TargetPending, error_evidence, receipt_matches,
                         receipt_requester, transient_http)


def prepare_source(provider, candidate, require_original_size):
    for attempt in range(3):
        try:
            refreshed = provider.refresh(candidate, session=provider.session)
            if (refreshed.source_id, refreshed.url) != (candidate.source_id, candidate.url):
                raise RuntimeError('Verified source identity changed before upload')
            if require_original_size:
                from .source_detail import resolve_original
                refreshed = resolve_original(provider.session, refreshed)
                if not candidate.size_bytes or refreshed.size_bytes != candidate.size_bytes:
                    raise RuntimeError('Recovery original size changed; source requires review')
            return refreshed
        except (SdilejError, requests.RequestException) as error:
            if attempt == 2 or isinstance(error, MissingSourceDetail):
                raise SourceUnavailable('Source preparation failed before target allocation') from error
            print(f'source_retry={attempt + 1} error={type(error).__name__}', flush=True)
            time.sleep(2 ** (attempt + 1))


def uploaded_identities(state: EpisodeState) -> set[str]:
    return {
        identity
        for identity, row in state.data["episodes"].items()
        if row.get("upload", {}).get("target_video_id")
    }


def target_confirmed(session, video_id: str, display_name: str) -> bool:
    # The default listing searches only its current folder. A moved video can
    # still be verified by its account-owned ID and semantic episode heading.
    # Callers use this after a completed relay without a gateway receipt.
    return (prehrajto.uploaded_video_count(session) is not None
            and existing_episode(session, display_name, video_id) == str(video_id))


@contextmanager
def serial_transfer():
    """Keep both accounts behind a single gate until the relay has finished."""
    directory = os.environ.get('SERIAL_TRANSFER_DIR')
    if not directory:
        yield
        return
    with (Path(directory) / 'video.lock').open('a+') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        guard.seek(0)
        previous = guard.read().strip()
        # A killed worker leaves "busy"; allow a full quiet window on recovery.
        delay = 10 if previous == 'busy' else float(previous or 0) - time.time()
        if delay > 0:
            time.sleep(delay)
        guard.truncate(0)
        guard.write('busy')
        guard.flush()
        try:
            yield
        finally:
            guard.truncate(0)
            guard.write(str(time.time() + 10))
            guard.flush()


def upload_continuously(
    rows: list[dict],
    state: EpisodeState,
    *,
    workers: int,
    source_email: str,
    source_password: str,
    target_email: str,
    target_password: str,
    refill_rows: Callable[[], list[dict] | None] | None = None,
    refill_interval_seconds: float = 15,
    idle_refill_seconds: float = 0,
    keep_waiting: Callable[[], bool] | None = None,
    claim_deadline: float | None = None,
    require_original_size: bool = False,
    target_login: Callable[[], object] | None = None,
    # Called with no argument for Sdilej (compatible with existing callers)
    # and with FASTSHARE for FastShare rows: each source has its own account.
    source_provider: Callable[..., EpisodeSourceProvider] | None = None,
    stop_event: threading.Event | None = None,
    select_source: Callable[[dict], dict] | None = None,
    recover_source_errors: bool = False,
    recover_target_errors: bool = False,
    transient_pause: threading.Event | None = None,
) -> dict:
    if not 1 <= workers <= 6:
        raise ValueError("workers must be between 1 and 6")
    if not 0 <= idle_refill_seconds <= 300:
        raise ValueError('Invalid idle refill duration')
    if claim_deadline is not None and not math.isfinite(claim_deadline):
        raise ValueError('Invalid monotonic claim deadline')

    def admission_closed():
        return claim_deadline is not None and time.monotonic() >= claim_deadline

    released = state.release_orphaned_claims()
    pending = collections.deque(
        row for row in rows
        if not state.uploaded(Episode.from_dict(row["episode"]))
    )
    if not pending and refill_rows is None:
        return {"released_orphaned_claims": released, "queued": len(rows), "uploaded_or_reconciled": 0,
                "target_video_count_before": None, "target_video_count_after": None,
                "claim_deadline_reached": admission_closed()}

    known_identities = {str(row["identity"]) for row in rows}
    known_versions = {(str(row['identity']), row.get('_dispatch_repair_checksum')) for row in rows}
    queue_condition = threading.Condition()
    in_flight = 0
    refilling = False
    refill_closed = False
    idle_since = None

    def login_source(kind=SDILEJ):
        if kind == FASTSHARE:
            return (source_provider(FASTSHARE) if source_provider is not None
                    else FastShareEpisodeProvider.authenticated(*fastshare_credentials()))
        return (source_provider() if source_provider is not None
                else EpisodeSourceProvider.authenticated(source_email, source_password))

    def login_pair(_index: int):
        provider = None if recover_source_errors else login_source()
        target = target_login() if target_login else target_session(target_email, target_password)
        return provider, target

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        pairs = list(executor.map(login_pair, range(workers)))
        source_login_errors = {}
        before = None if recover_target_errors else prehrajto.uploaded_video_count(pairs[0][1])
        execution = uuid.uuid4().hex

        def take_next_row() -> dict | None:
            nonlocal in_flight, refilling, refill_closed, idle_since
            while True:
                refill_leader = False
                with queue_condition:
                    # Drain existing transfers instead of starting the rest of
                    # a preloaded batch past the workflow's admission deadline.
                    if admission_closed():
                        return None
                    if stop_event is not None and stop_event.is_set():
                        return None
                    if transient_pause is not None and transient_pause.is_set():
                        return None
                    if pending:
                        idle_since = None
                        in_flight += 1
                        return pending.popleft()
                    if in_flight == 0 and idle_since is None:
                        idle_since = time.monotonic()
                    elif in_flight:
                        idle_since = None
                    idle_expired = in_flight == 0 and time.monotonic() - idle_since >= idle_refill_seconds
                    peer_active = (idle_expired and idle_refill_seconds > 0
                                   and keep_waiting is not None and keep_waiting())
                    if refill_rows is None or refill_closed or idle_expired and not peer_active:
                        return None
                    if not refilling:
                        refilling = True
                        refill_leader = True
                    else:
                        queue_condition.wait()
                        continue
                if refill_leader:
                    fresh_rows: list[dict] = []
                    try:
                        fresh_rows = refill_rows()
                    except Exception as error:
                        if recover_target_errors and isinstance(error, CheckpointError):
                            # A failed read of the append-only feed is not an
                            # integrity violation. Drain current relays and
                            # retry the same durable queue in the next batch.
                            if transient_pause is not None:
                                transient_pause.set()
                            with queue_condition:
                                refilling = False
                                queue_condition.notify_all()
                            return None
                        if not transient_http(error):
                            # A bad live queue/checkpoint is an integrity failure,
                            # not an empty reserve. Wake peers and fail closed.
                            if stop_event is not None:
                                stop_event.set()
                            with queue_condition:
                                refilling = False
                                queue_condition.notify_all()
                            raise
                        print(f"queue_refill_failed={type(error).__name__}", flush=True)
                    added = 0
                    with queue_condition:
                        if fresh_rows is None:
                            # The owner-specific budget is exhausted, not a
                            # temporary lack of new verified sources.
                            refill_closed = True
                            refilling = False
                            queue_condition.notify_all()
                            return None
                        for row in fresh_rows:
                            identity = str(row["identity"])
                            token = row.get('_dispatch_repair_checksum')
                            version = (identity, token)
                            if version in known_versions:
                                continue
                            if identity in known_identities:
                                revision = getattr(state, 'source_revision', None)
                                if not token or not callable(revision) or revision(identity) != token:
                                    continue
                            known_versions.add(version)
                            known_identities.add(identity)
                            pending.append(row)
                            added += 1
                    if added:
                        with queue_condition:
                            refilling = False
                            queue_condition.notify_all()
                        print(f"queue_refilled={added}", flush=True)
                    else:
                        time.sleep(refill_interval_seconds)
                        with queue_condition:
                            refilling = False
                            queue_condition.notify_all()

        def worker(index: int) -> int:
            nonlocal in_flight
            provider, target = pairs[index]
            # One session per source kind: a Sdilej login cooldown must not
            # stop FastShare rows, nor the reverse.
            providers = {} if provider is None else {SDILEJ: provider}
            completed = 0
            while True:
                row = take_next_row()
                if row is None:
                    return completed
                upload_request = None
                source_request = None
                transfer = ExitStack()
                try:
                    if not upload_eligible(row):
                        print(f"upload_deferred=quality_review identity={row['identity']}", flush=True)
                        continue
                    if admission_closed():
                        continue
                    episode = Episode.from_dict(row["episode"])
                    with state._lock:
                        if ((index, source_kind(row)) in source_login_errors
                                and not state.row(episode).get('prepared_target')):
                            continue
                        # Check after acquiring the shared state lock as well:
                        # another worker's checkpoint can outlive the deadline.
                        if admission_closed() or not state.claim(episode, f"{execution}-worker-{index}"):
                            continue
                    candidate = Candidate.from_dict(row["selected"])
                    if recover_target_errors and state.row(episode).get('prepared_target'):
                        record = state.row(episode)
                        if receipt_matches(record):
                            target_id = record['prepared_target']['target_video_id']
                            name = record.get('source', {}).get('display_name', row['display_name'])
                            # This is the same complete, accepted gateway transfer
                            # that would have committed in the original worker.
                            state.success(episode, target_id, name)
                            print(f"upload_reconciled video_id={target_id} evidence=gateway_receipt", flush=True)
                            completed += 1
                            continue
                        raise TargetPending('Allocated target requires confirmation; no new upload')
                    if not recover_target_errors:
                        existing = existing_episode(target, row["display_name"],
                                                    state.row(episode).get('prepared_target', {}).get('target_video_id'))
                        if existing:
                            if require_original_size and state.row(episode).get('prepared_target'):
                                raise RuntimeError('Recovery transfer is uncertain; retain target for review')
                            state.success(episode, existing, row["display_name"])
                            completed += 1
                            continue
                    if state.row(episode).get("prepared_target"):
                        raise RuntimeError("Existing upload requires reconciliation")
                    if select_source:
                        # Resolve an upgrade only after the global episode claim,
                        # and never change a source with an allocated target.
                        row = select_source(row)
                        candidate = Candidate.from_dict(row['selected'])
                        if not current_upload_eligible(row):
                            with state._lock:
                                state.row(episode).pop('claim', None)
                                state.save()
                            print(f"upload_deferred=language_review identity={row['identity']}", flush=True)
                            continue
                    elif not current_upload_eligible(row):
                        with state._lock:
                            state.row(episode).pop('claim', None)
                            state.save()
                        continue
                    kind = source_kind(candidate)
                    if kind == FASTSHARE and os.environ.get('SDILEJ_ONLY') == '1':
                        # Keep the frozen queue intact until a validated replacement arrives.
                        with state._lock:
                            state.row(episode).pop('claim', None)
                            state.save()
                        continue
                    if kind not in providers:
                        # Checking an existing target receipt or waiting for refill
                        # does not require opening a source session.
                        try:
                            providers[kind] = login_source(kind)
                        except (SdilejError, requests.RequestException, SourceUnavailable) as error:
                            source_login_errors[(index, kind)] = error_evidence(error.__cause__ or error)
                            with state._lock:
                                state.row(episode).pop('claim', None)
                                state.save()
                            print(f"source_login_deferred source={kind} "
                                  f"error={source_login_errors[(index, kind)]}", flush=True)
                            continue
                    provider = providers[kind]
                    transfer.enter_context(serial_transfer())
                    if admission_closed() or (stop_event and stop_event.is_set()) or (
                            transient_pause and transient_pause.is_set()):
                        with state._lock:
                            state.row(episode).pop('claim', None)
                            state.save()
                        continue
                    if select_source:
                        with state._lock:
                            if row.get('source_repair'):
                                # A failing replacement keeps its backoff once a
                                # source session is available to attempt it.
                                state.row(episode)['source_repair_checksum'] = row['source_repair']['checksum']
                            state.prepared(episode, candidate, row['display_name'])
                    refreshed = prepare_source(provider, candidate, require_original_size)

                    def prepared(video_id: str, size: int) -> None:
                        state.row(episode)["prepared_target"] = {"target_video_id": video_id, "size_bytes": size}
                        state.save()

                    state.row(episode)["prepared_target"] = {"creation_intent": True}
                    state.save()
                    upload_request = receipt_requester(state, episode) if recover_target_errors else None
                    options = dict(upload_requester=upload_request, require_gateway_receipt=True) if upload_request else {}
                    source_request = FreshSourceSession(provider, candidate,
                                                        require_original_size=require_original_size)
                    result = prehrajto.relay_upload(target, source_request, refreshed, row["display_name"], episode.description,
                                                   on_prepared=prepared, **options)
                    if upload_request:
                        # The SDK may return from its monitor while the POST is
                        # still awaiting a response. Keep this worker occupied
                        # and retain the allocation until acceptance is durable.
                        upload_request.finished.wait()
                        record = state.row(episode)
                        if (not receipt_matches(record)
                                or str(result.video_id) != str(record["transfer_receipt"]["target_video_id"])):
                            raise TargetPending('Relay returned without a complete accepted-transfer receipt')
                    elif not target_confirmed(target, result.video_id, row["display_name"]):
                        raise RuntimeError("Target listing and statistics did not confirm the uploaded episode")
                    state.success(episode, result.video_id, row["display_name"])
                    if upload_request:
                        try:
                            prehrajto.rename_video(target, result.video_id, row["display_name"])
                        except (prehrajto.PrehrajtoError, requests.RequestException) as error:
                            print(f"target_rename_deferred video_id={result.video_id} error={type(error).__name__}", flush=True)
                    completed += 1
                except Exception as error:
                    if source_request is not None and source_request.failure_before_return is error:
                        with state._lock:
                            record = state.row(episode)
                            if record.get('prepared_target') == {'creation_intent': True} and not record.get('transfer_receipt'):
                                # The source GET failed before the SDK could
                                # allocate anything. Persist removal with failure;
                                # never remove an ID or an older uncertain intent.
                                record.pop('prepared_target')
                    if upload_request and not upload_request.finished.is_set():
                        # The relay monitor can fail before its HTTP thread ends.
                        # Do not let a new batch exceed the two-transfer limit.
                        if transient_pause is not None:
                            transient_pause.set()
                        print(f'waiting_for_transfer_exit identity={row["identity"]}', flush=True)
                        upload_request.finished.wait()
                    if recover_target_errors and isinstance(error, CheckpointError):
                        # Halt new claims until the entire shared state (including
                        # the allocation intent/ID) is successfully pushed. If this
                        # retry also fails, propagate to the fatal circuit breaker.
                        if transient_pause is not None:
                            transient_pause.set()
                        state.failure(episode, error)
                        print(f'checkpoint_recovered identity={row["identity"]} error={error_evidence(error)}', flush=True)
                        continue
                    source_deferred = (recover_source_errors and isinstance(error, SourceUnavailable)
                                       and not state.row(episode).get('prepared_target'))
                    target_deferred = recover_target_errors and not source_deferred and (transient_http(error)
                        or isinstance(error, TargetPending)
                        or isinstance(error, prehrajto.PrehrajtoError) and bool(state.row(episode).get('prepared_target')))
                    if target_deferred and transient_http(error) and transient_pause is not None:
                        transient_pause.set()
                    if stop_event is not None and not (source_deferred or target_deferred):
                        stop_event.set()
                    try:
                        # A newly allocated target can appear in the listing
                        # before its bytes arrive. Strict replay must not call
                        # that a successful transfer after an exception.
                        reconciled = None
                        record = state.row(episode)
                        if (require_original_size and recover_target_errors
                                and isinstance(error, prehrajto.PrehrajtoError) and receipt_matches(record)):
                            reconciled = record['prepared_target']['target_video_id']
                        elif not require_original_size and not recover_target_errors:
                            reconciled = existing_episode(target, row["display_name"],
                                record.get('prepared_target', {}).get('target_video_id'))
                    except Exception:
                        reconciled = None
                    if reconciled:
                        state.success(episode, reconciled, row["display_name"])
                        completed += 1
                    else:
                        state.failure(episode, error)
                    outcome = ('upload_reconciled' if reconciled else 'source_deferred' if source_deferred
                               else 'target_deferred' if target_deferred else 'upload_failed')
                    print(f"{outcome} identity={row.get('identity')} error={error_evidence(error)}", flush=True)
                finally:
                    transfer.close()
                    with queue_condition:
                        in_flight -= 1
                        queue_condition.notify_all()

        completed = sum(executor.map(worker, range(workers)))
        try:
            after = None if recover_target_errors else prehrajto.uploaded_video_count(pairs[0][1])
        except Exception as error:
            if not recover_target_errors or not transient_http(error):
                raise
            after = None
            if transient_pause is not None:
                transient_pause.set()
            print(f'target_statistics_deferred error={error_evidence(error)}', flush=True)
    result = {"released_orphaned_claims": released, "queued": len(known_identities), "uploaded_or_reconciled": completed,
              "target_video_count_before": before, "target_video_count_after": after,
              "claim_deadline_reached": admission_closed()}
    if source_login_errors:
        result.update(source_unavailable=True, source_error=next(iter(source_login_errors.values())))
    return result
