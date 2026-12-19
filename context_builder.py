"""Bounded, evidence-oriented context and final prompt assembly."""

import json
from pathlib import Path
import re

import paths
import research


class ContextBudgetError(ValueError):
    """The non-compressible prompt content exceeds the configured budget."""


class ContextBuilder:
    def __init__(self, root, state, config, task_text, question=""):
        self.root = Path(root)
        self.state = state
        self.config = config
        self.task_text = task_text
        self.question = question or ""

    def _experiments(self):
        registry = research.read(paths.internal_path(self.root, "experiment_registry.json"), {}) or {}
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
            job = result.get("job", {}) if isinstance(result, dict) else {}
            output = latest.get("output_directory") or job.get("output_directory") or result.get("output_directory")
            review = result.get("research_review", {}) if isinstance(result, dict) else {}
            evidence = [str(review["evidence"])] if review.get("evidence") else []
            if output:
                output_path = Path(output)
                for name in ("analysis.json", "analysis_review.json", "validation.json"):
                    evidence.append(str(output_path / name))
            evidence = list(dict.fromkeys(evidence))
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

    def _summary_parts(self, *, include_fixed):
        config = self.config
        state = self.state
        parts = []
        if include_fixed:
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
            parts.append(("固定任务与关键约束", json.dumps(fixed_obj, ensure_ascii=False, indent=2), "fixed"))
        memory = research.memory_values(self.root)
        memory_fields = (
            ("已确认事实", "findings.md", "已确认；需保持原始来源"),
            ("已失败路线", "failed_approaches.md", "失败记录；保留证据来源"),
            ("未决问题", "unresolved_questions.md", "未验证；不得表述为结论"),
            ("下一步决策", "next_decisions.md", "决策依据需可追溯"),
        )
        for title, filename, status in memory_fields:
            value = str(memory.get(filename, ""))
            source_status = f"来源：{filename}；状态：{status}。详情请按 evidence_paths 读取。\n"
            parts.append((title, source_status + value, "memory"))
        experiments, total_experiments = self._experiments()
        selected = json.dumps(experiments, ensure_ascii=False, indent=2)
        parts.append(("相关实验摘要与可按需读取的证据路径", selected, "experiments"))
        remaining_budget = {
            "rounds": max(0, config.get("max_rounds", 0) - state.get("round", 0)),
            "experiments": max(0, config.get("max_searches", 0) - state.get("searches", 0)),
            "repairs": max(0, config.get("max_repairs", 0) - state.get("repairs", 0)),
        }
        budget = {
            "round": state.get("round"),
            "searches": state.get("searches"),
            "repairs": state.get("repairs"),
            "remaining": remaining_budget,
        }
        parts.append(("本轮及剩余预算", json.dumps(budget, ensure_ascii=False), "budget"))
        return parts, total_experiments

    @staticmethod
    def _compress(value, limit, *, source_label, status_label):
        if len(value) <= limit:
            return value, False
        references = list(dict.fromkeys(re.findall(
            r"(?:\.\.?/)?(?:reports|experiments|\.internal)/[A-Za-z0-9_.\-\u4e00-\u9fff/]+",
            value,
        )))
        field_paths = list(dict.fromkeys(re.findall(r'"path"\s*:\s*"([^"\\]+)', value)))
        flags = list(dict.fromkeys(re.findall(
            r"未验证|未核实|待核实|尚未验证|unverified|not verified",
            value,
            flags=re.IGNORECASE,
        )))
        provenance = "；证据路径：" + ", ".join(references) if references else ""
        if field_paths:
            provenance += "；校验字段：" + ", ".join(field_paths)
        verification = "；原标记：" + ", ".join(flags) if flags else "；未验证项仍必须标注未验证"
        required = f"来源：{source_label}{provenance}；状态：{status_label}{verification}。详情请读取证据路径。\n"
        marker = "\n[摘要已压缩；来源和验证状态已保留。]\n"
        room = max(0, limit - len(required) - len(marker))
        if len(required) + len(marker) > limit:
            # Keep machine-readable source and verification flags intact even if
            # there is no room for any evidence prose.
            required = f"来源：{source_label}{provenance}；状态：{status_label}{verification}"
            marker = "（摘要已压缩）"
            if len(required) + len(marker) > limit:
                raise ContextBudgetError(
                    f"cannot preserve source and verification markers in {limit} characters"
                )
            room = 0
        return required + value[:room] + marker, True

    def _render_summary(self, budget, *, include_fixed):
        parts, total_experiments = self._summary_parts(include_fixed=include_fixed)
        rendered = []
        sizes = {}
        omitted = []
        fixed_part = parts[0] if include_fixed else None
        if fixed_part:
            title, value, _ = fixed_part
            segment = f"\n## {title}\n{value}"
            if len(segment) > budget:
                raise ContextBudgetError(
                    f"fixed task and constraints require {len(segment)} characters, budget is {budget}"
                )
            rendered.append(segment)
            sizes[title] = len(segment)
            remaining = budget - len(segment)
            dynamic_parts = parts[1:]
        else:
            remaining = budget
            dynamic_parts = parts
        weights = (0.17, 0.16, 0.12, 0.11, 0.36, 0.08)
        for index, (title, value, kind) in enumerate(dynamic_parts):
            heading = f"\n## {title}\n"
            # Reserve equal minimum space for the metadata-rich evidence rows,
            # then allocate the rest by category weights.
            allowance = min(remaining, max(96, int(budget * weights[min(index, len(weights) - 1)])))
            if allowance <= len(heading):
                omitted.append(title)
                continue
            body_limit = allowance - len(heading)
            if kind == "experiments" and len(value) > body_limit:
                # Keep only complete JSON summary objects and their evidence paths.
                rows = json.loads(value)
                kept = []
                for row in rows:
                    candidate = json.dumps(kept + [row], ensure_ascii=False, indent=2)
                    if len(candidate) > body_limit:
                        break
                    kept.append(row)
                value = json.dumps(kept, ensure_ascii=False, indent=2)
                if len(kept) < len(rows):
                    omitted.append(f"{title}（保留 {len(kept)} 条完整摘要）")
            elif len(value) > body_limit:
                source_files = {
                    "已确认事实": "findings.md",
                    "已失败路线": "failed_approaches.md",
                    "未决问题": "unresolved_questions.md",
                    "下一步决策": "next_decisions.md",
                }
                source = source_files.get(title, title)
                status = "未验证项仍标注未验证"
                if kind == "memory":
                    status = "保留原状态标记"
                value, compressed = self._compress(value, body_limit, source_label=source, status_label=status)
                if compressed:
                    omitted.append(f"{title}（摘要压缩）")
            segment = heading + value
            rendered.append(segment)
            sizes[title] = len(segment)
            remaining -= len(segment)
        text = "".join(rendered)
        return text, sizes, omitted, total_experiments

    def build(self):
        budget = int(self.config.get("context_budget_chars", 24000))
        text, sizes, omitted, total_experiments = self._render_summary(budget, include_fixed=True)
        return text, {
            "budget_chars": budget,
            "used_chars": len(text),
            "remaining_chars": budget - len(text),
            "parts_chars": sizes,
            "omitted_or_compressed": omitted,
            "memory_versions": len(research.memory_history(self.root)),
            "registry_entries": total_experiments,
            "selected_experiments": len(self._experiments()[0]),
            "fixed_task_chars": sizes.get("固定任务与关键约束", 0),
            "question_chars": len(self.question),
        }

    def build_prompt(self, fixed_prompt, *, feedback="", state_text=""):
        """Assemble and meter the exact text passed to Codex."""
        budget = int(self.config.get("context_budget_chars", 24000))
        state_heading = "\n\n## 调度状态\n"
        feedback_heading = "\n\n## 上轮输出校验反馈\n"
        evidence_heading = "\n\n## 有预算的证据摘要\n"
        fixed = str(fixed_prompt) + state_heading + str(state_text)
        fixed_chars = len(fixed)
        if fixed_chars + len(feedback_heading) + len(evidence_heading) > budget:
            raise ContextBudgetError(
                f"fixed task, constraints and scheduler state require {fixed_chars} characters; configured budget is {budget}"
            )
        available = budget - fixed_chars - len(feedback_heading) - len(evidence_heading)
        feedback_budget = min(len(feedback), max(0, int(available * 0.22)))
        if feedback and feedback_budget:
            feedback, feedback_compressed = self._compress(
                feedback, feedback_budget,
                source_label="protocol_feedback field paths",
                status_label="校验错误仍未解决，禁止派发",
            )
        else:
            feedback_compressed = bool(feedback)
            feedback = "（本轮没有校验反馈）" if not feedback else "（反馈因预算不足省略；请先检查调用记录）"
        evidence_budget = budget - fixed_chars - len(feedback_heading) - len(feedback) - len(evidence_heading)
        summary, sizes, omitted, total_experiments = self._render_summary(evidence_budget, include_fixed=False)
        prompt = (
            fixed
            + feedback_heading + feedback
            + evidence_heading + summary
        )
        if len(prompt) > budget:
            raise ContextBudgetError(f"assembled prompt uses {len(prompt)} characters; budget is {budget}")
        part_sizes = {
            "fixed_prompt": len(str(fixed_prompt)),
            "scheduler_state": len(state_heading + str(state_text)),
            "protocol_feedback": len(feedback_heading + feedback),
            "evidence_summary": len(evidence_heading + summary),
            **sizes,
        }
        if feedback_compressed:
            omitted.append("上轮输出校验反馈（摘要压缩）")
        record = {
            "budget_chars": budget,
            "used_chars": len(prompt),
            "final_prompt_chars": len(prompt),
            "remaining_chars": budget - len(prompt),
            "parts_chars": part_sizes,
            "omitted_or_compressed": omitted,
            "memory_versions": len(research.memory_history(self.root)),
            "registry_entries": total_experiments,
            "selected_experiments": len(self._experiments()[0]),
            "fixed_task_chars": fixed_chars,
            "question_chars": len(self.question),
        }
        return prompt, record
