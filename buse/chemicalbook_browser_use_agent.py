import argparse
import asyncio
import json
import os
import re
import shutil
from urllib.parse import quote
from pathlib import Path

import pubchempy as pcp
import requests
from browser_use import Agent, ChatOpenAI
from browser_use.browser import BrowserProfile, BrowserSession
from playwright.async_api import async_playwright


DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_MODEL = "Qwen/Qwen3-VL-30B-A3B-Instruct"
SCRIPT_DIR = Path(__file__).resolve().parent
CAS_RE = re.compile(r"\b\d{2,7}-\d{2}-\d\b")
SMILES_TEXT_RE = re.compile(r"^[A-Za-z0-9@+\-\[\]\(\)=#$\\.\\/:%]+$")
RESULT_FIELDS = (
    "input_name",
    "search_query",
    "exact_match_en",
    "domestic_suppliers_en",
    "foreign_suppliers_en",
    "screenshot_path",
    "screenshot_error",
    "evidence_text",
    "blocked",
    "failure_reason",
)
LEGACY_OUTPUTS = (
    "chemicalbook_browser_use_agent_result.csv",
    "chemicalbook_browser_use_agent_result.json",
    "chemicalbook_browser_use_agent_task.txt",
    "chemicalbook_browser_use_agent_conversation",
)


def is_cas(value):
    return bool(CAS_RE.fullmatch(value.strip()))


def parse_cid(value):
    match = re.fullmatch(r"\s*CID\s+(\d+)\s*", value, flags=re.I)
    return match.group(1) if match else ""


def looks_like_smiles(value):
    text = value.strip()
    if not text or " " in text:
        return False
    if not SMILES_TEXT_RE.fullmatch(text):
        return False
    return any(char in text for char in "[]()=@#./\\")


def cas_from_synonyms(synonyms):
    values = []
    for item in synonyms or []:
        text = str(item).strip()
        if CAS_RE.fullmatch(text):
            values.append(text)
    return list(dict.fromkeys(values))


def find_sections(node, heading):
    matches = []
    if isinstance(node, dict):
        if node.get("TOCHeading") == heading:
            matches.append(node)
        for child in node.get("Section", []):
            matches.extend(find_sections(child, heading))
    return matches


def cas_from_pubchem_view(cid):
    try:
        url = f"https://pubchem.ncbi.nlm.nih.gov/rest/pug_view/data/compound/{cid}/JSON"
        data = requests.get(url, timeout=30).json()
    except Exception:
        return []

    values = []
    names_sections = find_sections(data.get("Record", {}), "Names and Identifiers")
    for names_section in names_sections:
        for other_section in find_sections(names_section, "Other Identifiers"):
            for cas_section in find_sections(other_section, "CAS"):
                for info in cas_section.get("Information", []):
                    for item in info.get("Value", {}).get("StringWithMarkup", []):
                        text = str(item.get("String", "")).strip()
                        if CAS_RE.fullmatch(text):
                            values.append(text)
    return list(dict.fromkeys(values))


def compound_record(compound):
    try:
        synonyms = compound.synonyms
    except Exception:
        synonyms = []
    cas_values = cas_from_synonyms(synonyms)
    if not cas_values:
        cas_values = cas_from_pubchem_view(compound.cid)
    return {
        "cid": compound.cid,
        "iupac_name": compound.iupac_name or "",
        "canonical_smiles": getattr(compound, "connectivity_smiles", "") or "",
        "isomeric_smiles": getattr(compound, "smiles", "") or "",
        "inchikey": compound.inchikey or "",
        "cas_values": cas_values,
    }


def pubchem_text_search_cids(term, limit):
    url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    params = {
        "db": "pccompound",
        "term": term,
        "retmode": "json",
        "retmax": str(limit),
    }
    data = requests.get(url, params=params, timeout=30).json()
    return data.get("esearchresult", {}).get("idlist", [])


