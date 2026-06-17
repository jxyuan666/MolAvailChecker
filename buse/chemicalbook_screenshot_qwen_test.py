import argparse
import asyncio
import base64
import json
import os
import re
import time

from pathlib import Path

import pubchempy as pcp
import requests
from playwright.async_api import async_playwright

from chemicalbook_browser_use_agent import cas_from_pubchem_view, cas_from_synonyms, resolve_output_dir, write_json


DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_MODEL = "Qwen/Qwen3-VL-30B-A3B-Instruct"
DOMESTIC_LABEL = "\u56fd\u5185\u4f9b\u5e94\u5546"
FOREIGN_LABEL = "\u56fd\u5916\u4f9b\u5e94\u5546"
ENGLISH_NAME_LABEL = "\u82f1\u6587\u540d\u79f0"
CAS_LABEL = "CAS"
BLOCKED_PATTERNS = (
    "captcha",
    "verify",
    "verification",
    "robot",
    "service unavailable",
    "access denied",
    "\u4eba\u673a\u8eab\u4efd\u9a8c\u8bc1",
    "\u65e0\u6cd5\u901a\u8fc7\u9a8c\u8bc1",
    "\u62d6\u52a8\u6ed1\u5757",
    "\u9a8c\u8bc1\u7801",
)


def normalize_text(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def pubchem_record_from_smiles(smiles):
    compounds = pcp.get_compounds(smiles, "smiles")
    if not compounds:
        return {}, "PubChem SMILES lookup did not return records."

    compound = compounds[0]
    try:
        synonyms = compound.synonyms
    except Exception:
        synonyms = []

    cas_values = cas_from_synonyms(synonyms)
    if not cas_values:
        cas_values = cas_from_pubchem_view(compound.cid)

    iupac_name = (compound.iupac_name or "").strip()
    record = {
        "cid": compound.cid,
        "input_smiles": smiles,
        "iupac_name": iupac_name,
        "cas_values": cas_values,
    }
    return record, ""


def choose_search_query(pubchem_record):
    cas_values = pubchem_record.get("cas_values") or []
    if cas_values:
        return cas_values[0], "cas"

    iupac_name = (pubchem_record.get("iupac_name") or "").strip()
    if iupac_name:
        return iupac_name, "iupac"

    return "", ""


def build_result(smiles, pubchem_record, search_query, search_query_type, output_dir, output_label):
    return {
        "input_smiles": smiles,
        "output_label": output_label,
        "pubchem_cid": pubchem_record.get("cid"),
        "pubchem_iupac_name": pubchem_record.get("iupac_name", ""),
        "pubchem_cas": (pubchem_record.get("cas_values") or [""])[0] if pubchem_record.get("cas_values") else "",
        "search_query": search_query,
        "search_query_type": search_query_type,
        "exact_match_en": False,
        "matched_name_en": "",
        "matched_cas": "",
        "domestic_suppliers_en": None,
        "foreign_suppliers_en": None,
        "page_url": "",
        "screenshot_path": str((output_dir / "search_page.png").resolve()),
        "html_path": str((output_dir / "search_page.html").resolve()),
        "blocked": False,
        "failure_reason": "",
        "evidence_text": "",
        "elapsed_seconds": None,
    }


async def close_notice_popup(page):
    selectors = [
        "div[role='dialog'] .close",
        ".modal .close",
        ".popup .close",
        ".layui-layer-close",
        "text=\u6211\u5df2\u9605\u8bfb",
    ]
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            await locator.wait_for(state="visible", timeout=1000)
            await locator.click(timeout=1000)
            await page.wait_for_timeout(500)
            return
        except Exception:
            continue


async def open_search_page(page, query):
    await page.goto("https://www.chemicalbook.com/ProductIndex.aspx", wait_until="domcontentloaded", timeout=120000)
    await page.wait_for_timeout(1500)
    await close_notice_popup(page)

    search_candidates = [
        "#Keyword",
        "input.sea_input",
        "input[id$='Keyword']",
    ]
    search_box = None
    for selector in search_candidates:
        locator = page.locator(selector).first
        try:
            await locator.wait_for(state="visible", timeout=4000)
            search_box = locator
            break
        except Exception:
            continue

    if search_box is None:
        raise RuntimeError("ChemicalBook search input not found.")

    await search_box.fill(query)
    search_button = page.locator("#SearchBtn, input.sea_but1, input[id$='SearchBtn']").first
    await search_button.click(timeout=4000)
    await page.wait_for_load_state("domcontentloaded")
    await page.wait_for_timeout(2500)


async def save_page_state(page, output_dir, stem):
    html_path = output_dir / f"{stem}.html"
    png_path = output_dir / f"{stem}.png"
    html_path.write_text(await page.content(), encoding="utf-8")
    await page.screenshot(path=str(png_path), full_page=True)
    return html_path, png_path


async def extract_exact_result(page, search_query, search_query_type):
    return await page.evaluate(
        """([searchQuery, queryType, englishNameLabel, casLabel, domesticLabel, foreignLabel]) => {
            const normalize = (value) => (value || "").replace(/\\s+/g, " ").trim().toLowerCase();
            const rows = Array.from(document.querySelectorAll("table.mid"));
            for (const row of rows) {
                const fields = {};
                for (const tr of row.querySelectorAll("table.mbox tr")) {
                    const tds = tr.querySelectorAll("td");
                    if (tds.length < 2) {
                        continue;
                    }
                    const label = (tds[0].innerText || "").replace(/[：:\\s]/g, "");
                    const value = (tds[1].innerText || "").trim();
                    if (label) {
                        fields[label] = value;
                    }
                }

                const englishName = fields[englishNameLabel] || "";
                const casValue = fields[casLabel] || "";
                const rowText = row.innerText || "";
                const domesticMatch = rowText.match(new RegExp(domesticLabel + "\\\\((\\\\d+)\\\\)"));
                const foreignMatch = rowText.match(new RegExp(foreignLabel + "\\\\((\\\\d+)\\\\)"));

                let exactMatch = false;
                if (queryType === "cas") {
                    exactMatch = normalize(casValue) === normalize(searchQuery);
                } else if (queryType === "iupac") {
                    exactMatch = normalize(englishName) === normalize(searchQuery);
                }

                if (!exactMatch) {
                    continue;
                }

                return {
                    exact_match_en: true,
                    matched_name_en: englishName,
                    matched_cas: casValue,
                    domestic_suppliers_en: domesticMatch ? Number(domesticMatch[1]) : null,
                    foreign_suppliers_en: foreignMatch ? Number(foreignMatch[1]) : null,
                    evidence_text: rowText,
                };
            }

            return {
                exact_match_en: false,
                matched_name_en: "",
                matched_cas: "",
                domestic_suppliers_en: null,
                foreign_suppliers_en: null,
                evidence_text: document.body ? (document.body.innerText || "") : "",
            };
        }""",
        [search_query, search_query_type, ENGLISH_NAME_LABEL, CAS_LABEL, DOMESTIC_LABEL, FOREIGN_LABEL],
    )


def detect_blocked(page_text):
    text = str(page_text or "")
    lowered = text.lower()
    for pattern in BLOCKED_PATTERNS:
        if pattern in text or pattern in lowered:
            return True
    return False


def extract_json(value):
    if not value:
        return {}
    text = str(value).strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S | re.I)
    if fenced:
        text = fenced.group(1)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        return {}
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}


