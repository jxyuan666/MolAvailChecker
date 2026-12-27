"""Fail closed before handing a ChemicalBook result image to storage or a model."""

from contextlib import suppress
from urllib.parse import urlsplit


class PageError(Exception):
    def __init__(self, state: str):
        self.state = state
        super().__init__(state)


# 'ready' permits a separate identity and supplier check. It is not a match.
_CHECK = r"""() => {
    if (!document.body || document.readyState === 'loading') return 'unknown';
    const text = document.title + '\n' + document.body.innerText;
    if (/访问过于频繁|操作频繁|请求过多|访问频繁|稍后再试|too many requests|rate limit/i.test(text))
        return 'rate_limited:text';
    const challenge = /captcha|challenge|geetest|turnstile|人机|验证码|安全验证|滑块|访问验证|请完成验证|身份验证|验证您|异常访问|访问受限|请先登录|请登录后|access denied|verify (?:that )?you|security check|checking your browser|are you (?:a )?robot|just a moment|unusual traffic|automated requests/i;
    if (challenge.test(text)) return 'blocked:verification_or_login_text';
    if (/\/(captcha|challenge|verify|login|signin|securitycheck)/i.test(location.pathname))
        return 'blocked:restricted_path';
    const visible = el => {
        const style = getComputedStyle(el);
        return el.getClientRects().length && style.visibility !== 'hidden'
            && style.visibility !== 'collapse' && style.opacity !== '0';
    };
    for (const el of document.body.querySelectorAll('*')) {
        const attrs = ['id','class','src','alt','title','aria-label','placeholder']
            .map(k => el.getAttribute(k) || '').join(' ');
        if (challenge.test(attrs) && visible(el)) return 'blocked:verification_element';
        if (el.matches('iframe, frame, object, embed, dialog[open], [role=dialog], [aria-modal=true], input[type=password]')
            || /overlay|backdrop|modal|mask|遮罩/i.test(attrs)) {
            if (visible(el)) {
                if (el.matches('iframe, frame, object, embed')) return 'blocked:embedded_content';
                if (el.matches('input[type=password]')) return 'blocked:login_form';
                return 'blocked:dialog_or_overlay';
            }
        }
    }
    return document.body.innerText.trim() ? 'ready' : 'unknown';
}"""


async def classify(page, status=200) -> str:
    if status == 429:
        return "rate_limited"
    if status in (401, 403, 407, 412, 451):
        return "blocked"
    try:
        url = page.url
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc.lower() not in {"chemicalbook.com", "www.chemicalbook.com"}:
            return "unknown"
        verdict = await page.evaluate(_CHECK)
        state, _, reason = verdict.partition(":")
        if reason:
            page._molavail_reason = reason
        if state in ("blocked", "rate_limited"):
            return state
        if state == "ready" and url == page.url and status == 200:
            return "ready"
    except Exception:
        # Navigation, lost execution context, invalid URL or closed page.
        pass
    return "unknown"


# Reject short-lived DOM changes too, even if an overlay is gone by the
# post-check. Never hide elements, dismiss dialogs or modify the site's UI.
_WATCH = """el => {
    const doc = el.ownerDocument;
    const guard = {changed:false, el};
    const observer = new MutationObserver(() => { guard.changed = true; });
    observer.observe(doc, {subtree:true, childList:true, characterData:true, attributes:true});
    guard.stop = () => observer.disconnect();
    return guard;
}"""

_CLEAR = """guard => {
    const el = guard.el;
    if (guard.changed || !el.isConnected || el.ownerDocument !== document ||
        el.matches('html, body') || el.querySelector('iframe, object, embed, canvas, video'))
        return false;
    const box = el.getBoundingClientRect();
    if (box.width <= 0 || box.height <= 0 || box.x < 0 || box.y < 0 ||
        box.right > innerWidth || box.bottom > innerHeight) return false;
    for (const other of document.querySelectorAll('body *')) {
        if (el.contains(other) || other.contains(el)) continue;
        const style = getComputedStyle(other);
        if (!['absolute','fixed','sticky'].includes(style.position) ||
            style.visibility === 'hidden' || style.opacity === '0') continue;
        const r = other.getBoundingClientRect();
        if (r.width && r.height && r.left < box.right && r.right > box.left &&
            r.top < box.bottom && r.bottom > box.top) return false;
    }
    for (const x of [0.1, 0.5, 0.9]) for (const y of [0.1, 0.5, 0.9]) {
        if (!el.contains(document.elementFromPoint(box.x+x*box.width, box.y+y*box.height))) return false;
    }
    return true;
}"""


async def _require_ready(page):
    state = await classify(page)
    if state != "ready":
        raise PageError(state)


async def capture(page, locator, verify) -> bytes:
    """Return a verified result element PNG in memory. Never save a fallback."""
    guard = None
    try:
        await _require_ready(page)
        url = page.url
        await locator.scroll_into_view_if_needed(timeout=5000)
        guard = await locator.evaluate_handle(_WATCH, timeout=5000)

        async def check():
            await _require_ready(page)
            if await verify() is not True:
                raise PageError("unknown")
            if page.url != url or not await guard.evaluate(_CLEAR):
                raise PageError("unknown")

        await check()
        image = await locator.screenshot(type="png", caret="initial", timeout=5000)
        await check()
        if not image.startswith(b"\x89PNG\r\n\x1a\n"):
            raise PageError("unknown")
        return image
    except PageError:
        raise
    except Exception as exc:
        state = await classify(page)
        raise PageError("unknown" if state == "ready" else state) from exc
    finally:
        if guard is not None:
            with suppress(Exception):
                await guard.evaluate("guard => guard.stop()")
            with suppress(Exception):
                await guard.dispose()