def pubchem_query_variants(value):
    text = value.strip()
    variants = [text]
    variants.append(re.sub(r";\s*hydron\s*;\s*chloride\b", " hydrochloride", text, flags=re.I))
    variants.append(re.sub(r";\s*hydrochloride\b", " hydrochloride", text, flags=re.I))
    variants.append(text.replace(";", " "))
    return list(dict.fromkeys(item.strip() for item in variants if item.strip()))


def pubchem_exact_search_terms(value):
    fields = ("UPAC", "CSYN", "SYNO", "DCSY", "DSYN")
    terms = []
    for variant in pubchem_query_variants(value):
        escaped = variant.replace('"', r"\"")
        for field in fields:
            terms.append(f'"{escaped}"[{field}]')
    return terms


def compound_records_from_cids(cids, limit):
    records = []
    for cid in cids[:limit]:
        try:
            compounds = pcp.get_compounds(str(cid), "cid")
        except Exception:
            continue
        for compound in compounds:
            records.append(compound_record(compound))
            if len(records) >= limit:
                return records
    return records


def records_from_pubchem_namespace(value, namespace, limit):
    try:
        compounds = pcp.get_compounds(value, namespace)
    except Exception as exc:
        return [], str(exc)
    return [compound_record(compound) for compound in compounds[:limit]], ""


def resolve_pubchem_by_text_search(input_value, limit):
    for term in pubchem_exact_search_terms(input_value):
        cids = pubchem_text_search_cids(term, limit)
        if not cids:
            continue
        records = compound_records_from_cids(cids, limit)
        if records:
            return records, ""
    return [], "PubChem text search did not return CID records."


def resolve_pubchem(input_value, limit, input_type="auto"):
    mode = (input_type or "auto").strip().lower()
    if mode == "auto":
        if is_cas(input_value):
            mode = "cas"
        elif parse_cid(input_value):
            mode = "cid"
        elif looks_like_smiles(input_value):
            mode = "smiles"
        else:
            mode = "name"

    if mode == "cas":
        records, error = records_from_pubchem_namespace(input_value, "name", limit)
        if records:
            return records, ""
        return resolve_pubchem_by_text_search(input_value, limit) if not error else ([], error)

    if mode == "cid":
        cid = parse_cid(input_value) or input_value.strip()
        return records_from_pubchem_namespace(cid, "cid", limit)

    if mode == "smiles":
        records, error = records_from_pubchem_namespace(input_value, "smiles", limit)
        if records:
            return records, ""
        return [], error or "PubChem SMILES lookup did not return records."

    records, direct_error = records_from_pubchem_namespace(input_value, "name", limit)
    if records:
        return records, ""

    fallback_records, fallback_error = resolve_pubchem_by_text_search(input_value, limit)
    if fallback_records:
        return fallback_records, ""
    return [], direct_error or fallback_error


def search_query_from_pubchem(pubchem_rows):
    for row in pubchem_rows:
        if row["cas_values"]:
            return row["cas_values"][0], "cas"
    for row in pubchem_rows:
        if row["iupac_name"]:
            return row["iupac_name"], "iupac"
    return "", ""


