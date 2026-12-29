import os
import re
import json
from urllib.parse import urljoin, urlparse, parse_qs
import requests
from bs4 import BeautifulSoup

AUT_USER = os.environ.get("AUT_USER", "").strip()
AUT_PASS = os.environ.get("AUT_PASS", "").strip()
WEBHOOK_URL = os.environ.get("N8N_WEBHOOK_URL", "").strip()

CAS_LOGIN_URL = "https://cas.aut.ac.ir/login"
COURSES_URL = "https://courses.aut.ac.ir/my/"


def login_cas(session: requests.Session) -> None:
    headers = {"User-Agent": "Mozilla/5.0"}
    resp = session.get(CAS_LOGIN_URL, params={"service": COURSES_URL}, headers=headers, timeout=30)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    form = soup.find("form")
    action = urljoin(resp.url, form.get("action") if form and form.get("action") else CAS_LOGIN_URL)

    payload = {}
    if form:
        for inp in form.find_all("input"):
            name = inp.get("name")
            if name:
                payload[name] = inp.get("value", "")

    # نام فیلدهای رایج CAS
    user_field = "username" if "username" in payload or not payload else next(
        (k for k in payload if "user" in k.lower()), "username"
    )
    pass_field = "password" if "password" in payload or not payload else next(
        (k for k in payload if "pass" in k.lower()), "password"
    )
    payload[user_field] = AUT_USER
    payload[pass_field] = AUT_PASS

    login_resp = session.post(action, data=payload, headers=headers, timeout=30, allow_redirects=True)
    login_resp.raise_for_status()


def extract_items(html: str, base_url: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    items = []
    seen_urls = set()

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith("#") or href.startswith("javascript:"):
            continue
        full_url = urljoin(base_url, href)
        title = " ".join(a.get_text(" ", strip=True).split())
        if not title:
            continue
        if "course" in full_url or "mod/" in full_url or full_url not in seen_urls:
            seen_urls.add(full_url)
            items.append({"title": title[:200], "url": full_url})

    return items


def main() -> None:
    if not AUT_USER or not AUT_PASS:
        raise RuntimeError("AUT_USER یا AUT_PASS تنظیم نشده است.")

    session = requests.Session()
    login_cas(session)

    resp = session.get(COURSES_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    resp.raise_for_status()

    items = extract_items(resp.text, resp.url)
    course_items = [x for x in items if "course/view.php" in x["url"]]

    print(f"FINAL_URL: {resp.url}")
    print(f"TOTAL_LINKS: {len(items)} | COURSE_LINKS: {len(course_items)}")
    print("SAMPLE_COURSES:", [x["title"] for x in course_items[:15]])

    payload = {
        "mode": "debug_dump_all",
        "final_url": resp.url,
        "total_links": len(items),
        "course_count": len(course_items),
        "courses": course_items[:50],
        "items": items[:50],
    }

    if not WEBHOOK_URL:
        print("N8N_WEBHOOK_URL خالی است.")
        return

    r = session.post(WEBHOOK_URL, json=payload, timeout=30)
    print(f"WEBHOOK_STATUS: {r.status_code}")
    print("WEBHOOK_BODY:", r.text[:400])


if __name__ == "__main__":
    main()
