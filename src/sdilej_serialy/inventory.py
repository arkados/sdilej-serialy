"""Read-only inventory of what the two target accounts really contain.

The inventory pages through ``/profil/nahrana-videa`` of each account, stores
one compact row per video and compares the result with the upload ledger and
the migration baseline. It never uploads, renames, moves or deletes anything
and never repairs a finding: discrepancies are only reported.

The `target-inventory` workflow publishes the result, plus `ledger.jsonl` (every
recorded upload with source, account, target ID and date), as a single commit on
the `inventory` branch. Older generations live in the private upload-ledger repo.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup

from sdilej_serialy.media import prehrajto
from sdilej_serialy.target import listing_rows, target_episode_key

LISTING_PATH = '/profil/nahrana-videa'
ACCOUNTS = ('a', 'b')
PAGE_KEY = re.compile(r'page|strana|stranka|offset', re.I)
# Processing rows and eventual consistency make stats and listing differ a bit.
COUNT_TOLERANCE = 0.005
# The portal stops paging after about 20,000 rows (about 2,000 pages). Such a
# run still holds the newest rows and is accepted as a capped window.
LISTING_CAP_ROWS = 19000
ACCEPTED = ('ok', 'capped')
SAMPLE = 50


def now_iso():
    return datetime.now(UTC).isoformat(timespec='seconds')


def pager_links(html, page_url):
    """Return absolute listing URLs that look like pagination links."""
    soup = BeautifulSoup(html, 'html.parser')
    found = {}
    for link in soup.select('a[href]'):
        url = urljoin(page_url, link['href'])
        parsed = urlparse(url)
        if parsed.path != LISTING_PATH:
            continue
        query = parse_qs(parsed.query)
        keys = [k for k in query if PAGE_KEY.search(k)]
        # The first page is the listing itself; a link back to it is no new page.
        if keys and any(v not in ('0', '1') for k in keys for v in query[k]):
            found[url] = keys
    return found


def pager_evidence(html, page_url):
    """Structural pager facts for diagnostics: parameter names only."""
    keys = defaultdict(int)
    for url, names in pager_links(html, page_url).items():
        for name in names:
            keys[name] += 1
    return dict(pager_keys=dict(keys), links=len(pager_links(html, page_url)),
                rows=len(listing_rows(html)))


def page_url_for(template, key, number):
    return re.sub(rf'({re.escape(key)}=)\d+', rf'\g<1>{number}', template)


def collect(session, *, max_pages=4000, delay=0.1, workers=4, sleep=time.sleep, log=print):
    """Read every listing page of one logged-in account by page number.

    Pages are fetched in small parallel batches. The first page supplies the
    pager parameter; reading ends with the first batch that adds no rows.
    """
    from concurrent.futures import ThreadPoolExecutor
    start = prehrajto.BASE_URL + LISTING_PATH
    first = session.get(start, params={'selectedFolderId': '-1'}, timeout=30)
    first.raise_for_status()
    if 'uploadedVideoListing' not in first.text:
        raise RuntimeError('Target listing unavailable')
    rows = {}
    for row in listing_rows(first.text):
        rows.setdefault(row['id'], row)
    links = pager_links(first.text, start)
    if not links:
        return dict(rows=rows, pages=1, exhausted=True)
    template = next(iter(links))
    key = links[template][0]

    def fetch(number):
        sleep(delay)
        response = session.get(page_url_for(template, key, number), timeout=30)
        response.raise_for_status()
        if 'uploadedVideoListing' not in response.text:
            raise RuntimeError('Target listing unavailable')
        return listing_rows(response.text)

    pages, number, exhausted = 1, 2, False
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while number <= max_pages:
            batch = list(range(number, min(number + workers * 2, max_pages + 1)))
            added = 0
            for found in pool.map(fetch, batch):
                for row in found:
                    if row['id'] not in rows:
                        rows[row['id']] = row
                        added += 1
            pages += len(batch)
            number += len(batch)
            if not added:
                exhausted = True
                break
            if pages % 100 < len(batch):
                log(f'inventory_pages={pages} rows={len(rows)}', flush=True)
    return dict(rows=rows, pages=pages, exhausted=exhausted)


def compact(row):
    return dict(id=row['id'], name=row['name'],
                key=target_episode_key(row['key']) if row['key'] else None,
                processing=bool(row['processing']))


def load_ledger(root, generation):
    directory = Path(root) / 'dual' / generation
    state = json.loads((directory / 'state.json').read_text())
    owned = defaultdict(dict)
    dates = {}
    pending = defaultdict(set)
    for identity, row in state['episodes'].items():
        account = row.get('target_account')
        upload = row.get('upload') or {}
        if upload.get('target_video_id'):
            owned[account][str(upload['target_video_id'])] = identity
            dates[str(upload['target_video_id'])] = upload.get('uploaded_at') or ''
        prepared = row.get('prepared_target') or {}
        if prepared.get('target_video_id'):
            pending[account].add(str(prepared['target_video_id']))
    baseline_path = Path(root) / 'config' / 'migration-baseline.json.gz'
    baseline = {}
    if baseline_path.exists():
        with gzip.open(baseline_path, 'rt') as handle:
            for video_id, meta in json.load(handle)['targets'].items():
                baseline[str(video_id)] = meta['account']
    return dict(owned=owned, pending=pending, baseline=baseline, dates=dates)


def export_ledger(root, generation):
    """Durable "what we uploaded" rows: source, account, target ID, date."""
    directory = Path(root) / 'dual' / generation
    state = json.loads((directory / 'state.json').read_text())
    sources = {}
    for name in ('manifest.jsonl', 'additions.jsonl'):
        path = directory / name
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            if line:
                item = json.loads(line)
                if item.get('identity') and isinstance(item.get('selected'), dict):
                    sources[item['identity']] = item['selected']
    rows = []
    for identity, row in state['episodes'].items():
        upload = row.get('upload')
        if not upload or not upload.get('target_video_id'):
            continue
        source = sources.get(identity, {})
        rows.append(dict(identity=identity, account=row.get('target_account'),
                         episode_key=row.get('episode_key'), target_id=str(upload['target_video_id']),
                         display_name=upload.get('display_name'), uploaded_at=upload.get('uploaded_at'),
                         source_platform='sdilej.cz', source_id=source.get('source_id'),
                         source_url=source.get('url')))
    return sorted(rows, key=lambda r: (r['account'] or '', int(r['target_id'])))


def compare(inventories, ledger, capped=()):
    """Return discrepancies. Nothing here is acted upon automatically.

    The portal lists newest uploads first and stops after about 20,000 rows.
    For a capped account only ledger uploads newer than the oldest listed
    upload (plus one day) can be judged missing; baseline rows are older."""
    report = {}
    all_ids = {account: {r['id'] for r in rows} for account, rows in inventories.items()}
    for account, rows in inventories.items():
        owner = {i: a for a, ids in ledger['owned'].items() for i in ids}
        owner.update({i: a for i, a in ledger['baseline'].items()})
        known = set(ledger['owned'].get(account, {})) | ledger['pending'].get(account, set()) \
            | {i for i, a in ledger['baseline'].items() if a == account}
        ids = all_ids[account]
        cutoff = None
        if account in capped:
            listed = [ledger['dates'][i] for i in ids if ledger['dates'].get(i)]
            if listed:
                oldest = datetime.fromisoformat(min(listed).replace('Z', '+00:00'))
                cutoff = (oldest + timedelta(days=1)).isoformat()
        wrong = sorted(i for i in ids if owner.get(i) not in (None, account))
        orphans = sorted(i for i in ids if i not in known and i not in wrong)
        candidates = set(ledger['owned'].get(account, {}))
        if account not in capped:
            candidates |= {i for i, a in ledger['baseline'].items() if a == account}
        missing = sorted(i for i in candidates if i not in ids
                         and (cutoff is None or (ledger['dates'].get(i) or '') > cutoff))
        by_key = defaultdict(list)
        for row in rows:
            if row['key']:
                by_key[row['key']].append(row['id'])
        duplicates = {k: v for k, v in by_key.items() if len(v) > 1}
        report[account] = dict(
            videos=len(ids), orphan_count=len(orphans), orphan_sample=orphans[:SAMPLE],
            missing_count=len(missing), missing_sample=missing[:SAMPLE], missing_ids=missing,
            wrong_account_count=len(wrong), wrong_account_sample=wrong[:SAMPLE],
            duplicate_episode_count=len(duplicates),
            duplicate_sample=dict(list(duplicates.items())[:SAMPLE]))
    return report


def verify_unlisted(session, ids, *, workers=4, sleep=time.sleep):
    """Resolve ledger IDs absent from the listing by their durable target ID.

    Videos moved out of the default listing still resolve on the read-only
    folder-edit page; only IDs that do not resolve are really gone."""
    from concurrent.futures import ThreadPoolExecutor

    def check(video_id):
        sleep(0.1)
        response = session.get(prehrajto.BASE_URL + '/profil/uprava-slozky-videa',
                               params={'videoId': video_id}, timeout=30)
        if response.status_code == 404:
            return video_id, False
        response.raise_for_status()
        return video_id, 'Změna složky videa' in response.text

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(pool.map(check, ids))


def read_rows(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def write_rows(path, rows):
    rows = sorted(rows, key=lambda r: int(r['id']))
    path.write_text(''.join(json.dumps(r, ensure_ascii=False, sort_keys=True) + '\n' for r in rows))


def write_lines(path, rows):
    path.write_text(''.join(json.dumps(r, ensure_ascii=False, sort_keys=True) + '\n' for r in rows))


def judge(result, stats_count):
    """Accept a snapshot only when it reaches the count the portal reports."""
    if not result['exhausted']:
        return 'page_limit'
    if stats_count is None:
        return 'stats_unavailable'
    found = len(result['rows'])
    if stats_count is not None and found >= LISTING_CAP_ROWS and found < stats_count * (1 - COUNT_TOLERANCE):
        return 'capped'
    if found < stats_count * (1 - COUNT_TOLERANCE) or found > stats_count * (1 + COUNT_TOLERANCE) + 5:
        return 'count_mismatch'
    return 'ok'


def run(root, out, generation, sessions, *, probe=False, **options):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    meta_path = out / 'meta.json'
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    inventories = {}
    for account, session in sessions.items():
        if probe:
            url = prehrajto.BASE_URL + LISTING_PATH
            response = session.get(url, params={'selectedFolderId': '-1'}, timeout=30)
            response.raise_for_status()
            print('inventory_probe', account, json.dumps(pager_evidence(response.text, url)), flush=True)
            soup = BeautifulSoup(response.text, 'html.parser')
            names = defaultdict(set)
            for link in soup.select('a[href]'):
                for k, v in parse_qs(urlparse(urljoin(url, link['href'])).query).items():
                    names[k].add(v[0][:12] if not v[0].isdigit() else '#')
            print('inventory_probe_params', account,
                  json.dumps({k: sorted(v)[:6] for k, v in names.items()}, ensure_ascii=False)[:900], flush=True)
            print('inventory_probe_forms', account, json.dumps(
                [dict(name=e.get('name'), options=[o.get('value') for o in e.select('option')][:12])
                 for e in soup.select('select,input[name]')][:15], ensure_ascii=False)[:900], flush=True)
            try:
                sample = json.loads((out / 'report.json').read_text())[account]['missing_sample'][:6]
            except (OSError, KeyError, ValueError):
                sample = []
            for video_id in sample:
                detail = session.get(prehrajto.BASE_URL + '/profil/uprava-slozky-videa',
                                     params={'videoId': video_id}, timeout=30)
                found = 'Změna složky videa' in detail.text
                print('inventory_probe_known', account, video_id, detail.status_code, found, flush=True)
            for extra in ({'selectedFolderId': '0'}, {'selectedFolderId': '1'}, {'filterIsPrivate': '1'}, {'filterIsPrivate': '0'}, {'filterIsDeleted': '1'},
                          {'filterIsDeleted': '0'}):
                params = {'selectedFolderId': '-1'} | extra
                head = session.get(url, params=params, timeout=30)
                links = pager_links(head.text, url)
                if not links:
                    print('inventory_probe_filter', account, extra, 'rows', len(listing_rows(head.text)), 'nolinks', flush=True)
                    continue
                template = next(iter(links))
                key = links[template][0]
                lo, hi = 1, 4000
                def rows_at(n):
                    page_url = re.sub(rf'({re.escape(key)}=)\d+', rf'\g<1>{n}', template)
                    got = session.get(page_url, params=params if 'selectedFolderId' not in page_url else None, timeout=30)
                    return len(listing_rows(got.text)) if 'uploadedVideoListing' in got.text else 0
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    lo, hi = (mid, hi) if rows_at(mid) else (lo, mid - 1)
                print('inventory_probe_filter', account, extra, 'last_page', lo, 'last_rows', rows_at(lo), flush=True)
            continue
        stats_count = prehrajto.uploaded_video_count(session)
        result = collect(session, **options)
        verdict = judge(result, stats_count)
        entry = meta.setdefault(account, {})
        entry.update(last_attempt=now_iso(), verdict=verdict, stats_count=stats_count,
                     pages=result['pages'], found=len(result['rows']))
        path = out / f'{account}.jsonl'
        if verdict in ACCEPTED:
            write_rows(path, [compact(r) for r in result['rows'].values()])
            entry.update(last_good=entry['last_attempt'], stale_since=None)
        else:
            entry['stale_since'] = entry.get('stale_since') or entry['last_attempt']
        print(f'inventory account={account} verdict={verdict} stats={stats_count} '
              f'found={len(result["rows"])} pages={result["pages"]}', flush=True)
        inventories[account] = read_rows(path)
    if probe:
        return None
    write_lines(out / 'ledger.jsonl', export_ledger(root, generation))
    report = compare(inventories, load_ledger(root, generation),
                     capped={a for a in meta if meta[a].get('verdict') == 'capped'})
    for account, session in sessions.items():
        item = report[account]
        ids = item.pop('missing_ids')
        resolved = verify_unlisted(session, ids) if ids else {}
        gone = sorted(i for i, ok in resolved.items() if not ok)
        item.update(unlisted_but_existing_count=len(ids) - len(gone), gone_count=len(gone),
                    gone_sample=gone[:SAMPLE])
    report['generated_at'] = now_iso()
    report['accounts'] = {a: {k: meta[a].get(k) for k in ('verdict', 'last_good', 'stale_since', 'stats_count', 'found')}
                          for a in meta}
    meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True) + '\n')
    (out / 'report.json').write_text(json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + '\n')
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--generation', required=True)
    parser.add_argument('--out', default='inventory')
    parser.add_argument('--root', default='.')
    parser.add_argument('--probe', action='store_true', help='print pager structure of page one only')
    parser.add_argument('--max-pages', type=int, default=4000)
    parser.add_argument('--delay', type=float, default=0.1)
    args = parser.parse_args(argv)
    from sdilej_serialy.auth import target_login_with_retry
    from sdilej_serialy.dual import credentials
    root = Path(args.root)
    plan = json.loads((root / 'dual' / args.generation / 'plan.json').read_text())
    sessions = {}
    from sdilej_serialy.resilience import retry_target_reads
    for alias, (email, password) in credentials(plan).items():
        # The SDK guards one account per module; set it per login, as the uploader does.
        previous = prehrajto.EXPECTED_EMAIL
        try:
            prehrajto.EXPECTED_EMAIL = email.strip().casefold()
            sessions[alias] = retry_target_reads(target_login_with_retry(prehrajto.login, email, password))
        finally:
            prehrajto.EXPECTED_EMAIL = previous
    report = run(root, args.out, args.generation, sessions, probe=args.probe,
                 max_pages=args.max_pages, delay=args.delay)
    if report is not None and any(report['accounts'][a]['verdict'] not in ACCEPTED for a in report['accounts']):
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
