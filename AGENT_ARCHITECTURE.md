# Research Agent architecture

This file describes the current implementation. Historical operational notes and
prior audits remain in [AGENT_AUDIT.md](AGENT_AUDIT.md). No real model, training,
evaluation, or live proxy lifecycle was run for this change.

## Paths and run layout

[paths.py](paths.py) resolves source, private config, external data, projects,
task runs, and snapshot stores. Environment overrides are
`CODEX_AGENT_CONFIG_DIR`, `CODEX_AGENT_DATA_DIR`, and standard `XDG_CONFIG_HOME`.
Legacy `CODEX_AGENT_HOME` and `CODEX_LAB_HOME` remain supported for existing
installations and test harnesses.

A new project has a path-bound full `project_id` in `project.json`; its readable
folder includes a short identity prefix. Concurrent creation is serialized by a
lock outside the source checkout. A same-name project at another resolved path
gets a distinct ID. Moving a project does not silently inherit a previous ID;
`migrate --project-map OLD=NEW` requires an exact path mapping.

New run layout:

```text
<data-root>/projects/<project>--<id-prefix>/
  project.json
  current.json
  code-versions/<full-content-hash>/
  tasks/<task>/<timestamp>--<run-id>/
    README.md
    task.md
    reports/
    experiments/<method>-<variant>-seed-<seed>/attempt-NNN/
    .internal/
```

The immutable code version store is shared across task runs for a project. The
run root keeps readable reports and experiment outputs. Dispatch journals,
locks, PIDs, model calls, scheduler state, research-memory versions, and fault
records are stored under `.internal`. For older task roots, the path adapter
continues to read the original file locations.

## Scheduler, snapshots, and attempts

`agent.py` resolves the project, picks or creates its task run, and starts a
scheduler plus an independent `supervisor.py` process. `lab.py` owns model and
batch phases, dispatch transactions, worker locks, resource gates, retries,
stop/resume, and completion checks. `research.py` owns content-addressed source
versions, attempt registry, cache and snapshot references, report generation,
research memory, and the publication whitelist.

The Codex session's working directory is the configured research source tree.
It may edit that checkout. Each experiment is dispatched from a verified,
immutable code snapshot. Training and evaluation run with `cwd` inside that
snapshot and write their artifacts under `LAB_DIR`; examples are in
[examples/](examples/). Snapshot acquire, verify, release, inventory, and GC use
one resolver. Explicit `snapshot_store` project options are preserved.

Each job is a structured object. The schema forbids user-supplied experiment IDs,
attempt numbers, and result claims. The Agent derives immutable identity from
method, variant, seed, params, hypothesis, split, initialization, dependencies,
and source revision. A readable display name does not affect identity. Retries
preserve attempts; changing the scientific identity requires a new variant or
seed.

Dispatch validates all jobs before charging experiment count or launching
workers. It records a journal before mutation, uses idempotent owners, and
reconciles claimed jobs after interruption. Train/evaluate scripts use process
groups and worker locks; startup recovery checks active worker locks and does not
start a second worker for an existing attempt.

## Context and memory

[ContextBuilder](context_builder.py) always includes the frozen task and core
constraints, then bounded sections for current facts, failed routes, unresolved
questions, decisions, relevant experiment summaries, evidence paths, and remaining
budgets. It records a per-call size and omission report in
`.internal/call-*/context_budget.json`. It does not include the full registry or
all curves by default. Evidence paths allow the model to inspect details when
needed.

Research memory has a current effective summary and immutable version records.
Each version stores only changed fields; older content remains readable through
the compatibility loader. Updates are validated together and committed by
atomically switching a version pointer. Reports are not automatically appended
to every prompt. New settings roll over at either the configured round count or
context budget. Explicit legacy `rounds`-only policies remain supported. Rollover
preserves rationale, failures, and open questions through memory.

## Codex protocol

At scheduler startup, [lab.inspect_codex](lab.py) reads the installed `codex
--version`, `codex exec --help`, and `codex exec resume --help` output. It builds
arguments only for supported options and records CLI version, requested model,
reasoning effort, cwd, session, args, elapsed time, actual model when present,
and usage when present. Actual model is `unknown` if events do not identify it.
Authentication material is not read or printed.

The output validator in [protocol.py](protocol.py) accepts structured job objects
and legacy JSON-encoded job strings, validates every response field and complete
`research_updates`, and bounds text/JSON updates. Invalid output is sent back to
the same research session with field-specific correction instructions. The
correction budget is separate from experiment count. A rejected answer cannot
create an attempt or consume search capacity. Update validation completes before
any research-memory commit.

## Failures and maintenance

There are three owners:

- Research code or experiment failures return through the research session.
- Codex invocation, protocol, and output failures are classified by the adapter.
- Uncaught scheduler defects are recorded with time, phase, exception, traceback,
  state version, Agent and experiment code revisions, and log references.

[supervisor.py](supervisor.py) runs outside the scheduler loop. It checks the
scheduler lock, each worker lock, and known worker/train/evaluate/Codex process
identities before recovery. It reuses existing network/quota wait behavior in the
scheduler, respects STOP, bounds restarts, and fuses repeated fingerprints.
Auth, disk, missing-data, and user-stop cases do not enter maintenance repair.

When enabled by a separate maintenance budget, [maintenance.py](maintenance.py)
creates an isolated Agent source copy outside the source and research project,
starts a separate workspace-write Codex session, restricts edits to Agent Python
code/schema and tests, rejects scientific analysis and domain adapter changes,
and rejects removal or alteration of existing test assertions. It runs local
compile and pytest checks. The baseline,
patch, call metadata, and validation output are retained. It never edits research
task files, budgets, data, evaluation standards, or historical results. The
current installation does not have an atomic versioned source switch, so a
passing patch is saved as a candidate and the run pauses for review. Automatic
application and rollback by process swap are not claimed as implemented.

## Events and logs

Raw Codex JSONL, scheduler and supervisor text, and worker/train/evaluate stdout
and stderr remain in separate files. [eventlog.py](eventlog.py) adapts records for display, preserves
unknown events, links command output to command IDs, sanitizes terminal controls,
and reads complete JSONL lines across UTF-8 boundaries, truncation, rotation, and
recreation. Initial tails start at complete records. The CLI provides source,
stage, experiment, severity, raw, time, tail, follow, and color filters.

Each file preserves its own sequence. The display merges files in a stable source
order (scheduler, Codex, worker, train, evaluate); it does not claim a globally
synchronized timeline when source timestamps are missing. Default output is
compact and points to the complete source log.

## Migration

`codex-agent migrate SOURCE` is read-only by default. It reports source/target,
conflicts, lock state, registry, dispatch, snapshot owners, bytes, and operations.
`--execute` copies to a hidden staging directory, copies and verifies referenced
snapshots, rewrites only known path fields, verifies content, then publishes the
new run. Exact project path mappings use `--project-map OLD=NEW`. Staging markers
and a verified publish marker allow an interrupted copy or pointer switch to be
resumed. Source data remains untouched. Historical migration is never automatic.

## Tests and limits

Run `python3 -m pip install -r requirements-test.txt` and
`python3 -m pytest -q`. The fake Codex and temporary project tests cover the CLI,
path isolation, snapshots, output validation, log reading, migration, supervisor,
maintenance patch isolation, locks, stop/resume, contracts, and publication
whitelist. Simulations are not evidence of real Codex, GPU, scientific evaluation,
or proxy lifecycle behavior. The default `doctor` command is read-only;
`doctor --smoke` is an explicit real-model operation and was not invoked.
