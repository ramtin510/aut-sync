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


def clean_text(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(str(text).split()).strip()


def normalize_digits_and_fa(text: str | None) -> str:
    if not text:
        return ""
    s = (
        str(text)
        .replace("ي", "ی")
        .replace("ك", "ک")
        .replace("ة", "ه")
        .replace("\u200c", " ")
    )
    persian = "۰۱۲۳۴۵۶۷۸۹"
    arabic = "٠١٢٣٤٥٦٧٨٩"
    for i, ch in enumerate(persian):
        s = s.replace(ch, str(i))
    for i, ch in enumerate(arabic):
        s = s.replace(ch, str(i))
    return s


def extract_course_id(url: str) -> int | None:
    m = re.search(r"[?&]id=(\d+)", url)
    return int(m.group(1)) if m else None


def extract_mod_info(url: str) -> tuple[str, str]:
    m = re.search(r"/mod/([^/]+)/view\.php\?id=(\d+)", url)
    if m:
        return m.group(1), f"{m.group(1)}:{m.group(2)}"
    return "other", url


def parse_timing_info(time_remaining: str | None) -> tuple[str | None, float | None]:
    """
    تشخیص زودتر/با تأخیر بودن تحویل و محاسبه اختلاف زمانی به ساعت:
    مقدار مثبت = زودتر از ددلاین | مقدار منفی = تأخیر بعد از ددلاین
    """
    if not time_remaining:
        return None, None

    s = normalize_digits_and_fa(time_remaining).lower()

    days = sum(int(x) for x in re.findall(r"(\d+)\s*(?:روز|days?)", s))
    hours = sum(int(x) for x in re.findall(r"(\d+)\s*(?:ساعت|hours?|hrs?)", s))
    mins = sum(int(x) for x in re.findall(r"(\d+)\s*(?:دقیقه|دقيقه|mins?|minutes?)", s))
    secs = sum(int(x) for x in re.findall(r"(\d+)\s*(?:ثانیه|ثانيه|secs?|seconds?)", s))
    total_hours = round(days * 24 + hours + mins / 60.0 + secs / 3600.0, 2)
    has_duration = any([days, hours, mins, secs])

    if any(k in s for k in ["زودتر", "پیش از موعد", "قبل از مهلت", "early"]):
        return "early", (total_hours if has_duration else 0.0)

    if any(k in s for k in ["دیرتر", "تاخیر", "تأخیر", "پس از مهلت", "بعد از مهلت", "late"]):
        return "late", (-total_hours if has_duration else 0.0)

    if any(k in s for k in ["عقب", "گذشته", "overdue"]):
        return "overdue", None

    if has_duration:
        return "remaining", None

    return None, None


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
                title = clean_text(a.get_text(" ", strip=True))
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


def get_assignment_details(session: requests.Session, assign_url: str) -> dict:
    details: dict = {}
    try:
        resp = session.get(assign_url, headers=HEADERS, timeout=20)
        if resp.status_code != 200:
            return details
        soup = BeautifulSoup(resp.text, "html.parser")

        deadline_keywords = ["مهلت", "موعد", "تاریخ تحویل", "تحویل تا", "due", "deadline"]
        opened_keywords = ["باز شده", "شروع", "opened", "allow submissions from"]
        status_keywords = ["وضعیت تحویل", "وضعیت ارسال", "submission status"]
        grading_status_keywords = ["وضعیت نمره", "grading status"]
        remaining_keywords = ["زمان باقی", "مهلت باقی", "time remaining"]
        modified_keywords = ["آخرین تغییر", "اخرین تغییر", "last modified"]
        files_keywords = ["تحویل فایل", "فایل های ارسالی", "فایل‌های ارسالی", "file submissions"]
        feedback_keywords = ["توضیحات بازخورد", "بازخورد", "feedback comments"]

        # ۱) تاریخ باز شدن و مهلت از باکس activity-dates
        dates_box = soup.find(attrs={"data-region": "activity-dates"})
        if dates_box:
            for div in dates_box.find_all("div"):
                txt = clean_text(div.get_text(" ", strip=True))
                txt_norm = normalize_digits_and_fa(txt).lower()
                if not details.get("deadline") and any(k in txt_norm for k in deadline_keywords):
                    details["deadline"] = txt
                elif not details.get("opened_at") and any(k in txt_norm for k in opened_keywords):
                    details["opened_at"] = txt

        # ۲) توضیحات / صورت تکلیف
        intro_box = soup.find("div", class_=re.compile(r"activity-description")) or soup.find("div", id="intro")
        if intro_box:
            intro_txt = clean_text(intro_box.get_text(" ", strip=True))
            if intro_txt:
                details["description"] = intro_txt[:1000]

        # ۳) جداول وضعیت تحویل و بازخورد/نمره
        submitted = None
        for tr in soup.find_all("tr"):
            cells = tr.find_all(["th", "td"])
            if len(cells) < 2:
                continue
            label_raw = clean_text(cells[0].get_text(" ", strip=True))
            label = normalize_digits_and_fa(label_raw).lower()
            val = clean_text(cells[1].get_text(" ", strip=True))
            val_norm = normalize_digits_and_fa(val).lower()
            if not val:
                continue

            if not details.get("deadline") and any(k in label for k in deadline_keywords) and "باقی" not in label:
                details["deadline"] = val

            elif any(k in label for k in status_keywords):
                details["submission_status"] = val
                if any(
                    k in val_norm
                    for k in [
                        "تلاشی",
                        "عدم تحویل",
                        "تحویل داده نشده",
                        "ارسال نشده",
                        "هنوز تحویل",
                        "بدون تحویل",
                        "پیش نویس",
                        "no attempt",
                        "not submitted",
                        "draft",
                    ]
                ):
                    submitted = False
                elif any(k in val_norm for k in ["تحویل داده شده", "ارسال شده", "submitted"]):
                    submitted = True

            elif any(k in label for k in grading_status_keywords):
                details["grading_status"] = val

            elif any(k in label for k in remaining_keywords):
                details["time_remaining"] = val
                timing_status, offset_hours = parse_timing_info(val)
                if timing_status:
                    details["timing_status"] = timing_status
                if offset_hours is not None:
                    details["offset_hours"] = offset_hours
                if submitted is None and timing_status in ("early", "late"):
                    submitted = True

            elif any(k in label for k in modified_keywords):
                if val not in ("-", "--"):
                    details["last_modified"] = val

            elif any(k in label for k in files_keywords):
                file_links = [clean_text(a.get_text(" ", strip=True)) for a in cells[1].find_all("a") if clean_text(a.get_text(" ", strip=True))]
                details["submitted_files"] = file_links if file_links else [val[:200]]

            elif any(k in label for k in feedback_keywords):
                details["feedback"] = val[:600]

            elif (label in ("نمره", "grade") or ("نمره" in label and "وضعیت" not in label and "شده" not in label and "توسط" not in label)):
                if val not in ("-", "--"):
                    details["grade"] = val

        if submitted is not None:
            details["submitted"] = submitted
    except Exception:
        pass
    return details


def get_page_content(session: requests.Session, page_url: str) -> str | None:
    """استخراج متن یا جدول داخل صفحات مودل (مثل صفحات نمرات کوییز)"""
    try:
        resp = session.get(page_url, headers=HEADERS, timeout=20)
        if resp.status_code != 200:
            return None
        soup = BeautifulSoup(resp.text, "html.parser")
        main = soup.find("div", role="main") or soup
        box = main.find("div", class_=re.compile(r"(generalbox|box|no-overflow)")) or main

        lines = []
        tables = box.find_all("table")
        if tables:
            for tbl in tables:
                for tr in tbl.find_all("tr"):
                    cols = [clean_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
                    cols = [c for c in cols if c]
                    if cols:
                        lines.append(" | ".join(cols))
            text = "\n".join(lines)
        else:
            text = "\n".join(
                clean_text(ln) for ln in box.get_text("\n", strip=True).splitlines() if clean_text(ln)
            )
        return text[:4000] if text else None
    except Exception:
        return None


def get_forum_discussions(session: requests.Session, forum_url: str, max_posts: int = 5) -> list[dict]:
    """استخراج آخرین اطلاعیه‌ها و پست‌های تالار گفتگو"""
    discussions = []
    try:
        resp = session.get(forum_url, headers=HEADERS, timeout=20)
        if resp.status_code != 200:
            return discussions
        soup = BeautifulSoup(resp.text, "html.parser")
        seen_d = set()

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if "/mod/forum/discuss.php?d=" not in href:
                continue
            full_d_url = urljoin(resp.url, href.split("#")[0])
            if full_d_url in seen_d:
                continue
            title = clean_text(a.get_text(" ", strip=True))
            if not title:
                continue
            seen_d.add(full_d_url)

            tr = a.find_parent("tr")
            meta = ""
            if tr:
                row_txt = clean_text(tr.get_text(" | ", strip=True))
                meta = row_txt[:250]

            entry = {"title": title[:200], "url": full_d_url, "meta": meta}

            # خواندن متن ۳ پست اول
            if len(discussions) < 3:
                try:
                    d_resp = session.get(full_d_url, headers=HEADERS, timeout=15)
                    if d_resp.status_code == 200:
                        d_soup = BeautifulSoup(d_resp.text, "html.parser")
                        post_body = (
                            d_soup.find("div", class_=re.compile(r"post-content-container"))
                            or d_soup.find("div", class_=re.compile(r"posting"))
                        )
                        if post_body:
                            body_txt = clean_text(post_body.get_text(" ", strip=True))
                            if body_txt:
                                entry["body"] = body_txt[:600]
                    time.sleep(0.1)
                except Exception:
                    pass

            discussions.append(entry)
            if len(discussions) >= max_posts:
                break
    except Exception:
        pass
    return discussions


def get_course_gradebook(session: requests.Session, course_id: int | None) -> list[dict]:
    """استخراج جدول ریزنمرات ثبت‌شده در بخش Grades خود کورسز"""
    if not course_id:
        return []
    grades = []
    try:
        url = f"{BASE_URL}/grade/report/user/index.php?id={course_id}"
        resp = session.get(url, headers=HEADERS, timeout=20)
        if resp.status_code != 200:
            return grades
        soup = BeautifulSoup(resp.text, "html.parser")
        table = soup.find("table", class_=re.compile(r"user-grade"))
        if not table:
            return grades

        for tr in table.find_all("tr"):
            name_cell = tr.find(["th", "td"], class_=re.compile(r"column-itemname"))
            grade_cell = tr.find("td", class_=re.compile(r"column-grade"))
            if not name_cell or not grade_cell:
                continue
            item_name = clean_text(name_cell.get_text(" ", strip=True))
            grade_val = clean_text(grade_cell.get_text(" ", strip=True))
            if not item_name or not grade_val or grade_val in ("-", "--", "خالی"):
                continue

            range_cell = tr.find("td", class_=re.compile(r"column-range"))
            pct_cell = tr.find("td", class_=re.compile(r"column-percentage"))
            weight_cell = tr.find("td", class_=re.compile(r"column-weight"))
            fb_cell = tr.find("td", class_=re.compile(r"column-feedback"))

            rec = {"item": item_name[:200], "grade": grade_val}
            if range_cell and clean_text(range_cell.get_text(" ", strip=True)) not in ("", "-"):
                rec["range"] = clean_text(range_cell.get_text(" ", strip=True))
            if pct_cell and clean_text(pct_cell.get_text(" ", strip=True)) not in ("", "-"):
                rec["percentage"] = clean_text(pct_cell.get_text(" ", strip=True))
            if weight_cell and clean_text(weight_cell.get_text(" ", strip=True)) not in ("", "-"):
                rec["weight"] = clean_text(weight_cell.get_text(" ", strip=True))
            if fb_cell and clean_text(fb_cell.get_text(" ", strip=True)) not in ("", "-"):
                rec["feedback"] = clean_text(fb_cell.get_text(" ", strip=True))[:400]
            grades.append(rec)
    except Exception:
        pass
    return grades


def find_section_name(tag) -> str:
    sec = tag.find_parent("li", class_=re.compile(r"\bsection\b")) or tag.find_parent(attrs={"data-for": "section"})
    if not sec:
        return ""
    heading = sec.find(class_=re.compile(r"sectionname")) or sec.find(["h2", "h3"])
    return clean_text(heading.get_text(" ", strip=True))[:150] if heading else ""


def get_course_items(session: requests.Session, course_url: str) -> list[dict]:
    resp = session.get(course_url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    items = []
    seen = set()
    for a in soup.find_all("a", href=True):
        full_url = urljoin(resp.url, a["href"].strip())
        if "/mod/" in full_url and full_url not in seen:
            title = clean_text(a.get_text(" ", strip=True))
            if not title:
                continue
            seen.add(full_url)
            mod_type, key = extract_mod_info(full_url)
            section_name = find_section_name(a)

            item: dict = {
                "key": key,
                "type": mod_type,
                "title": title[:200],
                "url": full_url,
            }
            if section_name:
                item["section"] = section_name

            if mod_type == "assign":
                assign_info = get_assignment_details(session, full_url)
                item.update(assign_info)
                time.sleep(0.15)
            elif mod_type == "page":
                page_txt = get_page_content(session, full_url)
                if page_txt:
                    item["page_content"] = page_txt
                time.sleep(0.15)
            elif mod_type == "forum":
                posts = get_forum_discussions(session, full_url)
                if posts:
                    item["discussions"] = posts
                time.sleep(0.15)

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
        cid = extract_course_id(c["url"])
        items = get_course_items(session, c["url"])
        gradebook = get_course_gradebook(session, cid)
        total_items += len(items)
        result.append({
            "course": c["title"],
            "url": c["url"],
            "items_count": len(items),
            "items": items,
            "gradebook": gradebook,
        })
        time.sleep(0.2)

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
