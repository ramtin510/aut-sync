import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup

AUT_USER = os.environ.get("AUT_USER", "").strip()
AUT_PASS = os.environ.get("AUT_PASS", "").strip()
WEBHOOK_URL = os.environ.get("N8N_WEBHOOK_URL", "").strip()

BASE_URL = "https://courses.aut.ac.ir"
LOGIN_URL = f"{BASE_URL}/login/index.php"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def extract_course_id(url: str) -> int | None:
    m = re.search(r"[?&]id=(\d+)", url)
    return int(m.group(1)) if m else None


def extract_mod_info(url: str) -> tuple[str, str]:
    m = re.search(r"/mod/([^/]+)/view\.php\?id=(\d+)", url)
    if m:
        return m.group(1), f"{m.group(1)}:{m.group(2)}"
    return "other", url


def login_via_sso(session: requests.Session) -> bool:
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

    sso_resp = session.get(sso_link, headers=HEADERS, timeout=30, allow_redirects=True)
    sso_resp.raise_for_status()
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

    after = session.post(action, data=payload, headers=HEADERS, timeout=30, allow_redirects=True)
    after.raise_for_status()
    return "courses.aut.ac.ir" in after.url and "login/index.php" not in after.url


def fetch_moodle_courses_api(session: requests.Session, sesskey: str, classification: str) -> list[dict]:
    api_url = (
        f"{BASE_URL}/lib/ajax/service.php"
        f"?sesskey={sesskey}&info=core_course_get_enrolled_courses_by_timeline_classification"
    )
    body = [
        {
            "index": 0,
            "methodname": "core_course_get_enrolled_courses_by_timeline_classification",
            "args": {
                "offset": 0,
                "limit": 0,
                "classification": classification,
                "sort": "fullname",
                "customfieldname": "",
                "customfieldvalue": "",
            },
        }
    ]
    r = session.post(api_url, json=body, headers=HEADERS, timeout=30)
    r.raise_for_status()
    data = r.json()
    if isinstance(data, list) and data and not data[0].get("error"):
        return data[0].get("data", {}).get("courses", [])
    return []


def get_latest_term_courses(session: requests.Session) -> list[dict]:
    """دریافت خودکار فقط درس‌های ترم اخیر (اول از API مودل، در صورت خطا از HTML)."""
    sesskey = None
    html_courses = []
    seen_urls = set()
