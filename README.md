# Codex Agent for research tasks

This repository contains the Agent implementation and CLI. Research project files stay in their existing checkout. New Agent runtime data, experiment output, and immutable source snapshots are stored outside this source tree.

## Installation and paths

The launcher resolves its own installed path and uses `python3` from `PATH`:

```bash
python3 -m pip install -r requirements.txt
export PATH="/path/to/codex-agent/bin:$PATH"
codex-agent doctor
```

The default configuration is `${XDG_CONFIG_HOME:-~/.config}/codex-agent/config.yaml`. An older `private-config/config.yaml` is still read as a compatibility fallback. Set `CODEX_AGENT_CONFIG_DIR` to choose another private configuration directory.

On this machine the default external data root is `/home/ubuntu/zy/codex-agent-data`. Elsewhere it resolves to `~/zy/codex-agent-data`. Set `CODEX_AGENT_DATA_DIR` to select a different writable location. The resolver in [paths.py](paths.py) owns source, config, data, project, run, and snapshot paths.

## Quick start

Run these commands from a research project directory that contains `task.md`, `train.py`, and `evaluate.py`:

```bash
codex-agent doctor                         # installation check; no research project is assumed
codex-agent doctor --project "$PWD"        # inspect this project's current task and config
codex-agent init                           # create task.md if missing
codex-agent start --project "$PWD" --task task.md
codex-agent status --project "$PWD"
codex-agent experiments
codex-agent experiments show MockMethod_ReadableVariant_seed7
codex-agent logs --tail 100 --color never
codex-agent logs -f --source codex
codex-agent resume --project "$PWD"
codex-agent stop --project "$PWD"
```

`doctor` checks paths, config parsing, Codex version and the actual supported `exec`/`exec resume` flags. Without `--project`, it does not treat the global config's example `project` value as a current task. With `--project`, it resolves the project's current task pointer and saved task config, then reports its config source, path and model. Current `codex-agent.yaml` options are evaluated using the task's normal auto-reload rules without writing the saved config. `doctor --smoke` requires `--project` and makes one explicit read-only Codex call; ordinary doctor checks do not call a model or start training.

## FlClash node selection and recovery

The Agent keeps using the configured local mixed proxy at `proxy.url`. Node control uses FlClash's Mihomo external controller only after reading the actual `external-controller` and `secret` fields from FlClash's generated `config.yaml`. It never assumes the mixed proxy port is the controller port. Only numeric loopback HTTP controller addresses are accepted. Controller API requests use a private direct opener, so environment `HTTP_PROXY`/`http_proxy` settings do not route them through another proxy. On first use, the controller secret is copied into `${XDG_CONFIG_HOME:-~/.config}/codex-agent/proxy-controller.secret` with mode `0600`; controller authentication is never logged. An explicit controller can instead be configured with `proxy.controller.url` plus the relative `proxy.controller.secret_file` file in the private config directory.

The current generated FlClash config on this machine has an empty `external-controller` field. FlClashCore owns the configured mixed proxy listener, but the controller API is disabled; its mixed proxy address is not a controller address. Status checks report this directly and never guess a controller port. Enabling controller access through FlClash and restarting/reloading its core requires a separate operational decision because the existing proxy is active. The Agent reads the exact saved endpoint and secret when configured, and controller requests use a private direct opener. It discovers the groups used by matching OpenAI/ChatGPT rules or live connection chains, actively refreshes delay for Japan/Singapore leaves, tries them in measured order, and checks HTTPS/TLS to `proxy.probe_url` after each switch. This HTTP/TLS probe does not prove that Codex streaming or WebSocket requests work.

`proxy.controller` defaults bound per-node delay timeout to 2500 ms, concurrency to 4, the delay phase to 15 seconds, and the whole selection to 40 seconds. `proxy.network_recovery` defaults to five explicit transport failures in 45 seconds before ending the current Codex process group and asking the proxy manager to select again. Silence alone does not trigger termination. Call deadlines, quota, auth, invalid schema, user stop, external SIGKILL and cgroup OOM are recorded separately. Retries resume the saved Codex session and use the existing bounded `proxy.retry_seconds`/`proxy.retry_cap` settings; no research experiment is dispatched during network retry.

Useful read-only checks:

```bash
codex-agent proxy status       # actual current OpenAI/ChatGPT route when controller is enabled
codex-agent doctor             # controller-independent checks and mail setup/queue state
codex-agent mail-status        # address source, keyring status and durable outbox statuses
```

