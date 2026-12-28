import json
import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

from sdilej_serialy.forpsi import batch_status, preserve


DEPLOY = Path(__file__).parents[1] / "deploy/forpsi"
RUN = DEPLOY / "run"
GENERATION = "pair-2026-09-25"


@pytest.fixture
def server(tmp_path):
    clone = tmp_path / "clone"
    clone.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    git = bin_dir / "git"
    git.write_text(dedent("""\
        #!/usr/bin/env bash
        printf 'git %s\\n' "$*" >> "$CALL_LOG"
        case "$*" in
            "fetch --depth 1 origin inventory") exit 1 ;;
            "config user.name"|"config user.email") echo bot ;;
            "remote get-url origin") echo git@github.com:arkados/sdilej-serialy.git ;;
        esac
        exit 0
        """))
    python = bin_dir / "python"
    python.write_text(dedent("""\
        #!/usr/bin/env bash
        module=${2#sdilej_serialy.}
        printf 'python %s run=%s provider=%s %s\\n' "$module" "$GITHUB_RUN_ID" "$SOURCE_PROVIDER" "${*:3}" >> "$CALL_LOG"
        [[ "$module" != "$FAIL_MODULE" ]] || exit 1
        case "$module ${*:3}" in
            "forpsi status"*) echo "$FAKE_STATUS" ;;
            *"--decision prepare"*) echo "$FAKE_RESERVE" ;;
            *"--decision audit"*) echo "$FAKE_AUDIT" ;;
            *"--decision needed"*) echo "$FAKE_SUBTITLES" ;;
            source_access*) echo "available=$FAKE_SOURCE" >> "$GITHUB_OUTPUT" ;;
            inventory*) [[ -z "$FAKE_LEDGER" ]] || echo '{}' > inventory/ledger.jsonl ;;
        esac
        """))
    for tool in (git, python):
        tool.chmod(0o755)

    def run(lane, passes=2, generation=GENERATION, **fake):
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALL_LOG": str(log),
               "SERIALY_PYTHON": str(python), "SERIALY_PASSES": str(passes),
               "SERIALY_STATE_DIR": str(tmp_path / "state"), "SERIALY_NO_SLEEP": "1",
               "INVOCATION_ID": "abc", "DUAL_GENERATION": generation, "QUALITY_AUDIT_ENABLED": "true",
               "FAIL_MODULE": "-", "FAKE_STATUS": "0 60 0", "FAKE_RESERVE": "true", "FAKE_AUDIT": "true",
               "FAKE_SUBTITLES": "true", "FAKE_SOURCE": "true", "FAKE_LEDGER": ""}
        env.pop("SOURCE_PROVIDER", None)
        env.update({key.upper(): value for key, value in fake.items()})
        log.unlink(missing_ok=True)
        result = subprocess.run([str(RUN), lane], cwd=clone, env=env, capture_output=True, text=True)
        calls = log.read_text().splitlines() if log.exists() else []
        return result, calls

    run.state = tmp_path / "state"
    run.clone = clone
    return run


def modules(calls):
    return [call.split()[1] for call in calls if call.startswith("python ")]


def test_every_transfer_pass_publishes_leftover_state_before_resetting_the_clone(server):
    result, calls = server("transfer")

    assert result.returncode == 0, result.stderr
    # git runs with bounded memory before the first fetch (OOM-killed pack-objects on 2026-12-15).
    configured = [c for c in calls if c.startswith("git config pack.") or c.startswith("git config core.packed")
                  or c.startswith("git config gc.")]
    assert "git config pack.threads 1" in configured and "git config gc.auto 0" in configured
    assert calls.index("git config pack.threads 1") < calls.index("git fetch --depth 1 origin main")
    calls = [c for c in calls if c not in configured]
    first = calls[:calls.index(next(c for c in calls if c.startswith("python dual ")))]
    # The workflow's "Preserve progress after interruption" runs before every reset.
    assert first[0].startswith("python forpsi run=forpsi-abc-1 provider=fastshare preserve")
    assert first[1:4] == ["git fetch --depth 1 origin main", "git reset --hard origin/main", "git clean -fdq"]
    dual = [call for call in calls if call.startswith("python dual ")]
    assert [call.split()[2] for call in dual] == ["run=forpsi-abc-1", "run=forpsi-abc-2"]
    assert all("provider=fastshare run --generation pair-2026-09-25 --mode full --persist-git-state "
               "--stop-claiming-at" in call for call in dual)
    # An empty queue waits ten minutes instead of spinning.
    assert "next_pass_in=600" in result.stdout


