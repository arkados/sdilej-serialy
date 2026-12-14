"""Steps of the Actions workflows that the Forpsi server lanes (deploy/forpsi/run) need.

On Actions a fresh checkout dropped whatever a failed job had not pushed; the
`Preserve progress after interruption` step tried to publish it first.  The
server reuses one clone, so the same step runs before every reset of it, and a
checkpoint that still cannot be published is kept on disk instead of vanishing.
"""

from __future__ import annotations

import argparse
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

from .git_state import CheckpointError, GitCheckpointPersister


def batch_status(root: Path, generation: str) -> tuple[int, int, int]:
    """remaining, retry delay (clamped as on Actions) and target-login failure of the last batch."""
    report = json.loads((root / 'dual' / generation / 'report.json').read_text())
    delay = max(60, min(300, int(report.get('retry_delay_seconds', 60))))
    return int(report['remaining']), delay, int(bool(report.get('target_login_unavailable', False)))


def preserve(root: Path, generation: str, backup_dir: Path, *, timeout_seconds: float = 300) -> str:
    """Publish the dual state left by an interrupted pass before the clone is reset."""
    directory = root / 'dual' / generation
    state = directory / 'state.json'
    report = directory / 'report.json'
    if not state.exists():
        return 'absent'
    try:
        GitCheckpointPersister(root, (report,), checkpoint_timeout_seconds=timeout_seconds)(state)
        return 'published'
    except CheckpointError:
        # The reset would drop it, exactly as a new Actions checkout did; keep a copy for review.
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')
        for path in (state, report):
            if path.exists():
                shutil.copy2(path, backup_dir / f'{stamp}-{path.name}')
        return 'retained'


def main(argv=None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='command', required=True)
    status = commands.add_parser('status')
    status.add_argument('--generation', required=True)
    keep = commands.add_parser('preserve')
    keep.add_argument('--generation', required=True)
    keep.add_argument('--backup-dir', type=Path, required=True)
    args = parser.parse_args(argv)
    root = Path.cwd()
    if args.command == 'status':
        print(*batch_status(root, args.generation))
    else:
        print(f'dual_checkpoint={preserve(root, args.generation, args.backup_dir)}', flush=True)


if __name__ == '__main__':
    main()