def build_task(input_value, pubchem_rows, search_query, search_query_type):
    pubchem_json = json.dumps(pubchem_rows, ensure_ascii=False, indent=2)
    return f"""
You are controlling a browser for one ChemicalBook search only.

Target input:
{input_value}

PubChem resolved records:
{pubchem_json}

Search query:
{search_query}

Search query type:
{search_query_type}

Allowed actions, in this exact order:
1. Open https://www.chemicalbook.com/ProductIndex.aspx
2. Close the notice popup. If "我已阅读" is visible, click it.
3. Type exactly "{search_query}" into the search box.
4. Click the search button once.
5. Read the loaded search result page using vision and visible text.
6. Return the final JSON immediately and stop.

Forbidden actions:
- Do not click product results, supplier links, order links, quote links, company links, document links, or download links.
- Do not scroll, paginate, open new tabs, go back, retry, or search any other query.
- Do not search the raw target input unless it is exactly "{search_query}".
- Do not take screenshots. Python will capture the search page after you return.

Decision rules:
- If search query type is "cas", exact_match_en is true when the search result page shows a product/result row whose CAS is exactly "{search_query}".
- For CAS searches, exact CAS equality is sufficient. Do not reject it because names, SMILES notation, salt/zwitterion notation, aromatic notation, or stereochemical wording look different.
- If search query type is "iupac", exact_match_en is true only when the visible English product name/title exactly matches "{search_query}".
- If exact_match_en is true, extract domestic_suppliers_en and foreign_suppliers_en from the visible supplier counts on the matched row/page.
- If exact_match_en is false, domestic_suppliers_en and foreign_suppliers_en must be null.
- If the page is blocked, captcha-protected, unavailable, or unreadable, set blocked=true and explain failure_reason.

Return only one valid JSON object with exactly these keys:
{{
  "input_name": "{input_value}",
  "search_query": "{search_query}",
  "exact_match_en": false,
  "domestic_suppliers_en": null,
  "foreign_suppliers_en": null,
  "evidence_text": "",
  "blocked": false,
  "failure_reason": ""
}}

Strict JSON rules:
- Return a JSON object only. Do not wrap it in markdown.
- Use true, false, and null exactly as JSON literals.
- Do not include comments, trailing commas, or extra keys.
"""
    return f"""
You are controlling a visible browser. Complete this ChemicalBook result-page lookup.

Target input:
{input_value}

PubChem resolved records:
{pubchem_json}

Search query to use on ChemicalBook:
{search_query}

Search query type:
{search_query_type}

Required workflow:
1. Open https://www.chemicalbook.com/ProductIndex.aspx
2. If a popup/overlay appears, close it before doing anything else. For the Chinese notice popup, click the small top-right X of the popup first.
3. Never click popup buttons or links containing .docx, .xlsx, "倡议书", "附件", "下载", or downloadable document titles.
4. If the small top-right X does not work, click the "我已阅读" button. Do not download files from the popup.
5. Search ChemicalBook using exactly this search query: {search_query}
6. Do not search the raw target input unless it is exactly the same as the search query above.
7. After the search results page loads, do not click supplier links and do not navigate to supplier pages.
8. Determine exact_match_en using the search query type, not by comparing the raw input SMILES string:
   - If search query type is "cas", exact_match_en is true when a ChemicalBook product/result row shows the exact CAS "{search_query}". CAS exact equality is the decisive identity check.
   - If search query type is "cas" and the CAS is exact, do not reject the result because English names, Chinese names, SMILES notation, salts, zwitterion notation, aromatic notation, or stereochemical text look different.
   - If search query type is "iupac", exact_match_en is true only when the visible English product name/title is an exact name match for the PubChem molecule or the result clearly says it is the same compound.
   - Do not accept analogs, positional isomers, enantiomers with the wrong stereochemistry, dimers, different salts, hydrates, complexes, or similar names when there is no exact CAS match.
9. If the page is a broad supplier/product list:
   - For CAS searches, accept only the row whose CAS equals "{search_query}" and extract supplier counts from that row.
   - For IUPAC searches, accept only the row whose English name/title exactly matches the PubChem molecule.
   - If no accepted row exists, set exact_match_en=false and immediately finish with the final JSON. Do not click the result, do not inspect suppliers, and do not use unrelated broad list counts as supplier counts.
10. If exact_match_en=false, domestic_suppliers_en and foreign_suppliers_en must be null.
11. Extract supplier counts only after exact_match_en=true on a specific matched ChemicalBook product page:
   - domestic_suppliers_en from text like "国内供应商(102)".
   - foreign_suppliers_en from text like "国外供应商(106)".
12. CRITICAL STOP RULE: once exact_match_en=false is known, immediately call done with the final JSON. Once exact_match_en=true plus domestic_suppliers_en and foreign_suppliers_en are known, immediately call done with the final JSON. Do not perform any further browser action.
13. Treat "国内供应商(...)" and "国外供应商(...)" as text labels only. They are not buttons for this task. Never click them.
14. Do not open ShowSupplier, supplier, quote, company, product, or vendor pages.
15. Do not take screenshots, do not download files, do not scroll for more data, and do not re-check after the result is decided.
16. If the page is blocked, captcha-protected, or service unavailable, set blocked=true and explain in failure_reason.

Return only one valid JSON object with exactly these keys:
{{
  "input_name": "{input_value}",
  "search_query": "{search_query}",
  "exact_match_en": false,
  "domestic_suppliers_en": null,
  "foreign_suppliers_en": null,
  "evidence_text": "",
  "blocked": false,
  "failure_reason": ""
}}

Strict JSON rules:
- Return a JSON object only. Do not wrap it in markdown.
- Use true, false, and null exactly as JSON literals.
- Do not include comments, trailing commas, or extra keys.
"""


