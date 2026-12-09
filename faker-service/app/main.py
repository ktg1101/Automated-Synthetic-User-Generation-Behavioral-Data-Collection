"""Faker service: sinh hồ sơ người mua giả cho website apple-shop.

Danh mục và từ khoá bên dưới phản ánh catalog của apple-shop (src/lib/catalog.ts).
Nếu catalog đổi, cập nhật CATEGORIES / SEARCH_TERMS cho khớp.
"""
import random
import re
import unicodedata

from faker import Faker
from fastapi import FastAPI, HTTPException, Query

app = FastAPI(title="Faker service")

DOMAINS = ["example.com", "example.org", "example.net"]

# (giá trị, trọng số)
DEVICES = [("desktop", 65), ("mobile", 35)]
PERSONAS = [("window_shopper", 45), ("researcher", 35), ("buyer", 20)]
CATEGORIES = [("MacBook", 40), ("Mac mini", 20), ("Mac Studio", 10), ("Phụ kiện", 30)]
SEARCH_TERMS = ["MacBook", "MacBook Pro", "MacBook Air", "Mac mini", "Mac Studio", "Keyboard", "SSD", "Magic"]
UTM_SOURCES = [None, "facebook", "google", "zalo", "newsletter"]
UTM_CAMPAIGNS = [None, "launch_2026", "retarget_q4", "brand"]
# Số trang xem sản phẩm/danh mục theo persona (min, max)
PAGE_VIEWS = {"window_shopper": (2, 4), "researcher": (3, 6), "buyer": (4, 7)}
PERSONA_NAMES = {p for p, _ in PERSONAS}
DEVICE_NAMES = {d for d, _ in DEVICES}


def pick(weighted):
    values, weights = zip(*weighted)
    return random.choices(values, weights=weights, k=1)[0]


def ascii_slug(text: str) -> str:
    """'Nguyễn Đức' -> 'nguyenduc' (username/email chỉ dùng ASCII)."""
    text = text.replace("đ", "d").replace("Đ", "D")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", text.lower())


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/users")
def users(
    n: int = Query(5, ge=1, le=100),
    locale: str = "vi_VN",
    persona: str | None = Query(None, description="Ép tất cả user về một persona: window_shopper | researcher | buyer"),
    device: str | None = Query(None, description="Ép thiết bị: desktop | mobile"),
):
    if persona is not None and persona not in PERSONA_NAMES:
        raise HTTPException(422, f"persona phải là một trong {sorted(PERSONA_NAMES)}")
    if device is not None and device not in DEVICE_NAMES:
        raise HTTPException(422, f"device phải là một trong {sorted(DEVICE_NAMES)}")

    fake = Faker(locale)
    seen, out = set(), []
    while len(out) < n:
        first, last = fake.first_name(), fake.last_name()
        username = f"{ascii_slug(first)}{ascii_slug(last)}{random.randint(100, 999)}"
        if username in seen:
            continue
        seen.add(username)
        p = persona or pick(PERSONAS)
        lo, hi = PAGE_VIEWS[p]
        out.append(
            {
                "username": username,
                "email": f"{username}@{random.choice(DOMAINS)}",
                "first_name": first,
                "last_name": last,
                "phone": fake.phone_number(),
                "city": fake.city(),
                "address": fake.street_address(),
                "job": fake.job(),
                "birthdate": fake.date_of_birth(minimum_age=18, maximum_age=60).isoformat(),
                # --- hành vi mua sắm (dùng bởi playwright-service) ---
                "persona": p,
                "device": device or pick(DEVICES),
                "preferred_category": pick(CATEGORIES),
                "search_term": random.choice(SEARCH_TERMS) if random.random() < 0.6 else None,
                "utm_source": random.choice(UTM_SOURCES),
                "utm_campaign": random.choice(UTM_CAMPAIGNS),
                "page_views": random.randint(lo, hi),
            }
        )
    return {"count": len(out), "users": out}
