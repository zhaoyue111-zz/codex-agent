"""Validation for Codex research responses before any persistent mutation."""

from __future__ import annotations

import json
import math
import re


REQUIRED_JOB_FIELDS = {
    "method", "variant", "seed", "hypothesis_id", "params",
    "dataset_split_hash", "initialization_hash",
}
OPTIONAL_JOB_FIELDS = {"cache_dependencies", "supplemental", "analyzer", "domain_analyzer", "display_name"}
UPDATE_FIELDS = {
    "findings.md", "failed_approaches.md", "unresolved_questions.md",
    "next_decisions.md", "hypotheses.json", "completion_evidence.json",
    "analysis_report.md", "ablation_report.md", "hypothesis_report.md",
    "failure_report.md", "public_artifacts.json",
}
MAX_UPDATE_FIELD_CHARS = 16000
MAX_UPDATE_TOTAL_CHARS = 36000
JSON_UPDATES = {
    "hypotheses.json", "completion_evidence.json", "public_artifacts.json"
}
REPORTS = {
    "analysis_report.md", "ablation_report.md", "hypothesis_report.md", "failure_report.md"
}
PUBLICATION_NAMES = REPORTS
HYPOTHESIS_STATUSES = {"supported", "not_supported", "inconclusive", "unverified"}
COMPLETION_CHECKS = {
    "evaluation", "ablation", "failure_analysis", "hypothesis_testing", "final_report", "export"
}
DEPENDENCY_FIELDS = {
    "checkpoint_hash", "dataset_split_hash", "method_config_hash", "sha256", "path"
}


class OutputValidationError(ValueError):
    def __init__(self, issues):
        self.issues = list(issues)
        super().__init__("\n".join(f"{item['path']}: {item['error']}" for item in self.issues))


def _issue(issues, path, error, allowed):
    issues.append({"path": path, "error": error, "allowed": allowed})


def _json_object(value, path, issues):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            _issue(issues, path, f"invalid legacy JSON string: {exc}", "provide a JSON object")
            return None
    if not isinstance(value, dict):
        _issue(issues, path, f"expected object, got {type(value).__name__}", "JSON object")
        return None
    return value


def _check_json(value, path, issues):
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            _issue(issues, path, "number must be finite", "finite JSON number")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _check_json(item, f"{path}[{index}]", issues)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                _issue(issues, path, "object keys must be strings", "string keys")
            else:
                _check_json(item, f"{path}.{key}", issues)
        return
    _issue(issues, path, f"not JSON serializable: {type(value).__name__}", "JSON value")