def extract_json(value):
    if not value:
        return {}

    text = str(value).strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S | re.I)
    if fenced:
        text = fenced.group(1)

    start = text.find("{")
    if start < 0:
        return {"raw_result": value}

    depth = 0
    in_string = False
    escape = False
    end = -1
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = index + 1
                break

    if end < 0:
        return {"raw_result": value}

    candidate = text[start:end]
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return {"raw_result": value}


def resolve_output_path(value):
    path = Path(value)
    if path.is_absolute():
        return path
    if len(path.parts) >= 2 and path.parts[0].lower() == "available" and path.parts[1].lower() == "buse":
        return Path.cwd() / path
    return SCRIPT_DIR / path


def safe_name(value):
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    text = text.strip("._-")
    return text or "input"


def resolve_output_dir(input_value, output_root):
    root = resolve_output_path(output_root)
    return root / safe_name(input_value)


def prepare_output_dir(output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    for child in output_dir.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def cleanup_legacy_outputs(output_dir):
    keep = output_dir.resolve()
    for name in LEGACY_OUTPUTS:
        path = (SCRIPT_DIR / name).resolve()
        if path == keep or keep in path.parents or not path.exists():
            continue
        if SCRIPT_DIR not in path.parents:
            continue
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


def write_json(output_json, row):
    output_json.parent.mkdir(parents=True, exist_ok=True)
    with open(output_json, "w", encoding="utf-8") as f:
        json.dump(row, f, ensure_ascii=False, indent=2)


async def extract_page_exact_result(page, search_query, search_query_type):
    return await page.evaluate(
        """([searchQuery, queryType]) => {
            const normalize = (value) => (value || "").replace(/\\s+/g, " ").trim().toLowerCase();
            const domesticLabel = "国内供应商";
            const foreignLabel = "国外供应商";
            const rows = Array.from(document.querySelectorAll("table.mid"));

            for (const row of rows) {
                const fields = {};
                for (const tr of row.querySelectorAll("table.mbox tr")) {
                    const cells = Array.from(tr.querySelectorAll("td"));
                    if (cells.length < 2) {
                        continue;
                    }
                    const label = (cells[0].innerText || "").replace(/[：:\\s]/g, "");
                    const value = (cells[1].innerText || "").trim();
                    if (label) {
                        fields[label] = value;
                    }
                }

                const rowText = row.innerText || "";
                const englishName = fields["英文名称"] || "";
                const casValue = fields["CAS"] || "";
                const domesticMatch = rowText.match(new RegExp(domesticLabel + "\\\\((\\\\d+)\\\\)"));
                const foreignMatch = rowText.match(new RegExp(foreignLabel + "\\\\((\\\\d+)\\\\)"));

                let exactMatch = false;
                if (queryType === "cas") {
                    exactMatch = normalize(casValue) === normalize(searchQuery);
                } else if (queryType === "iupac") {
                    exactMatch = normalize(englishName) === normalize(searchQuery);
                }

                if (exactMatch) {
                    return {
                        exact_match_en: true,
                        domestic_suppliers_en: domesticMatch ? Number(domesticMatch[1]) : null,
                        foreign_suppliers_en: foreignMatch ? Number(foreignMatch[1]) : null,
                        evidence_text: rowText
                    };
                }
            }

            return {
                exact_match_en: false,
                domestic_suppliers_en: null,
                foreign_suppliers_en: null,
                evidence_text: document.body ? (document.body.innerText || "") : ""
            };
        }""",
        [search_query, search_query_type],
    )


async def capture_search_page_with_playwright(search_query, search_query_type, output_dir, headless=True, filename="search_page.png"):
    if not search_query:
        return "", "no search query available for playwright screenshot", {}

    screenshot_path = output_dir / filename
    screenshot_path.parent.mkdir(parents=True, exist_ok=True)
    errors = []
    extracted = {}
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=headless)
            page = await browser.new_page(viewport={"width": 1400, "height": 1200})
            try:
                await page.goto("https://www.chemicalbook.com/ProductIndex.aspx", wait_until="domcontentloaded", timeout=120000)
                await page.wait_for_timeout(1000)
                for selector in (
                    "div[role='dialog'] .close",
                    ".modal .close",
                    ".popup .close",
                    ".layui-layer-close",
                    "text=\u6211\u5df2\u9605\u8bfb",
                ):
                    try:
                        locator = page.locator(selector).first
                        await locator.wait_for(state="visible", timeout=1000)
                        await locator.click(timeout=1000)
                        await page.wait_for_timeout(500)
                        break
                    except Exception:
                        continue

                search_box = None
                for selector in ("#Keyword", "#Keywords", "input.sea_input", "input[id$='Keyword']", "input[id$='Keywords']"):
                    locator = page.locator(selector).first
                    try:
                        await locator.wait_for(state="visible", timeout=5000)
                        search_box = locator
                        break
                    except Exception:
                        continue
                if search_box is None:
                    raise RuntimeError("ChemicalBook search input not found for screenshot")

                await search_box.fill(search_query)
                await page.locator("#SearchBtn, input.sea_but1, input[id$='SearchBtn']").first.click(timeout=5000)
                await page.wait_for_load_state("domcontentloaded", timeout=60000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    pass
                extracted = await extract_page_exact_result(page, search_query, search_query_type)
                await page.screenshot(path=str(screenshot_path), full_page=True, animations="disabled")
            finally:
                await browser.close()

        if screenshot_path.exists() and screenshot_path.stat().st_size > 0:
            return str(screenshot_path.resolve()), "", extracted
        errors.append("playwright form search screenshot created no file")
    except Exception as exc:
        errors.append(f"playwright form search screenshot failed: {exc}")

    direct_url = f"https://www.chemicalbook.com/Search.aspx?keyword={quote(search_query)}"
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=headless)
            page = await browser.new_page(viewport={"width": 1400, "height": 1200})
            try:
                await page.goto(direct_url, wait_until="domcontentloaded", timeout=120000)
                extracted = await extract_page_exact_result(page, search_query, search_query_type)
                await page.screenshot(path=str(screenshot_path), full_page=True, animations="disabled")
            finally:
                await browser.close()
        if screenshot_path.exists() and screenshot_path.stat().st_size > 0:
            return str(screenshot_path.resolve()), "", extracted
        errors.append("playwright direct search screenshot created no file")
    except Exception as exc:
        errors.append(f"playwright direct search screenshot failed: {exc}")

    return "", " | ".join(errors), extracted


