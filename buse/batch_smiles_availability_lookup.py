import argparse
import asyncio
import csv
import json
import math
import os
import time

from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace

import chemicalbook_browser_use_agent as siliconflow_agent
import chemicalbook_browser_use_agent_google as google_agent
import chemicalbook_screenshot_qwen_test as fast_lookup
from chemicalbook_browser_use_agent import resolve_output_dir, write_json


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_INPUT_CSV = SCRIPT_DIR.parent / "candidate-mol.csv"


def resolve_path(value):
    path = Path(value)
    if path.is_absolute():
        return path
    return Path.cwd() / path


def load_smiles_rows(input_csv, column, start, limit, dedupe):
    rows = []
    seen = set()
    with open(input_csv, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if column not in (reader.fieldnames or []):
            raise ValueError(f"Column not found: {column}")

        for row_number, row in enumerate(reader, start=1):
            smiles = (row.get(column) or "").strip()
            if not smiles:
                continue
            if dedupe and smiles in seen:
                continue
            seen.add(smiles)
            rows.append(
                {
                    "row_number": row_number,
                    "output_label": f"row_{row_number:04d}",
                    "smiles": smiles,
                    "source_row": row,
                }
            )

    end = None if limit is None else start + limit
    return rows[start:end]


def make_agent_args(smiles, output_root, json_name, headless, output_label, args):
    base = {
        "name": smiles,
        "output_label": output_label,
        "output_root": output_root,
        "json_name": json_name,
        "pubchem_limit": args.pubchem_limit,
        "input_type": "smiles",
        "api_key": args.api_key,
        "headless": headless,
        "max_steps": args.max_steps,
        "llm_timeout": args.llm_timeout,
        "step_timeout": args.step_timeout,
        "agent_run_timeout": args.agent_run_timeout,
        "max_retries": args.max_retries,
    }
    if args.provider == "google":
        base.update(
            {
                "model": args.model or os.environ.get("GOOGLE_MODEL", google_agent.DEFAULT_MODEL),
                "max_output_tokens": args.max_output_tokens,
                "thinking_budget": args.thinking_budget,
            }
        )
    else:
        base.update(
            {
                "model": args.model or os.environ.get("SILICONFLOW_MODEL", siliconflow_agent.DEFAULT_MODEL),
                "base_url": args.base_url,
                "max_completion_tokens": args.max_completion_tokens,
            }
        )
    return SimpleNamespace(**base)


def process_one(smiles, output_root, json_name, headless, output_label, startup_delay_seconds, args_dict):
    if startup_delay_seconds > 0:
        time.sleep(startup_delay_seconds)

    args = SimpleNamespace(**args_dict)
    if args.runner == "fast":
        result = fast_lookup.lookup_smiles_availability(
            smiles=smiles,
            output_root=output_root,
            json_name=json_name,
            headless=headless,
            output_label=output_label,
            startup_delay_seconds=0.0,
            use_vision=args.fast_use_vision,
            api_key=args.api_key,
            base_url=args.base_url,
            model=args.model or os.environ.get("SILICONFLOW_MODEL", fast_lookup.DEFAULT_MODEL),
            vision_timeout=args.llm_timeout,
        )
        result["output_label"] = output_label
        return result

    agent_args = make_agent_args(smiles, output_root, json_name, headless, output_label, args)
    if args.provider == "google":
        result = asyncio.run(google_agent.run_agent(agent_args))
    else:
        result = asyncio.run(siliconflow_agent.run_agent(agent_args))

    result["output_label"] = output_label
    return result


def sort_rows(rows):
    return sorted(rows, key=lambda item: item["row_number"])


def sort_results(results):
    def result_key(item):
        label = str(item.get("output_label") or "")
        match = label.rsplit("_", 1)
        if len(match) == 2 and match[1].isdigit():
            return int(match[1])
        return math.inf

    return sorted(results, key=result_key)


def write_error_result(smiles, output_root, json_name, error_text, output_label, elapsed_seconds=None):
    output_dir = resolve_output_dir(output_label, str(resolve_path(output_root)))
    output_dir.mkdir(parents=True, exist_ok=True)
    output_json = output_dir / json_name
    payload = {
        "input_name": smiles,
        "output_label": output_label,
        "search_query": "",
        "exact_match_en": False,
        "domestic_suppliers_en": None,
        "foreign_suppliers_en": None,
        "screenshot_path": "",
        "screenshot_error": "",
        "evidence_text": "",
        "blocked": False,
        "failure_reason": error_text,
        "elapsed_seconds": elapsed_seconds,
    }
    write_json(output_json, payload)
    return payload


def run_sequential(rows, args):
    results = []
    args_dict = vars(args).copy()
    for index, item in enumerate(rows, start=1):
        smiles = item["smiles"]
        output_label = item["output_label"]
        started = time.perf_counter()
        print(f"[{index}/{len(rows)}] {output_label} {smiles}")
        try:
            result = process_one(
                smiles=smiles,
                output_root=str(resolve_path(args.output_root)),
                json_name=args.json_name,
                headless=args.headless,
                output_label=output_label,
                startup_delay_seconds=0.0,
                args_dict=args_dict,
            )
        except Exception as exc:
            result = write_error_result(
                smiles,
                args.output_root,
                args.json_name,
                str(exc),
                output_label,
                round(time.perf_counter() - started, 3),
            )
        result["elapsed_seconds"] = round(time.perf_counter() - started, 3)
        results.append(result)
        print(
            f"exact_match={result.get('exact_match_en')} "
            f"domestic={result.get('domestic_suppliers_en')} "
            f"foreign={result.get('foreign_suppliers_en')} "
            f"elapsed={result.get('elapsed_seconds')}"
        )
    return results


def run_parallel(rows, args, workers):
    results = []
    future_to_smiles = {}
    output_root = str(resolve_path(args.output_root))
    args_dict = vars(args).copy()

    with ProcessPoolExecutor(max_workers=workers) as executor:
        for index, item in enumerate(rows):
            smiles = item["smiles"]
            output_label = item["output_label"]
            startup_delay_seconds = (index % max(1, workers)) * args.parallel_startup_stagger_seconds
            future = executor.submit(
                process_one,
                smiles,
                output_root,
                args.json_name,
                args.headless,
                output_label,
                startup_delay_seconds,
                args_dict,
            )
            future_to_smiles[future] = (smiles, output_label, time.perf_counter())

        completed = 0
        for future in as_completed(future_to_smiles):
            completed += 1
            smiles, output_label, started = future_to_smiles[future]
            print(f"[{completed}/{len(rows)}] {output_label} {smiles}")
            try:
                result = future.result()
            except Exception as exc:
                result = write_error_result(
                    smiles,
                    args.output_root,
                    args.json_name,
                    str(exc),
                    output_label,
                    round(time.perf_counter() - started, 3),
                )
            result["elapsed_seconds"] = round(time.perf_counter() - started, 3)
            results.append(result)
            print(
                f"exact_match={result.get('exact_match_en')} "
                f"domestic={result.get('domestic_suppliers_en')} "
                f"foreign={result.get('foreign_suppliers_en')} "
                f"elapsed={result.get('elapsed_seconds')}"
            )
    return results


def write_summary(results, output_root, input_csv, workers, elapsed_seconds):
    summary_path = resolve_path(output_root) / "batch_summary.json"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "input_csv": str(resolve_path(input_csv)),
        "workers": workers,
        "total": len(results),
        "exact_match_true": sum(1 for item in results if item.get("exact_match_en") is True),
        "blocked": sum(1 for item in results if item.get("blocked") is True),
        "failed": sum(1 for item in results if item.get("failure_reason")),
        "elapsed_seconds": round(elapsed_seconds, 3),
        "average_elapsed_seconds": round(
            sum((item.get("elapsed_seconds") or 0) for item in results) / len(results), 3
        ) if results else 0.0,
        "results": results,
    }
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"summary_json={summary_path}")


