#!/usr/bin/env python3
"""Installed entry point: /input -> /app/work -> /app/output."""

from __future__ import annotations

import argparse
import copy
import json
import os
import platform
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from source_value_chart import __version__
from source_value_chart.chart_pipeline import PipelineError, generate_chart, sha256_file, write_json


def _environment_root(variable: str, default: str) -> Path:
    return Path(os.environ.get(variable, default)).resolve()


def _inventory(root: Path) -> list[dict[str, Any]]:
    items = []
    if not root.is_dir():
        return items
    for path in sorted((item for item in root.rglob("*") if item.is_file()), key=lambda item: str(item).lower()):
        entry: dict[str, Any] = {"path": str(path.relative_to(root)).replace("\\", "/"), "bytes": path.stat().st_size}
        try:
            entry["sha256"] = sha256_file(path)
        except OSError as exc:
            entry["hash_error"] = str(exc)
        items.append(entry)
    return items


def _load_json(path: Path) -> Any:
    return json.loads(path.read_bytes().decode("utf-8-sig"))


def _job_from_case(case: dict[str, Any], work: Path, explicit: str | None) -> dict[str, Any]:
    if explicit:
        path = Path(explicit).resolve()
    elif (work / "chart_job.json").is_file():
        path = work / "chart_job.json"
    else:
        path = None
    if path is not None:
        if not path.is_file():
            raise PipelineError("job_missing", f"绘图任务文件不存在：{path}")
        job = _load_json(path)
    else:
        job = case.get("source_value_chart")
        if isinstance(job, str):
            job_path = Path(job)
            if not job_path.is_absolute():
                job_path = work / job_path
            job = _load_json(job_path)
    if not isinstance(job, dict):
        raise PipelineError("job_required", "case.json 未提供 source_value_chart 对象，且 /app/work/chart_job.json 或 --job 不可用")
    return job


def _artifact(output: Path, name: str, media_type: str) -> dict[str, Any]:
    path = output / name
    return {"path": str(path), "relative_path": name, "media_type": media_type, "bytes": path.stat().st_size, "sha256": sha256_file(path)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a source-traceable editable scientific chart.")
    parser.add_argument("--job", help="Optional chart job JSON; defaults to work/chart_job.json or case.source_value_chart")
    args = parser.parse_args(argv)
    input_root = _environment_root("SOURCE_VALUE_CHART_INPUT", "/input")
    work = _environment_root("SOURCE_VALUE_CHART_WORK", "/app/work")
    output = _environment_root("SOURCE_VALUE_CHART_OUTPUT", "/app/output")
    work.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    case: dict[str, Any] = {}
    result: dict[str, Any] = {
        "case_id": None,
        "output_contract": None,
        "status": "running",
        "version": {"generator": __version__, "python": platform.python_version()},
        "main_result": None,
        "files": [],
        "sources": _inventory(input_root),
        "checks": {},
        "limitations": [],
        "uncertainties": [],
        "changes": [],
        "human_confirmation": [],
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    result_path = output / "result.json"
    write_json(result_path, result)
    try:
        case_path = input_root / "case.json"
        task_path = input_root / "task.md"
        if not case_path.is_file():
            raise PipelineError("case_missing", f"缺少 {case_path}")
        case = _load_json(case_path)
        if not isinstance(case, dict):
            raise PipelineError("case_invalid", "case.json 顶层必须是对象")
        result["case_id"] = copy.deepcopy(case.get("case_id"))
        result["output_contract"] = copy.deepcopy(case.get("output_contract"))
        write_json(result_path, result)
        if not task_path.is_file():
            raise PipelineError("task_missing", f"缺少 {task_path}")
        task_text = task_path.read_bytes().decode("utf-8-sig")
        result["task"] = {"path": str(task_path), "sha256": sha256_file(task_path), "characters": len(task_text)}
        write_json(result_path, result)
        job = _job_from_case(case, work, args.job)
        write_json(work / "resolved_job.json", job)
        write_json(output / "resolved_job.json", job)
        manifest, validation, changes = generate_chart(job, input_root, work, output)
        basename = str(job.get("output_basename", "chart"))
        result["main_result"] = {"manifest": str(output / f"{basename}_manifest.json"), "numeric_fingerprint": manifest["numeric_fingerprint"]}
        result["files"] = [
            _artifact(output, f"{basename}.svg", "image/svg+xml"),
            _artifact(output, f"{basename}.png", "image/png"),
            _artifact(output, f"{basename}.pdf", "application/pdf"),
            _artifact(output, f"{basename}_manifest.json", "application/json"),
            _artifact(output, "validation_report.json", "application/json"),
            _artifact(output, "resolved_job.json", "application/json"),
        ]
        result["checks"] = validation
        result["changes"] = changes
        result["limitations"] = []
        if validation["exports"].get("pdf_render", {}).get("status") == "skipped":
            result["limitations"].append("系统无 pdftoppm，未执行 PDF 首页像素重渲染；已检查 PDF 文件结构。")
        result["source_trace"] = {"path": manifest["source"]["path"], "sha256": manifest["source"]["sha256"], "original_unmodified": manifest["source"]["original_unmodified"], "snapshot": manifest["source"]["snapshot"]}
        result["status"] = "completed"
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        write_json(result_path, result)
        return 0
    except PipelineError as exc:
        result["status"] = "failed"
        result["error"] = {"code": exc.code, "message": exc.message}
        result["limitations"].append("执行失败；未将缺失数据、冲突来源或不可用导出伪装为成品。")
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        write_json(result_path, result)
        (work / "failure.log").write_text(f"{exc.code}: {exc.message}\n", encoding="utf-8")
        print(f"source_value_chart: {exc.code}: {exc.message}", file=sys.stderr)
        return 2
    except Exception as exc:  # Preserve the contract even on dependency or rendering failures.
        result["status"] = "failed"
        result["error"] = {"code": "unexpected_failure", "message": f"{type(exc).__name__}: {exc}"}
        result["limitations"].append("发生未预期执行错误；详细堆栈保存在工作目录 failure.log。")
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        write_json(result_path, result)
        (work / "failure.log").write_text(traceback.format_exc(), encoding="utf-8")
        print(f"source_value_chart: unexpected failure: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
