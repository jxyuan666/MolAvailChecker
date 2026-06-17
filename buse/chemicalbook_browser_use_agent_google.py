import argparse
import asyncio
import json
import os

from browser_use import Agent
from browser_use.browser import BrowserProfile, BrowserSession
from browser_use.llm.google.chat import ChatGoogle

from chemicalbook_browser_use_agent import (
    build_task,
    capture_result_screenshot,
    cleanup_legacy_outputs,
    extract_json,
    normalize_result,
    prepare_output_dir,
    resolve_output_dir,
    resolve_pubchem,
    search_query_from_pubchem,
    write_json,
)


DEFAULT_MODEL = "gemini-2.5-flash-lite"


async def run_agent(args):
    api_key = args.api_key or os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise SystemExit("Set GOOGLE_API_KEY or GEMINI_API_KEY, or pass --api-key.")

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

    llm = ChatGoogle(
        model=args.model,
        api_key=api_key,
        temperature=0.0,
        thinking_budget=args.thinking_budget,
        max_output_tokens=args.max_output_tokens,
        max_retries=args.max_retries,
        include_system_in_user=True,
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
            "For this task, extraction of the requested counts is the terminal condition. "
            "If the visible result is not a complete exact match, set exact_match_en=false and finish immediately. "
            "If it is an exact match, after extracting domestic_suppliers_en and foreign_suppliers_en, "
            "finish immediately. Do not click, scroll, navigate, download, or take screenshots after the decision."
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
    parser = argparse.ArgumentParser(description="ChemicalBook supplier-count lookup using Google Gemini API.")
    parser.add_argument("--name", default="CID 6926425")
    parser.add_argument("--output-root", default="output")
    parser.add_argument("--json-name", default="result.json")
    parser.add_argument("--pubchem-limit", type=int, default=3)
    parser.add_argument("--input-type", choices=["auto", "name", "smiles", "cas", "cid"], default="auto")
    parser.add_argument("--model", default=os.environ.get("GOOGLE_MODEL", DEFAULT_MODEL))
    parser.add_argument("--api-key", default="")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--max-steps", type=int, default=15)
    parser.add_argument("--llm-timeout", type=int, default=120)
    parser.add_argument("--step-timeout", type=int, default=180)
    parser.add_argument("--agent-run-timeout", type=int, default=0)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--max-output-tokens", type=int, default=2048)
    parser.add_argument("--thinking-budget", type=int, default=0)
    return parser.parse_args()


def main():
    asyncio.run(run_agent(parse_args()))


if __name__ == "__main__":
    main()
