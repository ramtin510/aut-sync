import json
import os
import re
from datetime import datetime, timezone
import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout


PORTAL_URL = "https://portal.aut.ac.ir/"
USERNAME = os.environ["AUT_USERNAME"]
PASSWORD = os.environ["AUT_PASSWORD"]
WEBHOOK_URL = os.environ.get("N8N_PORTAL_WEBHOOK_URL", "").strip()
DEBUG_MODE = os.environ.get("AUT_PORTAL_DEBUG", "0") == "1"

DEBUG_DIR = "portal_debug"
if DEBUG_MODE:
    os.makedirs(DEBUG_DIR, exist_ok=True)


def to_en_digits(text: str) -> str:
    if not text:
        return ""
    trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    return text.translate(trans)


def clean_text(text: str) -> str:
    return re.sub(r"[ \t]+", " ", (text or "").replace("\u200c", "‌")).strip()


def save_debug(page, name: str):
    if not DEBUG_MODE:
        return
    try:
        page.screenshot(path=os.path.join(DEBUG_DIR, f"{name}.png"), full_page=True)
    except Exception:
        pass


def wait_settled(page, ms: int = 2000):
    try:
        page.wait_for_load_state("networkidle", timeout=10000)
    except PlaywrightTimeout:
        pass
    page.wait_for_timeout(ms)


def find_frame_with_text(page, keywords, timeout_ms: int = 20000):
    """جست‌وجوی متن در صفحه اصلی و تمام iframeها (برای Report Viewer)."""
    elapsed = 0
    step = 500
    while elapsed < timeout_ms:
        for frame in page.frames:
            try:
                body_text = frame.inner_text("body")
                if any(k in body_text for k in keywords):
                    return frame
            except Exception:
                continue
        page.wait_for_timeout(step)
        elapsed += step
    return page.main_frame


def extract_tables_and_lines(frame):
    """استخراج تمام جدول‌ها و خطوط متنی تمیز از فریم گزارش."""
    tables = frame.evaluate(
        """() => {
            const out = [];
            for (const tbl of document.querySelectorAll('table')) {
                const rows = [];
                for (const tr of tbl.querySelectorAll('tr')) {
                    const cells = Array.from(tr.querySelectorAll('th, td'))
                        .map(td => (td.innerText || '').replace(/\\s+/g, ' ').trim())
                        .filter(Boolean);
                    if (cells.length) rows.push(cells);
                }
                if (rows.length) out.push(rows);
            }
            return out;
        }"""
    )
    raw_text = frame.inner_text("body")
    lines = [clean_text(ln) for ln in raw_text.splitlines() if clean_text(ln)]
    return tables, lines


def login_portal(page):
    print("Opening portal...")
    page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=60000)
    wait_settled(page, 2500)
    save_debug(page, "01_portal_login")

    # کلیک روی ورود از درگاه سامانه یکپارچه
    sso_btn = page.get_by_text("ورود از درگاه سامانه یکپارچه", exact=False).first
    sso_btn.wait_for(state="visible", timeout=30000)
    sso_btn.click()

    # صفحه accounts.aut.ac.ir
    page.wait_for_url("**/accounts.aut.ac.ir/**", timeout=30000)
    wait_settled(page, 1500)

    user_input = page.locator(
        'input[name="username"], input#username, input[type="text"]'
    ).first
    pass_input = page.locator(
        'input[name="password"], input#password, input[type="password"]'
    ).first

    user_input.wait_for(state="visible", timeout=20000)
    user_input.fill(USERNAME)
    pass_input.fill(PASSWORD)

    submit_btn = page.locator(
        'button[type="submit"], input[type="submit"], button:has-text("ورود")'
    ).first
    submit_btn.click()

    # صبر برای بازگشت به پورتال و لود شدن داشبورد
    page.wait_for_url("**/portal.aut.ac.ir/**", timeout=45000)
    page.get_by_text("روزنامه", exact=False).first.wait_for(state="visible", timeout=45000)
    wait_settled(page, 2500)
    save_debug(page, "02_dashboard")
    print("Logged in successfully.")


