# ChemicalBook 分子可购买性批量查询

本项目用于批量判断一批 SMILES 分子在 ChemicalBook 上是否存在精确匹配的可购买供应商。

流程是：读取 CSV 的 `smiles` 列，用 PubChem 将 SMILES 解析为 CAS 或 IUPAC Name，再用该查询词检索 ChemicalBook，保存检索页截图、HTML 和结构化 JSON 结果。

英文文档：[README.md](README.md)

## 推荐目录结构

```text
chemicalbook-availability/
|-- src/
|   |-- batch_smiles_availability_lookup.py      # 主批处理脚本
|   |-- chemicalbook_screenshot_qwen_test.py     # fast 模式后端，Playwright 固定检索
|   |-- chemicalbook_browser_use_agent.py        # browser-use + Qwen agent 后端
|   |-- chemicalbook_browser_use_agent_google.py # browser-use + Gemini 后端
|   `-- draw_molecule_grid.py                    # 分子结构网格绘图
|-- example/
|   |-- input/
|   |   `-- mw-filter-example.csv                # 5 个分子的示例输入
|   |-- output/                                  # quickstart 生成的示例输出
|   `-- run-prompt.txt                          # 可直接运行的示例命令
|-- README.md
|-- README.zh-CN.md
`-- requirements.txt
```

建议 GitHub 只上传源码、README、requirements 和小型示例输入。运行产生的 `row_*/result.json`、截图、HTML 和大目录建议放在 `.gitignore` 中。

## 脚本说明

- `src/batch_smiles_availability_lookup.py`：主批处理入口。读取 CSV 的 `smiles` 列，按行调用指定后端，写出 `row_*/result.json`、截图、HTML 和 `batch_summary.json`，并支持对 `blocked=true` 行按轮次自动重跑。
- `src/chemicalbook_screenshot_qwen_test.py`：fast 模式后端。用 PubChem 将 SMILES 解析为 CAS 或 IUPAC Name，用 Playwright 固定流程检索 ChemicalBook，截图并解析页面，判断精确匹配和供应商数量，也可选择调用 Qwen 视觉模型辅助看图。
- `src/chemicalbook_browser_use_agent.py`：SiliconFlow/Qwen 的 browser-use agent 后端。保留由视觉模型控制浏览器的旧方案，用于需要 agent 自动操作页面并返回结构化 JSON 的场景。
- `src/chemicalbook_browser_use_agent_google.py`：Google/Gemini 的 browser-use agent 后端。功能与 Qwen agent 后端一致，但使用 Gemini 相关 API key 和模型配置。
- `src/draw_molecule_grid.py`：分子绘图工具。读取分子 CSV，用 RDKit 绘制带方框的分子结构网格图，支持 CID 标注和 `--scaler x*y` 控制每张图的排列规模。

## 输入文件

输入 CSV 至少需要 `smiles` 列。`cid` 不是必须字段，但推荐保留，方便后续整理和绘图。

```csv
cid,smiles
6926425,C1=CC(=CC=C1C[C@@H](C(=O)[O-])[NH3+])F
6926427,C1=CC(=CC(=C1)F)C[C@@H](C(=O)[O-])[NH3+]
```

## 安装环境

推荐使用 conda 安装 RDKit，再用 pip 安装其它依赖。

```powershell
conda create -n chembook python=3.11 -y
conda activate chembook
conda install -c conda-forge rdkit pillow -y
pip install -r requirements.txt
python -m playwright install chromium
```

如果使用 Qwen 或 Gemini agent，需要在环境变量里设置 API key。不要把 key 写入代码或提交到 GitHub。

SiliconFlow/Qwen 示例：

```powershell
$env:SILICONFLOW_API_KEY="your_api_key"
$env:SILICONFLOW_MODEL="Qwen/Qwen3-VL-30B-A3B-Instruct"
```

## Quickstart

推荐优先使用 fast 模式。该模式由 Playwright 固定执行打开网页、关闭弹窗、输入查询词、点击搜索、截图和解析页面，不让模型控制浏览器。

```powershell
python .\src\batch_smiles_availability_lookup.py `
  --input-csv .\example\input\mw-filter-example.csv `
  --column smiles `
  --output-root .\example\output `
  --runner fast `
  --headless `
  --workers 1
```

输出结构：

