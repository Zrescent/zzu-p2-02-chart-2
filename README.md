# source_value_chart 运行说明

本包从 CSV、TSV、JSON records 或 XLSX 真实表格生成分组柱状图、折线图和散点图，交付可编辑 SVG、PNG、PDF、双向数值映射及运行结果。原始材料不修改，不自动进行统计检验。

## 环境与依赖

- Python 3.10+
- `python -m pip install -r /skills/weekly-skill/requirements.txt`
- XLSX 需要 openpyxl；其他表格仅需 NumPy 与 Matplotlib。
- 如系统存在 `pdftoppm`，会自动重渲染 PDF 首页作导出检查；没有时明确记为 skipped，不影响三种主格式生成。

## 最小调用

`/input/case.json`：

```json
{
  "case_id": "minimal-001",
  "output_contract": {"formats": ["svg", "png", "pdf"], "dpi": 160},
  "source_value_chart": {
    "source": {"path": "values.csv"},
    "encoding": {
      "kind": "bar",
      "x_column": "condition",
      "x_type": "category",
      "y_column": "response",
      "series_column": "treatment",
      "category_order": ["control", "treated"],
      "series_order": ["batch B", "batch A"]
    },
    "transforms": {
      "y": {"multiplier": 0.001, "offset": 0, "unit": "mmol/L"}
    },
    "error": {
      "column": "sd",
      "meaning": "表中 sd 列；原文定义为标准差",
      "source": "values.csv!C"
    },
    "style": {
      "title": "Response by condition",
      "y_label": "Response (mmol/L)",
      "palette": {"batch B": "#0072B2", "batch A": "#D55E00"}
    }
  }
}
```

`values.csv` 的表头至少为 `condition,treatment,response,sd`。完整调用：

```bash
python /skills/weekly-skill/run.py
```

若由执行者根据 `task.md` 和实际材料编写任务：

```bash
python /skills/weekly-skill/run.py --job /app/work/chart_job.json
```

预期主文件：`/app/output/chart.svg`、`chart.png`、`chart.pdf`、`chart_manifest.json`、`validation_report.json`、`resolved_job.json`、`result.json`。局部自测可用环境变量 `SOURCE_VALUE_CHART_INPUT`、`SOURCE_VALUE_CHART_WORK`、`SOURCE_VALUE_CHART_OUTPUT` 重定向三个运行目录；正式运行无需设置。

## 任务字段

- `source`：`path` 必填；XLSX 可用 `sheet`，CSV 可用 `delimiter`。路径必须位于输入目录内。
- `encoding`：`kind` 为 `bar`、`line` 或 `scatter`；`x_column`、`y_column` 必填；`series_column` 可省略并用 `series_name` 命名单系列。`x_type` 为 `category` 或 `numeric`，柱状图仅支持类别轴。`category_order`、`series_order` 若给出，必须完整覆盖观察值；未给出时严格保留首次出现顺序。
- `transforms.x/y`：`multiplier`（非零）、`offset` 和可选 `unit`。绘制值为 `source * multiplier + offset`；误差距离只乘 `abs(multiplier)`，不加偏移。
- `error`：`column` 表示对称误差距离；或同时给 `lower_column`、`upper_column` 表示非对称距离。`meaning` 与 `source` 必填。误差值必须非负；脚本不根据原始重复测量计算 SD、SEM 或置信区间。
- `value_overrides`：授权改值数组，每项为 `{"row": 4, "column": "response", "value": 4.0, "reason": "..."}`。行号按 CSV/XLSX 的实际文件行号，JSON 按 records 的一基索引。仅允许修改 x、y 或误差数值列。
- `significance`：数组，每项含 `x1`、`x2`、`y`、`text` 和 `source`。`y` 使用变换后的图轴单位。默认 `auto_position: true`，改值后若横线将碰到数据或误差线则自动上移，并在清单和变更记录中区分请求高度与实际高度；统计文字不变。表单元格来源写 `{"path":"values.csv","row":4,"column":"p_note"}`，文字必须与该单元格完全一致；文本摘录来源写 `{"path":"note.md","locator":"Table 1 note","quote":"p = 0.031"}`，且 `text` 必须包含于原文摘录。来源不符会失败，不生成显著性。
- `style`：数据无关配置，包括 `title`、`x_label`、`y_label`、`figure_size`、`dpi`、`palette`、`legend`、`font_size`、`bar_width`、`grid`、`x_tick_rotation`、`x_scale`、`y_scale`。默认线性轴；对数轴不接受非正数据，柱状图禁用对数轴。
- `output_basename`：可选，默认 `chart`，只允许字母、数字、点和下划线（点不用于路径分隔）。

## 结果解释

`chart_manifest.json` 的 `row_map` 连接源行、源单元格、有效值、变换值、系列和 SVG 图元。有效图元含显示坐标、图像像素坐标及反算源值；缺失记录无图元并标明原因。`axis_map` 保存刻度和采样点双向映射。`numeric_fingerprint` 不含样式，仅改配色时必须相同。`validation_report.json` 汇总反算误差、刻度、顺序、误差与显著性语义、图例颜色及文件重开检查；`result.json` 原样保留案例契约并记录状态、来源、局限和变更。