def scrape_newspaper(page):
    print("Scraping روزنامه...")
    items = []
    try:
        header = page.get_by_text("روزنامه", exact=True).first
        header.click()
        wait_settled(page, 1800)
        save_debug(page, "03_newspaper")

        # استخراج محتوای پنل بازشده‌ی روزنامه
        raw_block = header.evaluate(
            """(el) => {
                let node = el;
                for (let i = 0; i < 6 && node.parentElement; i++) {
                    node = node.parentElement;
                    const txt = (node.innerText || '').trim();
                    if (txt.includes('روزنامه') && txt.length > 12 && !txt.includes('کارهای آتی')) {
                        return txt;
                    }
                }
                return '';
            }"""
        )
        lines = [
            clean_text(ln)
            for ln in raw_block.splitlines()
            if clean_text(ln) and clean_text(ln) != "روزنامه"
        ]
        if lines:
            items = lines
    except Exception as e:
        print(f"Warning scraping newspaper: {e}")
    return items


def open_academic_info(page):
    print("Opening اطلاعات تحصیلی...")
    # اگر از قبل داخل صفحه اطلاعات تحصیلی هستیم و دکمه برنامه هفتگی دیده می‌شود
    try:
        if page.get_by_text("برنامه هفتگی", exact=False).first.is_visible(timeout=2000):
            return
    except Exception:
        pass

    # اول تلاش از مسیر نوار/منو
    loc = page.get_by_text("اطلاعات تحصیلی", exact=False)
    clicked = False
    for i in range(loc.count()):
        candidate = loc.nth(i)
        try:
            if candidate.is_visible():
                candidate.click()
                clicked = True
                break
        except Exception:
            continue

    if not clicked:
        page.go_back()

    loc = page.get_by_text("برنامه هفتگی", exact=False)
for i in range(loc.count()):
    if loc.nth(i).is_visible():
        loc.nth(i).click()
        break
    wait_settled(page, 2000)


def parse_grades_from_text(text: str):
    """استخراج نوع نمره، ضریب تأثیر و مقدار نمره از متن صفحه جزئیات نمره."""
    grades = []
    normalized = to_en_digits(text)
    pattern = re.compile(
        r"نوع\s*نمره\s*:\s*([^\n]+?)\s+"
        r"(?:ضریب\s*ت[اأ]ثیر[^:]*:\s*([0-9.,]+)\s+)?"
        r"نمره\s*:\s*([0-9.,]+|[^\n]+)",
        re.MULTILINE,
    )
    for m in pattern.finditer(normalized):
        grades.append(
            {
                "type": clean_text(m.group(1)),
                "weight": clean_text(m.group(2)) if m.group(2) else None,
                "score": clean_text(m.group(3)),
            }
        )

    # حالت پشتیبان اگر چیدمان سطرها جدا از هم بود
    if not grades and "نوع نمره" in normalized:
        lines = [clean_text(x) for x in normalized.splitlines() if clean_text(x)]
        current = {}
        for ln in lines:
            if ln.startswith("نوع نمره"):
                if current:
                    grades.append(current)
                current = {"type": clean_text(ln.split(":", 1)[-1])}
            elif "ضریب" in ln and ":" in ln:
                current["weight"] = clean_text(ln.split(":", 1)[-1])
            elif ln.startswith("نمره") and ":" in ln:
                current["score"] = clean_text(ln.split(":", 1)[-1])
        if current:
            grades.append(current)

    return grades


