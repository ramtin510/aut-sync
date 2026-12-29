import os
import time
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup

AUT_USER = os.environ.get("AUT_USER", "").strip()
AUT_PASS = os.environ.get("AUT_PASS", "").strip()
WEBHOOK_URL = os.environ.get("N8N_WEBHOOK_URL", "").strip()

BASE_URL = "https://courses.aut.ac.ir"
LOGIN_URL = f"{BASE_URL}/login/index.php"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def login_via_sso(session: requests.Session) -> bool:
    # ۱. باز کردن صفحه لاگین courses برای پیدا کردن لینک سامانه یکپارچه
    resp = session.get(LOGIN_URL, headers=HEADERS, timeout=30, allow_redirects=True)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    sso_link = None
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        text = a.get_text(" ", strip=True)
        if any(k in href.lower() for k in ["oauth2", "oidc", "accounts.aut.ac.ir", "saml", "cas"]) or "یکپارچه" in text:
            sso_link = urljoin(resp.url, href)
            break

    if not sso_link:
        print("SSO_LINK_NOT_FOUND")
        return False

    print("SSO_LINK:", sso_link)

    # ۲. رفتن به صفحه لاگین accounts.aut.ac.ir
    sso_resp = session.get(sso_link, headers=HEADERS, timeout=30, allow_redirects=True)
    sso_resp.raise_for_status()
    print("SSO_PAGE:", sso_resp.url)

    sso_soup = BeautifulSoup(sso_resp.text, "html.parser")
    form = sso_soup.find("form")
    if not form:
        print("SSO_FORM_NOT_FOUND")
        return False

    action = urljoin(sso_resp.url, form.get("action") or sso_resp.url)
    payload = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        if name:
            payload[name] = inp.get("value", "")

    user_field = next((k for k in payload if "user" in k.lower() or "email" in k.lower()), "username")
    pass_field = next((k for k in payload if "pass" in k.lower()), "password")
    payload[user_field] = AUT_USER
    payload[pass_field] = AUT_PASS

    # ۳. ارسال یوزرنیم و پسورد به سامانه یکپارچه
    after = session.post(action, data=payload, headers=HEADERS, timeout=30, allow_redirects=True)
    after.raise_for_status()
    print("AFTER_SSO_LOGIN:", after.url)

    return "courses.aut.ac.ir" in after.url and "login/index.php" not in after.url


def get_courses(session: requests.Session) -> list[dict]:
    courses = []
    seen = set()

    for path in ["/my/", "/my/courses.php"]:
        resp = session.get(f"{BASE_URL}{path}", headers=HEADERS, timeout=30)
        if resp.status_code != 200:
            continue
        soup = BeautifulSoup(resp.text, "html.parser")
        for a in soup.find_all("a", href=True):
            full_url = urljoin(resp.url, a["href"].strip())
            if "course/view.php?id=" in full_url and full_url not in seen:
                title = " ".join(a.get_text(" ", strip=True).split())
                if title:
                    seen.add(full_url)
                    courses.append({"title": title, "url": full_url})
    return courses


def get_course_items(session: requests.Session, course_url: str) -> list[dict]:
    resp = session.get(course_url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    items = []
    seen = set()
    for a in soup.find_all("a", href=True):
        full_url = urljoin(resp.url, a["href"].strip())
        if "/mod/" in full_url and full_url not in seen:
            title = " ".join(a.get_text(" ", strip=True).split())
            if title:
                seen.add(full_url)
                items.append({"title": title[:200], "url": full_url})
    return items


def main() -> None:
    if not AUT_USER or not AUT_PASS or not WEBHOOK_URL:
        raise RuntimeError("یکی از Secretهای AUT_USER / AUT_PASS / N8N_WEBHOOK_URL خالی است.")

    session = requests.Session()
    ok = login_via_sso(session)
    if not ok:
        print("LOGIN_FAILED")
        return

    courses = get_courses(session)
    print(f"COURSES_FOUND: {len(courses)}")

    result = []
    for c in courses:
        items = get_course_items(session, c["url"])
        result.append({
            "course": c["title"],
            "url": c["url"],
            "items_count": len(items),
            "items": items,
        })
        time.sleep(0.5)

    payload = {
        "mode": "full_dump",
        "courses_count": len(result),
        "courses": result,
    }

    r = requests.post(WEBHOOK_URL, json=payload, timeout=30)
    print("WEBHOOK_STATUS:", r.status_code)


if __name__ == "__main__":
    main()