```text
example/output/
|-- row_0001/
|   |-- result.json
|   |-- search_page.png
|   `-- search_page.html
|-- row_0002/
|   `-- ...
`-- batch_summary.json
```

## 结果字段

每个 `result.json` 会包含：

```json
{
  "input_smiles": "",
  "pubchem_cid": 0,
  "pubchem_iupac_name": "",
  "pubchem_cas": "",
  "search_query": "",
  "search_query_type": "cas",
  "exact_match_en": false,
  "matched_name_en": "",
  "matched_cas": "",
  "domestic_suppliers_en": null,
  "foreign_suppliers_en": null,
  "blocked": false,
  "failure_reason": ""
}
```

结果解释：

```text
blocked=true
  页面被人机验证、访问限制或服务异常挡住。这个结果应视为未知。

blocked=false 且 exact_match_en=true
  找到精确匹配，可使用国内/国外供应商数量。

blocked=false 且 exact_match_en=false
  按当前 PubChem 查询信息没有找到精确匹配。
```

## 精确匹配逻辑

对每个 SMILES：

1. 用 PubChem 查询分子。
2. 优先提取 PubChem CAS，包括 synonyms 和 PUG-View。
3. 如果没有 CAS，则使用 PubChem IUPAC Name。
4. 用 CAS 或 IUPAC Name 检索 ChemicalBook。
5. CAS 查询时，ChemicalBook 页面 CAS 必须与查询 CAS 完全一致。
6. IUPAC 查询时，页面英文名称或标题必须与查询 IUPAC Name 完全一致。
7. 精确匹配后提取国内供应商和国外供应商数量。

脚本不会绕过验证码、登录墙或网站访问限制。

## fast 模式

正式批量查询建议使用：

```powershell
python .\src\batch_smiles_availability_lookup.py `
  --input-csv .\mw_filter_candidate.csv `
  --column smiles `
  --output-root .\mw_avai `
  --runner fast `
  --headless `
  --workers 1
```

如果需要让 Qwen 只看一次截图辅助判断，可以加：

```powershell
python .\src\batch_smiles_availability_lookup.py `
  --input-csv .\mw_filter_candidate.csv `
  --column smiles `
  --output-root .\mw_avai `
  --runner fast `
  --fast-use-vision `
  --headless `
  --workers 1
```

## agent 模式

agent 模式使用 browser-use 和视觉模型控制浏览器，速度比 fast 模式慢，但可以保留作为备用方案。

Qwen 后端：

```powershell
python .\src\batch_smiles_availability_lookup.py `
  --input-csv .\mw_filter_candidate.csv `
  --column smiles `
  --output-root .\agent_batch `
  --runner agent `
  --provider siliconflow `
  --headless `
  --workers 1
```

Gemini 后端：

```powershell
python .\src\batch_smiles_availability_lookup.py `
  --input-csv .\mw_filter_candidate.csv `
  --column smiles `
  --output-root .\agent_batch_google `
  --runner agent `
  --provider google `
  --headless `
  --workers 1
```

## blocked 自动重跑

`batch_smiles_availability_lookup.py` 主脚本自带 blocked 自动重跑逻辑。每一轮结束后，它会只把 `blocked=true` 的行放入下一轮继续跑，直到没有 blocked，或达到 `--max-blocked-rounds`。

低速稳定运行示例：

```powershell
python .\src\batch_smiles_availability_lookup.py `
  --input-csv .\mw_filter_candidate.csv `
  --column smiles `
  --output-root .\mw_avai `
  --runner fast `
  --headless `
  --workers 1 `
  --blocked-retry-workers 1 `
  --blocked-cooldown-seconds 30
```

## 分子结构绘图

从 CSV 生成带 CID 标注的分子结构网格图：

```powershell
python .\src\draw_molecule_grid.py `
  --input-csv .\mw_filter_candidate.csv `
  --output-dir .\outputs\figures `
  --scaler 5*4 `
  --output-prefix mw_filter_candidate_molecules
```

`--scaler x*y` 控制每张图的列数和行数。例如 `5*4` 表示每张图 5 列、4 行，共 20 个方框。

## 最小完整流程

```powershell
# 1. 批量查询可购买性
python .\src\batch_smiles_availability_lookup.py `
  --input-csv .\example\input\mw-filter-example.csv `
  --column smiles `
  --output-root .\example\output `
  --runner fast `
  --headless `
  --workers 1

# 2. 对筛选后的分子绘图
python .\src\draw_molecule_grid.py `
  --input-csv .\mw_filter_candidate.csv `
  --output-dir .\example\output\figures `
  --scaler 5*4
```

## 实用建议

- 建议 `--workers 1` 或 `--workers 2`，并发过高容易触发 ChemicalBook 人机验证。
- `blocked=true` 代表未知，不代表不可购买。
- 保留 `search_page.png` 和 `search_page.html`，方便人工复核。
- 不要提交 API key、完整截图目录、大体积 HTML 输出到 GitHub。