def scrape_courses_grades(page):
    print("Scraping course grades...")
    open_academic_info(page)
    save_debug(page, "04_academic_info")

    # تشخیص نام ترم فعال (در صورت وجود)
    semester = None
    try:
        body_txt = page.inner_text("body")
        m_sem = re.search(r"ترم\s+(?:اول|دوم|تابستان)\s+[۰-۹0-9]{2}-[۰-۹0-9]{2}", body_txt)
        if m_sem:
            semester = clean_text(m_sem.group(0))
    except Exception:
        pass

    detail_buttons = page.locator('button:has-text("جزئیات"), a:has-text("جزئیات")')
    count = detail_buttons.count()
    print(f"Found {count} course cards with جزئیات.")

    results = []
    for idx in range(count):
        open_academic_info(page)
        btns = page.locator('button:has-text("جزئیات"), a:has-text("جزئیات")')
        if idx >= btns.count():
            break

        btn = btns.nth(idx)
        # خواندن عنوان و اطلاعات کارت درس قبل از کلیک
        card_text = btn.evaluate(
            """(el) => {
                let node = el;
                for (let i = 0; i < 6 && node.parentElement; i++) {
                    node = node.parentElement;
                    const txt = (node.innerText || '').trim();
                    if (txt.length > 25 && txt.length < 700) {
                        return txt;
                    }
                }
                return '';
            }"""
        )
        card_lines = [
            clean_text(x)
            for x in card_text.splitlines()
            if clean_text(x) and clean_text(x) != "جزئیات"
        ]
        course_title = card_lines[0] if card_lines else f"Course #{idx + 1}"

        btn.scroll_into_view_if_needed()
        btn.click()
        wait_settled(page, 1800)

        try:
            page.get_by_text("جزئیات نمره در درس", exact=False).first.wait_for(
                state="visible", timeout=15000
            )
        except PlaywrightTimeout:
            pass

        wait_settled(page, 1000)
        if idx == 0:
            save_debug(page, "05_sample_course_grade")

        detail_text = page.inner_text("body")
        grades = parse_grades_from_text(detail_text)

        results.append(
            {
                "course": course_title,
                "card_meta": card_lines[1:6],
                "grades": grades,
            }
        )
        print(f"  - {course_title}: {len(grades)} grade(s)")

        # بازگشت به صفحه اطلاعات تحصیلی
        try:
            back_crumb = page.locator('a:has-text("اطلاعات تحصیلی"), span:has-text("اطلاعات تحصیلی")').first
            back_crumb.click()
        except Exception:
            page.go_back()
        wait_settled(page, 1500)

    return semester, results


def scrape_weekly_schedule(page):
    print("Scraping برنامه هفتگی...")
    open_academic_info(page)
    page.get_by_text("برنامه هفتگی", exact=False).first.click()
    wait_settled(page, 3000)

    frame = find_frame_with_text(page, ["برنامه هفتگی دانشجو", "شنبه", "یک شنبه"], timeout_ms=25000)
    save_debug(page, "06_weekly_schedule")

    tables, lines = extract_tables_and_lines(frame)
    return {
        "tables": tables,
        "lines": lines,
    }


def scrape_exam_schedule(page):
    print("Scraping برنامه امتحانی...")
    open_academic_info(page)
    page.get_by_text("برنامه امتحانی", exact=False).first.click()
    wait_settled(page, 3000)

    frame = find_frame_with_text(
        page, ["برنامه امتحان", "تاریخ و ساعت", "نام درس"], timeout_ms=25000
    )
    save_debug(page, "07_exam_schedule")

    tables, lines = extract_tables_and_lines(frame)
    return {
        "tables": tables,
        "lines": lines,
    }


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            locale="fa-IR",
            timezone_id="Asia/Tehran",
        )
        page = context.new_page()

        try:
            login_portal(page)
            newspaper = scrape_newspaper(page)
            semester, courses_grades = scrape_courses_grades(page)
            weekly_schedule = scrape_weekly_schedule(page)
            exam_schedule = scrape_exam_schedule(page)
        finally:
            browser.close()

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "semester": semester,
        "newspaper": newspaper,
        "courses_grades": courses_grades,
        "weekly_schedule": weekly_schedule,
        "exam_schedule": exam_schedule,
    }

    if DEBUG_MODE:
        with open(os.path.join(DEBUG_DIR, "portal_output.json"), "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

    print(
        json.dumps(
            {
                "semester": semester,
                "newspaper_items": len(newspaper),
                "courses_checked": len(courses_grades),
                "courses_with_grades": sum(1 for c in courses_grades if c["grades"]),
                "weekly_tables": len(weekly_schedule["tables"]),
                "exam_tables": len(exam_schedule["tables"]),
            },
            ensure_ascii=False,
        )
    )

    if WEBHOOK_URL:
        resp = requests.post(WEBHOOK_URL, json=payload, timeout=45)
        resp.raise_for_status()
        print(f"Webhook delivered: HTTP {resp.status_code}")
    else:
        print("N8N_PORTAL_WEBHOOK_URL is not set; skipped webhook POST.")


if __name__ == "__main__":
    main()
