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


def wait_settled(page, ms: int = 1500):
    try:
        page.wait_for_load_state("networkidle", timeout=7000)
    except PlaywrightTimeout:
        pass
    page.wait_for_timeout(ms)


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
            'button:has-text("برنامه امتحانی"):visible'
        )
        return loc.count() > 0
    except Exception:
        return False


def wait_
