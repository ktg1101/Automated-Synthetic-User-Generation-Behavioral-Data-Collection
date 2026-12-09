"""Playwright runner: mô phỏng người mua hàng trên website apple-shop (Next.js / Vercel).

Mỗi user giả đi một hành trình theo `persona`:
  window_shopper : xem trang chủ, lướt danh mục, mở 1-2 sản phẩm, không mua
  researcher     : tìm kiếm, lọc danh mục, mở 2-3 sản phẩm, đôi khi thêm 1 món vào giỏ
  buyer          : như trên + thêm 1-3 món vào giỏ, mở giỏ hàng, chỉnh số lượng, bấm "Tiến hành thanh toán"
                   (nếu request có place_order=true: gửi thêm một đơn hàng thử tới POST /api/orders)

Lưu ý về website (đã kiểm tra trong mã nguồn apple-shop):
  * Không có đăng ký/đăng nhập, nên không có bước "register".
  * PostHog chỉ được khởi tạo lần đầu khi người dùng thêm sản phẩm vào giỏ (src/lib/analytics.ts).
  * posthog-js dạng module KHÔNG gắn `window.posthog`, nên không gọi identify() trong trang được.
    Danh tính (`$identify`) được gửi qua API capture của PostHog sau khi đặt đơn.
"""
import asyncio
import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlencode

from fastapi import FastAPI
from playwright.async_api import async_playwright
from pydantic import BaseModel, Field