def write_summary_with_rounds(results, output_root, input_csv, workers, elapsed_seconds, round_summaries):
    summary_path = resolve_path(output_root) / "batch_summary.json"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    sorted_results = sort_results(results)
    payload = {
        "input_csv": str(resolve_path(input_csv)),
        "workers": workers,
        "total": len(sorted_results),
        "exact_match_true": sum(1 for item in sorted_results if item.get("exact_match_en") is True),
        "blocked": sum(1 for item in sorted_results if item.get("blocked") is True),
        "failed": sum(1 for item in sorted_results if item.get("failure_reason")),
        "elapsed_seconds": round(elapsed_seconds, 3),
        "average_elapsed_seconds": round(
            sum((item.get("elapsed_seconds") or 0) for item in sorted_results) / len(sorted_results), 3
        ) if sorted_results else 0.0,
        "round_count": len(round_summaries),
        "round_summaries": round_summaries,
        "results": sorted_results,
    }
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"summary_json={summary_path}")


def blocked_rows_from_results(all_rows, results_by_label):
    blocked = []
    for item in all_rows:
        result = results_by_label.get(item["output_label"])
        if result and result.get("blocked") is True:
            blocked.append(item)
    return blocked


def parse_args():
    parser = argparse.ArgumentParser(description="Batch CSV smiles availability lookup.")
    parser.add_argument("--input-csv", default=str(DEFAULT_INPUT_CSV))
    parser.add_argument("--column", default="smiles")
    parser.add_argument("--output-root", required=True)
    parser.add_argument("--runner", choices=["agent", "fast"], default="agent")
    parser.add_argument("--provider", choices=["siliconflow", "google"], default="siliconflow")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default=os.environ.get("SILICONFLOW_BASE_URL", siliconflow_agent.DEFAULT_BASE_URL))
    parser.add_argument("--json-name", default="result.json")
    parser.add_argument("--pubchem-limit", type=int, default=3)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--no-dedupe", action="store_true")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--max-steps", type=int, default=15)
    parser.add_argument("--llm-timeout", type=int, default=120)
    parser.add_argument("--step-timeout", type=int, default=180)
    parser.add_argument("--agent-run-timeout", type=int, default=0)
    parser.add_argument("--max-retries", type=int, default=1)
    parser.add_argument("--max-completion-tokens", type=int, default=2048)
    parser.add_argument("--max-output-tokens", type=int, default=2048)
    parser.add_argument("--thinking-budget", type=int, default=0)
    parser.add_argument(
        "--fast-use-vision",
        action="store_true",
        help="Only for --runner fast. Send the saved search-page screenshot to Qwen once after Playwright search.",
    )
    parser.add_argument(
        "--blocked-retry-workers",
        type=int,
        default=1,
        help="Worker count for blocked-only retry rounds. Keep this low to reduce retriggering validation.",
    )
    parser.add_argument("--blocked-retry-sleep", type=float, default=2.0)
    parser.add_argument(
        "--blocked-cooldown-seconds",
        type=float,
        default=30.0,
        help="Cooldown before the next blocked-only retry round.",
    )
    parser.add_argument(
        "--parallel-startup-stagger-seconds",
        type=float,
        default=1.5,
        help="Per-wave startup staggering for parallel workers to avoid bursty browser launches.",
    )
    parser.add_argument(
        "--max-blocked-rounds",
        type=int,
        default=0,
        help="0 means retry blocked rows without limit until none remain blocked.",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    rows = sort_rows(load_smiles_rows(
        input_csv=resolve_path(args.input_csv),
        column=args.column,
        start=args.start,
        limit=args.limit,
        dedupe=not args.no_dedupe,
    ))
    if not rows:
        raise SystemExit("No smiles found.")

    args.workers = max(1, int(args.workers))
    args.blocked_retry_workers = max(1, int(args.blocked_retry_workers))
    overall_started = time.perf_counter()
    pending_rows = rows
    results_by_label = {}
    round_summaries = []
    round_index = 0

    while pending_rows:
        round_index += 1
        print(f"round={round_index} pending={len(pending_rows)}")
        round_started = time.perf_counter()
        round_workers = args.workers if round_index == 1 else args.blocked_retry_workers

        if round_workers == 1:
            round_results = run_sequential(pending_rows, args)
        else:
            round_results = run_parallel(pending_rows, args, round_workers)

        round_elapsed = time.perf_counter() - round_started
        for result in round_results:
            results_by_label[result["output_label"]] = result

        current_blocked_rows = blocked_rows_from_results(rows, results_by_label)
        round_summary = {
            "round_index": round_index,
            "processed": len(pending_rows),
            "workers": round_workers,
            "blocked_after_round": len(current_blocked_rows),
            "elapsed_seconds": round(round_elapsed, 3),
            "processed_labels": [item["output_label"] for item in pending_rows],
        }
        round_summaries.append(round_summary)
        print(
            f"round={round_index} elapsed={round_summary['elapsed_seconds']} "
            f"blocked_after_round={round_summary['blocked_after_round']}"
        )

        if not current_blocked_rows:
            break

        if args.max_blocked_rounds and round_index >= args.max_blocked_rounds:
            print("blocked retry limit reached")
            break

        pending_rows = current_blocked_rows
        if args.blocked_cooldown_seconds > 0:
            print(f"cooldown_seconds={args.blocked_cooldown_seconds}")
            time.sleep(args.blocked_cooldown_seconds)
        if args.blocked_retry_sleep > 0:
            time.sleep(args.blocked_retry_sleep)

    final_results = [results_by_label[item["output_label"]] for item in rows if item["output_label"] in results_by_label]
    elapsed_seconds = time.perf_counter() - overall_started
    write_summary_with_rounds(final_results, args.output_root, args.input_csv, args.workers, elapsed_seconds, round_summaries)


if __name__ == "__main__":
    main()
