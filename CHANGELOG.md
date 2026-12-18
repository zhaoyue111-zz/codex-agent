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
