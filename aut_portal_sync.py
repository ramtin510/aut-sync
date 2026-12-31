import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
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
FETCH_WEEKLY_MODE = os.environ.get("FETCH_WEEKLY_SCHEDULE", "auto").strip().lower()

DEBUG_DIR = "portal_debug"
if DEBUG_MODE:
    os.makedirs(DEBUG_DIR, exist_ok=True)

ACADEMIC_MARKER = 'text="برنامه هفتگی" >> visible=true'
DETAIL_BTN_SELECTOR = 'button:has-text("جزئیات"):visible, a:has-text("جزئیات"):visible'
DAY_ORDER = {
    "شنبه": 0,
    "یک شنبه": 1,
    "یکشنبه": 1,
    "دوشنبه": 2,
    "سه شنبه": 3,
    "سه‌شنبه": 3,
    "چهارشنبه": 4,
    "پنج شنبه": 5,
    "پنجشنبه": 5,
    "جمعه": 6,
}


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


def should_fetch_weekly_schedule() -> bool:
    if FETCH_WEEKLY_MODE == "always":
        return True
    if FETCH_WEEKLY_MODE == "never":
        return False
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True
    tehran_tz = timezone(timedelta(hours=3, minutes=30))
    return datetime.now(tehran_tz).hour < 12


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


def find_frame_with_text(page, keywords, timeout_ms: int = 8000, step: int = 120):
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


def get_page_diagnostic(page, http_status=None) -> str:
    try:
        title = clean_text(page.title())
    except Exception:
        title = ""
    try:
        body_sample = clean_text(page.inner_text("body"))[:260]
    except Exception:
        body_sample = ""
    return (
        f"http_status={http_status} | url={page.url} | "
        f"title={title!r} | body={body_sample!r}"
    )


def login_portal_once(page):
    print("Opening portal...")
    resp = page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=45000)
    http_status = resp.status if resp else None

    # صبر هوشمند روی یکی از سه وضعیت: دکمه ورود یکپارچه، فرم لاگین CAS یا داشبورد
    deadline = time.monotonic() + 25.0
    reached_sso = False
    while time.monotonic() < deadline:
        if "accounts.aut.ac.ir" in page.url:
            reached_sso = True
            break

        try:
            body_norm = normalize_fa(page.inner_text("body"))
            if "اطلاعات تحصیلی" in body_norm and "روزنامه" in body_norm:
                print("Already logged in.")
                return
        except Exception:
            pass

        for btn_text in ("ورود از درگاه سامانه یکپارچه", "سامانه یکپارچه"):
            loc = page.get_by_text(btn_text, exact=False)
            if loc.count() > 0:
                try:
                    if loc.first.is_visible():
                        save_debug(page, "01_portal_login")
                        loc.first.click(timeout=10000)
                        page.wait_for_url(
                            "**/accounts.aut.ac.ir/**",
                            wait_until="domcontentloaded",
                            timeout=25000,
                        )
                        reached_sso = True
                        break
                except Exception:
                    pass
        if reached_sso:
            break

        page.wait_for_timeout(250)

    if not reached_sso:
        diag = get_page_diagnostic(page, http_status)
        print(f"LOGIN_PAGE_DIAG: {diag}")
        save_debug(page, "01_login_page_timeout")
        raise RuntimeError(f"SSO button not found on portal login page ({diag})")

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
        diag = get_page_diagnostic(page)
        print(f"SSO_SUBMIT_DIAG: {diag}")
        save_debug(page, "01b_after_submit_timeout")
        raise RuntimeError(f"Did not redirect back to portal after SSO submit ({diag})")

    if not wait_for_any_text(page, ["روزنامه", "اطلاعات تحصیلی"], timeout_ms=35000):
        diag = get_page_diagnostic(page)
        print(f"DASHBOARD_DIAG: {diag}")
        save_debug(page, "02_dashboard_timeout")
        raise RuntimeError(f"Portal dashboard did not finish loading ({diag})")

    save_debug(page, "02_dashboard")
    print("Logged in successfully.")


def login_portal(page, retries: int = 2):
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            login_portal_once(page)
            return
        except Exception as e:
            last_err = e
            print(f"Login attempt {attempt}/{retries} failed: {e}")
            if attempt < retries:
                page.wait_for_timeout(2500)
    raise last_err


