# Changelog

## 2026-12-17 Research architecture

- Move Agent source, launcher, private configuration/state and historical run store under zy.
- Replace per-job recursive project copies with shared content-addressed read-only code versions.
- Preserve dirty source without modifying Git index or worktree; enforce code/data separation.
- Add experiment identity, persistent registry, numbered attempts and dispatch recovery journal.
- Add cache integrity binding and conservative dependency-protected snapshot collection.
- Separate research/benchmark/optimization and require evidence-backed completion before done.
- Add persistent research memory, generic analysis interface, full-curve and fair-budget reports.
- Add bounded diagnostic plans and evidence-backed hypothesis decisions.
- Add whitelist artifact export, checkpoint references and staged-file size/type guard.
- Fix relocated offline configuration lookup and disappeared-process handling in proxy listener checks.
- Update mock integration tests for isolated code cwd and incomplete-contract pauses.

Breaking changes: anonymous parameter-only jobs require migration; project_cwd no longer exposes mutable code; scientific completion is no longer equivalent to target/exit-code success. Historical runs are retained without automatic replay.

## 2026-12-18 Unified repository layout

- Consolidate source, launcher, private configuration, runtime state and legacy Codex-Lab run archive under `zy/codex-agent`.
- Keep the former CUE-SFDA Agent run path as a compatibility symlink to the ignored runtime archive.
- Point the GitHub origin at `zhaoyue111-zz/codex-agent`; first push requires repository write access for the authenticated account.

## 2026-12-18 Proxy lifecycle and research audit

- Add `managed`, `shared`, and `dedicated` FlClash lifecycle modes, with identity checks, persistent lease records, structured JSONL lifecycle logs, last-user shutdown and startup recovery.
- Keep `stop` as pause and use `quit` for application exit; verify FlClash GUI, core, listening port and Agent user service before declaring shutdown complete.
- Drain Codex process groups before releasing the proxy and before scheduling training; handle normal worker termination signals and reconcile stale leases at scheduler startup.
- Add explicit `snapshot_include` resources with project boundary, symlink, blocked data/checkpoint type and byte-limit checks.
- Add storage inventory and dry-run-first GC; no user results, weights, caches or non-rebuildable revisions are removed.
- Add visible project/task/experiment/attempt hierarchy, attempt timing, experiment list/show/compare, common-step fairness checks and deterministic cross-experiment anomaly analysis.
- Add the optional segmentation analyzer and simulated K0/K1/K3/K5 coverage, with test-split exclusion from adaptive analysis.
- Harden report/export checks for placeholder reports, local paths, possible subject identifiers, symlink escapes and oversized artifacts.
- Retain `exclusive_shutdown` as a compatibility mapping; new deployments use `proxy.mode`.
- Fix strict Codex response schema: require every declared field and allow null values for unchanged research memory updates.
