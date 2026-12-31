import json
import os
import re
import sys
import time
from datetime import datetime, timezone
import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

PORTAL_URL = "https://portal.aut.ac.ir/"
USERNAME = os.environ.get("AUT_USERNAME") or os.environ["AUT_USER"]
PASSWORD = os.environ.get("AUT_PASSWORD") or os.environ["AUT_PASS"]
WEBHOOK_URL = (
    os.environ.get("N8N_PORTAL_WEBHOOK_URL")
    or os.environ.get("N8N_WEBHOOK_URL")
    or ""
).strip()
DEBUG_MODE = os.environ.get("AUT_PORTAL_DEBUG", "0") == "1"

DEBUG_DIR = "portal_debug"
if DEBUG_MODE:
    os.makedirs(DEBUG_DIR, exist_ok=True)

ACADEMIC_MARKER = 'text="برنامه هفتگی" >> visible=true'
DETAIL_BTN_SELECTOR = 'button:has-text("جزئیات"):visible, a:has-text("جزئیات"):visible'


def normalize_fa(text: str) -> str:
    if not text:
        return ""
    return (
        text.replace("ي", "ی")
        .replace("ك", "ک")
        .replace("ة", "ه")
        .replace("\u200c", "‌")
    )


def to_en_digits(text: str) -> str:
    if not text:
        return ""
    trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    return normalize_fa(text).translate(trans)


def clean_text(text: str) -> str:
    return re.sub(r"[ \t]+", " ", normalize_fa(text or "")).strip()


def save_debug(page, name: str):
    if not DEBUG_MODE:
        return
    try:
        page.screenshot(path=os.path.join(DEBUG_DIR, f"{name}.png"), full_page=True)
    except Exception:
        pass


def wait_for_any_text(page, texts, timeout_ms: int = 35000, step: int = 150) -> bool:
    norm_targets = [normalize_fa(t) for t in texts]
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        try:
            body_text = normalize_fa(page.inner_text("body"))
            if any(t in body_text for t in norm_targets):
                return True
        except Exception:
            pass
        page.wait_for_timeout(step)
    return False


def is_academic_page_visible(page) -> bool:
    try:
        return page.locator(ACADEMIC_MARKER).count() > 0
    except Exception:
        return False


def wait_for_academic_page(page, timeout_ms: int = 6000) -> bool:
    try:
        page.locator(ACADEMIC_MARKER).first.wait_for(state="visible", timeout=timeout_ms)
        return True
    except PlaywrightTimeout:
        return False


def click_visible(page, text: str, timeout_ms: int = 10000):
    """کلیک دقیق روی دکمه یا لینک قابل مشاهده (اول تطابق کامل متن)."""
    for sel in (
        f'button:text-is("{text}"):visible',
        f'a:text-is("{text}"):visible',
        f'input[value="{text}"]:visible',
        f'button:has-text("{text}"):visible',
        f'a:has-text("{text}"):visible',
        f'input[value*="{text}"]:visible',
    ):
        loc = page.locator(sel)
        if loc.count() > 0:
            loc.first.scroll_into_view_if_needed()
            loc.first.click(timeout=timeout_ms)
            return

    for exact_mode in (True, False):
        loc = page.get_by_text(text, exact=exact_mode)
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


def find_frame_with_text(page, keywords, timeout_ms: int = 8000, step: int = 150):
    norm_keywords = [to_en_digits(k) for k in keywords]
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        for frame in page.frames:
            try:
                body_text = to_en_digits(frame.inner_text("body"))
                if any(k in body_text for k in norm_keywords):
                    return frame
            except Exception:
                continue
        page.wait_for_timeout(step)
    return page.main_frame


def get_all_frames_text(page) -> str:
    chunks = []
    for frame in page.frames:
        try:
            txt = frame.inner_text("body")
            if txt and txt.strip():
                chunks.append(txt)
        except Exception:
            continue
    return "\n".join(chunks)