def _extract_dashboard_box_lines(header, title: str, forbidden_siblings):
    raw_block = header.evaluate(
        """(el, args) => {
            const { title, forbidden } = args;
            let node = el;
            for (let i = 0; i < 6 && node.parentElement; i++) {
                node = node.parentElement;
                const txt = (node.innerText || '').trim();
                if (txt.includes(title) && !forbidden.some(f => txt.includes(f))) {
                    if (txt.length > title.length + 2) return txt;
                }
            }
            return '';
        }""",
        {"title": title, "forbidden": forbidden_siblings},
    )
    return [
        to_en_digits(clean_text(ln))
        for ln in raw_block.splitlines()
        if clean_text(ln) and clean_text(ln) != title
    ]


def scrape_newspaper(page):
    print("Scraping روزنامه...")
    items = []
    try:
        header = page.get_by_text("روزنامه", exact=True).first
        forbidden = ["کارهای آتی", "تقویم", "حسابدار", "پرکاربرد"]
        items = _extract_dashboard_box_lines(header, "روزنامه", forbidden)
        if not items:
            header.click()
            page.wait_for_timeout(350)
            items = _extract_dashboard_box_lines(header, "روزنامه", forbidden)
        save_debug(page, "03_newspaper")
    except Exception as e:
        print(f"Warning scraping newspaper: {e}")
    return items


def scrape_upcoming_tasks(page):
    print("Scraping کارهای آتی...")
    items = []
    try:
        header = page.get_by_text("کارهای آتی", exact=True).first
        if not header.is_visible():
            return []
        forbidden = ["روزنامه", "تقویم", "حسابدار", "پرکاربرد"]
        items = _extract_dashboard_box_lines(header, "کارهای آتی", forbidden)
        if not items:
            header.click()
            page.wait_for_timeout(350)
            items = _extract_dashboard_box_lines(header, "کارهای آتی", forbidden)
    except Exception as e:
        print(f"Warning scraping upcoming_tasks: {e}")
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


def parse_academic_summary(body_txt: str):
    norm = to_en_digits(body_txt)

    def _find(pattern: str):
        m = re.search(pattern, norm)
        return m.group(1) if m else None

    return {
        "total_gpa": _find(r"معدل\s*کل\s*:\s*([0-9]+(?:\.[0-9]+)?)"),
        "term_gpa": _find(r"معدل\s*ترم\s*:\s*([0-9]+(?:\.[0-9]+)?)"),
        "units_passed": _find(r"گذرانده\s*:\s*([0-9]+(?:\.[0-9]+)?)"),
        "units_taken_total": _find(r"تعداد\s*واحد\s*اخذ\s*شده\s*:\s*([0-9]+(?:\.[0-9]+)?)"),
        "units_unannounced": _find(r"اعلام\s*نشده\s*:\s*([0-9]+(?:\.[0-9]+)?)"),
    }


def parse_course_card_meta(card_lines):
    code = None
    group = None
    units = None
    final_grade = None

    for raw_ln in card_lines[1:]:
        ln = to_en_digits(raw_ln)
        m_cg = re.search(r"(\d{5,})\s*گروه\s*(\d+)", ln)
        if m_cg:
            code, group = m_cg.group(1), m_cg.group(2)
            continue
        m_u = re.search(r"واحد\s*کل\s*:\s*([0-9]+(?:\.[0-9]+)?)", ln)
        if m_u:
            val = float(m_u.group(1))
            units = int(val) if val.is_integer() else val
            continue
        m_fg = re.search(r"نتیجه\s*نمره\s*:\s*(.+)", ln)
        if m_fg:
            fg = clean_text(m_fg.group(1))
            if fg and fg not in ("نامشخص", "-", "_", "--"):
                final_grade = fg

    return code, group, units, final_grade