`codex-agent mail-retry` requests a real SMTP retry for pending notices. `codex-agent mail-setup` checks the existing local Secret Service entry first and prompts only if no saved SMTP credential exists. Mail CLI and its detached dispatcher share the interpreter named in the private `mail-python` file (or `CODEX_AGENT_MAIL_PYTHON`); the selection requires `gi` and the Secret typelib and does not change the Agent or research Conda interpreter. The `mail-to` file in the current private config directory takes precedence over the legacy source `private-config/mail-to`; a conflict is reported by status/doctor. A detached singleton dispatcher continues due retries after the scheduler exits. It stops after eight attempts or 24 hours per notice, and after 32 attempts or 24 hours per dispatcher process. Missing address and credential states are persisted without a busy loop. An `smtp_accepted` notice means the SMTP server accepted the message, not that the recipient mailbox delivered it.

### Non-running and stalled task notices

A terminal `paused` or `done` state is enqueued by the scheduler and independently reconciled by the supervisor even if the exit callback never completes. A timed quota/network wait sends one notice with the next retry time; unexpected scheduler loss, orphan workers, bounded recovery, maintenance, and a live scheduler without a worker for five minutes send deduplicated health alerts. Healthy running Codex/training/evaluation is not a stall merely because output is quiet. Explicitly resuming a paused task creates a new notification episode and refreshes the finite structured-response repair budget while preserving the last validation feedback.

```bash
codex-agent watchdog --project "$PWD" # backfill a missing terminal/wait notice without resuming
codex-agent watchdog --all            # check each project's current run only
codex-agent mail-status
```

If both scheduler and supervisor are killed, install an independent user timer (no model requests, training, restart, or direct SMTP on the timer stack). Use the actual path returned by `command -v codex-agent`. Example service and timer files:

```ini
# ~/.config/systemd/user/codex-agent-watchdog.service
[Unit]
Description=Codex Agent notification watchdog
[Service]
Type=oneshot
ExecStart=/absolute/path/to/codex-agent watchdog --all
```

```ini
# ~/.config/systemd/user/codex-agent-watchdog.timer
[Unit]
Description=Check Codex Agent tasks every two minutes
[Timer]
OnBootSec=2min
OnUnitActiveSec=2min
[Install]
WantedBy=timers.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now codex-agent-watchdog.timer
```

The timer cannot send while the entire computer, network or user session is unavailable; the persistent outbox retries when the host and credentials are accessible. For a headless session, use a user service manager that remains active after logout (if your host policy allows it). No automatic installation of the timer is performed.


## Data layout

New runs follow this shape. The full project, code, and experiment identity hashes remain in metadata; directory names are readable labels.

```text
<data-root>/projects/<project-name>--<project-id-prefix>/
  project.json
  current.json
  code-versions/<full-content-hash>/
  tasks/<task-name>/<date-time>--<run-id>/
    README.md
    task.md
    reports/
      status.md
      experiment-comparison.md
      research_report.md       # only when exporter policy permits
    experiments/<method>-<variant>-seed-<seed>/attempt-001/
    .internal/
      config.json
      state.json
      experiment_registry.json
      dispatch.json
      scheduler.log
      scheduler.stderr.log
      supervisor.log
      supervisor.stderr.log
      call-*/
      round-*/
      memory/
      failures.jsonl
      recovery.jsonl
```

The project-level `code-versions` directory is shared by all task runs for that project. Each version is content-addressed, immutable, verified before execution, and retained with its attempt history. A source edit creates a new version. Project IDs bind to the resolved source path. A same-name project at another path gets a separate ID. A collision or moved project requires an explicit mapping; the resolver never silently joins their histories.

`README.md`, `reports/`, and `experiments/` are the normal reading entry points. The README links to current status, aggregate comparison, exported reports, local attempt evidence, and recovery records. It marks conclusions as unverified until the completion contract passes. Published files still pass through the existing export whitelist; local README links do not publish data or bypass that exporter.

The Codex session edits the configured research source checkout. Training and evaluation run from a frozen code version with `cwd` inside that version. Their outputs must go under `LAB_DIR`. Examples are in [examples/](examples/).

## Research config

