"""Single-consumer molecule lookup with JSON checkpoints and verified PNG evidence."""
import argparse
import asyncio
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

from playwright.async_api import async_playwright

import chemist
import guard
from lookup import Lookup, STOP
from throttle import Throttle, Paused
import vision


def save(path, data):
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def queries(args):
    single = {k: getattr(args, k) for k in chemist.SUPPORTED if getattr(args, k)}
    if bool(single) == bool(args.input_csv):
        raise ValueError("Supply a CSV or one molecule's identifiers")
    if single:
        return [single]
    with args.input_csv.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f, strict=True)
        names = [n.strip().lower() for n in next(reader, [])]
        if args.column and args.column not in names:
            raise ValueError("Column not found")
        if not names or len(names) != len(set(names)):
            raise ValueError("Empty or duplicate CSV headers")
        rows = []
        for values in reader:
            if not values:
                continue
            if len(values) != len(names):
                raise ValueError("CSV column count mismatch")
            row = {k: v.strip() for k, v in zip(names, values) if v.strip()}
            if args.column:
                row["smiles"] = row.pop(args.column, "")
            rows.append({k: v for k, v in row.items() if k in chemist.SUPPORTED})
        if not any(rows):
            raise ValueError("No supported identifiers")
        return rows


def parse(provider="deepseek", runner="fast"):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input-csv", type=Path)
    p.add_argument("--column", help="custom SMILES column", type=str.lower)
    for k in chemist.SUPPORTED:
        p.add_argument("--" + k)
    p.add_argument("--output-root", type=Path, default=Path("outputs/run"))
    p.add_argument("--runner", choices=["fast", "agent", "catalog"], default=runner)
    p.add_argument("--provider", choices=vision.PROVIDERS, default=provider)
    p.add_argument("--model")
    p.add_argument("--vision", "--fast-use-vision", action="store_true")
    p.add_argument("--workers", choices=[1], type=int, default=1)
    p.add_argument("--interval", type=int, default=60)
    p.add_argument("--hourly", type=int, default=60)
    p.add_argument("--daily", type=int, default=300)
    p.add_argument("--max-terms", type=int, choices=[1, 2, 3], default=3)
    p.add_argument("--directories", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--headless", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--manual", action="store_true", help="Keep a visible browser open on verification")
    p.add_argument("--start", type=int, default=0)
    p.add_argument("--limit", type=int)
    args = p.parse_args()
    if args.start < 0 or (args.limit is not None and args.limit <= 0):
        p.error("Invalid range")
    if args.interval < 30 or not 1 <= args.hourly <= 60 or not 1 <= args.daily <= 300:
        p.error("Use at least 30 seconds and at most 60/hour, 300/day")
    if args.vision and not os.getenv(vision.PROVIDERS[args.provider][0]):
        p.error("Missing " + vision.PROVIDERS[args.provider][0])
    if args.manual:
        args.headless = False
    if args.runner == "agent":
        try:
            from browser_use import Tools
        except ImportError:
            p.error("Install browser-use==1.0.12 for --runner agent")
    return args


async def batch(args, page, gate, session, tasks):
    output = args.output_root
    output.mkdir(parents=True, exist_ok=True)
    job = output / "batch_summary.json"
    summary = [{"row": i, "query": q, "status": "pending"} for i, q in tasks]
    if job.exists():
        if not args.resume:
            raise ValueError("Existing job: choose another output directory or --resume")
        old = json.loads(job.read_text(encoding="utf-8"))["rows"]
        if [(r["row"], r["query"]) for r in old] != tasks:
            raise ValueError("Resume input differs from original")
    elif any(output.iterdir()):
        raise ValueError("Use an empty output directory")
    lookup = Lookup(page, gate, args)
    await page.route("**/*", lookup.route)

    def checkpoint():
        save(job, {"rows": summary, "paused": bool(lookup.stop)})

    for item in summary:
        path = output / f"row_{item['row']:04d}" / "result.json"
        if args.resume and path.exists():
            previous = json.loads(path.read_text(encoding="utf-8"))
            if previous["query"] != item["query"]:
                raise ValueError("Resume row differs")
            if previous["status"] not in STOP:
                item["status"] = previous["status"]
    checkpoint()
    for item in summary:
        if item["status"] != "pending":
            continue
        if lookup.stop:
            break
        folder = output / f"row_{item['row']:04d}"
        folder.mkdir(exist_ok=True)
        path = folder / "result.json"
        for filename in ("search_page.png", "suppliers_1.png", "suppliers_2.png"):
            (folder / filename).unlink(missing_ok=True)
        result = dict(item, suppliers=[], directories=[], attempted_terms=[], blocked=False,
                      exact_match_en=False, screenshot_path="")
        try:
            mol = await asyncio.to_thread(chemist.resolve, item["query"], session)
        except Exception as exc:
            result.update(status="identity_error", error=str(exc)[:400])
        else:
            result.update(molecule=mol, pubchem_cid=mol["cid"], input_smiles=mol["smiles"])
            await lookup.run(mol, result, folder)
        result["checked_at"] = datetime.now(timezone.utc).isoformat()
        item["status"] = result["status"]
        save(path, result)
        checkpoint()
        print(item["row"], result["status"], path, flush=True)
        if lookup.stop:
            if args.manual and lookup.stop == "blocked":
                # No site action is initiated by the application during handoff.
                await page.unroute("**/*", lookup.route)
                await asyncio.to_thread(input, "Complete verification in the browser, then press Enter: ")
                if lookup.stop == "blocked" and await guard.classify(page) == "ready":
                    gate.resume_manual()
                    lookup.stop = lookup.reason = ""
                    await page.route("**/*", lookup.route)
                    # One operator-authorized continuation in the same browser context.
                    # A second interruption leaves the queue paused.
                    result = dict(item, suppliers=[], directories=[], attempted_terms=[],
                                  blocked=False, exact_match_en=False, screenshot_path="",
                                  molecule=mol, pubchem_cid=mol["cid"], input_smiles=mol["smiles"])
                    await lookup.run(mol, result, folder)
                    item["status"] = result["status"]
                    result["checked_at"] = datetime.now(timezone.utc).isoformat()
                    save(path, result)
                    checkpoint()
                    if not lookup.stop:
                        continue
            break
    checkpoint()
    if lookup.stop:
        return 2
    return int(any(row["status"] not in ("matched", "no_verified_match") for row in summary))


async def run(args):
    tasks = list(enumerate(queries(args), 1))[args.start:][:args.limit]
    if not tasks:
        raise ValueError("Empty input range")
    if args.runner == "catalog":
        import catalog
        return await asyncio.to_thread(catalog.run, tasks, args.output_root, save)
    state = Path.home() / ".molavailchecker" / "queue.json"
    with Throttle(state, args.interval, args.hourly, args.daily, args.resume) as gate, chemist.Session() as session:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=args.headless,
                                               executable_path=os.environ.get("MOLAVAIL_CHROMIUM"))
            try:
                context = await browser.new_context(viewport={"width": 1440, "height": 2200},
                                                    accept_downloads=False, service_workers="block")
                page = await context.new_page()
                return await batch(args, page, gate, session, tasks)
            finally:
                await browser.close()


def main(provider="deepseek", runner="fast"):
    try:
        return asyncio.run(run(parse(provider, runner)))
    except (Paused, ValueError, OSError, csv.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