def parse_grades_from_text(text: str):
    raw_grades = []
    normalized = to_en_digits(text)
    pattern = re.compile(
        r"نوع\s*نمره\s*:\s*([^\n]+?)\s+"
        r"(?:ضریب\s*ت[اأ]ثیر[^:]*:\s*([0-9.,]+)\s+)?"
        r"نمره\s*:\s*([0-9.,]+|[^\n]+)",
        re.MULTILINE,
    )
    for m in pattern.finditer(normalized):
        raw_grades.append(
            {
                "type": clean_text(m.group(1)),
                "weight": clean_text(m.group(2)) if m.group(2) else None,
                "score": clean_text(m.group(3)),
            }
        )

    if not raw_grades and "نوع نمره" in normalized:
        lines = [clean_text(x) for x in normalized.splitlines() if clean_text(x)]
        current = {}
        for ln in lines:
            if ln.startswith("نوع نمره"):
                if current:
                    raw_grades.append(current)
                current = {"type": clean_text(ln.split(":", 1)[-1])}
            elif "ضریب" in ln and ":" in ln:
                current["weight"] = clean_text(ln.split(":", 1)[-1])
            elif ln.startswith("نمره") and ":" in ln:
                current["score"] = clean_text(ln.split(":", 1)[-1])
        if current:
            raw_grades.append(current)

    cleaned = []
    for g in raw_grades:
        item = {"type": g.get("type", ""), "score": g.get("score", "")}
        w = g.get("weight")
        if w:
            try:
                if float(w.replace(",", ".")) != 0.0:
                    item["weight"] = w
            except ValueError:
                item["weight"] = w
        cleaned.append(item)

    return cleaned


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
    academic_summary = {}
    try:
        body_txt = page.inner_text("body")
        norm_body = to_en_digits(body_txt)
        m_sem = re.search(r"ترم\s+(?:اول|دوم|تابستان)\s+[0-9]{2}-[0-9]{2}", norm_body)
        if m_sem:
            semester = clean_text(m_sem.group(0))
        academic_summary = parse_academic_summary(body_txt)
    except Exception as e:
        print(f"Warning parsing academic summary: {e}")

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
            course_title = to_en_digits(card_lines[0]) if card_lines else f"Course #{idx + 1}"

            if is_ta_or_zero_unit(card_text):
                print(f"  - {course_title}: skipped (TA / 0 unit)")
                continue

            code, group, units, final_grade = parse_course_card_meta(card_lines)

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
                    "code": code,
                    "group": group,
                    "units": units,
                    "final_grade": final_grade,
                    "grades": grades,
                }
            )
            print(f"  - {course_title}: {len(grades)} grade(s)")

            click_breadcrumb_back(page)
        except Exception as e:
            print(f"  - Warning scraping course #{idx + 1}: {e}")

    results.sort(key=lambda c: (c.get("code") or "", c.get("course") or ""))
    return semester, academic_summary, results


def open_report_subpage(page, button_text: str):
    open_academic_info(page)
    page.wait_for_timeout(450)

    context = page.context
    initial_pages = len(context.pages)

    for attempt in range(3):
        click_visible(page, button_text)

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if len(context.pages) > initial_pages:
                new_page = context.pages[-1]
                try:
                    new_page.wait_for_load_state("domcontentloaded", timeout=10000)
                except PlaywrightTimeout:
                    pass
                return new_page, True

            if not is_academic_page_visible(page):
                return page, False

            page.wait_for_timeout(150)

        print(f"  - Retrying click on '{button_text}' (attempt {attempt + 2})...")
        page.wait_for_timeout(600)

    raise RuntimeError(f"Clicking '{button_text}' did not leave اطلاعات تحصیلی page.")


def wait_for_report_frame(target_page, content_keywords, timeout_ms: int = 22000):
    norm_keywords = [to_en_digits(k) for k in content_keywords]
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    best_child_frame = None

    while time.monotonic() < deadline:
        child_frames = [f for f in target_page.frames if f != target_page.main_frame]

        for frame in child_frames:
            try:
                body_text = to_en_digits(frame.inner_text("body"))
                if not body_text or len(body_text.strip()) < 15:
                    continue

                has_keyword = any(k in body_text for k in norm_keywords)
                row_count = frame.locator("table tr").count()

                if has_keyword and row_count > 0:
                    target_page.wait_for_timeout(350)
                    return frame

                if has_keyword:
                    best_child_frame = frame
                elif row_count >= 2 and len(body_text.strip()) > 60:
                    best_child_frame = best_child_frame or frame
            except Exception:
                continue

        if best_child_frame is not None:
            target_page.wait_for_timeout(600)
            return best_child_frame

        try:
            main_text = to_en_digits(target_page.main_frame.inner_text("body"))
            if any(k in main_text for k in norm_keywords):
                if target_page.main_frame.locator("table tr").count() > 0:
                    target_page.wait_for_timeout(350)
                    return target_page.main_frame
        except Exception:
            pass

        target_page.wait_for_timeout(200)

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