def extract_tables_and_lines(frame):
    """استخراج جدول‌های واقعی (بدون جدول‌های چیدمان تودرتو) و خطوط متنی تمیز از فریم."""
    tables = frame.evaluate(
        """() => {
            const all = Array.from(document.querySelectorAll('table'));
            const leaf = all.filter(tbl => !tbl.querySelector('table'));
            const target = leaf.length ? leaf : all;
            const out = [];
            for (const tbl of target) {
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
    cleaned_tables = [
        [[clean_text(cell) for cell in row] for row in tbl]
        for tbl in tables
    ]
    raw_text = frame.inner_text("body")
    lines = [clean_text(ln) for ln in raw_text.splitlines() if clean_text(ln)]
    return cleaned_tables, lines


def log_frame_diagnostics(target_page, label: str):
    """چاپ خلاصه کوتاه فریم‌ها در لاگ فقط زمانی که جدول گزارش خالی بماند."""
    info = []
    for idx, frame in enumerate(target_page.frames):
        try:
            txt = clean_text(frame.inner_text("body"))
            meta = frame.evaluate(
                """() => ({
                    tables: document.querySelectorAll('table').length,
                    embeds: document.querySelectorAll('embed, object').length,
                    canvases: document.querySelectorAll('canvas').length,
                    iframes: document.querySelectorAll('iframe').length,
                })"""
            )
            info.append(
                {
                    "idx": idx,
                    "is_main": frame == target_page.main_frame,
                    "url": frame.url[:120],
                    "text_len": len(txt),
                    "sample": txt[:120],
                    **meta,
                }
            )
        except Exception as e:
            info.append({"idx": idx, "url": frame.url[:120], "err": str(e)[:80]})
    print(f"  - [{label} diagnostics] {json.dumps(info, ensure_ascii=False)}")


def login_portal(page):
    print("Opening portal...")
    page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=45000)

    if "accounts.aut.ac.ir" not in page.url:
        sso_btn = page.get_by_text("ورود از درگاه سامانه یکپارچه", exact=False).first
        sso_btn.wait_for(state="visible", timeout=25000)
        save_debug(page, "01_portal_login")
        sso_btn.click()
        page.wait_for_url(
            "**/accounts.aut.ac.ir/**",
            wait_until="domcontentloaded",
            timeout=25000,
        )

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

    try:
        page.wait_for_url(
            "**/portal.aut.ac.ir/**",
            wait_until="commit",
            timeout=45000,
        )
    except PlaywrightTimeout:
        print(f"TIMEOUT_URL: {page.url}")
        save_debug(page, "01b_after_submit_timeout")
        try:
            print(f"TIMEOUT_BODY: {clean_text(page.inner_text('body'))[:400]}")
        except Exception:
            pass
        raise

    if not wait_for_any_text(page, ["روزنامه", "اطلاعات تحصیلی"], timeout_ms=35000):
        print(f"DASHBOARD_TIMEOUT_URL: {page.url}")
        save_debug(page, "02_dashboard_timeout")
        raise RuntimeError("Portal dashboard did not finish loading.")

    save_debug(page, "02_dashboard")
    print("Logged in successfully.")


def _extract_newspaper_lines(header):
    raw_block = header.evaluate(
        """(el) => {
            let node = el;
            for (let i = 0; i < 6 && node.parentElement; i++) {
                node = node.parentElement;
                const txt = (node.innerText || '').trim();
                if (txt.includes('روزنامه') && !txt.includes('کارهای آتی') && !txt.includes('تقویم')) {
                    if (txt.length > 10) return txt;
                }
            }
            return '';
        }"""
    )
    return [
        clean_text(ln)
        for ln in raw_block.splitlines()
        if clean_text(ln) and clean_text(ln) != "روزنامه"
    ]


def scrape_newspaper(page):
    print("Scraping روزنامه...")
    items = []
    try:
        header = page.get_by_text("روزنامه", exact=True).first
        items = _extract_newspaper_lines(header)
        if not items:
            header.click()
            page.wait_for_timeout(400)
            items = _extract_newspaper_lines(header)
        save_debug(page, "03_newspaper")
    except Exception as e:
        print(f"Warning scraping newspaper: {e}")
    return items


def click_breadcrumb_back(page) -> bool:
    if is_academic_page_visible(page):
        return True

    loc = page.locator('text="اطلاعات تحصیلی" >> visible=true')
    for i in range(loc.count()):
        try:
            loc.nth(i).click(timeout=3000)
            if wait_for_academic_page(page, timeout_ms=4500):
                return True
        except Exception:
            continue

    try:
        clicked = page.evaluate(
            """() => {
                for (const el of document.querySelectorAll('*')) {
                    const txt = (el.innerText || '').trim();
                    if (txt === 'اطلاعات تحصیلی' || txt.startsWith('اطلاعات تحصیلی')) {
                        const rect = el.getBoundingClientRect();
                        if (rect.width > 0 && rect.height > 0 && rect.top < 160) {
                            const bar = el.closest('div, nav, ul, ol, header') || el.parentElement;
                            if (!bar) continue;
                            const icon = bar.querySelector('i, svg, button, a, span[class*="arrow"], span[class*="back"]');
                            if (icon && icon !== el) {
                                icon.click();
                                return true;
                            }
                        }
                    }
                }
                return false;
            }"""
        )
        if clicked and wait_for_academic_page(page, timeout_ms=4500):
            return True
    except Exception:
        pass

    return False


def open_academic_info(page):
    if is_academic_page_visible(page):
        return

    if click_breadcrumb_back(page):
        return

    try:
        page.keyboard.press("Escape")
        if wait_for_academic_page(page, timeout_ms=1500):
            return
    except Exception:
        pass

    page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=30000)
    wait_for_any_text(page, ["اطلاعات تحصیلی", "روزنامه"], timeout_ms=15000)
    if click_breadcrumb_back(page):
        return

    raise RuntimeError("Could not open اطلاعات تحصیلی page.")


def parse_grades_from_text(text: str):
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


def is_ta_or_zero_unit(card_text: str) -> bool:
    norm = to_en_digits(card_text)
    if "تدریس یار" in norm:
        return True
    if re.search(r"واحد\s*کل\s*:\s*0(?:\D|$)", norm):
        return True
    return False


def scrape_courses_grades(page):
    print("Scraping course grades...")
    open_academic_info(page)
    save_debug(page, "04_academic_info")

    semester = None
    try:
        body_txt = clean_text(page.inner_text("body"))
        m_sem = re.search(r"ترم\s+(?:اول|دوم|تابستان)\s+[۰-۹0-9]{2}-[۰-۹0-9]{2}", body_txt)
        if m_sem:
            semester = clean_text(m_sem.group(0))
    except Exception:
        pass

    count = page.locator(DETAIL_BTN_SELECTOR).count()
    print(f"Found {count} course cards with جزئیات.")

    results = []
    for idx in range(count):
        try:
            open_academic_info(page)
            btns = page.locator(DETAIL_BTN_SELECTOR)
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

            if is_ta_or_zero_unit(card_text):
                results.append(
                    {
                        "course": course_title,
                        "card_meta": card_lines[1:6],
                        "grades": [],
                    }
                )
                print(f"  - {course_title}: skipped (TA / 0 unit)")
                continue

            btn.scroll_into_view_if_needed()
            btn.click()

            try:
                page.locator(ACADEMIC_MARKER).first.wait_for(state="hidden", timeout=2500)
            except PlaywrightTimeout:
                pass

            find_frame_with_text(
                page,
                ["تعداد:", "نوع نمره", "درصد مشارکت"],
                timeout_ms=6500,
                step=120,
            )

            if idx == 0:
                save_debug(page, "05_sample_course_grade")

            detail_text = get_all_frames_text(page)
            grades = parse_grades_from_text(detail_text)

            results.append(
                {
                    "course": course_title,
                    "card_meta": card_lines[1:6],
                    "grades": grades,
                }
            )
            print(f"  - {course_title}: {len(grades)} grade(s)")

            click_breadcrumb_back(page)
        except Exception as e:
            print(f"  - Warning scraping course #{idx + 1}: {e}")

    return semester, results


def open_report_subpage(page, button_text: str):
    """باز کردن گزارش از صفحه اطلاعات تحصیلی با اطمینان از تغییر صفحه (یا باز شدن تب جدید)."""
    open_academic_info(page)
    page.wait_for_timeout(450)  # فرصت کوتاه برای آماده شدن رویدادهای SPA بعد از برگشت

    context = page.context
    initial_pages = len(context.pages)

    for attempt in range(3):
        click_visible(page, button_text)

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            # اگر در تب جدید باز شد
            if len(context.pages) > initial_pages:
                new_page = context.pages[-1]
                try:
                    new_page.wait_for_load_state("domcontentloaded", timeout=10000)
                except PlaywrightTimeout:
                    pass
                return new_page, True

            # اگر در همین تب وارد زیرصفحه شد (دکمه‌های صفحه قبل ناپدید شدند)
            if not is_academic_page_visible(page):
                return page, False

            page.wait_for_timeout(150)

        print(f"  - Retrying click on '{button_text}' (attempt {attempt + 2})...")
        page.wait_for_timeout(600)

    raise RuntimeError(f"Clicking '{button_text}' did not leave اطلاعات تحصیلی page.")


def wait_for_report_frame(target_page, content_keywords, timeout_ms: int = 22000):
    """صبر هوشمند برای رندر شدن محتوای گزارش (اولویت با iframeهای داخلی، بدون فریب از breadcrumb)."""
    norm_keywords = [to_en_digits(k) for k in content_keywords]
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    best_child_frame = None

    while time.monotonic() < deadline:
        child_frames = [f for f in target_page.frames if f != target_page.main_frame]

        # ۱) اولویت کامل با فریم‌های داخلی (محل رندر گزارش‌ساز بهستان)
        for frame in child_frames:
            try:
                body_text = to_en_digits(frame.inner_text("body"))
                if not body_text or len(body_text.strip()) < 15:
                    continue

                has_keyword = any(k in body_text for k in norm_keywords)
                row_count = frame.locator("table tr").count()

                if has_keyword and row_count > 0:
                    target_page.wait_for_timeout(400)
                    return frame

                if has_keyword:
                    best_child_frame = frame
                elif row_count >= 2 and len(body_text.strip()) > 60:
                    best_child_frame = best_child_frame or frame
            except Exception:
                continue

        # اگر فریم داخلی با کلیدواژه پیدا شد ولی با div ساخته شده بود (بدون table)، کمی صبر کن و برگردان
        if best_child_frame is not None:
            target_page.wait_for_timeout(700)
            return best_child_frame

        # ۲) اگر گزارش مستقیماً داخل main_frame (بدون iframe) رندر شده بود
        try:
            main_text = to_en_digits(target_page.main_frame.inner_text("body"))
            if any(k in main_text for k in norm_keywords):
                if target_page.main_frame.locator("table tr").count() > 0:
                    target_page.wait_for_timeout(400)
                    return target_page.main_frame
        except Exception:
            pass

        target_page.wait_for_timeout(250)

    # اگر تا پایان مهلت کلیدواژه پیدا نشد، پرمحتواترین فریم داخلی را برگردان
    child_frames = [f for f in target_page.frames if f != target_page.main_frame]
    richest = None
    richest_len = 0
    for frame in child_frames:
        try:
            ln = len(frame.inner_text("body").strip())
            if ln > richest_len:
                richest_len = ln
                richest = frame
        except Exception:
            continue
    return richest or target_page.main_frame


def scrape_report(page, button_text: str, content_keywords, debug_name: str):
    target_page, is_popup = open_report_subpage(page, button_text)
    try:
        frame = wait_for_report_frame(target_page, content_keywords, timeout_ms=22000)
        save_debug(target_page, debug_name)

        tables, lines = extract_tables_and_lines(frame)

        # اگر جدول خالی بود و فریم‌های داخلی دیگری وجود داشت، متن همه فریم‌های داخلی را جمع کن
        if not tables and len(target_page.frames) > 1:
            extra_tables = []
            extra_lines = []
            for f in target_page.frames:
                if f == target_page.main_frame:
                    continue
                try:
                    t, l = extract_tables_and_lines(f)
                    extra_tables.extend(t)
                    extra_lines.extend(l)
                except Exception:
                    continue
            if extra_tables:
                tables = extra_tables
            if extra_lines and len(extra_lines) > len(lines):
                lines = extra_lines

        if not tables and len(lines) < 8:
            log_frame_diagnostics(target_page, button_text)

        return {
            "tables": tables,
            "lines": lines,
        }
    finally:
        if is_popup:
            try:
                target_page.close()
            except Exception:
                pass
        else:
            click_breadcrumb_back(page)


def scrape_weekly_schedule(page):
    print("Scraping برنامه هفتگی...")
    return scrape_report(
        page,
        button_text="برنامه هفتگی",
        content_keywords=[
            "شنبه",
            "یکشنبه",
            "یک شنبه",
            "دوشنبه",
            "سه شنبه",
            "چهارشنبه",
            "پنجشنبه",
            "ساعت شروع",
            "نام درس",
        ],
        debug_name="06_weekly_schedule",
    )


def scrape_exam_schedule(page):
    print("Scraping برنامه امتحانی...")
    return scrape_report(
        page,
        button_text="برنامه امتحانی",
        content_keywords=[
            "تاریخ امتحان",
            "تاریخ و ساعت",
            "ساعت امتحان",
            "شماره صندلی",
            "محل برگزاری",
            "مکان امتحان",
            "نام درس",
            "کد درس",
            "1405/",
            "1404/",
            "1406/",
        ],
        debug_name="07_exam_schedule",
    )


def main():
    started_at = time.monotonic()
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

        # فقط مدیا و فایل‌های سنگین صفحه لاگین CAS مسدود شوند تا گزارش‌ساز پورتال مختل نشود
        if not DEBUG_MODE:
            def _route_filter(route):
                req = route.request
                if req.resource_type == "media":
                    route.abort()
                elif req.resource_type in ("image", "font") and "accounts.aut.ac.ir" in req.url:
                    route.abort()
                else:
                    route.continue_()

            context.route("**/*", _route_filter)

        page = context.new_page()
        page.set_default_timeout(20000)
        page.set_default_navigation_timeout(35000)

        try:
            login_portal(page)
            newspaper = scrape_newspaper(page)

            try:
                semester, courses_grades = scrape_courses_grades(page)
            except Exception as e:
                print(f"Warning scraping courses_grades: {e}")

            try:
                weekly_schedule = scrape_weekly_schedule(page)
            except Exception as e:
                print(f"Warning scraping weekly_schedule: {e}")

            try:
                exam_schedule = scrape_exam_schedule(page)
            except Exception as e:
                print(f"Warning scraping exam_schedule: {e}")
        finally:
            browser.close()

    elapsed_sec = round(time.monotonic() - started_at, 1)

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
                "elapsed_sec": elapsed_sec,
                "semester": semester,
                "newspaper_items": len(newspaper),
                "courses_checked": len(courses_grades),
                "courses_with_grades": sum(1 for c in courses_grades if c["grades"]),
                "weekly_tables": len(weekly_schedule["tables"]),
                "weekly_lines": len(weekly_schedule["lines"]),
                "exam_tables": len(exam_schedule["tables"]),
                "exam_lines": len(exam_schedule["lines"]),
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
