"""One browser per worker process, never share a context between shipments."""
import os
from contextlib import contextmanager, ExitStack
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime


class BrowserPool:
    def __init__(self, limit):
        self.limit = limit
        self.office = False
        self.stack = ExitStack()
        self.browser = None

    def close(self):
        self.browser = None
        self.stack.close()

    def acquire(self, options):
        if (not self.browser or self.uses >= self.limit or self.options != options
                or not self.browser.is_connected()):
            self.close()
            from patchright.sync_api import sync_playwright
            runtime = self.stack.enter_context(sync_playwright())
            self.browser = runtime.chromium.launch(**options)
            self.stack.callback(self.browser.close)
            self.options, self.uses = options, 0
        self.uses += 1
        return self.browser


# Only the dedicated single-threaded worker enables reuse. CLI/office checks stay independent.
pool = BrowserPool(1)


@contextmanager
def browser_session(carrier, channel=None):
    args = ["--no-sandbox", "--window-position=4000,4000"]
    if os.environ.get(carrier + "_DISABLE_HTTP2", os.environ.get("UPS_DISABLE_HTTP2")) == "1":
        args.append("--disable-http2")
    if pool.office:
        channel = "chrome"
        args = []
    options = {"headless": False, "args": args}
    if channel:
        options["channel"] = channel
    try:
        yield pool.acquire(options)
    except BaseException:
        pool.close()
        raise
    finally:
        if pool.browser is not None and pool.uses >= pool.limit:
            pool.close()


def close_context(context):
    if pool.limit > 1:
        context.close()


def page_block(number, page, responses):
    """Classify explicit refusals. Never treat a successful HTTP status as a valid scan."""
    for response in responses:
        if getattr(response, "status", None) == 429:
            header = getattr(response, "headers", {}).get("retry-after") or "0"
            try:
                seconds = int(header)
            except ValueError:
                try:
                    seconds = int((parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds())
                except (ValueError, TypeError, OverflowError):
                    seconds = 0
            return {"tracking": number, "ok": False, "limited": True, "error": "HTTP 429",
                    "retry_after": max(0, seconds)}
    try:
        body = (page.locator("body").inner_text(timeout=1500) or "").lower()
    except Exception:
        body = ""
    if any(s in body for s in ("verify you are human", "verify you're human", "complete the captcha",
                               "security verification", "人机验证", "please verify you are a human")):
        return {"tracking": number, "ok": False, "error": "verification", "verification": True}
    if "access denied" in body or any(getattr(r, "status", None) == 403 for r in responses):
        return {"tracking": number, "ok": False, "request_rejected": True, "error": "HTTP 403"}
    return None