def validate_job(job, index, issues):
    prefix = f"jobs[{index}]"
    if isinstance(job, str):
        try:
            job = json.loads(job)
        except ValueError as exc:
            _issue(issues, prefix, f"legacy JSON job cannot be parsed: {exc}", "a structured job object")
            return None
    if not isinstance(job, dict):
        _issue(issues, prefix, f"expected object, got {type(job).__name__}", "structured job object")
        return None
    missing = REQUIRED_JOB_FIELDS - job.keys()
    unknown = job.keys() - REQUIRED_JOB_FIELDS - OPTIONAL_JOB_FIELDS - {"cache_dependencies"}
    if missing:
        _issue(issues, prefix, "missing fields: " + ", ".join(sorted(missing)), "all required identity fields")
    if unknown:
        _issue(issues, prefix, "unknown fields: " + ", ".join(sorted(unknown)), "only documented job fields; experiment identity is assigned by the Agent")
    for name in ("method", "variant", "hypothesis_id", "dataset_split_hash", "initialization_hash"):
        if name in job and (not isinstance(job[name], str) or not job[name].strip()):
            _issue(issues, f"{prefix}.{name}", "must be a non-empty string", "non-empty string")
        elif name in job and name in ("method", "variant") and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", job[name]):
            _issue(issues, f"{prefix}.{name}", "contains characters unsafe for experiment display names", "letters, numbers, dot, underscore, dash")
    if "seed" in job and (type(job["seed"]) is not int or job["seed"] < 0):
        _issue(issues, f"{prefix}.seed", "must be a non-negative integer", "integer >= 0")
    if "params" in job and isinstance(job["params"], str):
        try:
            restored_params = json.loads(job["params"])
        except ValueError as exc:
            _issue(issues, f"{prefix}.params", f"invalid JSON parameter object: {exc}", "a JSON string encoding an object")
            restored_params = None
        if isinstance(restored_params, dict):
            job = dict(job)
            job["params"] = restored_params
        elif restored_params is not None:
            _issue(issues, f"{prefix}.params", "decoded JSON value must be an object", "a JSON string encoding an object")
    if "params" in job and not isinstance(job["params"], dict):
        _issue(issues, f"{prefix}.params", "must be an object or a JSON-encoded object", "JSON object")
    _check_json(job, prefix, issues)
    dependencies = job.get("cache_dependencies", [])
    if not isinstance(dependencies, list):
        _issue(issues, f"{prefix}.cache_dependencies", "must be an array", "array of dependency objects")
    else:
        for dep_index, dependency in enumerate(dependencies):
            dep_path = f"{prefix}.cache_dependencies[{dep_index}]"
            if not isinstance(dependency, dict):
                _issue(issues, dep_path, "must be an object", "object with five required fields")
                continue
            missing_dep = DEPENDENCY_FIELDS - dependency.keys()
            extra_dep = dependency.keys() - DEPENDENCY_FIELDS
            if missing_dep:
                _issue(issues, dep_path, "missing fields: " + ", ".join(sorted(missing_dep)), "checkpoint_hash, dataset_split_hash, method_config_hash, sha256, path")
            if extra_dep:
                _issue(issues, dep_path, "unknown fields: " + ", ".join(sorted(extra_dep)), "the five documented dependency fields")
            for name in DEPENDENCY_FIELDS & dependency.keys():
                if not isinstance(dependency[name], str) or not dependency[name].strip():
                    _issue(issues, f"{dep_path}.{name}", "must be a non-empty string", "non-empty string")
    supplemental = job.get("supplemental")
    if supplemental is not None:
        required = {"question", "observations", "hypothesis", "variables", "control", "criterion", "budget", "completion_impact", "round", "selection_split"}
        if not isinstance(supplemental, dict):
            _issue(issues, f"{prefix}.supplemental", "must be an object", "structured diagnostic plan")
        else:
            missing_supplemental = required - supplemental.keys()
            extra_supplemental = supplemental.keys() - required
            if missing_supplemental:
                _issue(issues, f"{prefix}.supplemental", "missing fields: " + ", ".join(sorted(missing_supplemental)), "complete diagnostic plan")
            if extra_supplemental:
                _issue(issues, f"{prefix}.supplemental", "unknown fields: " + ", ".join(sorted(extra_supplemental)), "only documented diagnostic plan fields")
            for name in ("question", "observations", "hypothesis", "control", "criterion", "completion_impact"):
                if name in supplemental and (not isinstance(supplemental[name], str) or not supplemental[name].strip()):
                    _issue(issues, f"{prefix}.supplemental.{name}", "must be non-empty text", "non-empty text")
            variables = supplemental.get("variables")
            if not isinstance(variables, list) or not variables or not all(isinstance(item, str) and item.strip() for item in variables):
                _issue(issues, f"{prefix}.supplemental.variables", "must be a non-empty array of names", "array of non-empty strings")
            budget = supplemental.get("budget")
            if type(budget) is not int or budget < 1:
                _issue(issues, f"{prefix}.supplemental.budget", "must be a positive integer", "integer >= 1")
            round_number = supplemental.get("round")
            if type(round_number) is not int or round_number < 1:
                _issue(issues, f"{prefix}.supplemental.round", "must be a positive integer", "integer >= 1")
            if supplemental.get("selection_split") != "validation":
                _issue(issues, f"{prefix}.supplemental.selection_split", "must be validation", "validation")
    return job


