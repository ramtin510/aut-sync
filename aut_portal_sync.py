import json
import os
import re
import sys
from datetime import datetime, timezone
import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

PORTAL_URL = "https://portal.aut.ac.ir/"
USERNAME = os.environ["AUT_USERNAME"]
PASSWORD = os.environ["AUT_PASSWORD"]
WEBHOOK_URL = (
    os.environ.get("N8N_PORTAL_WEBHOOK_URL")
    or os.environ.get("N8N_WEBHOOK_URL")
    or ""
).strip()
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


def wait_settled(page, ms: int = 1000):
    try:
        page.wait_for_load_state("networkidle", timeout=4000)
    except PlaywrightTimeout:
        pass
    page.wait_for_timeout(ms)


def wait_for_any_text(page, texts, timeout_ms: int = 45000) -> bool:
    """صبر تا یکی از متن‌های مورد نظر در صفحه ظاهر شود."""
    elapsed = 0
    step = 500
    while elapsed < timeout_ms:
        try:
            body_text = page.inner_text("body")
            if any(t in body_text for t in texts):
                return True
        except Exception:
            pass
        page.wait_for_timeout(step)
        elapsed += step
    return False


def click_visible(page, text: str, timeout_ms: int = 15000):
    """کلیک روی اولین دکمه یا لینک قابل مشاهده با متن مشخص."""
    for sel in (
        f'button:has-text("{text}"):visible',
        f'a:has-text("{text}"):visible',
    ):
        loc = page.locator(sel)
        if loc.count() > 0:
            loc.first.scroll_into_view_if_needed()
            loc.first.click(timeout=timeout_ms)
            return

    loc = page.get_by_text(text, exact=False)
    for i in range(loc.count()):
        cand = loc.nth(i)
        try:
            if cand.is_visible():
                cand.scroll_into_view_if_needed()
                cand.click(timeout=timeout_ms)
                return
        except Exception:
            continue

    raise RuntimeError(f"Visible element with text '{text}' not found.")


def is_academic_page_visible(page) -> bool:
    try:
        loc = page.locator(
            'button:has-text("برنامه هفتگی"):visible, '
            'a:has-text("برنامه هفتگی"):visible, '
            'button:has-text("برنامه امتحانی"):visible, '
            'a:has-text("برنامه امتحانی"):visible'
        )
        return loc.count() > 0
    except Exception:
        return False


def wait_for_academic_page(page, timeout_ms: int = 10000) -> bool:
    elapsed = 0
    step = 500
    while elapsed < timeout_ms:
        if is_academic_page_visible(page):
            return True
        page.wait_for_timeout(step)
        elapsed += step
    return False