def parse_weekly_schedule_from_frame(frame):
    raw_entries = frame.evaluate(
        r"""() => {
            const toEn = (s) => (s || '')
                .replace(/[۰-۹]/g, d => '۰۱۲۳۴۵۶۷۸۹'.indexOf(d))
                .replace(/[٠-٩]/g, d => '٠١٢٣٤٥٦٧٨٩'.indexOf(d))
                .replace(/ي/g, 'ی')
                .replace(/ك/g, 'ک');

            const fmtTime = (mins) => {
                if (typeof mins !== 'number' || Number.isNaN(mins)) return null;
                const total = Math.round(mins);
                const h = Math.floor(total / 60);
                const m = total % 60;
                return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0');
            };

            const candidates = Array.from(document.querySelectorAll('table')).filter(tbl => {
                const t = toEn(tbl.innerText || '');
                return t.includes('روز/ساعت') && (t.includes('شنبه') || t.includes('دوشنبه'));
            });
            if (!candidates.length) return [];
            candidates.sort((a, b) => a.querySelectorAll('table').length - b.querySelectorAll('table').length);
            const table = candidates[0];

            const rows = Array.from(table.querySelectorAll(':scope > tbody > tr, :scope > thead > tr, :scope > tr'));
            const headerIdx = rows.findIndex(tr => toEn(tr.innerText || '').includes('روز/ساعت'));
            if (headerIdx < 0) return [];

            const slotStart = {};
            const slotEnd = {};
            let hc = 0;
            for (const cell of rows[headerIdx].querySelectorAll(':scope > th, :scope > td')) {
                const cs = cell.colSpan || 1;
                const txt = toEn(cell.innerText || '');
                const matches = [...txt.matchAll(/(\d{1,2}):(\d{2})/g)];
                if (matches.length >= 2) {
                    const t0 = parseInt(matches[0][1], 10) * 60 + parseInt(matches[0][2], 10);
                    const t1 = parseInt(matches[1][1], 10) * 60 + parseInt(matches[1][2], 10);
                    const step = (t1 - t0) / cs;
                    for (let k = 0; k < cs; k++) {
                        slotStart[hc + k] = t0 + k * step;
                        slotEnd[hc + k] = t0 + (k + 1) * step;
                    }
                }
                hc += cs;
            }

            const occupied = {};
            const rowDay = {};
            const results = [];

            for (let r = headerIdx + 1; r < rows.length; r++) {
                if (!occupied[r]) occupied[r] = {};
                let c = 0;
                const cells = rows[r].querySelectorAll(':scope > th, :scope > td');
                for (const cell of cells) {
                    while (occupied[r][c]) c++;
                    const cs = cell.colSpan || 1;
                    const rs = cell.rowSpan || 1;
                    const txt = toEn(cell.innerText || '').replace(/\s+/g, ' ').trim();

                    for (let dr = 0; dr < rs; dr++) {
                        if (!occupied[r + dr]) occupied[r + dr] = {};
                        for (let dc = 0; dc < cs; dc++) {
                            occupied[r + dr][c + dc] = true;
                        }
                    }

                    if (c === 0) {
                        if (txt) {
                            for (let dr = 0; dr < rs; dr++) {
                                rowDay[r + dr] = txt;
                            }
                        }
                    } else if (txt) {
                        const startMin = slotStart[c];
                        const endMin = slotEnd[c + cs - 1];
                        results.push({
                            day: rowDay[r] || '',
                            start_time: fmtTime(startMin),
                            end_time: fmtTime(endMin),
                            raw: txt,
                        });
                    }
                    c += cs;
                }
            }
            return results;
        }"""
    )

    items = []
    for entry in raw_entries:
        day = clean_text(entry.get("day", ""))
        raw = to_en_digits(clean_text(entry.get("raw", "")))
        if not raw:
            continue

        class_part = re.split(r"\s*امتحان\s*:", raw, maxsplit=1)[0].strip()

        location = None
        m_loc = re.search(r"محل\s*:\s*(.+)$", class_part)
        if m_loc:
            location = clean_text(m_loc.group(1))
            class_part = class_part[: m_loc.start()].strip()

        group = None
        m_grp = re.search(r"گروه\s*:\s*(\d+)", class_part)
        if m_grp:
            group = m_grp.group(1)
            class_part = class_part[: m_grp.start()].strip()

        course = clean_text(class_part)
        items.append(
            {
                "day": day,
                "start_time": entry.get("start_time"),
                "end_time": entry.get("end_time"),
                "course": course,
                "group": group,
                "location": location,
                "is_ta": "تدریس یار" in course,
            }
        )

    items.sort(
        key=lambda x: (
            DAY_ORDER.get(x.get("day") or "", 99),
            x.get("start_time") or "99:99",
            x.get("course") or "",
        )
    )
    return items


