"""Deterministic, source-traceable chart construction and validation."""

from __future__ import annotations

import copy
import csv
import hashlib
import json
import math
import re
import shutil
import struct
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from . import __version__


class PipelineError(RuntimeError):
    """An input, semantics, rendering, or export error safe to report."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Table:
    path: Path
    relative_path: str
    sha256: str
    columns: list[str]
    rows: list[dict[str, Any]]
    kind: str


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, np.generic):
        return _json_safe(value.item())
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_json_safe(value), ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _resolve_input(input_root: Path, name: str) -> Path:
    candidate = Path(name)
    path = candidate.resolve() if candidate.is_absolute() else (input_root / candidate).resolve()
    if not _inside(path, input_root):
        raise PipelineError("source_outside_input", f"来源路径必须位于输入目录内：{name}")
    if not path.is_file():
        raise PipelineError("source_missing", f"来源文件不存在：{name}")
    return path


def _column_letter(index: int) -> str:
    result = ""
    value = index + 1
    while value:
        value, remainder = divmod(value - 1, 26)
        result = chr(65 + remainder) + result
    return result


def cell_reference(table: Table, row_number: int, column: str) -> str:
    if table.kind == "json":
        return f"records[{row_number - 1}].{column}"
    return f"{_column_letter(table.columns.index(column))}{row_number}"


def read_table(job: dict[str, Any], input_root: Path) -> Table:
    source = job.get("source")
    if not isinstance(source, dict) or not source.get("path"):
        raise PipelineError("source_required", "source.path 必填")
    path = _resolve_input(input_root, str(source["path"]))
    suffix = path.suffix.lower()
    columns: list[str]
    rows: list[dict[str, Any]] = []
    if suffix in {".csv", ".tsv", ".txt"}:
        kind = "delimited"
        text = path.read_bytes().decode("utf-8-sig")
        delimiter = source.get("delimiter")
        if delimiter is None:
            delimiter = "\t" if suffix == ".tsv" else ","
            if suffix in {".csv", ".txt"}:
                try:
                    delimiter = csv.Sniffer().sniff(text[:4096], delimiters=",\t;").delimiter
                except csv.Error:
                    pass
        if not isinstance(delimiter, str) or len(delimiter) != 1:
            raise PipelineError("delimiter_invalid", "delimiter 必须是单个字符")
        reader = csv.reader(text.splitlines(), delimiter=delimiter)
        try:
            header = next(reader)
        except StopIteration as exc:
            raise PipelineError("table_empty", "表格为空") from exc
        columns = [str(item).strip() for item in header]
        if not columns or any(not item for item in columns) or len(set(columns)) != len(columns):
            raise PipelineError("header_invalid", "表头存在空名称或重复列")
        for row_number, values in enumerate(reader, start=2):
            if not values or all(not str(value).strip() for value in values):
                continue
            if len(values) != len(columns):
                raise PipelineError("row_width_mismatch", f"第 {row_number} 行列数与表头不一致")
            rows.append({"_row": row_number, **dict(zip(columns, values))})
    elif suffix == ".json":
        kind = "json"
        try:
            payload = json.loads(path.read_bytes().decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PipelineError("json_invalid", f"JSON 表格无法解析：{exc}") from exc
        records = payload.get("records") if isinstance(payload, dict) else payload
        if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
            raise PipelineError("json_records_required", "JSON 必须是对象数组或包含 records 对象数组")
        columns = []
        for record in records:
            for key in record:
                key = str(key)
                if key not in columns:
                    columns.append(key)
        for index, record in enumerate(records, start=1):
            rows.append({"_row": index, **record})
    elif suffix == ".xlsx":
        kind = "xlsx"
        try:
            import openpyxl
        except ImportError as exc:
            raise PipelineError("openpyxl_missing", "读取 XLSX 需要安装 openpyxl") from exc
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        sheet_name = source.get("sheet")
        if sheet_name is None:
            if len(workbook.sheetnames) != 1:
                workbook.close()
                raise PipelineError("sheet_required", "多工作表 XLSX 必须明确 source.sheet")
            sheet_name = workbook.sheetnames[0]
        if sheet_name not in workbook.sheetnames:
            workbook.close()
            raise PipelineError("sheet_missing", f"工作表不存在：{sheet_name}")
        sheet = workbook[sheet_name]
        values = sheet.iter_rows(values_only=True)
        try:
            header = next(values)
        except StopIteration as exc:
            workbook.close()
            raise PipelineError("table_empty", "工作表为空") from exc
        columns = [str(item).strip() if item is not None else "" for item in header]
        if not columns or any(not item for item in columns) or len(set(columns)) != len(columns):
            workbook.close()
            raise PipelineError("header_invalid", "表头存在空名称或重复列")
        for row_number, row_values in enumerate(values, start=2):
            if all(value is None for value in row_values):
                continue
            padded = list(row_values[: len(columns)]) + [None] * max(0, len(columns) - len(row_values))
            rows.append({"_row": row_number, **dict(zip(columns, padded))})
        workbook.close()
    else:
        raise PipelineError("table_format_unsupported", f"不支持的表格格式：{suffix}")
    if not rows:
        raise PipelineError("table_empty", "表格没有数据行")
    return Table(path, str(path.relative_to(input_root.resolve())).replace("\\", "/"), sha256_file(path), columns, rows, kind)


def _transform(job: dict[str, Any], axis: str) -> dict[str, Any]:
    value = job.get("transforms", {}).get(axis, {})
    if not isinstance(value, dict):
        raise PipelineError("transform_invalid", f"transforms.{axis} 必须是对象")
    multiplier = value.get("multiplier", 1)
    offset = value.get("offset", 0)
    if isinstance(multiplier, bool) or isinstance(offset, bool):
        raise PipelineError("transform_invalid", f"transforms.{axis} 含非法数值")
    try:
        multiplier = float(multiplier)
        offset = float(offset)
    except (TypeError, ValueError) as exc:
        raise PipelineError("transform_invalid", f"transforms.{axis} 含非法数值") from exc
    if not math.isfinite(multiplier) or not math.isfinite(offset) or multiplier == 0:
        raise PipelineError("transform_invalid", f"transforms.{axis} 要求有限数值且倍率非零")
    return {"multiplier": multiplier, "offset": offset, "unit": value.get("unit")}


def _is_missing(value: Any, tokens: set[str]) -> bool:
    return value is None or (isinstance(value, str) and value.strip().casefold() in tokens)


def _number(value: Any, tokens: set[str], label: str) -> float | None:
    if _is_missing(value, tokens):
        return None
    if isinstance(value, bool):
        raise PipelineError("number_invalid", f"{label} 不是有限数值")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise PipelineError("number_invalid", f"{label} 不是有限数值：{value!r}") from exc
    if not math.isfinite(result):
        raise PipelineError("number_invalid", f"{label} 不是有限数值：{value!r}")
    return result


def _apply_transform(value: float | None, transform: dict[str, Any]) -> float | None:
    if value is None:
        return None
    return value * transform["multiplier"] + transform["offset"]


def _series_slug(series: str, index: int) -> str:
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", series).strip("_") or "series"
    return f"s{index:02d}_{base[:48]}"


def _validate_significance(items: Any, table: Table, input_root: Path) -> list[dict[str, Any]]:
    if items in (None, []):
        return []
    if not isinstance(items, list):
        raise PipelineError("significance_invalid", "significance 必须是数组")
    validated = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict) or not all(key in item for key in ("x1", "x2", "y", "text", "source")):
            raise PipelineError("significance_invalid", f"显著性第 {index} 项字段不完整")
        text = str(item["text"])
        source = item["source"]
        if not text.strip() or not isinstance(source, dict) or not source.get("path"):
            raise PipelineError("significance_source_missing", f"显著性第 {index} 项缺少文字来源")
        source_path = _resolve_input(input_root, str(source["path"]))
        if "row" in source or "column" in source:
            if source_path.resolve() != table.path.resolve() or "row" not in source or "column" not in source:
                raise PipelineError("significance_source_invalid", f"显著性第 {index} 项必须给出主表完整行列")
            matches = [row for row in table.rows if row["_row"] == source["row"]]
            if not matches or source["column"] not in table.columns:
                raise PipelineError("significance_source_missing", f"显著性第 {index} 项来源单元格不存在")
            source_text = str(matches[0][source["column"]]).strip()
            if source_text != text.strip():
                raise PipelineError("significance_source_conflict", f"显著性第 {index} 项与来源单元格不一致")
            locator = cell_reference(table, int(source["row"]), str(source["column"]))
        else:
            quote = source.get("quote")
            if not quote or not source.get("locator"):
                raise PipelineError("significance_source_invalid", f"显著性第 {index} 项需要 locator 与 quote")
            try:
                external_text = source_path.read_bytes().decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise PipelineError("significance_source_unreadable", "文本摘录来源必须是 UTF-8 文本；PDF 请先按材料核对并使用表格单元格来源") from exc
            if str(quote) not in external_text or text.strip() not in str(quote):
                raise PipelineError("significance_source_conflict", f"显著性第 {index} 项不在所引原文摘录中")
            locator = str(source["locator"])
        try:
            y = float(item["y"])
        except (TypeError, ValueError) as exc:
            raise PipelineError("significance_invalid", f"显著性第 {index} 项 y 非数值") from exc
        if not math.isfinite(y):
            raise PipelineError("significance_invalid", f"显著性第 {index} 项 y 非有限数值")
        validated.append({**copy.deepcopy(item), "text": text, "y": y, "source_verified": True, "source_locator": locator})
    return validated


def _prepare_records(job: dict[str, Any], table: Table, input_root: Path) -> dict[str, Any]:
    encoding = job.get("encoding")
    if not isinstance(encoding, dict):
        raise PipelineError("encoding_required", "encoding 对象必填")
    kind = encoding.get("kind")
    x_column = encoding.get("x_column")
    y_column = encoding.get("y_column")
    series_column = encoding.get("series_column")
    if kind not in {"bar", "line", "scatter"}:
        raise PipelineError("chart_kind_invalid", "encoding.kind 仅支持 bar、line、scatter")
    if not x_column or not y_column or x_column not in table.columns or y_column not in table.columns:
        raise PipelineError("column_missing", "x_column 或 y_column 在真实表格中不存在")
    if series_column and series_column not in table.columns:
        raise PipelineError("column_missing", "series_column 在真实表格中不存在")
    x_type = encoding.get("x_type", "category" if kind == "bar" else "numeric")
    if x_type not in {"category", "numeric"} or (kind == "bar" and x_type != "category"):
        raise PipelineError("x_type_invalid", "柱状图要求 category；其他图支持 category 或 numeric")
    x_transform = _transform(job, "x")
    y_transform = _transform(job, "y")
    error = job.get("error")
    error_columns: list[str] = []
    if error is not None:
        if not isinstance(error, dict) or not str(error.get("meaning", "")).strip() or not str(error.get("source", "")).strip():
            raise PipelineError("error_semantics_required", "误差线必须明确 meaning 与 source")
        if error.get("column"):
            error_columns = [str(error["column"])]
        elif error.get("lower_column") and error.get("upper_column"):
            error_columns = [str(error["lower_column"]), str(error["upper_column"])]
        else:
            raise PipelineError("error_columns_required", "误差线需 column 或 lower_column + upper_column")
        if any(column not in table.columns for column in error_columns):
            raise PipelineError("column_missing", "误差列在真实表格中不存在")
    allowed_override_columns = {x_column, y_column, *error_columns}
    overrides: dict[tuple[int, str], dict[str, Any]] = {}
    changes = []
    raw_overrides = job.get("value_overrides", [])
    if not isinstance(raw_overrides, list):
        raise PipelineError("overrides_invalid", "value_overrides 必须是数组")
    row_lookup = {row["_row"]: row for row in table.rows}
    for item in raw_overrides:
        if not isinstance(item, dict) or not all(key in item for key in ("row", "column", "value")):
            raise PipelineError("overrides_invalid", "每个数值覆盖需 row、column、value")
        key = (item["row"], item["column"])
        if item["row"] not in row_lookup or item["column"] not in allowed_override_columns:
            raise PipelineError("overrides_invalid", f"数值覆盖超出允许的数据行列：{key}")
        if key in overrides:
            raise PipelineError("overrides_invalid", f"数值覆盖重复：{key}")
        overrides[key] = item
        changes.append({
            "type": "value_override",
            "source_row": item["row"],
            "column": item["column"],
            "cell": cell_reference(table, int(item["row"]), str(item["column"])),
            "old_value": row_lookup[item["row"]][item["column"]],
            "new_value": item["value"],
            "reason": item.get("reason", "未提供理由"),
        })
    tokens = set(job.get("missing_tokens", ["", "NA", "N/A", "null", "None", "nan"]))
    tokens = {str(token).strip().casefold() for token in tokens}
    records = []
    observed_categories: list[str] = []
    observed_series: list[str] = []
    seen_slots: set[tuple[Any, str]] = set()
    default_series = str(encoding.get("series_name", y_column))
    for original in table.rows:
        row = dict(original)
        for (row_number, column), override in overrides.items():
            if row_number == row["_row"]:
                row[column] = override["value"]
        row_number = row["_row"]
        series = str(row[series_column]).strip() if series_column else default_series
        if not series:
            raise PipelineError("series_missing", f"第 {row_number} 行系列为空")
        if series not in observed_series:
            observed_series.append(series)
        x_raw = row[x_column]
        y_raw = row[y_column]
        x_value = _number(x_raw, tokens, f"第 {row_number} 行 {x_column}") if x_type == "numeric" else None
        y_value = _number(y_raw, tokens, f"第 {row_number} 行 {y_column}")
        if x_type == "category":
            if _is_missing(x_raw, tokens):
                category = None
            else:
                category = str(x_raw).strip()
                if category not in observed_categories:
                    observed_categories.append(category)
        else:
            category = None
        record: dict[str, Any] = {
            "source_row": row_number,
            "series": series,
            "x_raw": x_raw,
            "y_raw": y_raw,
            "x_source": x_value if x_type == "numeric" else category,
            "y_source": y_value,
            "x_transformed": _apply_transform(x_value, x_transform) if x_type == "numeric" else category,
            "y_transformed": _apply_transform(y_value, y_transform),
            "source_cells": {
                "x": cell_reference(table, int(row_number), str(x_column)),
                "y": cell_reference(table, int(row_number), str(y_column)),
                "series": cell_reference(table, int(row_number), str(series_column)) if series_column else None,
            },
            "status": "valid" if y_value is not None and (x_type == "category" and category is not None or x_type == "numeric" and x_value is not None) else "missing",
            "error": None,
        }
        if record["status"] == "missing":
            reasons = []
            if y_value is None:
                reasons.append("missing_y")
            if x_type == "numeric" and x_value is None or x_type == "category" and category is None:
                reasons.append("missing_x")
            record["missing_reason"] = "+".join(reasons)
        if error is not None:
            distances = [_number(row[column], tokens, f"第 {row_number} 行 {column}") for column in error_columns]
            if any(value is not None and value < 0 for value in distances):
                raise PipelineError("error_negative", f"第 {row_number} 行误差距离不能为负")
            scale = abs(y_transform["multiplier"])
            if len(distances) == 1:
                low = high = distances[0]
                error_cells = [cell_reference(table, int(row_number), error_columns[0])]
            else:
                low, high = distances
                error_cells = [cell_reference(table, int(row_number), column) for column in error_columns]
            record["error"] = {
                "lower_source": low,
                "upper_source": high,
                "lower_transformed": low * scale if low is not None else None,
                "upper_transformed": high * scale if high is not None else None,
                "cells": error_cells,
            }
        slot = (record["x_source"], series)
        if kind in {"bar", "line"} and record["status"] == "valid":
            if slot in seen_slots:
                raise PipelineError("duplicate_slot", f"系列 {series!r} 的 x={record['x_source']!r} 重复；不得自动聚合")
            seen_slots.add(slot)
        records.append(record)
    category_order = encoding.get("category_order") or observed_categories
    series_order = encoding.get("series_order") or observed_series
    if x_type == "category":
        if not isinstance(category_order, list) or set(category_order) != set(observed_categories) or len(category_order) != len(observed_categories):
            raise PipelineError("category_order_conflict", "category_order 必须无重复地完整覆盖观察类别")
    else:
        category_order = []
    if not isinstance(series_order, list) or set(series_order) != set(observed_series) or len(series_order) != len(observed_series):
        raise PipelineError("series_order_conflict", "series_order 必须无重复地完整覆盖观察系列")
    significance = _validate_significance(job.get("significance"), table, input_root)
    return {
        "kind": kind,
        "x_column": x_column,
        "y_column": y_column,
        "series_column": series_column,
        "x_type": x_type,
        "category_order": list(category_order),
        "series_order": list(series_order),
        "x_transform": x_transform,
        "y_transform": y_transform,
        "error_semantics": copy.deepcopy(error),
        "records": records,
        "significance": significance,
        "changes": changes,
    }


def _display_pair(x: float, y: float, height: float) -> dict[str, list[float]]:
    return {"display_origin_bottom_left": [float(x), float(y)], "image_origin_top_left": [float(x), float(height - y)]}


def _layer_svg(path: Path, artist_series: dict[str, str]) -> None:
    namespace = "http://www.w3.org/2000/svg"
    ET.register_namespace("", namespace)
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    tree = ET.parse(path)
    root = tree.getroot()
    axes = next((element for element in root.iter(f"{{{namespace}}}g") if element.get("id") == "layer_axes"), None)
    if axes is None:
        raise PipelineError("svg_layer_failed", "SVG 缺少 layer_axes")
    children = list(axes)
    data_children = [child for child in children if child.get("id") in artist_series]
    if data_children:
        insert_at = min(children.index(child) for child in data_children)
        data_layer = ET.Element(f"{{{namespace}}}g", {"id": "layer_data"})
        series_layers: dict[str, ET.Element] = {}
        for child in data_children:
            axes.remove(child)
            slug = artist_series[child.get("id")]
            if slug not in series_layers:
                series_layers[slug] = ET.SubElement(data_layer, f"{{{namespace}}}g", {"id": f"series__{slug}"})
            series_layers[slug].append(child)
        axes.insert(insert_at, data_layer)
    children = list(axes)
    annotation_children = [child for child in children if str(child.get("id", "")).startswith("annotation__")]
    if annotation_children:
        insert_at = min(children.index(child) for child in annotation_children)
        layer = ET.Element(f"{{{namespace}}}g", {"id": "layer_annotations"})
        for child in annotation_children:
            axes.remove(child)
            layer.append(child)
        axes.insert(insert_at, layer)
    tree.write(path, encoding="utf-8", xml_declaration=True)


def _export_checks(svg: Path, png: Path, pdf: Path, work: Path) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    try:
        root = ET.parse(svg).getroot()
        ids = {element.get("id") for element in root.iter() if element.get("id")}
        required = {"layer_canvas", "layer_axes", "layer_data"}
        text_count = sum(1 for element in root.iter() if element.tag.endswith("text"))
        checks["svg"] = {"passed": required.issubset(ids) and text_count > 0, "editable_text_elements": text_count, "layers": sorted(required & ids)}
    except (ET.ParseError, OSError) as exc:
        raise PipelineError("svg_reopen_failed", f"SVG 重开失败：{exc}") from exc
    if not checks["svg"]["passed"]:
        raise PipelineError("svg_structure_failed", "SVG 缺少必要分层或可编辑文本")
    try:
        with png.open("rb") as handle:
            header = handle.read(24)
        width, height = struct.unpack(">II", header[16:24]) if len(header) == 24 else (0, 0)
        checks["png"] = {"passed": header[:8] == b"\x89PNG\r\n\x1a\n" and width > 0 and height > 0, "width": width, "height": height}
    except OSError as exc:
        raise PipelineError("png_reopen_failed", f"PNG 重开失败：{exc}") from exc
    if not checks["png"]["passed"]:
        raise PipelineError("png_invalid", "PNG 签名或尺寸无效")
    try:
        with pdf.open("rb") as handle:
            header = handle.read(8)
            handle.seek(max(0, pdf.stat().st_size - 1024))
            tail = handle.read()
        checks["pdf"] = {"passed": header.startswith(b"%PDF-") and b"%%EOF" in tail, "bytes": pdf.stat().st_size}
    except OSError as exc:
        raise PipelineError("pdf_reopen_failed", f"PDF 重开失败：{exc}") from exc
    if not checks["pdf"]["passed"]:
        raise PipelineError("pdf_invalid", "PDF 文件头或 EOF 无效")
    executable = shutil.which("pdftoppm")
    if executable:
        target = work / "pdf_render_check"
        try:
            completed = subprocess.run([executable, "-f", "1", "-singlefile", "-png", "-r", "100", str(pdf), str(target)], capture_output=True, text=True, timeout=60, check=False)
            rendered = target.with_suffix(".png")
            passed = completed.returncode == 0 and rendered.is_file() and rendered.stat().st_size > 0
            checks["pdf_render"] = {"status": "passed" if passed else "failed", "preview": str(rendered) if rendered.exists() else None, "stderr": completed.stderr[-1000:]}
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PipelineError("pdf_render_failed", f"PDF 渲染检查失败：{exc}") from exc
        if not passed:
            raise PipelineError("pdf_render_failed", "pdftoppm 无法渲染 PDF 首页")
    else:
        checks["pdf_render"] = {"status": "skipped", "reason": "pdftoppm 不可用"}
    return checks


def generate_chart(job: dict[str, Any], input_root: Path, work: Path, output: Path) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.colors as mcolors
    import matplotlib.pyplot as plt

    matplotlib.rcParams.update({"svg.fonttype": "none", "pdf.fonttype": 42, "ps.fonttype": 42, "svg.hashsalt": "source-value-chart-v1", "axes.unicode_minus": False})
    basename = str(job.get("output_basename", "chart"))
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", basename) or basename in {".", ".."}:
        raise PipelineError("output_name_invalid", "output_basename 含非法路径字符")
    table = read_table(job, input_root)
    prepared = _prepare_records(job, table, input_root)
    snapshot_dir = work / "source_snapshot"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    snapshot = snapshot_dir / table.path.name
    shutil.copy2(table.path, snapshot)
    if sha256_file(snapshot) != table.sha256:
        raise PipelineError("snapshot_failed", "来源快照哈希与原文件不一致")
    style = copy.deepcopy(job.get("style", {}))
    if not isinstance(style, dict):
        raise PipelineError("style_invalid", "style 必须是对象")
    records = prepared["records"]
    series_order = prepared["series_order"]
    category_order = prepared["category_order"]
    kind = prepared["kind"]
    x_type = prepared["x_type"]
    slugs = {series: _series_slug(series, index) for index, series in enumerate(series_order)}
    default_colors = plt.rcParams["axes.prop_cycle"].by_key().get("color", ["#0072B2"])
    palette = style.get("palette", {})
    if not isinstance(palette, dict):
        raise PipelineError("palette_invalid", "style.palette 必须是系列到颜色的对象")
    colors = {series: palette.get(series, default_colors[index % len(default_colors)]) for index, series in enumerate(series_order)}
    if any(not mcolors.is_color_like(color) for color in colors.values()):
        raise PipelineError("palette_invalid", "style.palette 含非法颜色")
    x_scale = style.get("x_scale", "linear")
    y_scale = style.get("y_scale", "linear")
    if x_scale not in {"linear", "log"} or y_scale not in {"linear", "log"} or x_type == "category" and x_scale != "linear" or kind == "bar" and y_scale != "linear":
        raise PipelineError("axis_scale_invalid", "类别 x 轴及柱状图 y 轴仅支持 linear；其他轴支持 linear/log")
    positive_records = [record for record in records if record["status"] == "valid"]
    if y_scale == "log" and any(record["y_transformed"] <= 0 for record in positive_records):
        raise PipelineError("log_nonpositive", "对数 y 轴不能表达零或负值")
    if x_scale == "log" and x_type == "numeric" and any(record["x_transformed"] <= 0 for record in positive_records):
        raise PipelineError("log_nonpositive", "对数 x 轴不能表达零或负值")
    size = style.get("figure_size", [6.4, 4.8])
    try:
        if len(size) != 2 or any(float(value) <= 0 for value in size):
            raise ValueError
        size = [float(value) for value in size]
        dpi = float(style.get("dpi", 160))
        if dpi <= 0:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise PipelineError("style_invalid", "figure_size 与 dpi 必须为正数") from exc
    plt.rcParams.update({"font.family": style.get("font_family", "DejaVu Sans"), "font.size": float(style.get("font_size", 10))})
    fig, ax = plt.subplots(figsize=size, dpi=dpi)
    fig.set_gid("layer_canvas")
    ax.set_gid("layer_axes")
    ax.set_xscale(x_scale)
    ax.set_yscale(y_scale)
    if x_type == "category":
        ax.set_xticks(list(range(len(category_order))), labels=category_order, rotation=float(style.get("x_tick_rotation", 0)))
    if style.get("grid", True):
        ax.grid(True, axis="y", alpha=0.2, linewidth=0.7)
        ax.set_axisbelow(True)
    ax.set_title(style.get("title", ""), gid="layer_title")
    x_label = style.get("x_label", prepared["x_column"])
    y_unit = prepared["y_transform"].get("unit")
    y_label = style.get("y_label", prepared["y_column"] + (f" ({y_unit})" if y_unit else ""))
    ax.set_xlabel(x_label, gid="layer_x_label")
    ax.set_ylabel(y_label, gid="layer_y_label")
    if x_scale == "linear" and x_type == "numeric":
        ax.ticklabel_format(axis="x", style="plain", useOffset=False)
    if y_scale == "linear":
        ax.ticklabel_format(axis="y", style="plain", useOffset=False)
    artist_series: dict[str, str] = {}
    geometry_records: dict[int, dict[str, Any]] = {}
    baseline = float(style.get("baseline", 0))
    if not math.isfinite(baseline):
        raise PipelineError("style_invalid", "baseline 必须为有限数值")
    category_index = {category: index for index, category in enumerate(category_order)}
    records_by_series = {series: [record for record in records if record["series"] == series] for series in series_order}
    for series_index, series in enumerate(series_order):
        series_records = records_by_series[series]
        slug = slugs[series]
        color = colors[series]
        valid = [record for record in series_records if record["status"] == "valid"]
        if kind == "bar":
            count = len(series_order)
            total_width = float(style.get("bar_width", 0.8))
            width = total_width / count
            if not 0 < total_width <= 1:
                raise PipelineError("style_invalid", "bar_width 必须在 (0, 1] 内")
            labeled = False
            for record in series_records:
                if record["status"] != "valid":
                    continue
                offset = -total_width / 2 + width / 2 + series_index * width
                x = category_index[record["x_source"]] + offset
                y = record["y_transformed"]
                rects = ax.bar([x], [y - baseline], bottom=baseline, width=width * 0.96, color=color, edgecolor=style.get("edgecolor", "#333333"), linewidth=float(style.get("edge_width", 0.5)), label=series if not labeled else None)
                labeled = True
                rect = rects[0]
                gid = f"glyph__{slug}__r{record['source_row']}"
                rect.set_gid(gid)
                artist_series[gid] = slug
                geometry_records[record["source_row"]] = {"kind": "bar", "artist": rect, "gid": gid, "x_expected": x, "baseline": baseline}
                if record["error"] is not None:
                    low = record["error"]["lower_transformed"]
                    high = record["error"]["upper_transformed"]
                    if low is not None and high is not None:
                        error_artists = ax.errorbar([x], [y], yerr=np.array([[low], [high]]), fmt="none", ecolor=style.get("error_color", "#222222"), elinewidth=float(style.get("error_width", 0.9)), capsize=float(style.get("error_capsize", 3)), capthick=float(style.get("error_width", 0.9)), zorder=4)
                        for part_index, artist in enumerate(list(error_artists[1]) + list(error_artists[2])):
                            gid_error = f"glyph__{slug}__error_r{record['source_row']}_{part_index}"
                            artist.set_gid(gid_error)
                            artist_series[gid_error] = slug
        else:
            if x_type == "category":
                by_category = {record["x_source"]: record for record in series_records}
                ordered = [by_category.get(category) for category in category_order]
                xs = [category_index[category] if item is not None else np.nan for category, item in zip(category_order, ordered)]
                ys = [item["y_transformed"] if item is not None and item["status"] == "valid" else np.nan for item in ordered]
                point_records = ordered
            else:
                point_records = sorted(series_records, key=lambda record: record["source_row"])
                xs = [record["x_transformed"] if record["x_transformed"] is not None else np.nan for record in point_records]
                ys = [record["y_transformed"] if record["y_transformed"] is not None else np.nan for record in point_records]
            if kind == "line":
                gid = f"glyph__{slug}__line"
                lines = ax.plot(xs, ys, color=color, marker=style.get("marker", "o"), markersize=float(style.get("marker_size", 5)), linewidth=float(style.get("line_width", 1.6)), linestyle=style.get("line_style", "-"), label=series)
                line = lines[0]
                line.set_gid(gid)
                artist_series[gid] = slug
                for vertex_index, record in enumerate(point_records):
                    if record is not None and record["status"] == "valid":
                        geometry_records[record["source_row"]] = {"kind": "line", "artist": line, "gid": gid, "vertex_index": vertex_index}
            else:
                present = [(index, record) for index, record in enumerate(point_records) if record is not None and record["status"] == "valid"]
                gid = f"glyph__{slug}__points"
                scatter = ax.scatter([xs[index] for index, _ in present], [ys[index] for index, _ in present], s=float(style.get("marker_size", 36)), color=color, label=series)
                scatter.set_gid(gid)
                artist_series[gid] = slug
                for offset_index, (_, record) in enumerate(present):
                    geometry_records[record["source_row"]] = {"kind": "scatter", "artist": scatter, "gid": gid, "offset_index": offset_index}
            for index, record in enumerate(point_records):
                if record is None or record["status"] != "valid" or record["error"] is None:
                    continue
                low = record["error"]["lower_transformed"]
                high = record["error"]["upper_transformed"]
                if low is not None and high is not None:
                    error_artists = ax.errorbar([xs[index]], [ys[index]], yerr=np.array([[low], [high]]), fmt="none", ecolor=style.get("error_color", "#222222"), elinewidth=float(style.get("error_width", 0.9)), capsize=float(style.get("error_capsize", 3)), capthick=float(style.get("error_width", 0.9)), zorder=4)
                    for part_index, artist in enumerate(list(error_artists[1]) + list(error_artists[2])):
                        gid_error = f"glyph__{slug}__error_r{record['source_row']}_{part_index}"
                        artist.set_gid(gid_error)
                        artist_series[gid_error] = slug
    for index, annotation in enumerate(prepared["significance"], start=1):
        if x_type == "category":
            try:
                x1 = category_index[annotation["x1"]]
                x2 = category_index[annotation["x2"]]
            except KeyError as exc:
                raise PipelineError("significance_invalid", "显著性 x1/x2 必须来自已观察类别") from exc
        else:
            x1 = _apply_transform(_number(annotation["x1"], set(), "显著性 x1"), prepared["x_transform"])
            x2 = _apply_transform(_number(annotation["x2"], set(), "显著性 x2"), prepared["x_transform"])
        left, right = sorted((x1, x2))
        spanning_records = []
        for record in positive_records:
            record_x = category_index[record["x_source"]] if x_type == "category" else record["x_transformed"]
            if left <= record_x <= right:
                spanning_records.append(record)
        y_limits_before = ax.get_ylim()
        axis_span = y_limits_before[1] - y_limits_before[0]
        data_top = max((record["y_transformed"] + (record["error"]["upper_transformed"] or 0) if record["error"] is not None else record["y_transformed"] for record in spanning_records), default=y_limits_before[1])
        requested_y = annotation["y"]
        minimum_y = data_top + axis_span * 0.05
        y = max(requested_y, minimum_y) if annotation.get("auto_position", True) else requested_y
        annotation["requested_y"] = requested_y
        annotation["rendered_y"] = y
        annotation["layout_adjusted"] = y != requested_y
        if y != requested_y:
            prepared["changes"].append({"type": "significance_layout", "annotation_index": index, "requested_y": requested_y, "rendered_y": y, "reason": "避免改值后与数据或误差线重叠；统计文字和来源未改"})
        tick = axis_span * 0.012
        headroom = axis_span * 0.055
        if y + tick + headroom > y_limits_before[1]:
            ax.set_ylim(top=y + tick + headroom)
        line = ax.plot([x1, x1, x2, x2], [y - tick, y, y, y - tick], color=style.get("annotation_color", "#222222"), linewidth=0.9, clip_on=False)[0]
        gid = f"annotation__{index:03d}_bracket"
        line.set_gid(gid)
        ax.text((x1 + x2) / 2, y, annotation["text"], ha="center", va="bottom", fontsize=float(style.get("annotation_font_size", 9)), gid=f"annotation__{index:03d}_text")
    if style.get("legend", True):
        legend = ax.legend(title=style.get("legend_title", prepared["series_column"]), frameon=bool(style.get("legend_frame", False)))
        if legend:
            legend.set_gid("layer_legend")
    try:
        fig.tight_layout()
    except (ValueError, RuntimeError) as exc:
        raise PipelineError("layout_failed", f"图形布局失败：{exc}") from exc
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    figure_height = float(fig.bbox.height)
    abs_tol = float(job.get("validation", {}).get("absolute_tolerance", 1e-6))
    rel_tol = float(job.get("validation", {}).get("relative_tolerance", 1e-7))
    inverse_errors = []
    row_map = []
    for record in records:
        exported = {key: copy.deepcopy(value) for key, value in record.items() if key not in {"error"}}
        exported["error"] = copy.deepcopy(record["error"])
        geometry = geometry_records.get(record["source_row"])
        if record["status"] != "valid":
            exported["glyph_id"] = None
            exported["geometry"] = None
            row_map.append(exported)
            continue
        if geometry is None:
            raise PipelineError("glyph_missing", f"第 {record['source_row']} 行有效数据没有图元")
        artist = geometry["artist"]
        if geometry["kind"] == "bar":
            bbox = artist.get_window_extent(renderer)
            x_display = (bbox.x0 + bbox.x1) / 2
            value_at_top = record["y_transformed"] >= geometry["baseline"]
            y_display = bbox.y1 if value_at_top else bbox.y0
            bbox_map = {"display_origin_bottom_left": [float(bbox.x0), float(bbox.y0), float(bbox.x1), float(bbox.y1)], "image_origin_top_left": [float(bbox.x0), float(figure_height - bbox.y1), float(bbox.x1), float(figure_height - bbox.y0)]}
        elif geometry["kind"] == "line":
            transformed_path = artist.get_path().transformed(artist.get_transform())
            point = transformed_path.vertices[geometry["vertex_index"]]
            x_display, y_display = float(point[0]), float(point[1])
            bbox_map = None
        else:
            offsets = artist.get_offsets()
            point = artist.get_offset_transform().transform(offsets[geometry["offset_index"]])
            x_display, y_display = float(point[0]), float(point[1])
            bbox_map = None
        inverse_x, inverse_y = ax.transData.inverted().transform((x_display, y_display))
        inverse_y_source = (float(inverse_y) - prepared["y_transform"]["offset"]) / prepared["y_transform"]["multiplier"]
        if x_type == "numeric":
            inverse_x_source: Any = (float(inverse_x) - prepared["x_transform"]["offset"]) / prepared["x_transform"]["multiplier"]
            x_error = abs(inverse_x_source - record["x_source"])
            x_tolerance = abs_tol + rel_tol * abs(record["x_source"])
            inverse_errors.append(x_error)
            if x_error > x_tolerance or not math.isfinite(inverse_x_source):
                raise PipelineError("inverse_value_failed", f"第 {record['source_row']} 行 x 图元反算误差 {x_error} 超出容差 {x_tolerance}")
        else:
            x_error = None
            x_tolerance = None
            nearest = int(np.rint(inverse_x))
            inverse_x_source = category_order[nearest] if 0 <= nearest < len(category_order) else None
            if inverse_x_source != record["x_source"]:
                raise PipelineError("inverse_category_failed", f"第 {record['source_row']} 行类别反算不一致")
        y_error = abs(inverse_y_source - record["y_source"])
        inverse_errors.append(y_error)
        tolerance = abs_tol + rel_tol * abs(record["y_source"])
        if y_error > tolerance or not math.isfinite(inverse_y_source):
            raise PipelineError("inverse_value_failed", f"第 {record['source_row']} 行图元反算误差 {y_error} 超出容差 {tolerance}")
        exported["glyph_id"] = geometry["gid"]
        if geometry["kind"] in {"line", "scatter"}:
            exported["glyph_locator"] = {"vertex_index": geometry.get("vertex_index"), "offset_index": geometry.get("offset_index")}
        exported["geometry"] = {
            "bbox": bbox_map,
            "value_endpoint": _display_pair(x_display, y_display, figure_height),
            "inverse_data": {"x": float(inverse_x), "y": float(inverse_y)},
            "inverse_source": {"x": inverse_x_source, "y": inverse_y_source},
            "inverse_absolute_error": {"x": x_error, "y": y_error},
            "inverse_tolerance": {"x": x_tolerance, "y": tolerance},
        }
        row_map.append(exported)
    y_limits = ax.get_ylim()
    x_limits = ax.get_xlim()
    x_mid = sum(x_limits) / 2
    y_mid = sum(y_limits) / 2
    tick_inverse_errors = []
    x_ticks = []
    for tick, label in zip(ax.get_xticks(), ax.get_xticklabels()):
        display_x, display_y = ax.transData.transform((tick, y_mid))
        inverse = ax.transData.inverted().transform((display_x, display_y))
        tick_inverse_errors.append(abs(float(inverse[0]) - float(tick)))
        item = {"data": float(tick), "label": label.get_text(), **_display_pair(float(display_x), float(display_y), figure_height), "inverse_data": float(inverse[0])}
        if x_type == "category":
            nearest = int(np.rint(tick))
            item["category"] = category_order[nearest] if 0 <= nearest < len(category_order) else None
        elif x_scale == "linear" or x_scale == "log":
            item["source_value"] = (float(tick) - prepared["x_transform"]["offset"]) / prepared["x_transform"]["multiplier"]
        x_ticks.append(item)
    y_ticks = []
    for tick, label in zip(ax.get_yticks(), ax.get_yticklabels()):
        display_x, display_y = ax.transData.transform((x_mid, tick))
        inverse = ax.transData.inverted().transform((display_x, display_y))
        tick_inverse_errors.append(abs(float(inverse[1]) - float(tick)))
        y_ticks.append({"data": float(tick), "source_value": (float(tick) - prepared["y_transform"]["offset"]) / prepared["y_transform"]["multiplier"], "label": label.get_text(), **_display_pair(float(display_x), float(display_y), figure_height), "inverse_data": float(inverse[1])})
    if any(error > abs_tol for error in tick_inverse_errors):
        raise PipelineError("inverse_tick_failed", "轴刻度正反算误差超出容差")
    output.mkdir(parents=True, exist_ok=True)
    svg_path = output / f"{basename}.svg"
    png_path = output / f"{basename}.png"
    pdf_path = output / f"{basename}.pdf"
    fig.savefig(svg_path, format="svg", metadata={"Title": str(style.get("title", basename)), "Creator": f"source_value_chart {__version__}"})
    fig.savefig(png_path, format="png", dpi=dpi, metadata={"Software": f"source_value_chart {__version__}"})
    fig.savefig(pdf_path, format="pdf", metadata={"Title": str(style.get("title", basename)), "Creator": f"source_value_chart {__version__}"})
    plt.close(fig)
    _layer_svg(svg_path, {gid: slug for gid, slug in artist_series.items() if slug != "__annotations__"})
    numeric_payload = {
        "encoding": {key: prepared[key] for key in ("kind", "x_column", "y_column", "series_column", "x_type", "category_order", "series_order")},
        "transforms": {"x": prepared["x_transform"], "y": prepared["y_transform"]},
        "error_semantics": prepared["error_semantics"],
        "rows": [{"source_row": record["source_row"], "series": record["series"], "x_source": record["x_source"], "y_source": record["y_source"], "x_transformed": record["x_transformed"], "y_transformed": record["y_transformed"], "status": record["status"], "error": record["error"]} for record in records],
        "significance": [{"x1": item["x1"], "x2": item["x2"], "y": item["y"], "text": item["text"]} for item in prepared["significance"]],
    }
    manifest = {
        "schema_version": "1.0",
        "generator": {"name": "source_value_chart", "version": __version__},
        "source": {"path": table.relative_path, "sha256": table.sha256, "bytes": table.path.stat().st_size, "rows": table.rows, "columns": table.columns, "table_kind": table.kind, "snapshot": str(snapshot), "original_unmodified": sha256_file(table.path) == table.sha256},
        "encoding": numeric_payload["encoding"],
        "transforms": numeric_payload["transforms"],
        "series": [{"name": series, "slug": slugs[series], "color": colors[series], "legend_label": series} for series in series_order],
        "error_semantics": prepared["error_semantics"],
        "significance": prepared["significance"],
        "row_map": row_map,
        "axis_map": {
            "coordinate_origins": {"display": "Matplotlib display pixels, bottom-left", "image": "uncropped output pixels, top-left", "svg": "same viewBox coordinates as display with y downward"},
            "figure_display_size": [float(fig.bbox.width), float(figure_height)],
            "x": {"scale": x_scale, "type": x_type, "transform": prepared["x_transform"], "limits": list(x_limits), "ticks": x_ticks},
            "y": {"scale": y_scale, "type": "numeric", "transform": prepared["y_transform"], "limits": list(y_limits), "ticks": y_ticks},
        },
        "numeric_fingerprint": canonical_hash(numeric_payload),
        "style_fingerprint": canonical_hash(style),
        "exports": {"svg": svg_path.name, "png": png_path.name, "pdf": pdf_path.name},
        "statistics_policy": "No statistical test, error statistic, or significance value is computed by this package.",
    }
    export_checks = _export_checks(svg_path, png_path, pdf_path, work)
    validation = {
        "status": "passed",
        "inverse_values": {"status": "passed", "checked_coordinates": len(inverse_errors), "max_absolute_error": max(inverse_errors, default=0.0), "absolute_tolerance": abs_tol, "relative_tolerance": rel_tol},
        "inverse_ticks": {"status": "passed", "checked_coordinates": len(tick_inverse_errors), "max_absolute_error": max(tick_inverse_errors, default=0.0)},
        "missing_values": {"status": "passed", "count": sum(record["status"] != "valid" for record in records), "policy": "retained as missing; no zero imputation"},
        "category_order": {"status": "passed", "order": category_order},
        "series_order": {"status": "passed", "order": series_order},
        "legend_colors": {"status": "passed", "mapping": colors, "note": "legend labels and data artists use the same series-color mapping"},
        "error_semantics": {"status": "passed" if prepared["error_semantics"] else "not_applicable", "value": prepared["error_semantics"]},
        "significance_sources": {"status": "passed" if prepared["significance"] else "not_applicable", "count": len(prepared["significance"]), "automatic_tests": 0},
        "source_integrity": {"status": "passed", "original_sha256": table.sha256, "snapshot_sha256": sha256_file(snapshot)},
        "exports": export_checks,
    }
    write_json(output / f"{basename}_manifest.json", manifest)
    write_json(output / "validation_report.json", validation)
    return manifest, validation, prepared["changes"]
