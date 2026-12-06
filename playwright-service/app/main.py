import asyncio
import os
import random
import time
from datetime import datetime, timezone
from urllib.parse import urlencode, urlparse

from fastapi import FastAPI
from playwright.async_api import async_playwright
from pydantic import BaseModel, Field

WP_INTERNAL_URL = os.getenv("WP_INTERNAL_URL", "http://wordpress").rstrip("/")
WP_PUBLIC_URL = os.getenv("WP_PUBLIC_URL", "http://localhost:8080").rstrip("/")
PH_KEY = os.getenv("POSTHOG_PROJECT_API_KEY", "")
PH_HOST = os.getenv("POSTHOG_INGEST_HOST", "https://us.i.posthog.com").rstrip("/")

app = FastAPI(title="Playwright runner")


class User(BaseModel):
    username: str
    email: str
    first_name: str = ""
    last_name: str = ""
    gender: str = ""
    phone: str = ""
    city: str = ""
    job: str = ""
    birthdate: str = ""
    persona: str = "reader"
    device: str = "desktop"          # desktop | mobile
    plan: str = "free"
    utm_source: str | None = None
    utm_campaign: str | None = None
    page_views: int = Field(3, ge=1, le=20)


class RunRequest(BaseModel):
    users: list[User]
    concurrency: int = Field(5, ge=1, le=10)
    browse_paths: list[str] | None = None   # None -> tự khám phá link của WordPress


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_capture(url: str) -> bool:
    """Request mà posthog-js gửi event tới PostHog."""
    return url.startswith(PH_HOST) and ("/e/" in url or "/i/v0/e/" in url or "/batch" in url)


async def ph_ready(page, timeout: int = 8000) -> bool:
    """Chờ posthog-js tải xong trong trang."""
    try:
        await page.wait_for_function("() => window.posthog && window.posthog.__loaded === true", timeout=timeout)
        return True
    except Exception:
        return False


IDENTIFY_JS = """([id, props, once, extra]) => {
  if (!window.posthog) return false;
  posthog.identify(id, props, once);
  posthog.capture('lab_user_registered', extra);
  return true;
}"""


async def discover_paths(browser) -> list[str]:
    """Đọc link nội bộ từ trang chủ để mỗi user duyệt các trang khác nhau."""
    ctx = await browser.new_context()
    page = await ctx.new_page()
    page.set_default_timeout(15000)
    host = urlparse(WP_INTERNAL_URL).netloc
    skip = ("wp-login", "wp-admin", "wp-json", "feed", "xmlrpc", "wp-content")
    found = {"/"}
    try:
        for entry in ("/", "/?paged=2"):
            await page.goto(f"{WP_INTERNAL_URL}{entry}", wait_until="domcontentloaded")
            hrefs = await page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
            for h in hrefs:
                u = urlparse(h)
                if u.netloc != host or any(s in u.path for s in skip):
                    continue
                found.add((u.path or "/") + (f"?{u.query}" if u.query else ""))
    except Exception:
        pass
    finally:
        await ctx.close()
    return sorted(found)[:50] or ["/"]