def parse_exam_schedule_from_frame(frame):
    raw_rows = frame.evaluate(
        """() => {
            const all = Array.from(document.querySelectorAll('table'));
            const leaf = all.filter(tbl => !tbl.querySelector('table'));
            const target = leaf.length ? leaf : all;
            const rows = [];
            for (const tbl of target) {
                for (const tr of tbl.querySelectorAll('tr')) {
                    const cells = Array.from(tr.querySelectorAll('th, td'))
                        .map(td => (td.innerText || '').replace(/\\s+/g, ' ').trim());
                    if (cells.some(Boolean)) rows.push(cells);
                }
            }
            return rows;
        }"""
    )

    day_names = set(DAY_ORDER.keys())
    exams = []
    seen = set()

    for row in raw_rows:
        norm_cells = [to_en_digits(clean_text(c)) for c in row]

        anchor = None
        for i, cell in enumerate(norm_cells):
            if re.match(r"^\d{5,}_\d+$", cell):
                anchor = i
                break
        if anchor is None:
            continue

        code, group = norm_cells[anchor].split("_", 1)
        course = norm_cells[anchor + 1] if anchor + 1 < len(norm_cells) else ""
        professor = norm_cells[anchor + 2] if anchor + 2 < len(norm_cells) else ""

        if "تدریس یار" in course:
            continue

        day = None
        exam_date = None
        exam_time = None
        location = None

        for cell in norm_cells[anchor + 3 :]:
            if not cell or cell in ("--", "-", "_"):
                continue

            if day is None and cell in day_names:
                day = cell
                continue

            m_date = re.search(r"(14\d{2}/\d{2}/\d{2})", cell)
            m_time = re.search(r"(\d{2}:\d{2}\s*-\s*\d{2}:\d{2})", cell)
            if m_date or m_time:
                if m_date:
                    exam_date = m_date.group(1)
                if m_time:
                    exam_time = m_time.group(1).replace(" ", "")
                continue

            if location is None:
                location = cell
            else:
                location = f"{location} - {cell}"

        if not exam_date and not day:
            continue

        dedup_key = (code, group, exam_date, exam_time)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        exams.append(
            {
                "code": code,
                "group": group,
                "course": course,
                "professor": professor,
                "day": day,
                "date": exam_date,
                "time": exam_time,
                "location": location,
            }
        )

    exams.sort(key=lambda x: (x.get("date") or "", x.get("time") or "", x.get("course") or ""))
    return exams


def scrape_weekly_schedule(page):
    print("Scraping برنامه هفتگی...")
    target_page, is_popup = open_report_subpage(page, "برنامه هفتگی")
    try:
        frame = wait_for_report_frame(
            target_page,
            ["روز/ساعت", "شنبه", "یک شنبه", "دوشنبه"],
            timeout_ms=22000,
        )
        save_debug(target_page, "06_weekly_schedule")

        items = parse_weekly_schedule_from_frame(frame)
        if not items:
            for f in target_page.frames:
                if f == frame:
                    continue
                try:
                    items = parse_weekly_schedule_from_frame(f)
                    if items:
                        break
                except Exception:
                    continue
        return items
    finally:
        if is_popup:
            try:
                target_page.close()
            except Exception:
                pass
        else:
            click_breadcrumb_back(page)