async def capture_result_screenshot(browser_session, output_dir, search_query="", search_query_type="", headless=True, filename="search_page.png"):
    screenshot_path = output_dir / filename
    screenshot_path.parent.mkdir(parents=True, exist_ok=True)
    errors = []
    extracted = {}

    try:
        page = await browser_session.get_current_page()
        if page is None:
            page = await browser_session.must_get_current_page()
        try:
            await page.bring_to_front()
        except Exception:
            pass
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
        extracted = await extract_page_exact_result(page, search_query, search_query_type)
        await page.screenshot(path=str(screenshot_path), full_page=True, animations="disabled")
        if screenshot_path.exists() and screenshot_path.stat().st_size > 0:
            return str(screenshot_path.resolve()), "", extracted
        errors.append("playwright page.screenshot created no file")
    except Exception as exc:
        errors.append(f"playwright page.screenshot failed: {exc}")

    try:
        await browser_session.take_screenshot(path=str(screenshot_path), full_page=True)
        if screenshot_path.exists() and screenshot_path.stat().st_size > 0:
            return str(screenshot_path.resolve()), "", extracted
        errors.append("browser_session.take_screenshot created no file")
    except Exception as exc:
        errors.append(f"browser_session.take_screenshot failed: {exc}")

    path, error, extracted = await capture_search_page_with_playwright(search_query, search_query_type, output_dir, headless, filename)
    if path:
        return path, "", extracted
    errors.append(error)

    return "", " | ".join(item for item in errors if item), extracted