def find_frame_with_text(page, keywords, timeout_ms: int = 15000):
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
    wait_settled(page, 1500)
    save_debug(page, "01_portal_login")

    # اگر هنوز روی صفحه ورود پورتال هستیم، روی دکمه SSO کلیک کن
    if "accounts.aut.ac.ir" not in page.url:
        sso_btn = page.get_by_text("ورود از درگاه سامانه یکپارچه", exact=False).first
        sso_btn.wait_for(state="visible", timeout=30000)
        sso_btn.click()
        page.wait_for_url(
            "**/accounts.aut.ac.ir/**",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        wait_settled(page, 1000)

    user_input = page.locator(
        'input[name="username"]:visible, input#username:visible, input[type="text"]:visible'
    ).first
    pass_input = page.locator(
        'input[name="password"]:visible, input#password:visible, input[type="password"]:visible'
    ).first

    user_input.wait_for(state="visible", timeout=20000)
    user_input.fill(USERNAME)
    pass_input.fill(PASSWORD)
    save_debug(page, "01a_sso_filled")

    submit_btn = page.locator(
        'button[type="submit"]:visible, input[type="submit"]:visible, button:has-text("ورود"):visible'
    )
    if submit_btn.count() > 0:
        submit_btn.first.click()
    else:
        pass_input.press("Enter")

    # صبر برای بازگشت به پورتال بدون گیر کردن روی load کامل منابع
    try:
        page.wait_for_url(
            "**/portal.aut.ac.ir/**",
            wait_until="commit",
            timeout=60000,
        )
    except PlaywrightTimeout:
        print(f"TIMEOUT_URL: {page.url}")
        save_debug(page, "01b_after_submit_timeout")
        try:
            err_txt = clean_text(page.inner_text("body"))[:500]
            print(f"TIMEOUT_BODY: {err_txt}")
        except Exception:
            pass
        raise

    if not wait_for_any_text(page, ["روزنامه", "اطلاعات تحصیلی"], timeout_ms=45000):
        print(f"DASHBOARD_TIMEOUT_URL: {page.url}")
        save_debug(page, "02_dashboard_timeout")
        try:
            print(f"DASHBOARD_TIMEOUT_BODY: {clean_text(page.inner_text('body'))[:500]}")
        except Exception:
            pass
        raise RuntimeError("Portal dashboard did not finish loading.")

    wait_settled(page, 1500)
    save_debug(page, "02_dashboard")
    print("Logged in successfully.")


def scrape_newspaper(page):
    print("Scraping روزنامه...")
    items = []
    try:
        header = page.get_by_text("روزنامه", exact=True).first
        header.click()
        wait_settled(page, 1200)
        save_debug(page, "03_newspaper")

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


def open_academic_info(page, state: dict):
    print("Opening اطلاعات تحصیلی...")
    if is_academic_page_visible(page):
        state.setdefault("academic_url", page.url)
        return

    if state.get("academic_url"):
        try:
            back_btn = page.locator('button:has-text("بازگشت"):visible, a:has-text("بازگشت"):visible')
            if back_btn.count() > 0:
                back_btn.first.click(timeout=5000)
                if wait_for_academic_page(page, 5000):
                    wait_settled(page, 800)
                    return
        except Exception:
            pass

        try:
            page.go_back(wait_until="domcontentloaded", timeout=15000)
            if wait_for_academic_page(page, 5000):
                wait_settled(page, 800)
                return
        except Exception:
            pass

    menu_loc = page.locator(
        'a:has-text("اطلاعات تحصیلی"):visible, '
        'button:has-text("اطلاعات تحصیلی"):visible, '
        'li:has-text("اطلاعات تحصیلی"):visible'
    )
    for i in range(menu_loc.count()):
        try:
            menu_loc.nth(i).click(timeout=5000)
            if wait_for_academic_page(page, 8000):
                state["academic_url"] = page.url
                wait_settled(page, 1000)
                return
        except Exception:
            continue

    if state.get("academic_url"):
        try:
            page.goto(state["academic_url"], wait_until="domcontentloaded", timeout=30000)
            if wait_for_academic_page(page, 10000):
                wait_settled(page, 1000)
                return
        except Exception:
            pass

    text_loc = page.get_by_text("اطلاعات تحصیلی", exact=False)
    for i in range(text_loc.count()):
        cand = text_loc.nth(i)
        try:
            if cand.is_visible():
                cand.click(timeout=5000)
                if wait_for_academic_page(page, 10000):
                    state["academic_url"] = page.url
                    wait_settled(page, 1000)
                    return
        except Exception:
            continue

    if not wait_for_academic_page(page, 12000):
        raise RuntimeError("Could not open اطلاعات تحصیلی page.")

    state["academic_url"] = page.url
    wait_settled(page, 1000)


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


def scrape_courses_grades(page, state: dict):
    print("Scraping course grades...")
    open_academic_info(page, state)
    save_debug(page, "04_academic_info")

    semester = None
    try:
        body_txt = page.inner_text("body")
        m_sem = re.search(r"ترم\s+(?:اول|دوم|تابستان)\s+[۰-۹0-9]{2}-[۰-۹0-9]{2}", body_txt)
        if m_sem:
            semester = clean_text(m_sem.group(0))
    except Exception:
        pass

    detail_selector = 'button:has-text("جزئیات"):visible, a:has-text("جزئیات"):visible'
    count = page.locator(detail_selector).count()
    print(f"Found {count} course cards with جزئیات.")

    results = []
    for idx in range(count):
        try:
            open_academic_info(page, state)
            btns = page.locator(detail_selector)
            if idx >= btns.count():
                break

            btn = btns.nth(idx)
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
            wait_settled(page, 1000)

            try:
                page.get_by_text("جزئیات نمره در درس", exact=False).first.wait_for(
                    state="visible", timeout=10000
                )
            except PlaywrightTimeout:
                pass

            wait_settled(page, 600)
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

            back_btn = page.locator('button:has-text("بازگشت"):visible, a:has-text("بازگشت"):visible')
            if back_btn.count() > 0:
                back_btn.first.click(timeout=5000)
            else:
                page.go_back(wait_until="domcontentloaded", timeout=15000)
            wait_settled(page, 800)
        except Exception as e:
            print(f"  - Warning scraping course #{idx + 1}: {e}")

    return semester, results


def scrape_weekly_schedule(page, state: dict):
    print("Scraping برنامه هفتگی...")
    open_academic_info(page, state)
    click_visible(page, "برنامه هفتگی")
    wait_settled(page, 2000)

    frame = find_frame_with_text(page, ["برنامه هفتگی دانشجو", "شنبه", "یک شنبه"], timeout_ms=15000)
    save_debug(page, "06_weekly_schedule")

    tables, lines = extract_tables_and_lines(frame)
    return {
        "tables": tables,
        "lines": lines,
    }


def scrape_exam_schedule(page, state: dict):
    print("Scraping برنامه امتحانی...")
    open_academic_info(page, state)
    click_visible(page, "برنامه امتحانی")
    wait_settled(page, 2000)

    frame = find_frame_with_text(
        page, ["برنامه امتحان", "تاریخ و ساعت", "نام درس"], timeout_ms=15000
    )
    save_debug(page, "07_exam_schedule")

    tables, lines = extract_tables_and_lines(frame)
    return {
        "tables": tables,
        "lines": lines,
    }


def main():
    state = {}
    semester = None
    newspaper = []
    courses_grades = []
    weekly_schedule = {"tables": [], "lines": []}
    exam_schedule = {"tables": [], "lines": []}

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            locale="fa-IR",
            timezone_id="Asia/Tehran",
        )
        page = context.new_page()
        page.set_default_timeout(30000)
        page.set_default_navigation_timeout(45000)

        try:
            login_portal(page)
            newspaper = scrape_newspaper(page)

            try:
                semester, courses_grades = scrape_courses_grades(page, state)
            except Exception as e:
                print(f"Warning scraping courses_grades: {e}")

            try:
                weekly_schedule = scrape_weekly_schedule(page, state)
            except Exception as e:
                print(f"Warning scraping weekly_schedule: {e}")

            try:
                exam_schedule = scrape_exam_schedule(page, state)
            except Exception as e:
                print(f"Warning scraping exam_schedule: {e}")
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