def image_data_url(path):
    data = Path(path).read_bytes()
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def call_qwen_vision(screenshot_path, search_query, search_query_type, api_key, base_url, model, timeout):
    if not api_key:
        return {}, "", "missing api key"

    prompt = f"""
Read this ChemicalBook search result screenshot and return JSON only.

Search query: {search_query}
Search query type: {search_query_type}

Rules:
- If query type is cas, exact_match_en is true only when the screenshot shows CAS exactly equal to "{search_query}".
- If query type is iupac, exact_match_en is true only when the visible English name/title exactly equals "{search_query}".
- If exact_match_en is true, extract domestic_suppliers_en and foreign_suppliers_en from visible supplier counts.
- If exact_match_en is false, supplier counts must be null.

Return exactly:
{{
  "exact_match_en": false,
  "domestic_suppliers_en": null,
  "foreign_suppliers_en": null,
  "evidence_text": "",
  "blocked": false,
  "failure_reason": ""
}}
"""
    payload = {
        "model": model,
        "temperature": 0,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_data_url(screenshot_path)}},
                ],
            }
        ],
    }
    try:
        response = requests.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=timeout,
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        return extract_json(content), content, ""
    except Exception as exc:
        return {}, "", str(exc)


async def _process_single_smiles(
    smiles,
    output_root,
    json_name,
    headless,
    output_label=None,
    startup_delay_seconds=0.0,
    use_vision=False,
    api_key="",
    base_url=DEFAULT_BASE_URL,
    model=DEFAULT_MODEL,
    vision_timeout=60,
):
    started = time.perf_counter()
    if startup_delay_seconds > 0:
        await asyncio.sleep(startup_delay_seconds)
    output_root = str(Path(output_root).resolve())
    output_name = output_label or smiles
    output_dir = resolve_output_dir(output_name, output_root)
    output_dir.mkdir(parents=True, exist_ok=True)

    pubchem_record, pubchem_error = pubchem_record_from_smiles(smiles)
    search_query, search_query_type = choose_search_query(pubchem_record)
    result = build_result(smiles, pubchem_record, search_query, search_query_type, output_dir, output_name)
    output_json = output_dir / json_name

    if not search_query:
        result["failure_reason"] = pubchem_error or "PubChem did not return CAS or IUPAC Name."
        result["elapsed_seconds"] = round(time.perf_counter() - started, 3)
        write_json(output_json, result)
        return result

    screenshot_path = output_dir / "search_page.png"
    html_path = output_dir / "search_page.html"

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=headless)
        page = await browser.new_page(viewport={"width": 1440, "height": 2200})
        try:
            try:
                await open_search_page(page, search_query)
            except Exception as exc:
                _, failure_png = await save_page_state(page, output_dir, "search_failure")
                result["page_url"] = page.url
                result["screenshot_path"] = str(failure_png.resolve())
                result["html_path"] = str((output_dir / "search_failure.html").resolve())
                result["failure_reason"] = str(exc)
                result["elapsed_seconds"] = round(time.perf_counter() - started, 3)
                write_json(output_json, result)
                return result

            page_text = await page.locator("body").inner_text()
            exact_result = await extract_exact_result(page, search_query, search_query_type)
            await page.screenshot(path=str(screenshot_path), full_page=True)
            html_path.write_text(await page.content(), encoding="utf-8")
            vision_json = {}
            vision_result = ""
            vision_error = ""
            if use_vision:
                vision_json, vision_result, vision_error = call_qwen_vision(
                    screenshot_path=screenshot_path,
                    search_query=search_query,
                    search_query_type=search_query_type,
                    api_key=api_key or os.environ.get("SILICONFLOW_API_KEY", ""),
                    base_url=base_url,
                    model=model,
                    timeout=vision_timeout,
                )

            result["page_url"] = page.url
            result["screenshot_path"] = str(screenshot_path.resolve())
            result["html_path"] = str(html_path.resolve())
            result["blocked"] = detect_blocked(page_text)
            result["exact_match_en"] = bool(exact_result.get("exact_match_en"))
            result["matched_name_en"] = exact_result.get("matched_name_en", "")
            result["matched_cas"] = exact_result.get("matched_cas", "")
            result["domestic_suppliers_en"] = exact_result.get("domestic_suppliers_en")
            result["foreign_suppliers_en"] = exact_result.get("foreign_suppliers_en")
            result["evidence_text"] = exact_result.get("evidence_text", "")
            result["vision_model"] = model if use_vision else ""
            result["vision_json"] = vision_json
            result["vision_result"] = vision_result
            result["vision_error"] = vision_error

            if not result["exact_match_en"] and vision_json.get("exact_match_en") is True:
                result["exact_match_en"] = True
                result["domestic_suppliers_en"] = vision_json.get("domestic_suppliers_en")
                result["foreign_suppliers_en"] = vision_json.get("foreign_suppliers_en")
                result["evidence_text"] = vision_json.get("evidence_text", result["evidence_text"])
                result["failure_reason"] = ""

            if result["blocked"]:
                result["failure_reason"] = "ChemicalBook page appears blocked or unavailable."
            elif not result["exact_match_en"]:
                result["failure_reason"] = "No exact ChemicalBook match found for the selected query."

            result["elapsed_seconds"] = round(time.perf_counter() - started, 3)
            write_json(output_json, result)
            return result
        finally:
            await browser.close()