SHOP_URL = os.getenv("SHOP_URL", "https://apple-shop-cyan.vercel.app").rstrip("/")
PH_KEY = os.getenv("POSTHOG_PROJECT_API_KEY", "")
PH_HOST = os.getenv("POSTHOG_INGEST_HOST", "https://us.i.posthog.com").rstrip("/")
CART_KEY = "northern-cart"          # localStorage key của giỏ hàng (cart-provider.tsx)
# Dấu hiệu gắn vào User-Agent để lọc traffic giả trong PostHog:
#   HogQL: properties.$raw_user_agent LIKE '%PlaywrightLab%'
LAB_UA_SUFFIX = "PlaywrightLab/1.0"
MASK_AUTOMATION_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'userAgentData', { get: () => undefined });
"""

app = FastAPI(title="Playwright runner (apple-shop)")


class User(BaseModel):
    username: str
    email: str
    first_name: str = ""
    last_name: str = ""
    phone: str = ""
    city: str = ""
    address: str = ""
    job: str = ""
    birthdate: str = ""
    persona: str = "researcher"             # window_shopper | researcher | buyer
    device: str = "desktop"                 # desktop | mobile
    preferred_category: str | None = None   # MacBook | Mac mini | Mac Studio | Phụ kiện
    search_term: str | None = None
    utm_source: str | None = None
    utm_campaign: str | None = None
    page_views: int = Field(4, ge=1, le=20)  # ngân sách số trang xem sản phẩm/danh mục
    dwell_ms: int = Field(1200, ge=0, le=15000)


class RunRequest(BaseModel):
    users: list[User]
    concurrency: int = Field(3, ge=1, le=10)
    # Mặc định KHÔNG đặt đơn: POST /api/orders ghi vào Supabase / gọi webhook n8n của website thật.
    place_order: bool = False
    flush_wait_ms: int = Field(4000, ge=0, le=20000)   # posthog-js gom batch ~3 s trước khi gửi
    # posthog-js MẶC ĐỊNH BỎ event nếu nhận ra trình duyệt tự động (navigator.webdriver, brand
    # "HeadlessChrome" trong userAgentData, UA chứa "HeadlessChrome"). Bật mask_automation để
    # event của user giả được ghi nhận như người thật.
    mask_automation: bool = True


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_capture(url: str) -> bool:
    """Request mà posthog-js gửi event tới PostHog."""
    return url.startswith(PH_HOST) and ("/e/" in url or "/i/v0/e/" in url or "/batch" in url)


DOC_HEIGHT_JS = "() => Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0)"
SCROLL_STATE_JS = "() => [window.pageYOffset, window.innerHeight, Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0)]"
READ_CART_JS = "(k) => { try { return JSON.parse(localStorage.getItem(k) || '[]'); } catch (e) { return []; } }"
ANON_ID_JS = """() => {
  for (const k of Object.keys(localStorage)) {
    const m = k.match(/^ph_(.+)_posthog$/);
    if (!m) continue;
    try { const d = JSON.parse(localStorage.getItem(k)); if (d && d.distinct_id) return [m[1], d.distinct_id]; } catch (e) {}
  }
  return null;
}"""

# persona -> (tỷ lệ cuộn tối thiểu, tối đa) so với chiều cao có thể cuộn
SCROLL_PROFILE = {"window_shopper": (0.3, 0.7), "researcher": (0.5, 0.9), "buyer": (0.4, 0.8)}
PERSONA = {
    #                p_search p_category products   add_prob
    "window_shopper": (0.15, 0.70, (1, 2), 0.0),
    "researcher":     (0.50, 0.80, (2, 3), 0.35),
    "buyer":          (0.30, 0.90, (2, 4), 0.85),
}


class Journey:
    """Trạng thái một hành trình của một user (một browser context)."""

    def __init__(self, page, user: User, res: dict):
        self.page, self.user, self.res = page, user, res

    # ---- tiện ích ---------------------------------------------------------
    def warn(self, msg: str):
        self.res["warnings"].append(msg[:200])

    async def press(self, locator):
        """Click (desktop) hoặc tap (mobile) một phần tử, cuộn tới nó trước."""
        await locator.scroll_into_view_if_needed(timeout=8000)
        if self.user.device == "mobile":
            await locator.tap(timeout=8000)
        else:
            await locator.click(timeout=8000)
        self.res["interactions"] += 1

    async def scroll(self):
        """Cuộn trang như người thật, độ sâu theo persona. Ghi lại độ sâu lớn nhất đạt được."""
        page = self.page
        y, vh, total = await page.evaluate(SCROLL_STATE_JS)
        max_scroll = max(0, total - vh)
        lo, hi = SCROLL_PROFILE.get(self.user.persona, (0.3, 0.8))
        target, pos = max_scroll * random.uniform(lo, hi), 0
        while pos < target:
            step = random.randint(200, 450)
            await page.evaluate("(s) => window.scrollBy(0, s)", step)
            pos += step
            await page.wait_for_timeout(random.randint(120, 320))
        y, vh, total = await page.evaluate(SCROLL_STATE_JS)
        depth = 100.0 if total <= vh else min(100.0, (y + vh) / total * 100)
        self.res["max_scroll_pct"] = round(max(self.res["max_scroll_pct"], depth), 1)
        if self.user.dwell_ms:
            await page.wait_for_timeout(int(self.user.dwell_ms * random.uniform(0.6, 1.4)))

    async def cart(self) -> list[dict]:
        return await self.page.evaluate(READ_CART_JS, CART_KEY)

    async def step(self, name: str, coro):
        """Chạy một bước; lỗi của bước chỉ thành cảnh báo, không làm hỏng cả hành trình."""
        try:
            return await coro
        except Exception as exc:  # noqa: BLE001
            self.warn(f"{name}: {str(exc).splitlines()[0]}")
            return None

    # ---- các bước ---------------------------------------------------------
    async def landing(self):
        utm = {k: v for k, v in {"utm_source": self.user.utm_source, "utm_campaign": self.user.utm_campaign}.items() if v}
        await self.page.goto(f"{SHOP_URL}/" + (f"?{urlencode(utm)}" if utm else ""), wait_until="load")
        self.res["pages_visited"] += 1
        await self.scroll()

    async def open_category(self, name: str):
        link = self.page.get_by_role("link", name=name, exact=True).first
        await self.press(link)
        await self.page.wait_for_url(re.compile(r"/shop\?category="), timeout=10000)
        self.res["pages_visited"] += 1
        self.res["categories_viewed"].append(name)
        await self.scroll()

    async def go_shop(self):
        """Vào /shop qua nút 'Khám phá Mac' trên trang chủ (hoặc goto nếu không thấy)."""
        btn = self.page.get_by_role("link", name=re.compile("Khám phá Mac"))
        if await btn.count():
            await self.press(btn.first)
            await self.page.wait_for_url(re.compile(r"/shop$|/shop\?"), timeout=10000)
        else:
            await self.page.goto(f"{SHOP_URL}/shop", wait_until="load")
        self.res["pages_visited"] += 1
        await self.scroll()

    async def search(self, term: str):
        await self.press(self.page.get_by_role("button", name="Tìm kiếm"))
        box = self.page.locator('input[name="q"]')
        await box.fill(term, timeout=8000)
        async with self.page.expect_navigation(timeout=10000):
            await box.press("Enter")
        self.res["pages_visited"] += 1
        self.res["searches"].append(term)
        await self.scroll()

    async def open_product(self) -> bool:
        """Mở một sản phẩm bất kỳ trong danh sách đang hiển thị. Trả False nếu danh sách trống."""
        links = self.page.locator('a[href^="/products/"]')
        n = await links.count()
        if n == 0:
            return False
        hrefs = [await links.nth(i).get_attribute("href") or "" for i in range(n)]
        viewed = set(self.res["products_viewed"])
        fresh = [i for i, h in enumerate(hrefs) if h.rsplit("/", 1)[-1] not in viewed]
        if not fresh:
            return False                              # không còn sản phẩm mới để xem: dừng như người thật
        idx = random.choice(fresh)
        href = hrefs[idx]
        await self.press(links.nth(idx))
        await self.page.wait_for_url(re.compile(r"/products/"), timeout=10000)
        self.res["pages_visited"] += 1
        self.res["products_viewed"].append((href or "").rsplit("/", 1)[-1])
        await self.scroll()
        return True

    async def add_from_product_page(self) -> bool:
        before = sum(i.get("quantity", 0) for i in await self.cart())
        await self.press(self.page.get_by_role("button", name="Thêm vào giỏ hàng", exact=True))
        await self.page.wait_for_timeout(700)
        after = sum(i.get("quantity", 0) for i in await self.cart())
        if after > before:
            self.res["cart_adds"] += 1
            return True
        self.warn("add_to_cart: giỏ hàng không tăng sau khi bấm")
        return False

    async def add_from_listing(self) -> bool:
        before = sum(i.get("quantity", 0) for i in await self.cart())
        buttons = self.page.get_by_role("button", name="Thêm vào giỏ", exact=True)
        n = await buttons.count()
        if n == 0:
            return False
        await self.press(buttons.nth(random.randrange(n)))
        await self.page.wait_for_timeout(700)
        after = sum(i.get("quantity", 0) for i in await self.cart())
        if after > before:
            self.res["cart_adds"] += 1
            return True
        return False

    async def back_to_list(self, list_url: str):
        await self.page.go_back(wait_until="load")
        if not await self.page.locator('a[href^="/products/"]').count():
            await self.page.goto(list_url, wait_until="load")

    async def view_cart(self):
        """Mở ngăn kéo giỏ hàng rồi sang trang /cart; chỉnh số lượng như người mua thật."""
        await self.press(self.page.get_by_role("button", name="Mở giỏ hàng"))
        await self.page.wait_for_timeout(500)
        to_cart = self.page.locator('aside a[href="/cart"]')
        if await to_cart.count():
            await self.press(to_cart.first)
            await self.page.wait_for_url(re.compile(r"/cart$"), timeout=10000)
        else:
            await self.page.goto(f"{SHOP_URL}/cart", wait_until="load")
        self.res["pages_visited"] += 1
        await self.scroll()
        if random.random() < 0.4:
            await self.press(self.page.get_by_role("button", name="+", exact=True).first)
            await self.page.wait_for_timeout(400)
        items = await self.cart()
        if len(items) > 1 and random.random() < 0.15:
            await self.press(self.page.get_by_role("button", name="Xóa").first)
            await self.page.wait_for_timeout(400)

    async def checkout_click(self):
        await self.press(self.page.get_by_role("button", name="Tiến hành thanh toán"))
        await self.page.wait_for_timeout(500)
        self.res["checkout_clicked"] = True


def _post_json(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


async def place_order(j: Journey, items: list[dict]):
    """Gửi một đơn hàng thử tới POST /api/orders (endpoint của website)."""
    u = j.user
    total = sum(i["price"] * i["quantity"] for i in items)
    payload = {
        "items": items,
        "total": total,
        "customer": {"name": f"{u.first_name} {u.last_name}".strip(), "email": u.email,
                     "phone": u.phone, "city": u.city, "address": u.address},
        "meta": {"source": "playwright-lab", "synthetic": True},
    }
    resp = await j.page.request.post(f"{SHOP_URL}/api/orders", data=payload)
    j.res["order_http_status"] = resp.status
    j.res["order_status"] = "placed" if resp.status in (200, 201) else "failed"
    j.res["order_total"] = total
    if j.res["order_status"] == "failed":
        j.warn(f"order: HTTP {resp.status}")


async def identify_after_order(j: Journey):
    """Nối id ẩn danh của trình duyệt với email bằng $identify, rồi ghi event lab_order_placed.

    posthog-js dạng module không gắn window.posthog nên không gọi identify() trong trang được;
    ta đọc distinct_id/token từ localStorage rồi gọi API capture của PostHog.
    """
    found = await j.page.evaluate(ANON_ID_JS)
    if not found:
        j.res["identify_status"] = "no_anon_id"   # PostHog chưa khởi tạo trong trang (chưa có add_to_cart?)
        return
    token, anon = found
    u = j.user
    person = {"email": u.email, "username": u.username, "first_name": u.first_name, "last_name": u.last_name,
              "phone": u.phone, "city": u.city, "job": u.job, "birthdate": u.birthdate,
              "persona": u.persona, "device": u.device, "source": "playwright-lab"}
    base = {"api_key": token, "timestamp": now_iso()}
    s1 = await asyncio.to_thread(_post_json, f"{PH_HOST}/i/v0/e/", {
        **base, "event": "$identify", "distinct_id": u.email,
        "properties": {"$anon_distinct_id": anon, "$set": person}})
    s2 = await asyncio.to_thread(_post_json, f"{PH_HOST}/i/v0/e/", {
        **base, "event": "lab_order_placed", "distinct_id": u.email,
        "properties": {"order_value": j.res["order_total"], "items_count": sum(i["quantity"] for i in j.res["cart_items"]),
                       "persona": u.persona, "device": u.device,
                       "utm_source": u.utm_source, "utm_campaign": u.utm_campaign}})
    ok = s1 < 300 and s2 < 300
    j.res["identify_status"] = "identified" if ok else f"failed({s1},{s2})"


async def run_one(pw, browser, sem: asyncio.Semaphore, user: User, req: RunRequest, progress: dict) -> dict:
    async with sem:
        res = {
            "email": user.email, "username": user.username,
            "persona": user.persona, "device": user.device,
            "journey_status": "unknown", "journey_error": "", "warnings": [],
            "pages_visited": 0, "interactions": 0, "max_scroll_pct": 0.0,
            "categories_viewed": [], "searches": [], "products_viewed": [],
            "cart_adds": 0, "cart_items": [], "cart_total": 0, "checkout_clicked": False,
            "order_status": "not_requested", "order_http_status": None, "order_total": 0,
            "identify_status": "skipped",
            "posthog_loaded": False, "posthog_requests": 0, "posthog_requests_ok": 0, "tracking_ok": None,
        }
        ctx_opts = {"locale": "vi-VN", "viewport": {"width": 1280, "height": 800}}
        if user.device == "mobile":
            ctx_opts = {**pw.devices["Pixel 7"], "locale": "vi-VN"}
        base_ua = ctx_opts.get("user_agent") or (
            f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{browser.version} Safari/537.36")
        ctx_opts["user_agent"] = f"{base_ua.replace('HeadlessChrome', 'Chrome')} {LAB_UA_SUFFIX}"
        ctx = await browser.new_context(**ctx_opts)
        if req.mask_automation:
            await ctx.add_init_script(MASK_AUTOMATION_JS)
        page = await ctx.new_page()
        page.set_default_timeout(15000)

        def on_response(resp):
            if is_capture(resp.url):
                res["posthog_requests"] += 1
                if resp.status < 400:
                    res["posthog_requests_ok"] += 1

        page.on("response", on_response)
        j = Journey(page, user, res)
        p_search, p_cat, (n_lo, n_hi), p_add = PERSONA.get(user.persona, PERSONA["researcher"])
        n_products = min(random.randint(n_lo, n_hi), max(1, user.page_views - 2))

        try:
            await j.landing()                                    # lỗi ở đây = hỏng cả hành trình
            await j.step("go_shop", j.go_shop())
            if random.random() < p_cat:
                cat = user.preferred_category or random.choice(["MacBook", "Mac mini", "Mac Studio", "Phụ kiện"])
                await j.step(f"category:{cat}", j.open_category(cat))
            if user.search_term and random.random() < p_search:
                await j.step("search", j.search(user.search_term))

            list_url = page.url
            for k in range(n_products):
                opened = await j.step("open_product", j.open_product())
                if not opened:
                    break
                if random.random() < p_add:
                    await j.step("add_to_cart", j.add_from_product_page())
                if k < n_products - 1:
                    await j.step("back", j.back_to_list(list_url))

            if user.persona == "buyer" and res["cart_adds"] == 0:     # người mua phải có ít nhất một món
                await j.step("back", j.back_to_list(list_url))
                await j.step("add_from_listing", j.add_from_listing())

            if res["cart_adds"] > 0 and user.persona in ("buyer", "researcher") and (user.persona == "buyer" or random.random() < 0.5):
                await j.step("view_cart", j.view_cart())
                if user.persona == "buyer":
                    await j.step("checkout_click", j.checkout_click())

            res["cart_items"] = (await j.cart()) if res["cart_adds"] else []
            res["cart_total"] = sum(i["price"] * i["quantity"] for i in res["cart_items"])

            if req.place_order and user.persona == "buyer" and res["cart_items"]:
                await j.step("place_order", place_order(j, res["cart_items"]))

            # Chờ SDK gửi hết batch (chỉ khi có event để gửi)
            if res["cart_adds"] and req.flush_wait_ms:
                await page.wait_for_timeout(req.flush_wait_ms)
            if res["order_status"] == "placed" and PH_KEY:
                await j.step("identify", identify_after_order(j))
            elif res["order_status"] == "placed":
                res["identify_status"] = "no_posthog_key"

            res["journey_status"] = "completed"
        except Exception as exc:  # noqa: BLE001
            res["journey_status"] = "error"
            res["journey_error"] = str(exc).splitlines()[0][:300]
        finally:
            await ctx.close()

        res["posthog_loaded"] = res["posthog_requests"] > 0
        if res["posthog_requests_ok"] > 0:
            res["tracking_ok"] = True
        elif res["cart_adds"] > 0:
            res["tracking_ok"] = False      # đã thêm vào giỏ mà không thấy request PostHog nào thành công
        # Tương thích tên cũ (workflow n8n cũ đọc register_status / register_error)
        res["register_status"] = res["journey_status"]
        res["register_error"] = res["journey_error"]

        progress["done"] += 1
        if progress["done"] % 25 == 0 or progress["done"] == progress["total"]:
            print(f"[progress] {progress['done']}/{progress['total']}", flush=True)
        return res


@app.get("/health")
def health():
    return {"status": "ok", "shop_url": SHOP_URL, "posthog_configured": bool(PH_KEY), "posthog_host": PH_HOST}


@app.post("/run")
async def run(req: RunRequest):
    t0 = time.perf_counter()
    sem = asyncio.Semaphore(req.concurrency)
    progress = {"done": 0, "total": len(req.users)}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        try:
            results = await asyncio.gather(*(run_one(pw, browser, sem, u, req, progress) for u in req.users))
        finally:
            await browser.close()

    summary: dict[str, int] = {}
    for r in results:
        summary[r["journey_status"]] = summary.get(r["journey_status"], 0) + 1
    return {
        "count": len(results),
        "summary": summary,
        "shop_url": SHOP_URL,
        "orders_placed": sum(1 for r in results if r["order_status"] == "placed"),
        "cart_adds": sum(r["cart_adds"] for r in results),
        "posthog_loaded": sum(1 for r in results if r["posthog_loaded"]),
        "tracking_ok": sum(1 for r in results if r["tracking_ok"] is True),
        "interactions": sum(r["interactions"] for r in results),
        "duration_sec": round(time.perf_counter() - t0, 1),
        "results": results,
    }
