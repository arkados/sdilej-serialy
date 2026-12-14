# Forpsi deployment (uploaders)

Production runs on the Forpsi server `uploaders` (194.182.92.129) as three
instances of `sdilej-serialy@.service`, replacing the scheduled workflows:

| Instance | Replaces | Notes |
| --- | --- | --- |
| `transfer` | `dual-sync` | Prehraj.to accounts A (Pavel) and B (Zdenek); one shared queue, as before. |
| `prepare` | `prepare-source-reserve`, `episode-subtitles`, `source-quality-audit` | One lane, because they shared one concurrency group; subtitles at most hourly, the audit at most every 6 h. |
| `inventory` | `target-inventory` | Every 6 h; force-pushes the single snapshot commit to the `inventory` branch. |

`pipeline-health` is not needed: each lane is its own loop, and nothing on the
server calls the GitHub API (`supervise` would dispatch Actions runs).

GitHub `main` remains the only durable state. Each pass fetches the newest
checkpoint (shallow), resets the clone to it and the pipeline pushes its own
checkpoints as on Actions. Before a transfer reset, `forpsi preserve` publishes a
dual checkpoint that an interrupted pass left behind; one that still cannot be
published is copied to `/var/lib/sdilej-serialy/unpublished/` for review. Each
pass sets its own `GITHUB_RUN_ID` (`forpsi-…`). A `flock` per lane refuses a
second copy of a lane (for example a manual run next to the service).

The host address is fixed: after three consecutive `target_login_unavailable`
batches (Prehraj.to HTTP 403) the transfer lane waits 30 minutes instead of
moving to a new runner. FastShare files are downloaded directly, without a proxy.
The Sdilej website (`sdilej.cz`, `www.sdilej.cz`) answers the FORPSI IPv4
addresses with HTTP 403 and their IPv6 address with HTTP 200, so
`SDILEJ_WEB_IPV6=1` binds only those website connections to IPv6. Sdilej data
servers and every other host keep the default route; no proxy is involved.

Setup:

- System user `sdilej-serialy` with home `/var/lib/sdilej-serialy`, a repository
  deploy key with write access and the GitHub host key verified against the
  GitHub Meta API.
- Three shallow clones of `main` in the home directory, named `transfer`,
  `prepare` and `inventory`, each with a checkpoint commit identity.
- The project with the `whisper` and `visual` extras in
  `/opt/sdilej-serialy/venv` (the lanes run the clone's `src`, so reinstall the
  venv when `pyproject.toml` dependencies change); FFmpeg and Tesseract (`ces`,
  `eng`) on the host; `run` in `/opt/sdilej-serialy`; the unit template in
  `/etc/systemd/system`.
- `runtime.env.example` filled in as `/etc/sdilej-serialy/runtime.env` (root,
  0600). Sdilej sessions are cached (encrypted) in
  `/var/lib/sdilej-serialy/sdilej-sessions`, the Whisper model in
  `/var/lib/sdilej-serialy/huggingface`.

Switching hosts: disable `pipeline-health` first (it re-dispatches itself), then
`dual-sync`, `prepare-source-reserve`, `episode-subtitles`,
`source-quality-audit` and `target-inventory`, and wait until none of their runs
is active before enabling the services. Never run both places against the same
Prehraj.to accounts. To go back, stop and disable the three services first.
