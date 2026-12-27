# MolAvailChecker

程序先核对分子，再查询 ChemicalBook。结果只写 JSON 和经过复核的网页原始元素 PNG，无 HTML、录像和本地采购数据库。

## 安装与运行

推荐 Python 3.12 和较新的操作系统。Bash 示例

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m playwright install chromium
python src/batch_smiles_availability_lookup.py --cid 2244 --output-root outputs/aspirin
python src/batch_smiles_availability_lookup.py --name aspirin --cas 50-78-2 --runner agent --vision --output-root outputs/model
python src/batch_smiles_availability_lookup.py --input-csv example/input/mw-filter-example.csv --limit 1 --output-root outputs/batch
```

旧系统可通过 PLAYWRIGHT_NODEJS_PATH 和 MOLAVAIL_CHROMIUM 指定兼容的 Node 和 Chromium。

## 输入和后端

- 单分子可以组合多个选项，批量 CSV 每行一个分子。支持 cid、smiles、inchi、inchikey、name、cas、chembl、chebi、drugbank、kegg、hmdb、unii、wikidata。表头不区分大小写。--column 指定自定义 SMILES 列。其他列忽略。每个非空标识须各自唯一且一致。输入会发送到 PubChem，检索词会发送给 ChemicalBook。
- --runner fast 直接使用 Playwright。--runner agent 使用 browser-use 1.0.12 的 Tools 注册工具并由程序依序调用。两个模式都用 Playwright 管理浏览器，不启动可自行导航和截图的 Agent。旧脚本名称保留，参数统一为主程序的 --help 清单，旧并发和重试选项已取消。
- --vision 只将通过检查的截图提交给外部模型，可能产生费用。默认 deepseek-flash 使用 DEEPSEEK_API_KEY，也可用 --provider siliconflow 配合 SILICONFLOW_API_KEY，或 --provider google 配合 GEMINI_API_KEY。--model 指定视觉模型。令牌从环境变量读取。未开启 --vision 时不会发送图片。
- --max-terms 1 至 3，默认 3。优先检索反向映射一致的 CAS、IUPAC 名和常用名。仅明确的结果页未匹配时才换词。--no-directories 只查结果卡，默认最多再打开国内和国外两个同一 CB 编号的供应商目录。截图失败不重新搜索。

## 限速与恢复

同一用户共享 ~/.molavailchecker/queue.json 和文件锁。串行执行，按搜索和目录导航计数，不按静态资源计数。默认间隔 60 秒，滚动每小时 60 次、每天 300 次。--interval、--hourly、--daily 分别要求至少 30 秒、至多 60 次、至多 300 次。请遵守站点更严格的配额。不同机器和账户之间不共享限额。

拦截、登录、异常遮罩和人机验证会暂停。429、503 遵守 Retry-After。无头运行时保存进度并退出。--manual 需要图形环境，人工在同一窗口处理后按回车。检查通过且冷却结束后允许一次继续，若再次受限即停机。浏览器关闭后不保存登录状态。无人值守长期运行应使用站点授权的数据服务。

新任务使用空目录。仅在访问恢复后，用相同命令加 --resume 继续受限及待办行。不要定时重试受限任务。退出码 0 表示完成，1 表示有异常行，2 表示暂停或参数错误。

## 结果

- batch_summary.json 保存各行状态。row_0001/result.json 保存输入、实际检索词、匹配依据、数量、目录、供应商和图片相对路径。图片包括 search_page.png 和可选的 suppliers_1.png、suppliers_2.png。
- matched 表示卡片匹配。match 为 cas_to_cid 时仅核验 CAS 反查同一 CID，无法证明商品的立体结构。structure_verified 为真表示核对完整 InChIKey 或异构 SMILES。SMILES 核验保留手性、同位素、组分和电荷。名称只用于检索。
- suppliers 仅接受同行有明确标识的商家。无法解析的价格留空。listed 表示目录记录，priced 表示标价，均不保证库存。若只有供应商数量和链接，或表格没有支持的字段，可能没有商家明细。不自动翻页。模型结果仅放在 vision.unverified_transcription 中，不覆盖身份或报价。
- no_verified_match 表示无唯一可验证匹配。unknown 表示未知页面或导航失败。identity_error 表示解析或上游请求失败。blocked、rate_limited 会暂停，后续行 pending。不能据此断言分子不可采购。
- 截图前后检查页面、身份、DOM 变化和遮挡，通过才保存原始元素 PNG。异常时允许缺图，保留已提取字段。动态网页无法保证零漏检。

参考 [PubChem](https://pubchem.ncbi.nlm.nih.gov/docs/pug-rest)、[DeepSeek 视觉输入](https://api-docs.deepseek.com/guides/vision/)、[Retry-After](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Retry-After)。

## ChemicalBook 暂停期间的独立目录查询

```bash
python src/batch_smiles_availability_lookup.py --runner catalog --input-csv example/input/mw-filter-example.csv --output-root outputs/directory
```

该模式只查 PubChem Chemical Vendors，不会启动浏览器、调用视觉模型或改变 ChemicalBook 暂停状态。每行 JSON 的 leads 保留来源 CID、SID、货号和产品链接。目录映射可能包含其他立体异构体或过期页面，未核验商品本身，价格和库存留空。供应商名称数按字符串去重。

在原始 CID 缺少 CAS 且分子含正负电荷时，通过完整 InChIKey 查找其他质子化写法。要求完整 InChI 一致，且 RDKit 电荷归一后的异构结构、组分数和总电荷相同。保留原 CID，以 equivalent_cids 标记关联记录。只使用能通过 PubChem CAS 标识符接口唯一反查的 CAS。cas_to_equivalent_cid 表示从对应的另一种写法获取 CAS，不能当作商品页直接提供的结构。页面停止时 reason 区分 HTTP 状态、验证或登录文字、嵌入内容、弹窗等。没有保存任何验证页面。
