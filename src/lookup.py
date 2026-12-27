"""Read-only ChemicalBook tools. One browser page, bounded actions, no search retries."""
import asyncio
from urllib.parse import quote, urlsplit

from playwright.async_api import Error as BrowserError

import chemist
import guard
import vision
from throttle import Paused

STOP = {"blocked", "rate_limited"}
SEARCH = "https://www.chemicalbook.com/Search.aspx?keyword="


class Lookup:
    def __init__(self, page, gate, args):
        self.page, self.gate, self.args = page, gate, args
        self.stop = ""
        self.reason = ""
        self.allowed = None
        page.on("response", self.on_response)

    def on_response(self, response):
        if urlsplit(response.url).hostname not in {"www.chemicalbook.com", "chemicalbook.com"}:
            return
        code = response.status
        if code in (429, 503, 401, 403, 407, 412, 451):
            self.stop = "rate_limited" if code in (429, 503) else "blocked"
            self.reason = f"HTTP {code} ({response.request.resource_type})"
            self.gate.pause(self.stop, response.headers.get("retry-after", ""))

    async def route(self, route):
        # Only the scheduler can start a main-frame navigation. No auto-refresh or popups.
        request = route.request
        if request.is_navigation_request() and request.frame == self.page.main_frame:
            if self.allowed != request.url:
                return await route.abort()
            self.allowed = None
        if self.stop:
            return await route.abort()
        await route.fallback()

    async def visit(self, url):
        if self.stop:
            raise guard.PageError(self.stop)
        if self.page.url != "about:blank":
            state = await guard.classify(self.page)
            if state in STOP:
                raise guard.PageError(state)
        await self.gate.wait()
        if self.stop:
            raise guard.PageError(self.stop)
        if self.page.url != "about:blank":
            state = await guard.classify(self.page)
            if state in STOP:
                raise guard.PageError(state)
        self.page._molavail_reason = ""
        self.allowed = url
        try:
            response = await self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await self.page.wait_for_timeout(1200)
            state = self.stop or await guard.classify(self.page, response.status if response else 0)
        except BrowserError:
            state = self.stop or await guard.classify(self.page)
            if state not in STOP:
                state = "unknown"
        finally:
            self.allowed = None
        if state != "ready":
            raise guard.PageError(state)

    async def evidence(self, locator, verify, path, record):
        try:
            png = await guard.capture(self.page, locator, verify)
        except guard.PageError as exc:
            if exc.state in STOP or self.stop:
                raise guard.PageError(self.stop or exc.state)
            record["screenshot_error"] = "unverified_or_unstable"
            return
        if self.stop:
            raise guard.PageError(self.stop)
        path.write_bytes(png)
        record["screenshot_path"] = path.name
        if self.args.vision:
            try:
                record["vision"] = await asyncio.to_thread(
                    vision.review, png, self.args.provider, self.args.model)
            except Exception as exc:
                record["vision_error"] = type(exc).__name__

    async def search(self, mol, term, result, folder):
        result["attempted_terms"].append(term)
        await self.visit(SEARCH + quote(term, safe=""))
        found, locator = await chemist.extract(self.page, mol)
        if not found:
            state = await guard.classify(self.page)
            if self.stop or state != "ready":
                raise guard.PageError(self.stop or state)
            if not await self.page.locator("table.mid:visible").count():
                text = await self.page.locator("body").inner_text()
                if not any(t in text.lower() for t in ("no results", "没有找到", "未找到", "0 results")):
                    raise guard.PageError("unknown")
            return False
        result.update(found, page_url=self.page.url, search_query=term, exact_match_en=True)

        async def verify():
            current, _ = await chemist.extract(self.page, mol)
            return current == found and not self.stop

        await self.evidence(locator, verify, folder / "search_page.png", result)
        return True

    async def directory(self, mol, url, result, folder, index):
        await self.visit(url)
        suppliers, locator = await chemist.extract_suppliers(self.page, mol)
        item = {"url": self.page.url, "status": "verified" if suppliers else "unverified"}
        result["directories"].append(item)
        if not suppliers:
            state = self.stop or await guard.classify(self.page)
            if state != "ready":
                raise guard.PageError(state)
            return

        async def verify():
            current, _ = await chemist.extract_suppliers(self.page, mol)
            return current == suppliers and not self.stop

        if locator is None:
            item["screenshot_error"] = "multiple_tables"
        else:
            await self.evidence(locator, verify, folder / f"suppliers_{index}.png", item)
        for entry in suppliers:
            if entry not in result["suppliers"]:
                result["suppliers"].append(entry)

    async def run(self, mol, result, folder):
        # Bind the identifiers and approved destinations outside the model's control.
        terms = iter(mol["terms"][:self.args.max_terms])
        links = iter(())

        async def search_chemicalbook() -> bool:
            """Query the next approved term once and inspect the returned card."""
            return await self.search(mol, next(terms), result, folder)

        async def extract_suppliers() -> None:
            """Inspect the next identity-linked supplier directory once."""
            i, url = next(links)
            await self.directory(mol, url, result, folder, i)

        actions = {fn.__name__: fn for fn in (search_chemicalbook, extract_suppliers)}
        if self.args.runner == "agent":
            from browser_use import Tools
            tools = Tools()
            for fn in actions.values():
                tools.action(fn.__doc__)(fn)
            actions = {tool.name: tool.function for tool in tools.functions}

        try:
            for _ in mol["terms"][:self.args.max_terms]:
                if await actions["search_chemicalbook"]():
                    result["status"] = "matched"
                    if self.args.directories:
                        links = enumerate(dict.fromkeys(result["supplier_urls"]), 1)
                        for _ in dict.fromkeys(result["supplier_urls"]):
                            await actions["extract_suppliers"]()
                    break
            else:
                result["status"] = "no_verified_match"
            if self.stop:
                raise guard.PageError(self.stop)
        except (guard.PageError, BrowserError, Paused) as exc:
            state = self.stop or getattr(exc, "state", "unknown")
            if state in STOP:
                self.gate.pause(state)
                self.stop = state
            result.update(status=state, blocked=state in STOP, reason=self.reason or getattr(self.page, "_molavail_reason", "") or state)
