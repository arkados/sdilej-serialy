"""Resolve allocated targets that never received a transfer receipt.

A target ID is allocated before the bytes are sent. When the receipt was lost
the row stays blocked as an uncertain allocation forever. The target account is
the evidence: if the allocated video (or the same episode) is listed there the
episode is done, otherwise the allocation is released so it can be uploaded.
"""
from __future__ import annotations

from .models import Episode
from .resilience import receipt_matches
from .target import existing_episode


def reconcile_pending(state, rows, sessions, *, limit=150, log=print):
    """Return counts of confirmed, released and skipped allocations."""
    by_identity = {r['identity']: r for r in rows}
    result = dict(confirmed=0, released=0, skipped=0)
    with state._lock:
        candidates = [(identity, dict(record)) for identity, record in state.data['episodes'].items()
                      if record.get('prepared_target') and not record.get('upload') and not record.get('claim')
                      and not receipt_matches(record) and identity in by_identity
                      and record.get('target_account') in sessions]
    for identity, record in candidates[:limit]:
        row = by_identity[identity]
        episode = Episode.from_dict(row['episode'])
        known = (record['prepared_target'] or {}).get('target_video_id')
        if not str(known or '').isdigit():
            # An intent without a real target ID has no evidence to judge by.
            result['skipped'] += 1
            continue
        name = (record.get('source') or {}).get('display_name') or row['display_name']
        try:
            found = existing_episode(sessions[record['target_account']], name,
                                     known)
        except Exception as error:  # an unreadable target never releases anything
            result['skipped'] += 1
            log(f'pending_reconcile_skipped identity={identity} error={type(error).__name__}', flush=True)
            continue
        if found:
            state.success(episode, found, name)
            result['confirmed'] += 1
        else:
            with state._lock:
                saved = state.row(episode)
                saved.pop('prepared_target', None)
                saved.pop('transfer_receipt', None)
                state.save()
            result['released'] += 1
    return result