def validate_updates(value, issues, *, require_all=True):
    if not isinstance(value, dict):
        _issue(issues, "research_updates", "must be an object", "object containing all documented update fields")
        return {}
    missing = UPDATE_FIELDS - value.keys() if require_all else set()
    extra = value.keys() - UPDATE_FIELDS
    if missing:
        _issue(issues, "research_updates", "missing fields: " + ", ".join(sorted(missing)), "all documented update fields; use null for no change")
    if extra:
        _issue(issues, "research_updates", "unknown fields: " + ", ".join(sorted(extra)), "only documented update fields")
    normalized = {}
    total_text = 0
    total_json = 0
    for name, item in value.items():
        path = f"research_updates.{name}"
        if item is None:
            normalized[name] = None
            continue
        if name in JSON_UPDATES:
            obj = _json_object(item, path, issues)
            if obj is None:
                continue
            _check_json(obj, path, issues)
            encoded = json.dumps(obj, ensure_ascii=False, allow_nan=False)
            total_json += len(encoded)
            if len(encoded) > MAX_UPDATE_FIELD_CHARS:
                _issue(issues, path, f"JSON update exceeds {MAX_UPDATE_FIELD_CHARS} characters", "a concise summary with evidence paths")
            if name == "hypotheses.json":
                for hid, row in obj.items():
                    if not isinstance(row, dict):
                        _issue(issues, f"{path}.{hid}", "must be an object", "status and evidence fields")
                        continue
                    if row.get("status") not in HYPOTHESIS_STATUSES:
                        _issue(issues, f"{path}.{hid}.status", "invalid status", ", ".join(sorted(HYPOTHESIS_STATUSES)))
                    if not isinstance(row.get("evidence"), list) or not all(isinstance(ref, str) and ref for ref in row.get("evidence", [])):
                        _issue(issues, f"{path}.{hid}.evidence", "must be an array of evidence paths", "non-empty relative evidence paths")
            if name == "completion_evidence.json":
                extra_checks = obj.keys() - COMPLETION_CHECKS
                if extra_checks:
                    _issue(issues, path, "unknown evidence categories: " + ", ".join(sorted(extra_checks)), "known completion categories")
                for key, refs in obj.items():
                    if not isinstance(refs, list) or not all(isinstance(ref, str) and ref for ref in refs):
                        _issue(issues, f"{path}.{key}", "must be an array of evidence paths", "array of non-empty relative paths")
            if name == "public_artifacts.json":
                extra_names = obj.keys() - PUBLICATION_NAMES
                if extra_names:
                    _issue(issues, path, "unknown publication names: " + ", ".join(sorted(extra_names)), "approved report filenames only")
                for filename, approval in obj.items():
                    if approval != {"aggregate_only": True, "contains_sensitive_data": False}:
                        _issue(issues, f"{path}.{filename}", "approval must explicitly assert aggregate_only=true and contains_sensitive_data=false", "the exact two-field approval object")
            normalized[name] = obj
        else:
            if not isinstance(item, str) or not item.strip():
                _issue(issues, path, "must be non-empty text or null", "Markdown text or null")
            else:
                total_text += len(item)
                if len(item) > MAX_UPDATE_FIELD_CHARS:
                    _issue(issues, path, f"text exceeds {MAX_UPDATE_FIELD_CHARS} characters", "a concise evidence summary with paths to detailed files")
                normalized[name] = item
    if total_text + total_json > MAX_UPDATE_TOTAL_CHARS:
        _issue(issues, "research_updates", f"updates total {total_text + total_json} characters", f"at most {MAX_UPDATE_TOTAL_CHARS} characters total")
    return normalized


def validate_answer(answer):
    issues = []
    if not isinstance(answer, dict):
        raise OutputValidationError([{"path": "$", "error": "expected object", "allowed": "analysis, jobs, research_updates"}])
    required = {"analysis", "jobs", "research_updates"}
    missing = required - answer.keys()
    extra = answer.keys() - required
    if missing:
        _issue(issues, "$", "missing fields: " + ", ".join(sorted(missing)), "analysis, jobs, research_updates")
    if extra:
        _issue(issues, "$", "unknown fields: " + ", ".join(sorted(extra)), "analysis, jobs, research_updates")
    if "analysis" in answer and (not isinstance(answer["analysis"], str) or not answer["analysis"].strip()):
        _issue(issues, "analysis", "must be non-empty readable text", "non-empty text")
    jobs = answer.get("jobs")
    normalized_jobs = []
    if not isinstance(jobs, list):
        _issue(issues, "jobs", "must be an array", "array of structured job objects")
    else:
        for index, job in enumerate(jobs):
            normalized = validate_job(job, index, issues)
            if normalized is not None:
                normalized_jobs.append(normalized)
    updates = validate_updates(answer.get("research_updates"), issues, require_all=True)
    if issues:
        raise OutputValidationError(issues)
    return {"analysis": answer["analysis"], "jobs": normalized_jobs, "research_updates": updates}

