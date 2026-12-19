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
codex-agent doctor                         # read-only installation check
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

`doctor` checks paths, config parsing, Codex version and the actual supported `exec`/`exec resume` flags. It does not call a model, start training, or change a proxy. `codex-agent doctor --smoke` is a separate, explicit real Codex call and was not run for this change.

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

Tests use fake Codex, synthetic projects and local subprocesses. They do not represent a real Codex request, GPU training/evaluation, or a live proxy lifecycle.