def lookup_smiles_availability(
    smiles,
    output_root="output_smiles_single",
    json_name="result.json",
    headless=True,
    output_label=None,
    startup_delay_seconds=0.0,
    use_vision=False,
    api_key="",
    base_url=DEFAULT_BASE_URL,
    model=DEFAULT_MODEL,
    vision_timeout=60,
):
    return asyncio.run(_process_single_smiles(
        smiles,
        output_root,
        json_name,
        headless,
        output_label,
        startup_delay_seconds,
        use_vision,
        api_key,
        base_url,
        model,
        vision_timeout,
    ))


def parse_args():
    parser = argparse.ArgumentParser(description="Single-smiles ChemicalBook availability processor.")
    parser.add_argument("--smiles", required=True)
    parser.add_argument("--output-root", default="output_smiles_single")
    parser.add_argument("--json-name", default="result.json")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--use-vision", action="store_true")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--base-url", default=os.environ.get("SILICONFLOW_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--model", default=os.environ.get("SILICONFLOW_MODEL", DEFAULT_MODEL))
    parser.add_argument("--vision-timeout", type=int, default=60)
    return parser.parse_args()


def main():
    args = parse_args()
    result = lookup_smiles_availability(
        smiles=args.smiles,
        output_root=args.output_root,
        json_name=args.json_name,
        headless=args.headless,
        use_vision=args.use_vision,
        api_key=args.api_key,
        base_url=args.base_url,
        model=args.model,
        vision_timeout=args.vision_timeout,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
