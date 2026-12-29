import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

CAS_START_URL = "https://courses.aut.ac.ir/login/index.php?authCASattras=CASattras"
BASE_URL = "https://courses.aut.ac.ir"

WEBHOOK_URL = os.getenv("N8N_WEBHOOK_URL", "").strip()
COURSE_IDS = [114916]

SEED_FIRST_RUN = False
STATE_FILE = Path("aut_courses_state.json")


def login_cas(username: str, password: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    )

    r = session.get(CAS_START_URL, timeout=25, allow_redirects=True)
    r.raise_for_status()

    soup = BeautifulSoup(r.text, "html.parser")
    form = soup.find("form")
    if not form:
        raise RuntimeError("فرم لاگین در مسیر CAS پیدا نشد.")

    action_url = urljoin(r.url, form.get("action") or "")
    payload = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        if name:
            payload[name] = inp.get("value", "")

    user_keys = [
        k for k in payload if re.search(r"user|login|email|id|code|username", k, re.I)
    ]
    pass_keys = [k for k in payload if re.search(r"pass|pwd", k, re.I)]
    if not user_keys or not pass_keys:
        raise RuntimeError(f"فیلدهای نام کاربری/رمز پیدا نشدند: {list(payload.keys())}")

    payload[user_keys[0]] = username
    payload[pass_keys[0]] = password

    resp = session.post(action_url, data=payload, timeout=25, allow_redirects=True)
    resp.raise_for_status()
    return session


def classify_kind(href: str) -> str:
    if "/mod/resource/" in href:
        return "file_or_pdf"
    if "/mod/folder/" in href:
        return "folder"
    if "/mod/forum/" in href:
        return "forum_announcement"
    if "/mod/assign/" in href:
        return "assignment"
    if "/mod/url/" in href:
        return "link"
    return "activity"


def fetch_overview(session: requests.Session, course_id: int) -> dict:
    url = f"{BASE_URL}/course/overview.php?id={course_id}"
    resp = session.get(url, timeout=25, allow_redirects=True)
    resp.raise_for_status()

    if any(k in resp.url.lower() for k in ["login/index.php", "cas", "accounts.aut.ac.ir"]):
        raise RuntimeError(f"نشست برای درس {course_id} معتبر نیست ({resp.url}).")

    soup = BeautifulSoup(resp.text, "html.parser")
    page_title = (
        soup.title.string.strip()
        if soup.title and soup.title.string
        else f"Course {course_id}"
    )

    items = []
    for a in soup.select("a[href]"):
        href = a.get("href", "").strip()
        text = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not text or len(text) < 2:
            continue
        if any(
            k in href
            for k in [
                "/mod/resource/",
                "/mod/assign/",
                "/mod/forum/",
                "/mod/folder/",
                "/mod/url/",
                "/mod/page/",
            ]
        ):
            full_url = urljoin(BASE_URL, href)
            uid = hashlib.sha256(f"{course_id}|{full_url}|{text}".encode()).hexdigest()[:16]
            items.append(
                {
                    "id": uid,
                    "kind": classify_kind(href),
                    "title": text,
                    "url": full_url,
                }
            )

    deduped = {it["id"]: it for it in items}
    return {
        "course_id": course_id,
        "course_title": page_title,
        "url": url,
        "items": list(deduped.values()),
    }


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"initialized": False, "seen_ids": []}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main() -> None:
    username = os.getenv("AUT_USER", "").strip()
    password = os.getenv("AUT_PASS", "")
    if not username or not password:
        raise RuntimeError("AUT_USER یا AUT_PASS تنظیم نشده است.")

    session = login_cas(username, password)
    state = load_state()
    seen = set(state.get("seen_ids", []))

    courses_payload = []
    total_new = 0

    for cid in COURSE_IDS:
        data = fetch_overview(session, cid)
        new_items = []
        for it in data["items"]:
            if it["id"] not in seen:
                new_items.append(it)
                seen.add(it["id"])

        if new_items:
            total_new += len(new_items)
            courses_payload.append(
                {
                    "course_id": cid,
                    "course_title": data["course_title"],
                    "url": data["url"],
                    "new_items": new_items,
                }
            )

    if not state.get("initialized") and SEED_FIRST_RUN:
        state["initialized"] = True
        state["seen_ids"] = list(seen)
        save_state(state)
        print(f"وضعیت اولیه ذخیره شد ({len(seen)} مورد). چیزی به Webhook فرستاده نشد.")
        return

    if total_new == 0:
        print("مورد جدیدی پیدا نشد.")
        return

    if not WEBHOOK_URL:
        raise RuntimeError("N8N_WEBHOOK_URL تنظیم نشده است.")

    payload = {
        "source": "courses.aut.ac.ir/overview",
        "total_new": total_new,
        "courses": courses_payload,
    }
    r = requests.post(WEBHOOK_URL, json=payload, timeout=25)
    r.raise_for_status()

    state["initialized"] = True
    state["seen_ids"] = list(seen)
    save_state(state)
    print(f"ارسال شد: {total_new} مورد جدید به Webhook.")


if __name__ == "__main__":
    main()
