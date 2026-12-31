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