def scrape_exam_schedule(page):
    print("Scraping برنامه امتحانی...")
    target_page, is_popup = open_report_subpage(page, "برنامه امتحانی")
    try:
        frame = wait_for_report_frame(
            target_page,
            ["تاریخ و ساعت", "نام استاد", "شماره و گروه درس", "1405/", "1406/"],
            timeout_ms=22000,
        )
        save_debug(target_page, "07_exam_schedule")

        items = parse_exam_schedule_from_frame(frame)
        if not items:
            for f in target_page.frames:
                if f == frame:
                    continue
                try:
                    items = parse_exam_schedule_from_frame(f)
                    if items:
                        break
                except Exception:
                    continue
        return items
    finally:
        if is_popup:
            try:
                target_page.close()
            except Exception:
                pass
        else:
            click_breadcrumb_back(page)


def compute_content_hash(data: dict) -> str:
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def post_webhook(payload: dict):
    if not WEBHOOK_URL:
        print("N8N_PORTAL_WEBHOOK_URL is not set; skipped webhook POST.")
        return
    resp = requests.post(WEBHOOK_URL, json=payload, timeout=45)
    resp.raise_for_status()
    print(f"Webhook delivered: HTTP {resp.status_code}")


def main():
    started_at = time.monotonic()
    semester = None
    academic_summary = {}
    newspaper = []
    upcoming_tasks = []
    courses_grades = []
    exam_schedule = []
    fetch_weekly = should_fetch_weekly_schedule()
    weekly_schedule = [] if fetch_weekly else None

    try:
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
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            )

            # فقط مدیا و فایل‌های سنگین صفحه لاگین CAS مسدود شوند تا صفحه ورود و گزارش‌ساز پورتال مختل نشود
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
                login_portal(page, retries=2)
                newspaper = scrape_newspaper(page)
                upcoming_tasks = scrape_upcoming_tasks(page)

                try:
                    semester, academic_summary, courses_grades = scrape_courses_grades(page)
                except Exception as e:
                    print(f"Warning scraping courses_grades: {e}")

                if fetch_weekly:
                    try:
                        weekly_schedule = scrape_weekly_schedule(page)
                    except Exception as e:
                        print(f"Warning scraping weekly_schedule: {e}")
                else:
                    print("Skipping برنامه هفتگی (afternoon scheduled run).")

                try:
                    exam_schedule = scrape_exam_schedule(page)
                except Exception as e:
                    print(f"Warning scraping exam_schedule: {e}")
            finally:
                browser.close()

        elapsed_sec = round(time.monotonic() - started_at, 1)

        content_hash = compute_content_hash(
            {
                "semester": semester,
                "academic_summary": academic_summary,
                "newspaper": newspaper,
                "upcoming_tasks": upcoming_tasks,
                "courses_grades": courses_grades,
                "exam_schedule": exam_schedule,
            }
        )

        payload = {
            "status": "ok",
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "elapsed_sec": elapsed_sec,
            "content_hash": content_hash,
            "semester": semester,
            "academic_summary": academic_summary,
            "newspaper": newspaper,
            "upcoming_tasks": upcoming_tasks,
            "courses_grades": courses_grades,
            "exam_schedule": exam_schedule,
            "weekly_schedule": weekly_schedule,
        }

        if DEBUG_MODE:
            with open(os.path.join(DEBUG_DIR, "portal_output.json"), "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)

        print(
            json.dumps(
                {
                    "status": "ok",
                    "elapsed_sec": elapsed_sec,
                    "content_hash": content_hash[:12],
                    "semester": semester,
                    "newspaper_items": len(newspaper),
                    "upcoming_tasks": len(upcoming_tasks),
                    "courses_checked": len(courses_grades),
                    "courses_with_grades": sum(1 for c in courses_grades if c["grades"]),
                    "exams_count": len(exam_schedule),
                    "weekly_classes": len(weekly_schedule) if weekly_schedule is not None else "skipped",
                },
                ensure_ascii=False,
            )
        )

        post_webhook(payload)

    except Exception as err:
        elapsed_sec = round(time.monotonic() - started_at, 1)
        error_payload = {
            "status": "error",
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "elapsed_sec": elapsed_sec,
            "error_type": type(err).__name__,
            "error_message": str(err)[:500],
        }
        print(f"FATAL ERROR: {error_payload}")
        try:
            post_webhook(error_payload)
        except Exception as wh_err:
            print(f"Failed to deliver error webhook: {wh_err}")
        raise


if __name__ == "__main__":
    main()