Copy [config.research.example.json](config.research.example.json), update the absolute project path, fixed matrix, metric, split hashes, resource paths, and local Codex settings. `model` and `reasoning_effort` are passed through from that config; the Agent does not select a hard-coded model. The shared snapshot store is the default. `snapshot_store` may be explicitly configured in project options.

Context size, session rollover, structured-response repair, scheduler recovery, and maintenance repair have separate settings in `config.json`. New configs roll over on either the configured context threshold or round limit; old `rounds`-only settings remain supported. The maintenance repair budget is separate from research experiment counts. Agent maintenance is **partial self-repair**: it can prepare and test a candidate patch in an isolated copy, then saves the candidate for review and pauses. It does not deploy that patch or switch the live Agent source tree automatically. `codex-agent doctor` reports this boundary; `codex-agent doctor --smoke` is an explicit real, read-only Codex call using the production schema and invocation builder.

## Reading logs

The log reader keeps raw Codex JSONL and command stdout/stderr. Its display layer distinguishes the source and preserves event order within each source. Example:

```text
[2026-12-19T10:20:01 | scheduler | scheduler_status | info] round=2 phase=batch
[发生时间未知 | codex | codex_message | info] 验证结果仍缺少独立评估证据……
[发生时间未知 | codex | command | info] 执行命令：python train.py
[发生时间未知 | codex | command | info] 命令结束 exit=0 耗时=12s
[发生时间未知 | train | process_output | error] CUDA out of memory
[发生时间未知 | train | process_output | error] stderr: CUDA out of memory in worker process
[…省略 31 条常规输出；完整记录见 .internal/round-002/job-0/train.log]
```

When the source has no timestamp the display says so; it does not invent an event time. Default logs focus on stage changes, Codex messages and commands, summaries, errors, and recovery. Long routine output is capped in the default view.

```bash
codex-agent logs -f
codex-agent logs --source codex
codex-agent logs --source scheduler
codex-agent logs --experiment MockMethod_ReadableVariant_seed7 --stage train
codex-agent logs --level error
codex-agent logs --tail 100 --color never
codex-agent logs --raw
codex-agent logs --since 2026-12-19T09:00:00Z
```

Use `--source train --raw` or `--source evaluate --raw` for full stage output. Color supports `auto`, `always`, and `never`; non-TTY and `NO_COLOR` use readable plain text by default.

## Legacy tasks and migration

Existing hash-named tasks remain readable through `status`, `logs`, `resume`, and `experiments show`. New tasks use the external layout. No historical run is migrated or cleaned automatically.

First inspect an old run. The command is read-only unless `--execute` is present:

```bash
codex-agent migrate /path/to/legacy-project/run-id
codex-agent migrate /path/to/legacy-project/run-id --json
```

The plan reports source and target, conflicts, active scheduler/worker locks, referenced snapshots, registry/dispatch/owner checks, expected bytes, and planned operations. For a project that moved, map its one old absolute path explicitly:

```bash
codex-agent migrate /path/to/legacy-project/run-id \
  --project-map /old/project/path=/new/project/path
codex-agent migrate /path/to/legacy-project/run-id --execute \
  --project-map /old/project/path=/new/project/path
```

Migration copies to a staging directory, verifies file and snapshot hashes, then publishes the new task and only updates `current.json` if the old pointer still refers to that run and there is no newer pointer. An interrupted staging copy can be inspected and resumed by rerunning the same command. The complete original tree remains in place. Review the dry-run output before adding `--execute`.

For a migrated task, view status with `codex-agent status --project /new/project/path`, results with `codex-agent experiments show <experiment-id>`, and logs with `codex-agent logs --project /new/project/path --tail 100 --color never`. Resume with `codex-agent resume --project /new/project/path`. History stays in place until you explicitly review and execute a migration; this implementation does not clean it up.

## Checks

Install test dependencies and run the simulated regression suite:

```bash
python3 -m pip install -r requirements-test.txt
python3 -m pytest -q
python3 -m py_compile agent.py lab.py paths.py research.py storage.py \
  context_builder.py eventlog.py protocol.py supervisor.py maintenance.py \
  migration.py doctor.py
```

Tests use fake Codex, a local Mihomo controller stub, an SMTP mock, synthetic projects and local subprocesses. They do not make a real Codex request, run GPU training/evaluation, send email, or switch a live proxy. On this machine the controller setting is saved on loopback at `127.0.0.1:59903`, but FlClash is stopped, so real node latency, target connectivity, and controller API availability remain unverified.