async def run_one(pw, browser, sem: asyncio.Semaphore, user: User, paths: list[str], progress: dict) -> dict:
    async with sem:
        res = {
            "email": user.email,
            "username": user.username,
            "register_status": "unknown",
            "register_error": "",
            "pages_visited": 0,
            "posthog_loaded": False,
            "posthog_requests": 0,
            "posthog_requests_ok": 0,
            "tracking_ok": False,
        }
        ctx_opts = {"locale": "vi-VN", "viewport": {"width": 1280, "height": 800}}
        if user.device == "mobile":
            ctx_opts = {**pw.devices["Pixel 7"], "locale": "vi-VN"}
        ctx = await browser.new_context(**ctx_opts)
        page = await ctx.new_page()
        page.set_default_timeout(15000)

        def on_response(resp):
            if is_capture(resp.url):
                res["posthog_requests"] += 1
                if resp.status < 400:
                    res["posthog_requests_ok"] += 1

        page.on("response", on_response)
        utm = {k: v for k, v in {"utm_source": user.utm_source, "utm_campaign": user.utm_campaign}.items() if v}

        try:
            # 1) Landing page (kèm UTM) -> posthog-js tự gửi $pageview
            landing = "/" + (f"?{urlencode(utm)}" if utm else "")
            await page.goto(f"{WP_INTERNAL_URL}{landing}", wait_until="load")
            res["posthog_loaded"] = await ph_ready(page)
            res["pages_visited"] += 1

            # 2) Đăng ký tài khoản như người dùng thật
            await page.goto(f"{WP_INTERNAL_URL}/wp-login.php?action=register", wait_until="load")
            res["pages_visited"] += 1
            await page.fill("#user_login", user.username)
            await page.fill("#user_email", user.email)
            await page.click("#wp-submit")
            await page.wait_for_load_state("load")
            res["pages_visited"] += 1

            if "checkemail=registered" in page.url:
                res["register_status"] = "registered"
                # 3) Gắn danh tính trong trình duyệt (posthog.identify) + event nghiệp vụ
                if await ph_ready(page):
                    await page.evaluate(
                        IDENTIFY_JS,
                        [
                            user.email,
                            {
                                "email": user.email,
                                "username": user.username,
                                "first_name": user.first_name,
                                "last_name": user.last_name,
                                "gender": user.gender,
                                "phone": user.phone,
                                "city": user.city,
                                "job": user.job,
                                "birthdate": user.birthdate,
                                "persona": user.persona,
                                "device": user.device,
                                "plan": user.plan,
                                "source": "playwright-lab",
                            },
                            utm,
                            {"plan": user.plan, "persona": user.persona},
                        ],
                    )
            else:
                res["register_status"] = "failed"
                err = page.locator("#login_error")
                if await err.count():
                    res["register_error"] = (await err.inner_text()).strip()[:300]

            # 4) Duyệt thêm (page_views - 1) trang ngẫu nhiên
            for path in random.choices(paths, k=max(0, user.page_views - 1)):
                await page.goto(f"{WP_INTERNAL_URL}{path}", wait_until="load")
                res["pages_visited"] += 1
                await page.wait_for_timeout(random.randint(200, 600))

            # 5) Chờ SDK gửi hết event rồi mới đóng trình duyệt
            for _ in range(30):
                if res["posthog_requests_ok"] >= res["pages_visited"]:
                    break
                await page.wait_for_timeout(200)
            res["tracking_ok"] = res["posthog_loaded"] and res["posthog_requests_ok"] >= res["pages_visited"]
        except Exception as exc:  # noqa: BLE001
            res["register_status"] = "error"
            res["register_error"] = str(exc)[:300]
        finally:
            await ctx.close()

        progress["done"] += 1
        if progress["done"] % 25 == 0 or progress["done"] == progress["total"]:
            print(f"[progress] {progress['done']}/{progress['total']}", flush=True)
        return res


@app.get("/health")
def health():
    return {"status": "ok", "posthog_configured": bool(PH_KEY)}


@app.post("/run")
async def run(req: RunRequest):
    t0 = time.perf_counter()
    sem = asyncio.Semaphore(req.concurrency)
    progress = {"done": 0, "total": len(req.users)}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        try:
            paths = req.browse_paths or await discover_paths(browser)
            results = await asyncio.gather(*(run_one(pw, browser, sem, u, paths, progress) for u in req.users))
        finally:
            await browser.close()

    summary: dict[str, int] = {}
    for r in results:
        summary[r["register_status"]] = summary.get(r["register_status"], 0) + 1
    return {
        "count": len(results),
        "summary": summary,
        "posthog_loaded": sum(1 for r in results if r["posthog_loaded"]),
        "tracking_ok": sum(1 for r in results if r["tracking_ok"]),
        "paths_discovered": len(paths),
        "duration_sec": round(time.perf_counter() - t0, 1),
        "results": results,
    }
