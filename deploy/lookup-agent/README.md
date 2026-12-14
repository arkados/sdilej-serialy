# FastShare lookup agent

`prepare-reserve` (GitHub Actions) queues every series whose rule-based lookup
ended without a file in `state/fastshare-lookup.json`. This timer analyses that
queue on a workstation with the Claude Code subscription (`claude -p`, no tools,
structured output). It never runs in Actions and never uploads.

- At most 10 series a run and 30 a day; an item is analysed once per
  fingerprint (missing episodes, observed files, approved rules). Unchanged
  items are skipped; anything over the budget waits for the next run.
- The model only names an alias, a template (`code`, `single_season`) and
  `source_id` examples. Titles and durations come from the observed public rows,
  and `python -m sdilej_serialy.lookup_rules` validates every proposal.
- Valid proposals arrive as a PR under `rules/proposals/`. They are inert until
  a reviewed commit runs `python -m sdilej_serialy.lookup_rules promote FILE`,
  which validates again and writes `rules/fastshare-lookup.json`. The next
  preparation re-queues the misses of that series despite their backoff.

Install:

```sh
python3 -m venv ~/.local/share/sdilej-serialy-lookup-agent/venv
~/.local/share/sdilej-serialy-lookup-agent/venv/bin/pip install 'git+https://github.com/arkados/sdilej-serialy.git'
cp deploy/lookup-agent/sdilej-lookup-agent.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now sdilej-lookup-agent.timer
```

The last run is in `~/.local/state/sdilej-serialy-lookup-agent/last-run.json`
(series analysed, proposals, tokens, cost, seconds); the ledger of analysed
fingerprints is `ledger.json` next to it.
