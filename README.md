# MolAvailChecker

[中文使用说明、限速与结果字段](README.zh-CN.md)

Resolve molecules through PubChem and RDKit, then inspect ChemicalBook product cards and supplier directories. Output consists of JSON records and verified original PNG crops.

Use Python 3.12 in a virtual environment.

```bash
python -m pip install -r requirements.txt
python -m playwright install chromium
python src/batch_smiles_availability_lookup.py --cid 2244 --output-root outputs/aspirin
python src/batch_smiles_availability_lookup.py --input-csv example/input/mw-filter-example.csv --runner agent --limit 1 --output-root outputs/sample
```

Use `--runner catalog` for independent PubChem directory leads without a browser. These leads are unverified and include the source CID.

The fast runner uses Playwright directly. The agent runner registers bounded browser-use Tools and invokes them in a fixed order. Both share a serial queue with a 60-second navigation interval, rolling hourly and daily limits and a per-user pause file. Verification pauses the queue. Use --manual for attended handoff or --resume after clearance. Never schedule retries of blocked jobs.

Opt in with --vision to send approved crops to deepseek-flash using DEEPSEEK_API_KEY. Transcription cannot establish identity or overwrite observed supplier data. A CAS-only match is marked separately from a structural match. A directory count does not establish stock. See --help for flags. Legacy script names use the same CLI and output format.
