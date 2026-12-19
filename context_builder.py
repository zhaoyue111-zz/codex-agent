"""Bounded, evidence-oriented context assembly for research rounds."""

import json
from pathlib import Path
import re

import research


class ContextBuilder:
    def __init__(self, root, state, config, task_text, question=""):
        self.root = Path(root)
        self.state = state
        self.config = config
        self.task_text = task_text
        self.question = question or ""

    def _experiments(self):
        registry = research.read(self.root / "experiment_registry.json", {}) or {}
        tokens = {
            word.lower()
            for word in re.findall(r"[A-Za-z0-9_-]{3,}|[\u4e00-\u9fff]{2,}", self.question)
        }
        selected = []
        for eid, row in registry.items():
            label = row.get("display_name") or (
                f"{row.get('method')} / {row.get('variant')} / seed {row.get('seed')}"
            )
            identity = row.get("identity", {})
            searchable = " ".join(
                str(value)
                for value in (eid, label, row.get("method"), identity.get("variant"), row.get("hypothesis_id"))
            ).lower()
            relevance = sum(token in searchable for token in tokens)
            attempts = row.get("attempts", [])
            latest = attempts[-1] if attempts else {}
            result = latest.get("result", {}) if isinstance(latest, dict) else {}
            review = result.get("research_review", {}) if isinstance(result, dict) else {}
            output = result.get("output_directory")
            evidence = [str(review["evidence"])] if review.get("evidence") else []
            if output:
                evidence.append(str(Path(output) / "analysis.json"))
            evidence_status = (
                "verified individual result"
                if result.get("validation") and review.get("execution_evidence")
                else "unverified; inspect evidence before relying on it"
            )
            summary = {
                "display_name": label,
                "identity_hash": row.get("identity_hash"),
                "method": row.get("method"),
                "variant": identity.get("variant"),
                "seed": row.get("seed"),
                "hypothesis_id": row.get("hypothesis_id"),
                "status": row.get("status"),
                "attempt": latest.get("attempt"),
                "aggregate_metrics": row.get("metrics", {}),
                "failure_type": result.get("error"),
                "analysis_summary": review.get("summary"),
                "evidence_paths": evidence,
                "evidence_status": evidence_status,
            }
            selected.append((relevance, latest.get("finished_at", 0), summary))
        selected.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in selected[:5]], len(registry)

    def build(self):
        config = self.config
        state = self.state
        fixed_obj = {
            "task_and_project_rules": self.task_text,
            "constraints": {
                "task_type": config.get("task_type"),
                "metric": config.get("metric"),
                "direction": config.get("mode"),
                "experiment_matrix": config.get("experiment_matrix", []),
                "stages": config.get("stages"),
                "offline_resources": config.get("offline", {}),
                "validation_only_for_selection": True,
                "completion_requires_verified_contract": True,
            },
        }
        fixed = json.dumps(fixed_obj, ensure_ascii=False, indent=2)
        budget = max(int(config.get("context_budget_chars", 24000)), len(fixed) + 512)
        remaining_budget = {
            "rounds": max(0, config.get("max_rounds", 0) - state.get("round", 0)),
            "experiments": max(0, config.get("max_searches", 0) - state.get("searches", 0)),
            "repairs": max(0, config.get("max_repairs", 0) - state.get("repairs", 0)),
        }
        memory = research.memory_values(self.root)
        experiments, total_experiments = self._experiments()
        parts = [
            ("固定任务与关键约束", fixed),
            ("已确认事实（来源：findings.md；未核实项必须保留未验证标记）", str(memory.get("findings.md", ""))),
            ("已失败路线（来源：failed_approaches.md）", str(memory.get("failed_approaches.md", ""))),
            ("未决问题（来源：unresolved_questions.md）", str(memory.get("unresolved_questions.md", ""))),
            ("下一步决策（来源：next_decisions.md）", str(memory.get("next_decisions.md", ""))),
            ("相关实验摘要与可按需读取的证据路径", json.dumps(experiments, ensure_ascii=False, indent=2)),
            ("本轮及剩余预算", json.dumps({"round": state.get("round"), "searches": state.get("searches"), "repairs": state.get("repairs"), "remaining": remaining_budget}, ensure_ascii=False)),
        ]
        rendered = []
        sizes = {}
        omitted = []
        fixed_heading = f"\n## {parts[0][0]}\n"
        fixed_segment = fixed_heading + fixed
        rendered.append(fixed_segment)
        sizes[parts[0][0]] = len(fixed_segment)
        available = max(0, budget - len(fixed_segment))
        weights = (0.22, 0.14, 0.12, 0.10, 0.34, 0.08)
        used = len(fixed_segment)
        for index, (title, value) in enumerate(parts[1:]):
            heading = f"\n## {title}\n"
            allowance = max(0, int(available * weights[index]) - len(heading))
            if allowance <= 0:
                omitted.append(title)
                continue
            if len(value) > allowance:
                marker = "\n[按预算压缩；请按证据路径读取详情；来源和未验证标记已保留]\n"
                value = value[: max(0, allowance - len(marker))] + marker
                omitted.append(f"{title}（压缩后注入）")
            segment = heading + value
            rendered.append(segment)
            sizes[title] = len(segment)
            used += len(segment)
        text = "".join(rendered)
        return text, {
            "budget_chars": budget,
            "used_chars": len(text),
            "remaining_chars": max(0, budget - len(text)),
            "parts_chars": sizes,
            "omitted_or_compressed": omitted,
            "memory_versions": len(research.memory_history(self.root)),
            "registry_entries": total_experiments,
            "selected_experiments": len(experiments),
            "fixed_task_chars": len(fixed),
            "question_chars": len(self.question),
        }
