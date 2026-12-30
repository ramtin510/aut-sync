import json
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
        print("SSO_LINK_NOT_FOUND | URL:", resp.url, flush=True)
        return False

    sso_resp = session.get(sso_link, headers=HEADERS, timeout=30, allow_redirects=True)
    sso_resp.raise_for_status()
    sso_soup = BeautifulSoup(sso_resp.text, "html.parser")

    form = sso_soup.find("form")
    if not form:
        print("SSO_FORM_NOT_FOUND | URL:", sso_resp.url, flush=True)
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
    print("AFTER_SSO_URL:", after.url, flush=True)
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
    sesskey = None
    html_courses = []
    seen_urls = set()

    for path in ["/my/", "/my/courses.php"]:
        resp = session.get(f"{BASE_URL}{path}", headers=HEADERS, timeout=30)
        if resp.status_code != 200:
            continue
        if not sesskey:
            m = re.search(r'"sesskey"\s*:\s*"([^"]+)"', resp.text)
            if m:
                sesskey = m.group(1)

        soup = BeautifulSoup(resp.text, "html.parser")
        for a in soup.find_all("a", href=True):
            full_url = urljoin(resp.url, a["href"].strip())
            if "course/view.php?id=" in full_url and full_url not in seen_urls:
                title = " ".join(a.get_text(" ", strip=True).split())
                if title:
                    seen_urls.add(full_url)
                    html_courses.append({"title": title, "url": full_url})

    if sesskey:
        try:
            all_api = fetch_moodle_courses_api(session, sesskey, "all")
            inprogress_api = fetch_moodle_courses_api(session, sesskey, "inprogress")

            if inprogress_api and len(inprogress_api) < len(all_api):
                print(f"TERM_METHOD: moodle_inprogress ({len(inprogress_api)}/{len(all_api)})", flush=True)
                return [
                    {"title": c.get("fullname", "").strip(), "url": c.get("viewurl", "")}
                    for c in inprogress_api
                    if c.get("viewurl")
                ]

            if all_api:
                now_ts = int(datetime.now(timezone.utc).timestamp())
                valid_starts = [
                    c.get("startdate", 0)
                    for c in all_api
                    if 0 < c.get("startdate", 0) <= now_ts + 60 * 86400
                ]
                if valid_starts:
                    latest_start = max(valid_starts)
                    recent = [
                        {"title": c.get("fullname", "").strip(), "url": c.get("viewurl", "")}
                        for c in all_api
                        if c.get("viewurl") and c.get("startdate", 0) >= latest_start - 90 * 86400
                    ]
                    if recent and len(recent) < len(all_api):
                        print(f"TERM_METHOD: moodle_startdate ({len(recent)}/{len(all_api)})", flush=True)
                        return recent
        except Exception as e:
            print("MOODLE_API_FALLBACK:", e, flush=True)

    with_ids = [(extract_course_id(c["url"]), c) for c in html_courses]
    with_ids = [(cid, c) for cid, c in with_ids if cid is not None]
    if not with_ids:
        return html_courses

    max_id = max(cid for cid, _ in with_ids)
    selected = [c for cid, c in with_ids if max_id - cid <= 3000]
    print(f"TERM_METHOD: id_window (max_id={max_id}, {len(selected)}/{len(html_courses)})", flush=True)
    return selected


def get_assignment_details(session: requests.Session, assign_url: str) -> tuple[str | None, bool | None]:
    deadline = None
    submitted = None
    try:
        resp = session.get(assign_url, headers=HEADERS, timeout=20)
        if resp.status_code != 200:
            return None, None
        soup = BeautifulSoup(resp.text, "html.parser")

        deadline_keywords = ["مهلت", "موعد", "تاریخ تحویل", "تحویل تا", "due", "deadline"]
        status_keywords = ["وضعیت تحویل", "وضعیت ارسال", "submission status"]

        dates_box = soup.find(attrs={"data-region": "activity-dates"})
        if dates_box:
            for div in dates_box.find_all("div"):
                txt = " ".join(div.get_text(" ", strip=True).split())
                if any(k in txt.lower() for k in deadline_keywords):
                    deadline = txt
                    break

        for tr in soup.find_all("tr"):
            cells = tr.find_all(["th", "td"])
            if len(cells) >= 2:
                label = " ".join(cells[0].get_text(" ", strip=True).split()).lower()
                val = " ".join(cells[1].get_text(" ", strip=True).split())
                val_lower = val.lower()

                if not deadline and any(k in label for k in deadline_keywords) and val:
                    deadline = val

                if any(k in label for k in status_keywords) and val:
                    if any(k in val_lower for k in ["تلاشی", "عدم تحویل", "تحویل داده نشده", "ارسال نشده", "no attempt", "not submitted"]):
                        submitted = False
                    elif any(k in val_lower for k in ["تحویل داده شده", "ارسال شده", "submitted"]):
                        submitted = True
    except Exception:
        pass
    return deadline, submitted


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
                mod_type, key = extract_mod_info(full_url)
                item = {
                    "key": key,
                    "type": mod_type,
                    "title": title[:200],
                    "url": full_url,
                }
                if mod_type == "assign":
                    deadline, submitted = get_assignment_details(session, full_url)
                    if deadline:
                        item["deadline"] = deadline
                    if submitted is not None:
                        item["submitted"] = submitted
                    time.sleep(0.2)
                items.append(item)
    return items


def main() -> None:
    if not AUT_USER or not AUT_PASS or not WEBHOOK_URL:
        raise RuntimeError(
            f"Secrets missing: AUT_USER={bool(AUT_USER)}, AUT_PASS={bool(AUT_PASS)}, WEBHOOK_URL={bool(WEBHOOK_URL)}"
        )

    session = requests.Session()
    if not login_via_sso(session):
        raise RuntimeError("LOGIN_FAILED")

    term_courses = get_latest_term_courses(session)
    print("SELECTED_COURSES:", len(term_courses), [c["title"] for c in term_courses], flush=True)

    result = []
    total_items = 0
    for c in term_courses:
        items = get_course_items(session, c["url"])
        total_items += len(items)
        result.append({
            "course": c["title"],
            "url": c["url"],
            "items_count": len(items),
            "items": items,
        })
        time.sleep(0.3)

    payload = {
        "mode": "latest_term_full_dump",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "courses_count": len(result),
        "total_items": total_items,
        "courses": result,
    }

    raw_len = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    print("SENDING_TO_WEBHOOK:", WEBHOOK_URL, "| BYTES:", raw_len, flush=True)
    r = requests.post(WEBHOOK_URL, json=payload, timeout=60)
    print("WEBHOOK_STATUS:", r.status_code, "| BODY:", r.text[:300], flush=True)
    r.raise_for_status()


if __name__ == "__main__":
    main()