def test_sdilej_worker_passes_resume_within_ten_seconds(server):
    for lane, status in [('prepare', '0 60 0'), ('transfer', '0 60 0'), ('transfer', '1 300 0')]:
        result, _ = server(lane, sdilej_only='1', fake_status=status)
        assert result.returncode == 0, result.stderr
        assert 'next_pass_in=10\n' in result.stdout


def test_a_fixed_address_backs_off_after_three_target_login_failures(server):
    result, _ = server("transfer", passes=4, fake_status="7 120 1")

    assert result.returncode == 0, result.stderr
    pauses = [line for line in result.stdout.splitlines() if line.startswith("next_pass_in=")]
    assert pauses == ["next_pass_in=120", "next_pass_in=120", "next_pass_in=1800"]
    assert "target_login_unavailable consecutive=3" in result.stdout


def test_a_failed_transfer_stops_the_lane_for_a_systemd_restart(server):
    result, calls = server("transfer", fail_module="dual")

    assert result.returncode != 0
    assert modules(calls).count("dual") == 1


def test_prepare_lane_runs_the_three_serialized_workflows_in_order(server):
    result, calls = server("prepare", passes=1, fail_module="catalog_refresh")

    assert result.returncode == 0, result.stderr
    assert modules(calls) == ["migration", "reserve", "source_access", "audio_check", "catalog_refresh",
                              "replenish", "episode_subtitles", "source_access", "source_access",
                              "episode_subtitles", "reserve", "source_audit"]
    by_module = {}
    for call in calls:
        if call.startswith("python "):
            by_module.setdefault(call.split()[1], []).append(call)
    # New sources come from FastShare; subtitles and the audit stay on Sdilej as on Actions.
    assert "provider=fastshare" in by_module["replenish"][0]
    assert "--runtime-minutes 110 --persist-git-state --workers 2 --checkpoint-batch 5 --maintain-reserve" \
        in by_module["replenish"][0]
    assert all("provider=sdilej" in call for call in by_module["episode_subtitles"] + by_module["source_audit"])
    assert "provider=fastshare" in by_module["source_access"][0]
    assert by_module["source_access"][1].endswith("--cooldown-only")
    assert "step_failed=catalog_refresh" in result.stdout


def test_a_full_reserve_skips_the_fastshare_login_and_subtitles_wait_an_hour(server):
    result, calls = server("prepare", passes=2, fake_reserve="false", fake_audit="false")

    assert result.returncode == 0, result.stderr
    assert "replenish" not in modules(calls)
    assert all("provider=fastshare" not in call for call in calls if call.startswith("python source_access"))
    # The subtitle and audit lanes ran from cron; a five-minute pass does not repeat them.
    assert modules(calls).count("episode_subtitles") == 2
    assert modules(calls).count("source_audit") == 0
    assert (server.state / "last-source-audit").exists()


def test_a_second_copy_of_a_lane_is_refused(server):
    server.state.mkdir()
    lock = server.state / "locks"
    lock.mkdir()
    holder = subprocess.Popen(["flock", str(lock / "transfer.lock"), "sleep", "30"])
    try:
        for _ in range(50):
            if subprocess.run(["flock", "-n", str(lock / "transfer.lock"), "true"]).returncode:
                break
        result, calls = server("transfer")
    finally:
        holder.kill()

    assert result.returncode == 75
    assert calls == []


@pytest.mark.parametrize("lane, generation", [("upload", GENERATION), ("transfer", ""), ("transfer", "../x")])
def test_unknown_lane_or_generation_is_refused_before_touching_the_clone(server, lane, generation):
    result, calls = server(lane, generation=generation)

    assert result.returncode == 2
    assert calls == []


def test_inventory_publishes_one_snapshot_commit_to_its_branch(server):
    result, calls = server("inventory", passes=1, fake_ledger="1")

    assert result.returncode == 0, result.stderr
    assert any("python inventory" in call and "--generation pair-2026-09-25 --out inventory" in call
               for call in calls)
    assert calls[-1] == "git -C {} push -f git@github.com:arkados/sdilej-serialy.git inventory".format(
        calls[-1].split()[2])


