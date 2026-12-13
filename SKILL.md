---
name: source-value-chart
description: 从真实表格生成或修改科研数据图表，建立源值—图元—轴坐标双向映射并交付可编辑 SVG、真实 PNG、PDF 及溯源检查。用于柱状图、折线图、散点图的生成、改值重绘和配色修改，尤其需要核对刻度、单位倍率、缺失值、类别顺序、误差线、显著性来源、颜色与图例时。
---

# source_value_chart

## 适用边界

读取案例实际提供的表格和文字材料，只绘制材料中已经给出的统计量。不得代选统计检验、计算或补写显著性，不得把空值当作零，不得擅自排序类别或系列，不得用示意图替代真实数据图。

## 独立运行约定

作品安装到 `/skills/weekly-skill` 后，从任意当前目录运行：

```bash
python /skills/weekly-skill/run.py
```

默认读取 `/input/case.json`、`/input/task.md` 和 `/input` 中实际材料，在 `/app/work` 处理，在 `/app/output` 交付。脚本不依赖开发机路径或其他题目录。正式运行时先读 `environment/resources.yaml`（如存在），选择其中可用的 Python 与渲染工具；不可用时按 `requirements.txt` 安装依赖。

## 执行顺序

1. 读取完整 `case.json` 与 `task.md`，逐项列出材料、编辑范围、禁止改动项和 `output_contract`。保留 `case_id` 及原始 `output_contract` 的全部字段，不按题名猜内容。
2. 检查真实表格的工作表、表头、行列和文件哈希。原始文件只读；在 `/app/work` 保存快照及 `resolved_job.json`。缺材料、缺列、非法数值或来源冲突时写入失败状态，不伪造图形。
3. 从 `case.json` 的 `source_value_chart` 对象取得绘图任务；若案例只给自然语言，则由执行者据真实材料在 `/app/work/chart_job.json` 编写同一结构，再以 `--job /app/work/chart_job.json` 调用。字段定义见 `README.md`。
4. 将数据与样式分开处理。按任务明确的类别顺序、系列顺序和单位变换生成图形；缺失值保留缺失状态。误差线必须注明已有统计量含义，显著性文字必须附来源；两者均不自动推断。
5. 生成带 `layer_canvas`、`layer_axes`、`layer_data`、`layer_annotations`、`layer_legend` 等可编辑分组及稳定图元 ID 的 SVG，同时导出真实 PNG 和 PDF。SVG 文本保持文本，PDF 嵌入 TrueType 字体。
6. 从已渲染图元的显示坐标反算数据坐标，再逆转单位倍率与偏移，与有效源值比较。保存行列、变换、系列、图元、轴刻度及双向坐标映射。改值后重跑同一检查；仅改配色时比较数值指纹，必须不变。
7. 重开并解析 SVG、PNG、PDF；有 `pdftoppm` 时额外渲染 PDF 检查页。核对方向、单位、刻度、图例、误差线、显著性、文本、裁切及导出签名。首版可用后尽早写入输出，不以文件存在替代科学校验。
8. 写入 `result.json`：完整保留 `case_id`、原始 `output_contract`，并记录状态、文件、来源定位、版本、检查、修改、不确定性和人工确认事项。区分 `completed`、`partial`、`failed`；部分完成必须列明缺口。

## 修改与回退

`value_overrides` 仅用于明确授权的数值修改，逐项记录源行、列、原值、新值和理由；不覆盖原始材料。无修改时该数组为空。仅修改 `style.palette` 不得改变数值指纹。回退方法是移除相应覆盖并恢复样式副本，原文件哈希可用于确认原稿未变。

## 输出与复核

主输出为 `chart.svg`、`chart.png`、`chart.pdf`；附 `chart_manifest.json`、`validation_report.json`、`resolved_job.json`、`result.json`。清单包含源文件版本、原始行列、有效值、图元 ID、显示像素与数据坐标正反映射、误差与显著性语义、颜色和图例映射、数值指纹及导出检查。所有路径须实际存在且可打开。

## 最小示例与自测

`README.md` 给出最小输入和完整命令。开发阶段已用合成输入覆盖正常、改值、仅改配色、缺列及显著性来源冲突；合成数据只用于验证，不是正式案例答案。无真实对照时不得报告得分、增益或提速数字。