def as_bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"true", "yes", "1"}


def normalize_result(row, input_name, search_query):
    exact_match = as_bool(row.get("exact_match_en", False))
    normalized = {
        "input_name": input_name,
        "search_query": search_query,
        "exact_match_en": exact_match,
        "domestic_suppliers_en": row.get("domestic_suppliers_en") if exact_match else None,
        "foreign_suppliers_en": row.get("foreign_suppliers_en") if exact_match else None,
        "screenshot_path": row.get("screenshot_path", ""),
        "screenshot_error": row.get("screenshot_error", ""),
        "evidence_text": row.get("evidence_text", ""),
        "blocked": as_bool(row.get("blocked", False)),
        "failure_reason": row.get("failure_reason", ""),
    }
    return {field: normalized.get(field) for field in RESULT_FIELDS}


async def run_agent(args):
    api_key = args.api_key or os.environ.get("SILICONFLOW_API_KEY", "")
    if not api_key:
        raise SystemExit("Set SILICONFLOW_API_KEY or pass --api-key.")

    output_label = getattr(args, "output_label", args.name)
    output_dir = resolve_output_dir(output_label, args.output_root)
    cleanup_legacy_outputs(output_dir)
    prepare_output_dir(output_dir)
    output_json = output_dir / args.json_name

    pubchem_rows, pubchem_error = resolve_pubchem(args.name, args.pubchem_limit, args.input_type)
    search_query, search_query_type = search_query_from_pubchem(pubchem_rows)

    if not search_query:
        parsed = {
            "input_name": args.name,
            "search_query": "",
            "exact_match_en": False,
            "domestic_suppliers_en": None,
            "foreign_suppliers_en": None,
            "screenshot_path": "",
            "screenshot_error": "",
            "evidence_text": "",
            "blocked": False,
            "failure_reason": pubchem_error or "PubChem did not return CAS or IUPACName; ChemicalBook search was not attempted.",
        }
        parsed = normalize_result(parsed, args.name, "")
        write_json(output_json, parsed)
        print(json.dumps(parsed, ensure_ascii=False, indent=2))
        return parsed

    task = build_task(args.name, pubchem_rows, search_query, search_query_type)

    llm = ChatOpenAI(
        model=args.model,
        api_key=api_key,
        base_url=args.base_url,
        temperature=0.0,
        max_retries=args.max_retries,
        max_completion_tokens=args.max_completion_tokens,
        timeout=args.llm_timeout,
    )

    browser_session = BrowserSession(
        browser_profile=BrowserProfile(
            headless=args.headless,
            window_size={"width": 1400, "height": 950},
            viewport={"width": 1400, "height": 900},
            highlight_elements=True,
            wait_between_actions=0.8,
            accept_downloads=False,
            auto_download_pdfs=False,
        )
    )

    agent = Agent(
        task=task,
        llm=llm,
        browser_session=browser_session,
        use_vision=True,
        vision_detail_level="high",
        max_actions_per_step=1,
        llm_timeout=args.llm_timeout,
        step_timeout=args.step_timeout,
        save_conversation_path=None,
        final_response_after_failure=True,
        extend_system_message=(
            "Strict action limit: only close the popup, enter the provided query, click search once, "
            "read the loaded search result page, then call done with JSON. "
            "Never click results or supplier/order/company/document links. Never scroll, paginate, retry, "
            "open new tabs, download files, or take screenshots. For CAS queries, exact CAS equality is sufficient."
        ),
    )

    screenshot_path = ""
    screenshot_error = ""
    screenshot_result = {}
    try:
        agent_task = agent.run(max_steps=args.max_steps)
        if getattr(args, "agent_run_timeout", 0):
            history = await asyncio.wait_for(agent_task, timeout=args.agent_run_timeout)
        else:
            history = await agent_task
        result_text = history.final_result() or ""
        parsed = extract_json(result_text)
        parsed = normalize_result(parsed, args.name, search_query)
    except Exception as exc:
        parsed = {
            "input_name": args.name,
            "search_query": search_query,
            "exact_match_en": False,
            "domestic_suppliers_en": None,
            "foreign_suppliers_en": None,
            "screenshot_path": "",
            "screenshot_error": "",
            "evidence_text": "",
            "blocked": False,
            "failure_reason": str(exc),
        }
        parsed = normalize_result(parsed, args.name, search_query)
    finally:
        screenshot_path, screenshot_error, screenshot_result = await capture_result_screenshot(
            browser_session,
            output_dir,
            search_query=search_query,
            search_query_type=search_query_type,
            headless=args.headless,
        )
        await browser_session.kill()

    if screenshot_result.get("exact_match_en") is True:
        parsed = normalize_result(
            {
                **parsed,
                "exact_match_en": True,
                "domestic_suppliers_en": screenshot_result.get("domestic_suppliers_en"),
                "foreign_suppliers_en": screenshot_result.get("foreign_suppliers_en"),
                "evidence_text": screenshot_result.get("evidence_text", parsed.get("evidence_text", "")),
                "blocked": False,
                "failure_reason": "",
            },
            args.name,
            search_query,
        )

    parsed["screenshot_path"] = screenshot_path
    parsed["screenshot_error"] = screenshot_error
    write_json(output_json, parsed)
    print(json.dumps(parsed, ensure_ascii=False, indent=2))
    print(f"json_output={output_json}")
    return parsed


def parse_args():
    parser = argparse.ArgumentParser(description="ChemicalBook result-page supplier-count lookup.")
    parser.add_argument("--name", default="CID 6926425")
    parser.add_argument("--output-root", default="output")
    parser.add_argument("--json-name", default="result.json")
    parser.add_argument("--pubchem-limit", type=int, default=3)
    parser.add_argument("--input-type", choices=["auto", "name", "smiles", "cas", "cid"], default="auto")
    parser.add_argument("--model", default=os.environ.get("SILICONFLOW_MODEL", DEFAULT_MODEL))
    parser.add_argument("--base-url", default=os.environ.get("SILICONFLOW_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--api-key", default="")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--max-steps", type=int, default=15)
    parser.add_argument("--llm-timeout", type=int, default=120)
    parser.add_argument("--step-timeout", type=int, default=180)
    parser.add_argument("--agent-run-timeout", type=int, default=0)
    parser.add_argument("--max-retries", type=int, default=1)
    parser.add_argument("--max-completion-tokens", type=int, default=2048)
    return parser.parse_args()


def main():
    asyncio.run(run_agent(parse_args()))


if __name__ == "__main__":
    main()