def test_unit_template_runs_each_lane_in_its_own_clone_with_private_credentials():
    unit = (DEPLOY / "sdilej-serialy@.service").read_text()

    assert "WorkingDirectory=/var/lib/sdilej-serialy/%i" in unit
    assert "ExecStart=/opt/sdilej-serialy/run %i" in unit
    assert "EnvironmentFile=/etc/sdilej-serialy/runtime.env" in unit
    assert "User=sdilej-serialy" in unit
    assert "SDILEJ_SESSION_CACHE_DIR=/var/lib/sdilej-serialy/sdilej-sessions" in unit
    example = (DEPLOY / "runtime.env.example").read_text()
    assert "SOURCE_PROVIDER=fastshare" in example
    assert "DUAL_ENABLED=true" in example
    assert "SOURCE_PREPARATION_ENABLED=true" in example
    secrets = [line for line in example.splitlines() if line.split("=")[0].endswith(("PASSWORD", "EMAIL", "KEY"))]
    assert len(secrets) == 16 and all(line.endswith("=") for line in secrets)
    assert all(f"FASTSHARE_{slot}_{field}=" in secrets
               for slot in "AB" for field in ("EMAIL", "PASSWORD"))


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def clone(tmp_path):
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(remote), str(work))
    for directory in (work,):
        git(directory, "config", "user.name", "test")
        git(directory, "config", "user.email", "test@example.invalid")
    state = work / "dual" / GENERATION / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"episodes": {}}')
    git(work, "add", "-A")
    git(work, "commit", "-qm", "init")
    git(work, "push", "-q", "origin", "HEAD:main")
    return remote, work, state


def test_preserve_publishes_a_checkpoint_left_by_an_interrupted_pass(clone, tmp_path):
    remote, work, state = clone
    state.write_text('{"episodes": {"1:1:1": {"upload": {"target_video_id": "9"}}}}')

    assert preserve(work, GENERATION, tmp_path / "kept") == "published"
    assert "target_video_id" in git(remote, "show", f"main:dual/{GENERATION}/state.json")
    assert not (tmp_path / "kept").exists()


def test_preserve_keeps_a_copy_when_the_checkpoint_cannot_be_published(clone, tmp_path):
    remote, work, state = clone
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    git(other, "config", "user.name", "test")
    git(other, "config", "user.email", "test@example.invalid")
    (other / "dual" / GENERATION / "state.json").write_text('{"episodes": {"remote": 1}}')
    git(other, "commit", "-qam", "remote")
    git(other, "push", "-q", "origin", "HEAD:main")
    state.write_text('{"episodes": {"local": 1}}')

    assert preserve(work, GENERATION, tmp_path / "kept", timeout_seconds=0.5) == "retained"
    kept = list((tmp_path / "kept").glob("*-state.json"))
    assert len(kept) == 1 and json.loads(kept[0].read_text()) == {"episodes": {"local": 1}}


def test_preserve_without_state_does_nothing(tmp_path):
    assert preserve(tmp_path, GENERATION, tmp_path / "kept") == "absent"


def test_batch_status_clamps_the_retry_delay_like_the_workflow(tmp_path):
    report = tmp_path / "dual" / GENERATION / "report.json"
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({"remaining": 3, "retry_delay_seconds": 5, "target_login_unavailable": True}))
    assert batch_status(tmp_path, GENERATION) == (3, 60, 1)
    report.write_text(json.dumps({"remaining": 0, "retry_delay_seconds": 9000}))
    assert batch_status(tmp_path, GENERATION) == (0, 300, 0)


def test_every_refresh_prunes_the_checkpoint_objects_the_reset_strands(server):
    result, calls = server("transfer", passes=1)

    assert result.returncode == 0, result.stderr
    reset = calls.index("git reset --hard origin/main")
    # gc stays off (it was OOM-killed); pruning is cheap and runs while the clone is idle.
    assert calls[reset + 1:reset + 4] == ["git clean -fdq", "git reflog expire --expire=now --all",
                                          "git prune --expire=now"]
