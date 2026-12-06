import random
import re
import unicodedata

from faker import Faker
from fastapi import FastAPI, Query

app = FastAPI(title="Faker service")

DOMAINS = ["example.com", "example.org", "example.net"]


def ascii_slug(text: str) -> str:
    """'Nguyễn Đức' -> 'nguyenduc' (username/email WordPress chỉ nhận ASCII)."""
    text = text.replace("đ", "d").replace("Đ", "D")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", text.lower())


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/users")
def users(n: int = Query(5, ge=1, le=100), locale: str = "vi_VN"):
    fake = Faker(locale)
    seen, out = set(), []
    while len(out) < n:
        first, last = fake.first_name(), fake.last_name()
        username = f"{ascii_slug(first)}{ascii_slug(last)}{random.randint(100, 999)}"
        if username in seen:
            continue
        seen.add(username)
        out.append(
            {
                "username": username,
                "email": f"{username}@{random.choice(DOMAINS)}",
                "first_name": first,
                "last_name": last,
                "phone": fake.phone_number(),
                "city": fake.city(),
                "job": fake.job(),
                "birthdate": fake.date_of_birth(minimum_age=18, maximum_age=60).isoformat(),
            }
        )
    return {"count": len(out), "users": out}
