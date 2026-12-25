#!/usr/bin/env python3
"""
Triangle Kids Activity Finder - 5-Town Scraper (plain Python, no AI).

Scrapes upcoming kids/youth/teen parks & recreation classes from:
  - Cary           (WebTrac: nccaryweb.myvscloud.com)
  - Holly Springs  (WebTrac: nchollyspringsweb.myvscloud.com)
  - Fuquay-Varina  (WebTrac: ncfuquayvarinaweb.myvscloud.com)
  - Morrisville    (ActiveNet REST API: anc.apm.activecommunities.com/mprplaymorr)
  - Apex           (ActiveNet REST API: anc.apm.activecommunities.com/apexparksrecculres)

Outputs normalized JSON to classes.json and caches geocoded venues in venue_coords.json.

Usage:
  python3 scrape_triangle.py [--out classes.json] [--strict] [--skip-counts] [--skip-geocode]
  python3 scrape_triangle.py --webtrac-playwright [--out docs/triangle-classes.json] [--strict]
"""
import argparse
import atexit
import html as html_lib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from curl_cffi import requests

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(HERE, "classes.json")
GEOCODE_CACHE = os.path.join(HERE, "venue_coords.json")

TIMEOUT = 35
RETRIES = 2
WORKERS = 4  # polite concurrency for ActiveNet
WEBTRAC_WORKERS = 1  # sequential WebTrac requests; parallel hits trigger Cloudflare 403s
WEBTRAC_IMPERSONATIONS = ("chrome120", "chrome116", "chrome110", "firefox160", "chrome")
WEBTRAC_PLAYWRIGHT = False
WEBTRAC_DELAY = 0.25

WEBTRAC_TOWNS = {
    "cary": {
        "label": "Cary",
        "base": "https://nccaryweb.myvscloud.com/webtrac/web/",
        "types": [
            "Education", "Environmental Education", "Events", "Fitness and Wellness",
            "Games and Gatherings", "Outdoor Recreation", "Performing Arts",
            "Specialized Recreation", "Sports Instruction and Events", "Studio Arts",
            "Summer Camps", "Tennis", "Track Out and Teacher Workdays", "Visual Arts",
        ],
        "subdivide": "beginmonth",
    },
    "holly-springs": {
        "label": "Holly Springs",
        "base": "https://nchollyspringsweb.myvscloud.com/webtrac/web/",
        "types": [
            "After School", "Art", "Athletics", "Before School", "Clubs", "Cooking",
            "Dance", "Drama", "Education", "Events", "Fitness", "Music",
            "Nature and Outdoor", "Pickleball", "Preschool Sports", "Special Interest",
            "Specialized Recreation", "Summer Camp", "Technology", "Tennis", "Track Out",
        ],
        "subdivide": "daysofweek",
    },
    "fuquay-varina": {
        "label": "Fuquay-Varina",
        "base": "https://ncfuquayvarinaweb.myvscloud.com/webtrac/web/",
        "types": [
            "Art and Culture", "Athletics", "Camp", "Camps", "Dance",
            "Education and Enrichment", "Event", "Fitness and Wellness",
            "Games and Socials", "Music", "Nature and Outdoor Education",
            "Special Events", "Specialized Recreation", "Technology",
            "Theatre", "Visual Arts",
        ],
        "subdivide": "beginmonth",
    },
}

ACTIVENET_TOWNS = {
    "morrisville": {
        "label": "Morrisville",
        "slug": "mprplaymorr",
    },
    "apex": {
        "label": "Apex",
        "slug": "apexparksrecculres",
    },
}

# Known real street addresses for major community centers to assist Nominatim geocoding
# (Coordinates themselves are NEVER hardcoded; they are resolved via Nominatim and cached.)
KNOWN_ADDRESSES = {
    ("cary", "bond park community center"): "150 Metro Park Dr, Cary, NC 27513",
    ("cary", "herbert c. young community center"): "101 Wilkinson Ave, Cary, NC 27513",
    ("cary", "middle creek community center"): "123 Middle Creek Park Ave, Apex, NC 27539",
    ("cary", "cary arts center"): "101 Dry Ave, Cary, NC 27511",
    ("cary", "the hive"): "712 Slash Pine Dr, Cary, NC 27519",
    ("cary", "cary tennis park"): "2727 Louis Stephens Dr, Cary, NC 27519",
    ("cary", "page-walker arts & history center"): "119 Ambassador Loop, Cary, NC 27513",
    ("cary", "stevens nature center"): "2625 Kildaire Farm Rd, Cary, NC 27518",
    ("cary", "cary theater"): "122 E Chatham St, Cary, NC 27511",
    ("cary", "downtown cary park"): "327 S Academy St, Cary, NC 27511",
    ("cary", "bond park boathouse"): "801 High House Rd, Cary, NC 27513",
    ("cary", "sk8-cary"): "2040 NW Maynard Rd, Cary, NC 27513",
    ("holly-springs", "hunt recreation center"): "301 Stinson Ave, Holly Springs, NC 27540",
    ("holly-springs", "w.e. hunt recreation center"): "301 Stinson Ave, Holly Springs, NC 27540",
    ("holly-springs", "holly springs cultural center"): "300 W Ballentine St, Holly Springs, NC 27540",
    ("holly-springs", "bass lake park"): "900 Bass Lake Rd, Holly Springs, NC 27540",
    ("holly-springs", "womble park"): "1201 Grigsby Ave, Holly Springs, NC 27540",
    ("holly-springs", "sugg farm"): "2401 Grigsby Ave, Holly Springs, NC 27540",
    ("holly-springs", "ting park"): "101 Sportsmanship Way, Holly Springs, NC 27540",
    ("fuquay-varina", "fuquay-varina community center"): "820 S Main St, Fuquay-Varina, NC 27526",
    ("fuquay-varina", "fuquay-varina arts center"): "123 E Vance St, Fuquay-Varina, NC 27526",
    ("fuquay-varina", "south park community center"): "820 S Main St, Fuquay-Varina, NC 27526",
    ("fuquay-varina", "action park"): "609 Wake Chapel Rd, Fuquay-Varina, NC 27526",
    ("fuquay-varina", "hilltop needles community center"): "4525 Hilltop Needmore Rd, Fuquay-Varina, NC 27526",
    ("fuquay-varina", "hilltop needmore town park community center"): "4525 Hilltop Needmore Rd, Fuquay-Varina, NC 27526",
    ("morrisville", "cedar fork community center"): "1050 B Town Hall Dr, Morrisville, NC 27560",
    ("morrisville", "morrisville aquatics & fitness center"): "1301 Morrisville Pkwy, Morrisville, NC 27560",
    ("morrisville", "morrisville community park"): "1520 Morrisville Pkwy, Morrisville, NC 27560",
    ("morrisville", "church street park"): "5800 Cricket Pitch Way, Morrisville, NC 27560",
    ("morrisville", "shiloh park"): "922 Church St, Morrisville, NC 27560",
    ("apex", "john m. brown community center"): "53 Hunter St, Apex, NC 27502",
    ("apex", "the halle cultural arts center"): "237 N Salem St, Apex, NC 27502",
    ("apex", "apex nature park"): "2600 Evans Rd, Apex, NC 27502",
    ("apex", "pleasant park"): "3400 Pleasant Plains Rd, Apex, NC 27502",
    ("apex", "apex community park"): "2200 Laura Duncan Rd, Apex, NC 27502",
    ("apex", "kelly road park"): "1609 Kelly Rd, Apex, NC 27502",
    ("apex", "apex senior center"): "63 Hunter St, Apex, NC 27502",
}

_local = threading.local()
_pw_fetcher = None
_webtrac_playwright_failed = False


class HtmlResponse:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code


def get_session():
    if not hasattr(_local, "s"):
        _local.s = requests.Session(impersonate="chrome")
    return _local.s


def log(*args):
    print(*args, file=sys.stderr, flush=True)


def is_webtrac_url(url):
    return ".myvscloud.com/" in (url or "")


def is_blocked_html(text, status_code=200):
    if status_code != 200:
        return True
    head = (text or "")[:4000]
    return (
        "Just a moment" in head
        or "Attention Required" in head
        or "Sorry, you have been blocked" in head
    )


def get_webtrac_session(url, impersonate):
    # myvscloud.com sets Cloudflare cookies on a shared parent domain; reusing one
    # session across Cary / Fuquay / Holly Springs caused later hosts to 403.
    host = url.split("/")[2]
    if not hasattr(_local, "webtrac_sessions"):
        _local.webtrac_sessions = {}
    key = (host, impersonate)
    if key not in _local.webtrac_sessions:
        _local.webtrac_sessions[key] = requests.Session(impersonate=impersonate)
    return _local.webtrac_sessions[key]


class PlaywrightWebTracFetcher:
    """One Chromium browser; a fresh context per WebTrac host so clearance cookies stay isolated."""

    def __init__(self):
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._host = None

    def start(self):
        if self._browser:
            return
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        launch_kwargs = {
            "headless": True,
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        try:
            # Prefer installed Chrome so GitHub runners use new headless, not the
            # more detectable chrome-headless-shell build.
            self._browser = self._pw.chromium.launch(channel="chrome", **launch_kwargs)
        except Exception:
            self._browser = self._pw.chromium.launch(**launch_kwargs)

    def close(self):
        for obj_name in ("_context", "_browser"):
            obj = getattr(self, obj_name)
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
                setattr(self, obj_name, None)
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._page = None
        self._host = None

    def _wait_until_clear(self, timeout_s=20):
        deadline = time.time() + timeout_s
        html = ""
        while time.time() < deadline:
            try:
                title = self._page.title()
                html = self._page.content()
            except Exception:
                time.sleep(0.5)
                continue
            # Hard WAF blocks will not clear by waiting.
            if "Attention Required" in title or "Sorry, you have been blocked" in (html or "")[:4000]:
                return html
            if not is_blocked_html(html, 200) and "Just a moment" not in title:
                return html
            time.sleep(1)
        try:
            return self._page.content()
        except Exception:
            return html

    def _ensure_host(self, url):
        host = url.split("/")[2]
        if self._host == host and self._context and self._page:
            return
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
        self._context = self._browser.new_context(
            locale="en-US",
            viewport={"width": 1366, "height": 768},
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        self._page = self._context.new_page()
        self._page.set_default_timeout(TIMEOUT * 1000)
        self._page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        warmup = f"https://{host}/webtrac/web/search.html?module=AR&display=Detail"
        log(f"  [webtrac] Playwright warmup {host}")
        self._page.goto(warmup, wait_until="domcontentloaded", timeout=TIMEOUT * 1000)
        html = self._wait_until_clear()
        if is_blocked_html(html, 200):
            raise RuntimeError(f"Playwright warmup blocked for {host}")
        self._host = host

    def get(self, url):
        self.start()
        self._ensure_host(url)
        # Prefer the browser cookie jar via the context request API after warmup.
        try:
            resp = self._context.request.get(url, timeout=TIMEOUT * 1000)
            text = resp.text()
            if not is_blocked_html(text, resp.status):
                return HtmlResponse(text, resp.status)
        except Exception:
            pass
        self._page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT * 1000)
        html = self._wait_until_clear()
        if is_blocked_html(html, 200):
            raise RuntimeError(f"Playwright fetch blocked: {url}")
        return HtmlResponse(html, 200)


def get_playwright_fetcher():
    global _pw_fetcher
    if _pw_fetcher is None:
        _pw_fetcher = PlaywrightWebTracFetcher()
        atexit.register(_pw_fetcher.close)
    return _pw_fetcher


def webtrac_get_curl(url):
    last = None
    impersonations = list(WEBTRAC_IMPERSONATIONS)
    current = getattr(_local, "webtrac_impersonate", impersonations[0])
    if current in impersonations:
        impersonations.remove(current)
        impersonations.insert(0, current)
    for impersonate in impersonations:
        # One retry per fingerprint; rotating too aggressively can escalate a Cloudflare block.
        for attempt in range(2):
            try:
                r = get_webtrac_session(url, impersonate).get(url, timeout=TIMEOUT)
                if not is_blocked_html(r.text, r.status_code):
                    _local.webtrac_impersonate = impersonate
                    time.sleep(WEBTRAC_DELAY)
                    return HtmlResponse(r.text, r.status_code)
                last = f"HTTP {r.status_code}"
            except Exception as e:
                last = repr(e)
            time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"GET failed ({last}): {url}")


def webtrac_get_playwright(url):
    last = None
    for attempt in range(2):
        try:
            r = get_playwright_fetcher().get(url)
            if not is_blocked_html(r.text, r.status_code):
                time.sleep(WEBTRAC_DELAY)
                return r
            last = f"HTTP {r.status_code}"
            if "Attention Required" in (r.text or "")[:4000] or "Sorry, you have been blocked" in (r.text or "")[:4000]:
                break
        except Exception as e:
            last = repr(e)
            if "blocked" in str(e).lower():
                break
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET failed ({last}): {url}")


def webtrac_get(url):
    global _webtrac_playwright_failed
    if WEBTRAC_PLAYWRIGHT and not _webtrac_playwright_failed:
        try:
            return webtrac_get_playwright(url)
        except Exception as e:
            log(f"  [webtrac] Playwright failed ({e}); falling back to curl_cffi")
            _webtrac_playwright_failed = True
    try:
        return webtrac_get_curl(url)
    except Exception as curl_err:
        if _webtrac_playwright_failed or WEBTRAC_PLAYWRIGHT:
            raise
        log(f"  [webtrac] curl_cffi blocked ({curl_err}); trying Playwright Chromium")
        return webtrac_get_playwright(url)


def http_get(url, headers=None):
    if is_webtrac_url(url):
        return webtrac_get(url)
    last = None
    for attempt in range(RETRIES + 1):
        try:
            r = get_session().get(url, headers=headers, timeout=TIMEOUT)
            if r.status_code == 200 and "Just a moment" not in r.text[:3000]:
                return r
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = repr(e)
        time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"GET failed ({last}): {url}")


def http_post_json(url, payload, headers=None):
    last = None
    for attempt in range(RETRIES + 1):
        try:
            r = get_session().post(url, json=payload, headers=headers, timeout=TIMEOUT)
            if r.status_code == 200:
                return r
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = repr(e)
        time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"POST failed ({last}): {url}")


# ------------------------------------------------------------ Parsing helpers

DAY_MAP = {
    "su": 6, "sun": 6, "sunday": 6,
    "m": 0, "mo": 0, "mon": 0, "monday": 0,
    "tu": 1, "tue": 1, "tues": 1, "tuesday": 1,
    "w": 2, "we": 2, "wed": 2, "wednesday": 2,
    "th": 3, "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "f": 4, "fr": 4, "fri": 4, "friday": 4,
    "sa": 5, "sat": 5, "saturday": 5,
}
DAY_CANON = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def parse_days(days_str):
    """Return sorted list of canonical 3-letter days ['Mon', 'Wed'] from town strings."""
    if not days_str:
        return []
    s = days_str.strip()
    if re.search(r"m\s*-\s*f|mon\s*-\s*fri", s, re.I):
        return ["Mon", "Tue", "Wed", "Thu", "Fri"]
    found = set()
    for tok in re.split(r"[,/\s&]+", s):
        t = tok.strip().lower().rstrip(".")
        if t in DAY_MAP:
            found.add(DAY_MAP[t])
    return [DAY_CANON[i] for i in sorted(found)]


def parse_date_str(s):
    """Parse MM/DD/YYYY, YYYY-MM-DD, or 'January 5, 2027' -> YYYY-MM-DD or None."""
    if not s:
        return None
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def parse_date_range(s):
    if not s:
        return None, None
    s = s.strip()
    parts = re.split(r"\s+to\s+|\s*-\s*(?=\d{1,2}/|\d{4}-|[A-Za-z])", s, maxsplit=1)
    if len(parts) == 2:
        return parse_date_str(parts[0]), parse_date_str(parts[1])
    d = parse_date_str(s)
    return d, d


def count_meetings(start_iso, end_iso, days_canon):
    """Estimate number of class meetings between start and end dates inclusive."""
    if not start_iso:
        return None
    try:
        d1 = date.fromisoformat(start_iso)
        d2 = date.fromisoformat(end_iso) if end_iso else d1
    except ValueError:
        return None
    if d2 < d1:
        return 1
    if d1 == d2:
        return 1
    span = (d2 - d1).days
    if span > 400:
        return None
    if not days_canon:
        # Assume weekly if multi-week, else daily for short camp
        return max(1, (span // 7) + 1) if span >= 14 else (span + 1)
    target_wds = {DAY_CANON.index(d) for d in days_canon if d in DAY_CANON}
    if not target_wds:
        return None
    cnt = 0
    cur = d1
    while cur <= d2:
        if cur.weekday() in target_wds:
            cnt += 1
        cur += timedelta(days=1)
    return max(cnt, 1)


def parse_ages(age_text, min_y=None, min_m=None, max_y=None, max_m=None):
    """Return (min_age_float, max_age_float, clean_age_text)."""
    # ActiveNet sends 0/0/0/0 when the numeric age fields are blank; the real age is then in the text
    # ("Any" = all ages, or "At least 5 but less than 12y ..."). Treating 0/0 as an age made those
    # classes "0-0 mos", which matched only age 0.
    if (min_y or 0) == 0 and (min_m or 0) == 0 and (max_y or 0) == 0 and (max_m or 0) == 0:
        min_y = max_y = None
        min_m = max_m = None
    if min_y is not None or max_y is not None:
        mn = (min_y or 0) + (min_m or 0) / 12.0 if min_y is not None else None
        mx = (max_y or 0) + (max_m or 0) / 12.0 if max_y is not None else None
        # ActiveNet uses max age 0 (with min > 0) to mean open-ended, e.g. "55+", "18+".
        if mx == 0 and not max_m and mn is not None and mn > 0:
            mx = None
        if mx is not None and mx >= 90:
            mx = None
        if mn is not None and mx is not None:
            if mn < 1 and mx < 1:
                txt = f"{int(round(mn*12))}-{int(round(mx*12))} mos"
            else:
                mn_d = int(round(mn)) if abs(mn - round(mn)) < 0.15 else round(mn, 1)
                mx_d = int(round(mx)) if abs(mx - round(mx)) < 0.15 else round(mx, 1)
                txt = f"{mn_d}-{mx_d}"
        elif mn is not None:
            txt = f"{int(mn)}+"
        elif mx is not None:
            txt = f"Up to {int(mx)}"
        else:
            txt = "All Ages"
        return (round(mn, 2) if mn is not None else None,
                round(mx, 2) if mx is not None else None,
                txt)

    if not age_text:
        return None, None, ""
    raw = " ".join(age_text.split()).strip()
    low = raw.lower()
    if low in ("any", "all", "all ages", "none", "n/a", "-"):
        return None, None, "All Ages"

    # ActiveNet phrasing: "At least 7 but less than 12y 11m 5w"
    m = re.search(r"at least\s+(\d+(?:\.\d+)?)\s*(m|mos|months?)?\s+but less than\s+(\d+(?:\.\d+)?)\s*(y|m|mos|months?)?", low)
    if m:
        v1 = float(m.group(1))
        if m.group(2) and m.group(2).startswith("m"):
            v1 = round(v1 / 12.0, 2)
        v2 = float(m.group(3))
        if m.group(4) and m.group(4).startswith("m"):
            v2 = round(v2 / 12.0, 2)
        return v1, v2, f"{int(v1) if v1==int(v1) else v1}-{int(v2) if v2==int(v2) else v2}"

    # "6 Months - 3 Years" or "18m - 3y"
    m = re.search(r"(\d+(?:\.\d+)?)\s*(months?|mos|m)\s*(?:-|to)\s*(\d+(?:\.\d+)?)\s*(years?|yrs?|y|months?|mos|m)?", low)
    if m:
        v1 = round(float(m.group(1)) / 12.0, 2)
        v2 = float(m.group(3))
        if m.group(4) and m.group(4).startswith("m"):
            v2 = round(v2 / 12.0, 2)
        return v1, v2, raw

    # "10 and under" / "12 & under"
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:and|&)\s+under\b", low)
    if m:
        v2 = float(m.group(1))
        return 0.0, v2, f"Up to {int(v2)}"

    # "6 - 12" or "6 to 12" or "6-12" or Fuquay-Varina's "6 o 7" (ages 6 or 7)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|to|o)\s*(\d+(?:\.\d+)?)", low)
    if m:
        v1, v2 = float(m.group(1)), float(m.group(2))
        if v2 >= 90:
            return v1, None, f"{int(v1)}+"
        return v1, v2, f"{int(v1) if v1==int(v1) else v1}-{int(v2) if v2==int(v2) else v2}"

    # "18+" or "50 and up" or "At least 16"
    m = re.search(r"(?:at least\s+)?(\d+(?:\.\d+)?)\s*(?:\+|and up|and older|& up)", low)
    if m:
        v1 = float(m.group(1))
        return v1, None, f"{int(v1)}+"

    m = re.search(r"at least\s+(\d+(?:\.\d+)?)", low)
    if m:
        v1 = float(m.group(1))
        return v1, None, f"{int(v1)}+"

    m = re.search(r"(?:under|up to|less than)\s+(\d+(?:\.\d+)?)", low)
    if m:
        v2 = float(m.group(1))
        return 0.0, v2, f"Up to {int(v2)}"

    return None, None, raw



def fill_missing_age_from_title(title, min_age, max_age, age_text):
    """If the Ages column is blank or could not be parsed, use an age written in the title.

    Holly Springs "Sing It! Group Voice Lessons (Ages 10 - 12)" has an empty Ages cell,
    and the item page has no "Allow Ages" rule. The age is only in the title.
    """
    if min_age is not None or max_age is not None:
        return min_age, max_age, age_text
    title = title or ""
    m = re.search(
        r"\bages?\s*(\d+(?:\.\d+)?)\s*(?:-|–|—|to|o)\s*(\d+(?:\.\d+)?)",
        title,
        re.I,
    )
    if m:
        return parse_ages(f"{m.group(1)}-{m.group(2)}")
    m = re.search(r"\bages?\s*(\d+(?:\.\d+)?)\s*\+", title, re.I)
    if m:
        return parse_ages(f"{m.group(1)}+")
    return min_age, max_age, age_text


ADULT_PAT = re.compile(
    r"\b(adult|adults|senior|seniors|50\+|55\+|60\+|65\+|18\+|21\+|"
    r"active adult|men'?s league|women'?s league|coed adult|silver sneakers|"
    r"retire|aarp|medicare|bingo for seniors|day trip|senior trip)\b",
    re.I,
)
YOUTH_PAT = re.compile(
    r"\b(kid|kids|youth|teen|teens|child|children|toddler|toddlers|preschool|"
    r"pre-k|prek|tot|tots|junior|jr\.?|camp|camps|track[\s-]?out|after[\s-]?school|"
    r"before[\s-]?school|mommy|daddy|parent[\s&-]+child|parent[\s&-]+tot|"
    r"little|mini|tiny|pee[\s-]?wee|kinder|elementary|middle school|high school|"
    r"babysit|family|all ages|boy|girl|boys|girls|cub|youth)\b",
    re.I,
)


def classify_youth(min_age, max_age, title, raw_cat, sub_cat=""):
    """
    Return 'include', 'adult', or 'ambiguous'.
    Rules:
      - Exclude adult-only programs (min_age >= 18, or adult/senior sub_category/title).
      - Include clearly youth/kids/teen classes (max_age <= 19, or min_age <= 14 when not adult-only).
      - If age is unknown/open-ended, include only if title/category clearly indicates kids/youth;
        otherwise exclude as 'ambiguous'.
    """
    blob = f"{title} {raw_cat} {sub_cat}".strip()
    is_adult_text = bool(ADULT_PAT.search(blob))
    is_youth_text = bool(YOUTH_PAT.search(blob))

    if min_age is not None and min_age >= 18:
        return "adult"
    if sub_cat and re.search(r"adult|senior|18\+|50\+|55\+", sub_cat, re.I) and not is_youth_text:
        return "adult"
    if max_age is not None and max_age <= 19:
        if is_adult_text and not is_youth_text and (min_age is None or min_age >= 16):
            return "adult"
        return "include"
    if min_age is not None and min_age < 18:
        # Open-ended like "12+" or "6 - 99" or "16+"
        if is_adult_text and not is_youth_text:
            return "adult"
        if min_age <= 14:
            return "include"
        if is_youth_text:
            return "include"
        return "ambiguous"
    # Age unknown or All Ages
    if is_adult_text and not is_youth_text:
        return "adult"
    if is_youth_text:
        return "include"
    return "ambiguous"


# ------------------------------------------------------------ v2 helpers (adults, instructors, in-session filter)
_PLACEHOLDER_INSTRUCTOR = re.compile(
    r"^(staff|tbd|tba|n/?a|none|null|-+|\.+|instructor|instructors|various|to be announced|to be determined|unknown|see description)$", re.I)


def clean_instructor(names):
    """Join published instructor names; drop blanks/placeholders. Returns '' if nothing usable."""
    if not names:
        return ""
    if isinstance(names, str):
        names = [names]
    out = []
    for n in names:
        n = clean_text(str(n or "")).strip(" ,;|")
        if not n or _PLACEHOLDER_INSTRUCTOR.match(n) or re.search(r"\bstaff$", n, re.I):
            continue
        # "Last, First" -> "First Last"
        m = re.match(r"^([A-Za-z'\-\. ]+),\s*([A-Za-z'\-\. ]+)$", n)
        if m and " " not in m.group(1).strip():
            n = f"{m.group(2).strip()} {m.group(1).strip()}"
        if n not in out:
            out.append(n)
    return ", ".join(out)


def audience_for(kind, min_age, max_age):
    """youth | adult | all. 'all' = ambiguous/all-ages programs kept for everyone."""
    if kind == "adult":
        return "adult"
    if kind == "ambiguous":
        return "all"
    # Youth-classified but open to adults too (e.g. "Ages 12+", "All ages")
    if (max_age is None and min_age is not None and min_age < 18 and min_age >= 12) :
        return "all"
    return "youth"


def started_unregistrable(c, today_iso):
    """True when a class already started (start < today, not ended) and registration is not open."""
    sd = c.get("startDate")
    if not sd or sd >= today_iso:
        return False
    if c.get("endDate") and c["endDate"] < today_iso:
        return False  # already handled by past filter
    if c.get("dropIn"):
        return False
    if c.get("regClosed"):
        return True
    if c.get("status") == "open" and (c.get("spotsLeft") is None or c.get("spotsLeft") > 0):
        return False
    return True


def parse_webtrac_instructor(html_text):
    soup = BeautifulSoup(html_text, "html.parser")
    for st in soup.find_all("strong"):
        if "instructor" in st.get_text(" ", strip=True).lower():
            box = st.parent.find_next_sibling() if st.parent else None
            if box is None:
                continue
            parts = [x for x in box.get_text("|", strip=True).split("|")]
            return clean_instructor(parts)
    return ""


# ------------------------------------------------------------ Before & After Care category
# Brandon (Dec 24, 2026, revised): keep before-care / after-care programs, but put them in their own
# category "care" (Before & After Care) so visitors can filter them in or out.
# Matches Holly Springs "Before School"/"After School" categories (AS CARE / BS CARE tracks),
# Morrisville "Afterschool - 2026-2027" / "Before School - 2026-2027", and explicit BC/AC/"before care"/"after care".
# Does NOT match real classes like "After School Art", "Afterschool Art with Ms. Claudia", "Tree Care", "Afternoon Bridge".
_CARE_TITLE = re.compile(
    r"\b(?:before|after)[\s-]*care\b"
    r"|^\s*\d*\s*(?:AS|BS)\s+(?:CARE|YR\s+REG)\b"
    r"|^\s*(?:before[\s-]*school|after[\s-]*school)\s*[-:\u2013]\s*\d{4}"
    r"|^\s*(?:BC|AC)\b[\s:\-]",
    re.I,
)
_CARE_CATEGORY = re.compile(r"^\s*(?:before|after)[\s-]*school\s*$", re.I)


def is_care_program(c):
    title = c.get("title") or ""
    raw = c.get("rawCategory") or ""
    if _CARE_CATEGORY.match(raw):
        return True
    if _CARE_TITLE.search(title):
        return True
    return False


def normalize_category(title, raw_cat="", sub_cat="", min_age=None, max_age=None):
    """Activity-type category (never an age group). Title keywords win; the town's own
    category is used as a fallback. Age is handled only by the Age box on the page."""
    t = (title or "").lower()
    rc = f"{raw_cat or ''} {sub_cat or ''}".lower()

    def has(pattern, s):
        return re.search(pattern, s) is not None

    # Before & After Care FIRST, before any activity keyword. Holly Springs "AS CARE Track 1"
    # matched the old Sports rule because of the word "Track", and Morrisville
    # "Afterschool - 2026-2027" fell through to Sports via its source category "Fitness".
    if is_care_program({"title": title or "", "rawCategory": raw_cat or ""}) or is_care_program({"title": title or "", "rawCategory": sub_cat or ""}):
        return "care"

    # Known titles whose words collide with another activity keyword.
    if has(r"\bbook club\b", t):
        return "lifeskills"
    if has(r"\bkindergarten readiness\b", t):
        return "other"
    if has(r"\bartificial intelligence\b|\bios:", t):
        return "stem"
    if has(r"editing and sharing your .*photos|photos", t) and has(r"android|iphone|ipad", t):
        return "art"
    if has(r"travel chat|taste of the big easy", t):
        return "social"
    if has(r"coffee 201|coffee: its history", t):
        return "cooking"
    if has(r"\bbase camp\b", t):
        return "outdoors"
    if has(r"\bjoad\b", t):
        return "sports"
    if has(r"\bgraceful expressions\b", t) and not has(r"dance|ballet|hip[\s-]?hop|tumble", t):
        return "dance"
    if has(r"\b(act now|act & sing|play reading|mini-musical|musical theatre|reader'?s theatre)\b", t):
        return "art"
    if has(r"\b(stitch|paper craft\w*|handmade cards|yarn|crochet|knit)\b", t):
        return "art"
    if has(r"\b(kindergym|rev\+flow)\b", t):
        return "fitness" if has(r"rev\+flow", t) else "sports"
    if has(r"\b(singers|choir)\b", t):
        return "music"
    if has(r"\b(scarf dyeing|flower arranging|fabric and friends|bloom & create)\b", t):
        return "art"


    # Tone and Sculpt is a workout, not clay sculpture.
    if has(r"\btone and sculpt\b|\btrapfit\b", t):
        return "fitness"
    if has(r"\bscene work\b", t):
        return "art"
    if has(r"\b(birds of prey|let'?s talk green)\b", t):
        return "outdoors"
    if has(r"\bping pong\b", t):
        return "sports"
    if has(r"\b(iphone|ipad|android|ios:)\b", t) and not has(r"photo", t):
        return "stem"
    if has(r"\bfull body composition\b", t):
        return "fitness"

    # Games & Cards before Fitness, so "Mahjong Meetup: Bootcamp" is not a workout.
    if has(r"mah[\s-]?jongg?|mahjong|\bbridge\b|\bchess\b|\bdominoes\b|\brummikub\b|\bbunco\b|\bbingo\b|\bcanasta\b|\bpinochle\b|\beuchre\b|\bpoker\b|\bscrabble\b|\bcribbage\b|\bboard games?\b|\btrivia\b|dungeons\s*&\s*dragons|\bd&d\b|\bpokemon\b|\bpuzzles?\b|\bcrokinole\b|\bcards?\s*&\s*games\b|\bfun\s*&\s*games\b|\bopen cards\b|\bopen games\b|\bcard time\b|\bpotluck\s*&\s*games\b", t):
        return "games"

    # Social event dances / balls, before the Dance class rule.
    if has(r"\bsnow ball\b|daddy daughter|sneaker ball|\bprom\b", t):
        return "social"
    # Day trips, before Art, so "Day Trip: ... Art" is still a trip.
    if has(r"\bday trip\b|\bsenior trips?\b|\bteen trips?\b|\bout and about\b|\bexcursions?\b", t) or has(r"\bday trip\b", rc):
        return "social"

    # Camps / track-out (program format)
    if has(r"\b(camp|camps|track[\s-]?out|trackout|teacher workday|school'?s out|summer camp|holiday camp|winter break camp|spring break camp)\b", t) \
            or has(r"\b(camp|camps|track[\s-]?out|track out and teacher workdays)\b", rc):
        if not has(r"\bcampfire\b", t):
            return "camps"
    # Cooking & Baking. Outdoor cooking skills and Catch N Cook stay Outdoors.
    if has(r"\bcooking\b|\bcook\b|\bbaking\b|\bbake\b|\bculinary\b|\bchefs?\b|\bkitchen\b|\bdumplings?\b|\bpretzels?\b|cinnamon rolls?|hand pies?|\bespresso\b|\blattes?\b|\bbarista\b|\bcupcakes?\b|\bpizzas?\b|\bsushi\b|\brecipes?\b|flavours of ukraine|crumb and cream|golden chefs|bagel cafe|stir it up|mini chef|cookie decorating|\bgalette\b|\bcalzones?\b|\bmochi\b|chili challenge", t) \
            and not has(r"outdoor cooking|catch n cook|cake painting|espresso reads", t):
        return "cooking"

    # Swim / aquatics
    if has(r"\b(swim|swims|swimming|aquatic|aquatics|lifeguard|water safety|water polo|diving|pool)\b", t) or has(r"\baquatics?\b", rc):
        return "swim"
    # Martial arts (before art, because "martial arts" contains "arts")
    if has(r"\b(karate|tae[\s-]?kwon[\s-]?do|taekwondo|hapkido|martial|ninjutsu|judo|jiu[\s-]?jitsu|jujitsu|kung[\s-]?fu|aikido|sword)\b", t):
        return "martial"
    # Aerial classes are Fitness, even if a title also says arts, dance, or hoop.
    if has(r"\baerial\b|\baerial silks?\b|\bsilks\b|\bhammock\b|\blyra\b|\btrapeze\b", t) and not has(r"\bscarf\b", t):
        return "fitness"

    # Fitness / wellness movement
    if has(r"\b(fitness|fit|yoga|pilates|barre|strength|cardio|hiit|bootcamp|boot camp|tai chi|qi gong|qigong|aerobics|conditioning|wellness|workout|meditation|sound bath|stretch\w*|circuit|pound|refit|aerial|zumba|sit and be fit|in motion|seniorcize|steel strong)\b", t) \
            and not has(r"\bmahjong\b", t) \
            and not (has(r"\bdance\b", t) and not has(r"\b(zumba|fitness|workout|yoga|pilates)\b", t)) \
            and not has(r"\b(tech saturdays|iphone|apple watch|computer)\b", t):
        return "fitness"
    # Dance
    if has(r"(dance|dancing|\bballet|tap|jazz|hip[\s-]?hop|contemporary|lyrical|pointe|ballroom|bollywood|bharatanatyam|clogging|swing era|line danc\w*|cheer|cheerleading|tumbling|tumble)\b", t) \
            and not has(r"\b(yoga|pilates)\b", t):
        return "dance"
    # Music
    if has(r"\b(music|piano|guitar|violin|ukulele|drum|drums|drumming|singing|sing|voice|vocal|choir|band|orchestra|instrument|instrumental|songwriting|songbook|beatmaking|melodies|rhythms)\b", t) \
            and not has(r"\bmusical theat\w*\b", t):
        return "music"
    # Arts, crafts, theatre
    if has(r"\b(art|arts|paint|painting|draw|drawing|sketch|pottery|ceramic|ceramics|clay|sculpt|sculpting|craft|crafts|crafty|sewing|crochet|knit|knitting|theater|theatre|drama|acting|improv|cartoon|manga|anime|photography|film|watercolor|pastel|acrylic|quilting|scrapbooking|basket weaving|textiles|mud flings|broadway|playhouse|main stage|storytime|take a bow|actor'?s studio)\b", t) \
            and not has(r"\bmartial arts?\b", t):
        return "art"
    # STEM / tech
    if has(r"\b(stem|steam|coding|code|robot|robots|robotics|robothink|lego|minecraft|python|scratch|science|engineering|3d print\w*|technology|technologies|computer|computers|electronics|chess|math|astronomy|rocket|rockets|ai|google|windows|tech)\b", t):
        return "stem"
    # Sports
    if has(r"\b(sport|sports|athletic|athletics|soccer|basketball|baseball|softball|t-ball|tee ball|tennis|pickleball|volleyball|football|lacrosse|golf|fencing|archery|badminton|gymnastic|gymnastics|skate|skateboard|skating|hockey|cricket|running|climbing|bowling|disc golf|multi-sport|kidokinetics|sportsplay)\b", t):
        return "sports"
    # Outdoors / nature
    if has(r"\b(nature|outdoor|outdoors|hike|hikes|hiking|fishing|fish|bird|birding|birding 101|wildlife|environment\w*|eco|ecology|garden\w*|kayak\w*|canoe\w*|campfire|naturalist|trail|trails|forest|tree|trees|planet|creature|creatures|moths|invasive plant)\b", t):
        return "outdoors"


    if has(r"american sign language|\basl\b|books club|\bscam", t):
        return "lifeskills"
    if has(r"\bend of life\b", t):
        return "lifeskills"

    # Social, Clubs & Trips
    if has(r"unwind and connect|coffee and conversation|\bmovies?\b|\bmovie night\b|\bmarathon\b|\bmatinee\b|b-movies|classic tv|\bsocials?\b|\bsocial scene\b|speed[\s-]?friending|\bmeetup\b|\bpicnic\b|tea party|\btea\b|potluck|luncheon|ice cream social|newcomer|celebration|egg hunt|hangout|\bparty\b|comedy|color hunt|yard sale|mommy daughter tea|victorian tea|grandparents", t) \
            or has(r"^(social|special events|events|day trip)\b", rc) or has(r"\bsocial\s*/", rc):
        if not has(r"music and movement", t):
            return "social"

    # Life Skills & Seminars
    if has(r"\bretirement\b|estate plan|\bwills?\b|\btrusts?\b|medicare|\bfinance\b|investing|babysitt|cpr|first aid|\bsafety\b|cybersecurity|genealogy|\bhistory\b|book club|book lovers|english as a second language|\basl\b|american sign language|\bspanish\b|\bfrench\b|language classes|writers club|\bpoetry\b|resources for seniors|caregiver|empowered aging|health talk|blood pressure|scams?\b|aging|dementia|declutter|downsizing|next-of-kin|legal|solo business|senior center|hearing clinic|mental health|diabetes|gut talk|happy gut|healthy lungs|stay longer|rehab screening|belly bliss|herbs for|digital health|driver|driving|end of life|balance workshop|aching knees|itchy skin|afib|live at home|parkinson|memory cafe|support group", t) \
            or has(r"\blife skills\b|\beducation\s*/\s*senior\b", rc):
        return "lifeskills"

    # Fallback: the town's own category, mapped to an activity type
    if has(r"\b(camp|camps|track out)\b", rc):
        return "camps"
    if has(r"\b(dance)\b", rc):
        return "dance"
    if has(r"\b(music|performing arts/music)\b", rc):
        return "music"
    if has(r"\b(art|arts|visual arts|studio arts|theatre|drama|crafts)\b", rc) and not has(r"performing arts", rc):
        return "art"
    if has(r"\b(fitness|wellness)\b", rc):
        return "fitness"
    if has(r"\b(athletic|athletics|sports|tennis|pickleball)\b", rc):
        return "sports"
    if has(r"\b(technology|stem)\b", rc):
        return "stem"
    if has(r"\b(nature|outdoor|environmental)\b", rc):
        return "outdoors"
    return "other"

def parse_cost_webtrac(cost_str):
    """Parse WebTrac Cost cell like '$10.00/$13.00', '$50.00', 'Free' -> (res, non_res)."""
    if not cost_str:
        return None, None
    s = cost_str.strip()
    if re.search(r"\bfree\b", s, re.I):
        return 0.0, 0.0
    nums = [float(x.replace(",", "")) for x in re.findall(r"\$\s*([\d,]+(?:\.\d{1,2})?)", s)]
    if len(nums) >= 2:
        return min(nums[0], nums[1]), max(nums[0], nums[1])
    if len(nums) == 1:
        return nums[0], nums[0]
    return None, None


def clean_text(s):
    if not s:
        return ""
    return " ".join(html_lib.unescape(s).split()).strip()


def make_per_class(fee, meetings):
    if fee is None or not meetings or meetings <= 0:
        return None
    return round(fee / meetings, 2)


# ------------------------------------------------------------ WebTrac scraper

def parse_webtrac_page(html_text, town_key, town_label, base_url, raw_type):
    soup = BeautifulSoup(html_text, "html.parser")
    truncated = bool(re.search(r"returned more than \d+ records|Some records have not been included", html_text, re.I))
    records = []

    # Map each table to its preceding program heading if any
    for table in soup.select("table"):
        prog_title = ""
        # Look for nearest preceding heading or .result-header
        parent = table.find_parent(class_=re.compile(r"result-content|search-result|grouping"))
        if parent:
            h = parent.select_one("h2, h3, .result-header__title")
            if h:
                prog_title = clean_text(h.get_text(" ", strip=True))
                # Strip trailing " - CODE"
                prog_title = prog_title.split("\n")[0].strip()
                prog_title = re.sub(r"\s*-\s*[A-Z0-9]{3,}.*$", "", prog_title).strip()
                if len(prog_title) > 90: prog_title = ""

        for tr in table.select("tbody tr"):
            tds = tr.select("td")
            if len(tds) < 5:
                continue
            fields = {}
            for td in tds:
                mh = td.select_one(".mobile-column-header")
                k = clean_text(mh.get_text(" ", strip=True)) if mh else clean_text(td.get("data-title", ""))
                if mh:
                    # Copy text without mobile header
                    mh_txt = mh.get_text(" ", strip=True)
                    full_txt = td.get_text(" ", strip=True)
                    v = clean_text(full_txt[len(mh_txt):] if full_txt.startswith(mh_txt) else full_txt)
                else:
                    v = clean_text(td.get_text(" ", strip=True))
                if k and k not in fields:
                    fields[k] = v

            code = fields.get("Activity #") or fields.get("Activity Number") or ""
            if not code:
                continue
            desc = fields.get("Description") or ""
            title = desc
            if prog_title and (not title or len(title) < 5 or title.lower().startswith("section")):
                title = f"{prog_title} - {title}" if title else prog_title
            elif prog_title and prog_title.lower() not in title.lower() and len(title) < 28:
                title = f"{prog_title}: {title}"

            fm = re.search(r"FMID=(\d+)", str(tr))
            fmid = fm.group(1) if fm else None
            avail_raw = fields.get("Availability", "")
            action_labels = " ".join(a.get("aria-label", "") for a in tr.select("[aria-label]"))

            # WebTrac appends " *" to some ranges (e.g. "12/12/2026 - 02/13/2027 *"); strip it
            # so the end date is not lost.
            dates_txt = re.sub(r"\s*\*+\s*$", "", fields.get("Dates", "") or "")
            start_iso, end_iso = parse_date_range(dates_txt)
            days_canon = parse_days(fields.get("Days", ""))
            times = fields.get("Times", "")
            loc = fields.get("Location", "")
            min_age, max_age, age_text = parse_ages(fields.get("Ages", ""))
            min_age, max_age, age_text = fill_missing_age_from_title(title, min_age, max_age, age_text)
            res_fee, non_res_fee = parse_cost_webtrac(fields.get("Cost", ""))

            # Registration URL (WebTrac search listing by exact activity code)
            reg_url = f"{base_url}search.html?Action=Start&keyword={urllib.parse.quote(code)}&display=listing"

            records.append({
                "town": town_key,
                "townLabel": town_label,
                "activityCode": code,
                "fmid": fmid,
                "title": title,
                "rawCategory": raw_type,
                "subCategory": "",
                "venueName": loc,
                "venueAddress": "",
                "minAge": min_age,
                "maxAge": max_age,
                "ageText": age_text,
                "days": days_canon,
                "daysText": ", ".join(days_canon) if days_canon else fields.get("Days", ""),
                "times": times,
                "startDate": start_iso,
                "endDate": end_iso,
                "residentFee": res_fee,
                "nonResidentFee": non_res_fee,
                "availRaw": avail_raw,
                "actionLabels": action_labels,
                "registrationUrl": reg_url,
                "deepLink": False,  # WebTrac links to search results listing; UI offers one-click copy of code
            })

    return records, truncated


def parse_webtrac_counts(page_text):
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page_text, flags=re.S)
    t = html_lib.unescape(re.sub(r"<[^>]+>", " | ", t))
    t = re.sub(r"(\s*\|\s*)+", " | ", t)
    t = re.sub(r"\s+", " ", t)
    mx = re.search(r"Overall Max Count:\s*\|?\s*(\d+)", t)
    en = re.search(r"Overall Total Enrolled:\s*\|?\s*(\d+)", t)
    wl = re.search(r"On Waitlist:\s*\|?\s*(\d+)", t)
    return (int(mx.group(1)) if mx else None,
            int(en.group(1)) if en else None,
            int(wl.group(1)) if wl else None)


def fetch_webtrac_town(town_key, cfg, today_iso, skip_counts=False):
    base = cfg["base"]
    label = cfg["label"]
    by_code = {}
    errors = []

    def fetch_type(tval):
        url = f"{base}search.html?module=AR&type={urllib.parse.quote(tval)}&display=Detail"
        r = http_get(url)
        recs, trunc = parse_webtrac_page(r.text, town_key, label, base, tval)
        if trunc:
            log(f"  [{town_key}] type={tval!r} truncated ({len(recs)} rows), subdividing...")
            sub_recs = []
            if cfg["subdivide"] == "beginmonth":
                for m in range(1, 13):
                    u2 = f"{base}search.html?module=AR&type={urllib.parse.quote(tval)}&beginmonth={m}&display=Detail"
                    try:
                        r2 = http_get(u2)
                        sr, _ = parse_webtrac_page(r2.text, town_key, label, base, tval)
                        sub_recs.extend(sr)
                    except Exception as e:
                        errors.append(f"{tval}/m{m}: {e}")
            else:
                for dow in ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]:
                    u2 = f"{base}search.html?module=AR&type={urllib.parse.quote(tval)}&daysofweek={dow}&display=Detail"
                    try:
                        r2 = http_get(u2)
                        sr, _ = parse_webtrac_page(r2.text, town_key, label, base, tval)
                        sub_recs.extend(sr)
                    except Exception as e:
                        errors.append(f"{tval}/{dow}: {e}")
            if sub_recs:
                recs = sub_recs
        return recs

    # Sequential type fetches: WebTrac/Cloudflare 403s the GitHub runner when
    # several search pages are requested in parallel.
    for t in cfg["types"]:
        try:
            for rec in fetch_type(t):
                by_code.setdefault(rec["activityCode"], rec)
        except Exception as e:
            errors.append(f"type={t}: {e}")
            log(f"  [{town_key}] ERROR type={t}: {e}")

    # Filter to upcoming youth/kids/teen classes
    youth = []
    adult_excl = 0
    ambig_excl = 0
    past_excl = 0

    for rec in by_code.values():
        if rec["endDate"] and rec["endDate"] < today_iso:
            past_excl += 1
            continue
        cls_kind = classify_youth(rec["minAge"], rec["maxAge"], rec["title"], rec["rawCategory"])
        rec["audience"] = audience_for(cls_kind, rec["minAge"], rec["maxAge"])
        if cls_kind == "adult":
            adult_excl += 1
        elif cls_kind == "ambiguous":
            ambig_excl += 1
        if "cancel" in (rec["availRaw"] or "").lower():
            continue
        youth.append(rec)

    # Determine status & fetch exact spotsLeft for Available classes
    def enrich_counts(rec):
        a = (rec["availRaw"] or "").lower()
        act = (rec["actionLabels"] or "").lower()
        if "waitlist" in a or ("waitlist" in act and "add to cart" not in act):
            rec["status"] = "waitlist"
            rec["spotsLeft"] = 0
            return
        if "full" in a or "unavailable" in a or "closed" in a:
            rec["status"] = "full"
            rec["spotsLeft"] = 0
            rec["regClosed"] = ("unavailable" in a or "closed" in a)
            return
        if skip_counts or not rec.get("fmid"):
            rec["status"] = "open" if "available" in a else "unknown"
            rec["spotsLeft"] = None
            return
        try:
            u = f"{base}iteminfo.html?Module=AR&FMID={rec['fmid']}&option=enrollmentcounts"
            r = http_get(u)
            mx, en, wl = parse_webtrac_counts(r.text)
            if mx is not None and en is not None:
                spots = max(mx - en, 0)
                rec["spotsLeft"] = spots
                if spots > 0:
                    rec["status"] = "open"
                elif wl and wl > 0:
                    rec["status"] = "waitlist"
                else:
                    rec["status"] = "full"
            else:
                rec["status"] = "open" if "available" in a else "unknown"
                rec["spotsLeft"] = None
        except Exception:
            rec["status"] = "open" if "available" in a else "unknown"
            rec["spotsLeft"] = None

    for rec in youth:
        enrich_counts(rec)

    # Instructor names are only on each activity's WebTrac item detail page.
    instr_errors = [0]

    def fetch_instructor(rec):
        rec["instructor"] = ""
        if not rec.get("fmid"):
            return
        try:
            r = http_get(f"{base}iteminfo.html?Module=AR&FMID={rec['fmid']}")
            rec["instructor"] = parse_webtrac_instructor(r.text)
        except Exception:
            instr_errors[0] += 1

    for rec in youth:
        fetch_instructor(rec)
    if instr_errors[0]:
        log(f"  [{town_key}] instructor lookups failed: {instr_errors[0]}")

    # Finalize normalized records
    out = []
    for rec in youth:
        meetings = count_meetings(rec["startDate"], rec["endDate"], rec["days"])
        cat = normalize_category(rec["title"], rec["rawCategory"], "", rec["minAge"], rec["maxAge"])
        # Holly Springs year-round before/after school "Reg" activities charge a one-time
        # $30 school-year registration fee; tuition is billed separately per session/track.
        # Dividing that registration fee by the full-year meeting count is misleading.
        reg_fee_only = (
            town_key == "holly-springs"
            and re.search(r"\bReg\b", rec["title"] or "")
            and re.search(r"^(AS|BS)\b|CARE", rec["title"] or "")
            and (rec["residentFee"] or 0) <= 30
        )
        out.append({
            "town": town_key,
            "townLabel": label,
            "venueName": rec["venueName"],
            "venueAddress": rec["venueAddress"],
            "lat": None,
            "lng": None,
            "title": rec["title"],
            "category": cat,
            "rawCategory": rec["rawCategory"],
            "minAge": rec["minAge"],
            "maxAge": rec["maxAge"],
            "ageText": rec["ageText"],
            "days": rec["days"],
            "daysText": rec["daysText"],
            "times": rec["times"],
            "startDate": rec["startDate"],
            "endDate": rec["endDate"],
            "meetings": meetings,
            "residentFee": rec["residentFee"],
            "nonResidentFee": rec["nonResidentFee"],
            "perClassResident": None if reg_fee_only else make_per_class(rec["residentFee"], meetings),
            "perClassNonResident": None if reg_fee_only else make_per_class(rec["nonResidentFee"], meetings),
            "status": rec["status"],
            "spotsLeft": rec["spotsLeft"],
            "activityCode": rec["activityCode"],
            "registrationUrl": rec["registrationUrl"],
            "deepLink": rec["deepLink"],
            "audience": rec.get("audience", "youth"),
            "instructor": rec.get("instructor", ""),
            "dropIn": False,
            "regClosed": bool(rec.get("regClosed")),
        })

    kept = []
    started_hidden = 0
    for c in out:
        if started_unregistrable(c, today_iso):
            started_hidden += 1
            continue
        kept.append(c)
    out = kept

    log(f"[{town_key}] raw={len(by_code)} kept={len(out)} adultIncl={adult_excl} ambigIncl={ambig_excl} pastExcl={past_excl} startedClosedHidden={started_hidden} errs={len(errors)}")
    return out, {
        "ok": len(out) > 0,
        "count": len(out),
        "rawTotal": len(by_code),
        "adultIncluded": adult_excl,
        "ambiguousIncluded": ambig_excl,
        "pastExcluded": past_excl,
        "startedClosedHidden": started_hidden,
        "error": "; ".join(errors[:5]) if errors and len(out) == 0 else None,
    }


# ---- ActiveNet detail_date parsing -------------------------------------------
_DN = r"(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"
_DD = r"([A-Z][a-z]+ \d{1,2}, \d{4})"
_TM = r"(\d{1,2}(?::\d{2})?\s*(?:am|pm)|Noon|Midnight)"
_DAY_LINE = re.compile(r"^(?:Each\s+)?" + _DN + r"\s+from\s+" + _TM + r"\s+to\s+" + _TM + r"(.*)$", re.I)


def _fmt_time(t):
    t = t.strip()
    if t.lower() in ("noon", "midnight"):
        return t.title()
    m = re.match(r"(\d{1,2}(?::\d{2})?)\s*(am|pm)", t, re.I)
    if not m:
        return t
    hm = m.group(1)
    if ":" not in hm:
        hm += ":00"
    return f"{hm} {m.group(2).lower()}"


def parse_detail_date(text):
    """Parse ActiveNet detail_date HTML into (days, times, start_iso, end_iso).

    Examples:
      "From January 5, 2027 to February 23, 2027<br/>Each Tuesday from 4:45pm to 5:45pm"
      "January 9, 2027<br/> Saturday from 10am to 11am"
    """
    if not text or text.strip() in ("--", "-"):
        return [], "", None, None
    txt = html_lib.unescape(text)
    lines = [l.strip() for l in re.split(r"<br\s*/?>", txt, flags=re.I)]
    lines = [re.sub(r"<[^>]+>", "", l).strip() for l in lines]
    start_iso = end_iso = None
    day_times = []  # (canon day, time string, monthly?)
    mode = None
    plus = []
    for ln in lines:
        if not ln:
            continue
        low = ln.lower()
        if low.startswith("except"):
            mode = "except"
            continue
        if low.startswith("plus"):
            mode = "plus"
            continue
        if mode == "except":
            continue
        m = re.match(r"^From\s+" + _DD + r"\s+to\s+" + _DD, ln)
        if m:
            s_, e_ = parse_date_str(m.group(1)), parse_date_str(m.group(2))
            start_iso = min(x for x in [start_iso, s_] if x) if (start_iso or s_) else None
            end_iso = max(x for x in [end_iso, e_] if x) if (end_iso or e_) else None
            mode = None
            continue
        m = re.match(r"^" + _DD + r"$", ln)
        if m:
            d_ = parse_date_str(m.group(1))
            if d_:
                start_iso = min(start_iso, d_) if start_iso else d_
                end_iso = max(end_iso, d_) if end_iso else d_
            mode = None
            continue
        m = _DAY_LINE.match(ln)
        if m:
            day = DAY_CANON[DAY_MAP[m.group(1).lower()[:3]]]
            t = f"{_fmt_time(m.group(2))} - {_fmt_time(m.group(3))}"
            if "next day" in (m.group(4) or "").lower():
                t += " (next day)"
            monthly = "week of each month" in (m.group(4) or "").lower() or "weeks of each month" in (m.group(4) or "").lower()
            if mode == "plus":
                plus.append((day, t, monthly))
            else:
                day_times.append((day, t, monthly))
            continue
        if mode == "plus":
            m2 = re.search(_DN + r",\s+" + _DD + r"\s+from\s+" + _TM + r"\s+to\s+" + _TM, ln, re.I)
            if m2:
                day = DAY_CANON[DAY_MAP[m2.group(1).lower()[:3]]]
                plus.append((day, f"{_fmt_time(m2.group(3))} - {_fmt_time(m2.group(4))}", False))
    if not day_times:
        day_times = plus
    days = sorted({d for d, _, _ in day_times}, key=DAY_CANON.index)
    times = ""
    if day_times:
        uniq = []
        for _, t, _ in day_times:
            if t not in uniq:
                uniq.append(t)
        if len(uniq) == 1:
            times = uniq[0]
        else:
            parts = []
            for d, t, _ in day_times:
                p = f"{d} {t}"
                if p not in parts:
                    parts.append(p)
            times = "; ".join(parts)
        if any(mo for _, _, mo in day_times) and "week of each month" not in txt.lower():
            pass
        if any(mo for _, _, mo in day_times):
            times = (times + " (monthly)").strip()
    return days, times, start_iso, end_iso



# ------------------------------------------------------------ ActiveNet scraper

def parse_activenet_prices(price_json):
    """Extract (resident_fee, non_resident_fee) from ActiveNet estimateprice JSON."""
    ep = (price_json or {}).get("body", {}).get("estimateprice", {})
    est = (ep.get("estimate_price") or "").strip()
    if est.lower() == "free":
        return 0.0, 0.0

    res = None
    non_res = None
    other_prices = []

    for group in ep.get("prices", []) or []:
        for det in group.get("details", []) or []:
            p_str = det.get("price", "")
            desc = (det.get("description") or "").lower()
            m = re.search(r"([\d,]+(?:\.\d{1,2})?)", p_str)
            if not m:
                continue
            val = float(m.group(1).replace(",", ""))
            if "non-resident" in desc or "nonresident" in desc or "non resident" in desc:
                non_res = val if non_res is None else min(non_res, val)
            elif "resident" in desc:
                res = val if res is None else min(res, val)
            else:
                other_prices.append(val)

    if res is not None and non_res is not None:
        return res, non_res
    if res is not None:
        return res, res
    if non_res is not None:
        return non_res, non_res
    if other_prices:
        return min(other_prices), max(other_prices)
    # Fallback to estimate_price string
    nums = [float(x.replace(",", "")) for x in re.findall(r"\$\s*([\d,]+(?:\.\d{1,2})?)", est)]
    if len(nums) >= 2:
        return min(nums), max(nums)
    if len(nums) == 1:
        return nums[0], nums[0]
    return None, None


def fetch_activenet_town(town_key, cfg, today_iso):
    slug = cfg["slug"]
    label = cfg["label"]
    base = f"https://anc.apm.activecommunities.com/{slug}"

    s = get_session()
    r0 = http_get(f"{base}/activity/search")
    m = re.search(r"__csrfToken\s*=\s*[\x27\x22]([^\x27\x22]+)[\x27\x22]", r0.text)
    csrf = m.group(1) if m else ""

    payload = {
        "activity_search_pattern": {
            "skills": [], "time_after_str": "", "days_of_week": None,
            "activity_select_param": 2, "center_ids": [], "time_before_str": "",
            "open_spots": None, "activity_id": None, "activity_category_ids": [],
            "date_before": "", "min_age": None, "date_after": "",
            "activity_type_ids": [], "site_ids": [], "for_map": False,
            "geographic_area_ids": [], "season_ids": [], "activity_department_ids": [],
            "activity_other_category_ids": [], "child_season_ids": [],
            "activity_keyword": "", "instructor_ids": [], "max_age": None,
            "custom_price_from": "", "custom_price_to": ""
        },
        "activity_transfer_pattern": {}
    }

    def fetch_page(page_num):
        hdrs = {
            "Content-Type": "application/json;charset=utf-8",
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-Token": csrf,
            "page_info": json.dumps({"order_by": "", "page_number": page_num, "total_records_per_page": 20}),
        }
        r = http_post_json(f"{base}/rest/activities/list?locale=en-US", payload, headers=hdrs)
        return r.json()

    d1 = fetch_page(1)
    pinfo = d1.get("headers", {}).get("page_info", {})
    total_pages = int(pinfo.get("total_page", 1))
    all_items = list(d1.get("body", {}).get("activity_items", []))

    for p in range(2, total_pages + 1):
        dp = fetch_page(p)
        all_items.extend(dp.get("body", {}).get("activity_items", []))

    # Deduplicate by id
    by_id = {it["id"]: it for it in all_items if "id" in it}

    # Expand ActiveNet parent activities into their registrable sub-activities.
    # Parent shells (especially Apex, which lists them with no dates/days/times) are
    # not themselves the sessions a family registers for; the children are.
    sub_hdrs = {"Content-Type": "application/json;charset=utf-8", "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf}
    parent_expanded = 0
    parent_kept_no_children = 0
    parent_shell_dropped = 0
    children_added = 0

    def fetch_subs(aid):
        try:
            r = http_post_json(f"{base}/rest/activities/subs/{aid}?locale=en-US", {}, headers=sub_hdrs)
            return r.json().get("body", {}).get("sub_activities") or []
        except Exception as e:
            log(f"[{town_key}] subs {aid} failed: {e}")
            return None

    expanded = {}
    frontier = [it for it in by_id.values() if it.get("parent_activity")]
    depth = 0
    while frontier and depth < 3:
        depth += 1
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            results = list(ex.map(lambda it: (it, fetch_subs(it["id"])), frontier))
        nxt = []
        for it, kids in results:
            if kids is None:
                # leave as-is on failure
                expanded.setdefault(it["id"], it)
                continue
            if not kids:
                parent_kept_no_children += 1
                it["_keep_nested"] = True
                if not it.get("date_range") and not it.get("date_range_start") and it.get("item_type", 1) == 1:
                    parent_shell_dropped += 1
                    continue  # undated shell with nothing registrable
                expanded.setdefault(it["id"], it)
                continue
            parent_expanded += 1
            pname = clean_text(it.get("name", ""))
            for k in kids:
                if "id" not in k:
                    continue
                k = dict(k)
                k["_parent_name"] = pname
                if k.get("parent_activity"):
                    nxt.append(k)
                    # keep nested parent only if it later turns out to have no children
                    k["_nested_parent_pending"] = True
                children_added += 1
                if k["id"] not in by_id or k["id"] not in expanded:
                    expanded[k["id"]] = k
        frontier = nxt
    # remove top-level parents that were expanded (they are not in 'expanded' unless re-added)
    final_items = {}
    for iid, it in by_id.items():
        if it.get("parent_activity"):
            if iid in expanded:
                final_items[iid] = expanded[iid]
        else:
            final_items[iid] = it
    for iid, it in expanded.items():
        if iid not in final_items and not (it.get("_nested_parent_pending") and it["id"] in [f["id"] for f in []]):
            # nested parents: if expanded further they were not stored as themselves unless kept
            if it.get("parent_activity") and it.get("_nested_parent_pending"):
                # stored only if it had no children; check flag set below
                if it.get("_keep_nested"):
                    final_items[iid] = it
                continue
            final_items[iid] = it
    by_id = final_items
    log(f"[{town_key}] parents expanded={parent_expanded} parentsKeptNoChildren={parent_kept_no_children} undatedShellsDropped={parent_shell_dropped} childrenSeen={children_added} itemsAfterExpand={len(by_id)}")

    # Pre-filter past & definitely adult items before calling detail/price endpoints
    candidates = []
    adult_excl = 0
    ambig_excl = 0
    past_excl = 0

    for it in by_id.values():
        start_iso = parse_date_str(it.get("date_range_start"))
        end_iso = parse_date_str(it.get("date_range_end"))
        if not start_iso and it.get("date_range"):
            start_iso, end_iso = parse_date_range(it.get("date_range"))
        if end_iso and end_iso < today_iso:
            past_excl += 1
            continue

        min_age, max_age, age_text = parse_ages(
            it.get("ages") or it.get("age_description") or "",
            it.get("age_min_year"), it.get("age_min_month"),
            it.get("age_max_year"), it.get("age_max_month"),
        )
        title = clean_text(it.get("name", ""))
        pname = clean_text(it.get("_parent_name") or "")
        if pname and pname.lower() not in title.lower():
            # Generic child names such as "Beginner" or "Advanced" need the parent program name.
            title = f"{pname}: {title}" if title else pname
        min_age, max_age, age_text = fill_missing_age_from_title(title, min_age, max_age, age_text)

        candidates.append((it, start_iso, end_iso, min_age, max_age, age_text, title))

    # Fetch detail + estimateprice for candidates (polite 4 workers)
    det_hdrs = {"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest"}

    def enrich_item(tup):
        it, start_iso, end_iso, min_age, max_age, age_text, title = tup
        aid = it["id"]
        raw_cat = ""
        sub_cat = ""
        space_status = ""
        res_fee, non_res_fee = None, None
        det_sessions = None
        det_first = det_last = None
        instructor = ""
        drop_in = bool(it.get("allow_drop_in_reg"))
        try:
            rd = http_get(f"{base}/rest/activity/detail/{aid}?locale=en-US", headers=det_hdrs)
            det = rd.json().get("body", {}).get("detail", {})
            raw_cat = clean_text(det.get("category") or "")
            sub_cat = clean_text(det.get("sub_category") or "")
            ss = det.get("space_status")
            space_status = clean_text(ss.get("label", "") if isinstance(ss, dict) else str(ss or ""))
            oi = det.get("other_info") or {}
            if isinstance(oi, dict) and isinstance(oi.get("sessions"), int) and oi.get("sessions") > 0:
                det_sessions = oi.get("sessions")
            det_first = parse_date_str(str(det.get("first_date") or "")[:10]) if det.get("first_date") else None
            det_last = parse_date_str(str(det.get("last_date") or "")[:10]) if det.get("last_date") else None
            if det.get("allow_drop_in_reg"):
                drop_in = True
            names = []
            for p in det.get("instructors") or []:
                if not isinstance(p, dict) or p.get("show_instructor_online") is False:
                    continue
                nm = " ".join(x for x in [clean_text(p.get("first_name") or ""), clean_text(p.get("last_name") or "")] if x)
                if p.get("is_single_name"):
                    nm = clean_text(p.get("first_name") or p.get("last_name") or "")
                names.append(nm)
            instructor = clean_instructor(names)
        except Exception:
            pass
        dd_days, dd_times, dd_start, dd_end = [], "", None, None
        # item_type 2 = daycare/camp programs whose detaildate can be an unrelated old schedule
        if it.get("item_type", 1) != 2:
            try:
                rdd = http_get(f"{base}/rest/activity/detail/detaildate/{aid}?locale=en-US", headers=det_hdrs)
                dd_days, dd_times, dd_start, dd_end = parse_detail_date(rdd.json().get("body", {}).get("detail_date"))
            except Exception:
                pass
        try:
            rp = http_get(f"{base}/rest/activity/detail/estimateprice/{aid}?locale=en-US", headers=det_hdrs)
            res_fee, non_res_fee = parse_activenet_prices(rp.json())
        except Exception:
            pass
        # Fallback: parse Resident $X / Non-Resident $Y from description text if API returned None
        if res_fee is None:
            desc = it.get("desc") or ""
            mr = re.search(r"resident\s*:?\s*\$(\d+(?:\.\d{1,2})?)", desc, re.I)
            mnr = re.search(r"non-?resident\s*:?\s*\$(\d+(?:\.\d{1,2})?)", desc, re.I)
            if mr:
                res_fee = float(mr.group(1))
            if mnr:
                non_res_fee = float(mnr.group(1))
            if res_fee is not None and non_res_fee is None:
                non_res_fee = res_fee
        return (it, start_iso, end_iso, min_age, max_age, age_text, title, raw_cat, sub_cat, space_status, res_fee, non_res_fee, det_sessions, det_first, det_last, dd_days, dd_times, dd_start, dd_end, instructor, drop_in)

    enriched = []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for res in ex.map(enrich_item, candidates):
            enriched.append(res)

    out = []
    started_hidden = 0
    for it, start_iso, end_iso, min_age, max_age, age_text, title, raw_cat, sub_cat, space_status, res_fee, non_res_fee, det_sessions, det_first, det_last, dd_days, dd_times, dd_start, dd_end, instructor, drop_in in enriched:
        if it.get("item_type", 1) == 2:
            det_first = det_last = None  # daycare/camp program detail dates can be stale
        if not start_iso:
            start_iso = dd_start or det_first
            end_iso = end_iso or dd_end or det_last
        elif not end_iso:
            end_iso = dd_end or det_last
        if end_iso and end_iso < today_iso:
            past_excl += 1
            continue

        cls_kind = classify_youth(min_age, max_age, title, raw_cat, sub_cat)
        audience = audience_for(cls_kind, min_age, max_age)
        if cls_kind == "adult":
            adult_excl += 1
        elif cls_kind == "ambiguous":
            ambig_excl += 1
        if "cancel" in title.lower() and title.lower().startswith("cancel"):
            continue

        loc_label = clean_text((it.get("location") or {}).get("label", ""))
        venue_name = loc_label
        venue_addr = ""
        if "|" in loc_label:
            parts = [p.strip() for p in loc_label.split("|", 1)]
            venue_name = parts[0]
            if re.search(r"\d", parts[1]):
                venue_addr = f"{parts[1]}, {label}, NC"

        days_canon = parse_days(it.get("days_of_week") or "")
        times = clean_text(it.get("time_range") or "")
        if not days_canon and dd_days:
            days_canon = dd_days
        if (not times or times == "--") and dd_times:
            times = dd_times
        if times == "--":
            times = ""
        meetings = det_sessions if det_sessions else count_meetings(start_iso, end_iso, days_canon)

        total_open = it.get("total_open")
        um = it.get("urgent_message")
        urgent = (um.get("message", "") if isinstance(um, dict) else str(um or "")).lower()
        sp_low = space_status.lower()
        if isinstance(total_open, int):
            spots = max(total_open, 0)
            if spots > 0:
                status = "open"
            elif "wait" in urgent or "wait" in sp_low or str((it.get("action_link") or {}).get("label") or "").lower().find("wait") >= 0:
                status = "waitlist"
            else:
                status = "full"
        else:
            spots = None
            if "wait" in urgent or "wait" in sp_low:
                status = "waitlist"
                spots = 0
            elif "full" in urgent or "full" in sp_low:
                status = "full"
                spots = 0
            else:
                status = "unknown"

        um_desc = (um.get("status_description", "") if isinstance(um, dict) else "").lower()
        reg_closed = "closed" in sp_low or "closed" in um_desc or "cancel" in sp_low
        if reg_closed and status == "open":
            status = "full"
            spots = 0

        detail_url = it.get("detail_url") or (it.get("fee") or {}).get("href") or f"{base}/activity/search"
        cat = normalize_category(title, raw_cat, sub_cat, min_age, max_age)

        out.append({
            "town": town_key,
            "townLabel": label,
            "venueName": venue_name,
            "venueAddress": venue_addr,
            "lat": None,
            "lng": None,
            "title": title,
            "category": cat,
            "rawCategory": f"{raw_cat} / {sub_cat}".strip(" /"),
            "minAge": min_age,
            "maxAge": max_age,
            "ageText": age_text,
            "days": days_canon,
            "daysText": ", ".join(days_canon) if days_canon else (clean_text(it.get("days_of_week") or "") if clean_text(it.get("days_of_week") or "") != "--" else ""),
            "times": times,
            "startDate": start_iso,
            "endDate": end_iso,
            "meetings": meetings,
            "residentFee": res_fee,
            "nonResidentFee": non_res_fee,
            "perClassResident": make_per_class(res_fee, meetings),
            "perClassNonResident": make_per_class(non_res_fee, meetings),
            "status": status,
            "spotsLeft": spots,
            "activityCode": str(it.get("number") or it.get("id") or ""),
            "registrationUrl": detail_url,
            "deepLink": True,
            "audience": audience,
            "instructor": instructor,
            "dropIn": bool(drop_in),
            "regClosed": bool(reg_closed),
        })

    kept = []
    for c in out:
        if started_unregistrable(c, today_iso):
            started_hidden += 1
            continue
        kept.append(c)
    out = kept

    log(f"[{town_key}] raw={len(by_id)} kept={len(out)} adultIncl={adult_excl} ambigIncl={ambig_excl} pastExcl={past_excl} startedClosedHidden={started_hidden}")
    return out, {
        "ok": len(out) > 0,
        "count": len(out),
        "rawTotal": len(by_id),
        "adultIncluded": adult_excl,
        "ambiguousIncluded": ambig_excl,
        "pastExcluded": past_excl,
        "startedClosedHidden": started_hidden,
        "error": None if len(out) > 0 else "0 youth classes found",
    }


# ------------------------------------------------------------ Geocoding

def normalize_venue_base(name):
    """Strip room suffixes like ' - Room 102' or ' - Gym' to get the facility name."""
    if not name:
        return ""
    # Remove room/field details after ' - ' or ' | '
    base = re.split(r"\s+[-|:]\s+", name.strip())[0].strip()
    return base


def nominatim_lookup(query):
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode({
        "q": query,
        "format": "json",
        "limit": 1,
        "countrycodes": "us",
    })
    r = requests.get(
        url,
        headers={"User-Agent": "TriangleKidsActivityFinder/1.0 (local parks rec aggregator)"},
        timeout=15,
    )
    if r.status_code != 200:
        return None
    data = r.json()
    if not data:
        return None
    lat = float(data[0]["lat"])
    lng = float(data[0]["lon"])
    # Sanity check: Wake / Chatham / Durham / Johnston Triangle bounds
    if not (35.40 <= lat <= 36.10 and -79.20 <= lng <= -78.35):
        return None
    return {"lat": round(lat, 6), "lng": round(lng, 6), "display": data[0].get("display_name", "")}


def geocode_classes(classes, cache_path=GEOCODE_CACHE, skip_geocode=False):
    cache = {}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {}

    # Collect unique (town, base_venue) pairs
    unique_venues = {}
    for c in classes:
        vname = c.get("venueName") or ""
        base_v = normalize_venue_base(vname)
        if not base_v or base_v.lower() in ("n/a", "tbd", "various", "virtual", "online"):
            continue
        key = f"{c['town']}::{base_v.lower()}"
        if key not in unique_venues:
            low_v = (vname or "").lower()
            known_addr = KNOWN_ADDRESSES.get((c["town"], base_v.lower()))
            if not known_addr:
                for (kt, kv), ka in KNOWN_ADDRESSES.items():
                    if kt == c["town"] and kv in low_v:
                        known_addr = ka
                        break
                if not known_addr:
                    if c["town"] == "apex":
                        if "jmbcc" in low_v or "john m. brown" in low_v or "hunter" in low_v:
                            known_addr = "53 Hunter St, Apex, NC 27502"
                        elif "senior center" in low_v or "salem" in low_v or "saunders" in low_v or "seaboard" in low_v or "friendship" in low_v:
                            known_addr = "63 Hunter St, Apex, NC 27502"
                        elif "acp " in low_v or "apex community park" in low_v:
                            known_addr = "2200 Laura Duncan Rd, Apex, NC 27502"
                        elif "seagroves" in low_v:
                            known_addr = "201 Parkfield Dr, Apex, NC 27502"
                        elif "jaycee" in low_v:
                            known_addr = "451 E Williams St, Apex, NC 27502"
                    elif c["town"] == "morrisville":
                        if "cedar fork" in low_v or "1050" in low_v or "cfcc" in low_v:
                            known_addr = "1050 B Town Hall Dr, Morrisville, NC 27560"
                        elif "mafc" in low_v or "aquatics" in low_v or "1301" in low_v:
                            known_addr = "1301 Morrisville Pkwy, Morrisville, NC 27560"
            addr = c.get("venueAddress") or known_addr or ""
            unique_venues[key] = (c["town"], c["townLabel"], base_v, addr)

    updated = False
    force_keys = set()
    for key, (town_key, town_label, base_v, addr) in unique_venues.items():
        known_addr = KNOWN_ADDRESSES.get((town_key, base_v.lower()))
        if known_addr and key in cache and cache[key].get("knownAddress", cache[key].get("address")) != known_addr:
            force_keys.add(key)
    if not skip_geocode:
        for key, (town_key, town_label, base_v, addr) in unique_venues.items():
            if key in cache and cache[key].get("lat") is not None and key not in force_keys:
                continue
            queries = []
            if addr:
                queries.append(addr)
            queries.append(f"{base_v}, {town_label}, NC")
            queries.append(f"{base_v}, North Carolina")
            res = None
            for q in queries:
                try:
                    time.sleep(1.05)  # Nominatim 1 req/sec policy
                    res = nominatim_lookup(q)
                    if res:
                        break
                except Exception as e:
                    log(f"  [geocode] error for {q!r}: {e}")
            if res:
                cache[key] = {
                    "venueName": base_v,
                    "town": town_key,
                    "address": addr or res["display"],
                    "lat": res["lat"],
                    "lng": res["lng"],
                }
                if KNOWN_ADDRESSES.get((town_key, base_v.lower())):
                    cache[key]["knownAddress"] = KNOWN_ADDRESSES[(town_key, base_v.lower())]
            else:
                cache[key] = {
                    "venueName": base_v,
                    "town": town_key,
                    "address": addr,
                    "lat": None,
                    "lng": None,
                }
            updated = True

        if updated:
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(cache, f, indent=2, ensure_ascii=False)
                f.write("\n")

    # Apply coordinates to classes
    geocoded_cnt = 0
    for c in classes:
        base_v = normalize_venue_base(c.get("venueName") or "")
        key = f"{c['town']}::{base_v.lower()}"
        hit = cache.get(key)
        known = KNOWN_ADDRESSES.get((c["town"], base_v.lower()))
        if known and (not c["venueAddress"] or c["venueAddress"] != known) and base_v.lower() == "the hive":
            c["venueAddress"] = known
        if hit:
            if known and hit.get("address") != known:
                hit["address"] = known
            if not c["venueAddress"] and hit.get("address"):
                c["venueAddress"] = hit["address"]
            if hit.get("lat") is not None and hit.get("lng") is not None:
                c["lat"] = hit["lat"]
                c["lng"] = hit["lng"]
                geocoded_cnt += 1

    return cache, geocoded_cnt


# ------------------------------------------------------------ Main

def refresh_html(html_path, data):
    with open(html_path, "r", encoding="utf-8") as f:
        s = f.read()
    start, end = "/*INLINE_DATA_START*/", "/*INLINE_DATA_END*/"
    if start not in s or end not in s:
        log(f"[html] markers not found in {html_path}; skipped")
        return
    a = s.index(start) + len(start)
    b = s.index(end)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    s = s[:a] + payload + s[b:]
    tmp = html_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(s)
    os.replace(tmp, html_path)
    log(f"[html] refreshed inline snapshot in {html_path}")


def main():
    ap = argparse.ArgumentParser(description="Scrape 5-town Triangle kids/youth classes")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--strict", action="store_true", help="Exit non-zero if any town fails or returns 0 classes")
    ap.add_argument("--skip-counts", action="store_true", help="Skip per-class WebTrac enrollment count lookups")
    ap.add_argument("--skip-geocode", action="store_true", help="Skip Nominatim geocoding (use cache only)")
    ap.add_argument("--html", default=None, help="Also refresh the inline data snapshot inside this HTML file")
    ap.add_argument("--today", default=None, help="Override today's date (YYYY-MM-DD, ET)")
    ap.add_argument("--venue-cache", default=None, help="Venue coordinate cache path (default: venue_coords.json next to --out, else next to this script)")
    ap.add_argument("--webtrac-playwright", action="store_true", help="Fetch WebTrac pages with Playwright Chromium (falls back to curl_cffi on failure)")
    args = ap.parse_args()

    global WEBTRAC_PLAYWRIGHT
    WEBTRAC_PLAYWRIGHT = bool(args.webtrac_playwright)

    t0 = time.time()
    today_iso = args.today or datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    all_classes = []
    sources = {}

    for town_key, cfg in WEBTRAC_TOWNS.items():
        try:
            cls_list, meta = fetch_webtrac_town(town_key, cfg, today_iso, skip_counts=args.skip_counts)
            all_classes.extend(cls_list)
            sources[town_key] = meta
        except Exception as e:
            log(f"[{town_key}] FAILED: {e}")
            sources[town_key] = {"ok": False, "count": 0, "error": str(e)}

    for town_key, cfg in ACTIVENET_TOWNS.items():
        try:
            cls_list, meta = fetch_activenet_town(town_key, cfg, today_iso)
            all_classes.extend(cls_list)
            sources[town_key] = meta
        except Exception as e:
            log(f"[{town_key}] FAILED: {e}")
            sources[town_key] = {"ok": False, "count": 0, "error": str(e)}

    cache_path = args.venue_cache
    if not cache_path:
        sibling = os.path.join(os.path.dirname(os.path.abspath(args.out)), "venue_coords.json")
        cache_path = sibling if os.path.exists(sibling) else GEOCODE_CACHE
    cache, geocoded_cnt = geocode_classes(all_classes, cache_path=cache_path, skip_geocode=args.skip_geocode)

    # Keep Before Care / After Care programs, categorized as "Before & After Care".
    care_count = 0
    for c in all_classes:
        if is_care_program(c):
            c["category"] = "care"
            care_count += 1
    if care_count:
        log(f"Categorized {care_count} Before Care / After Care programs as Before & After Care")

    # Safety net: same in-session rule again (the page also applies it dynamically by ET date).
    before = len(all_classes)
    all_classes = [c for c in all_classes if not started_unregistrable(c, today_iso)]
    if before != len(all_classes):
        log(f"Post-filter removed {before - len(all_classes)} started/unregistrable classes")

    # Sort deterministically by town, startDate, title
    all_classes.sort(key=lambda c: (c["town"], c["startDate"] or "9999-99-99", c["title"]))

    # Recount per-town totals after the in-session filter.
    for tk, meta in sources.items():
        if isinstance(meta, dict) and meta.get("ok"):
            meta["count"] = sum(1 for c in all_classes if c["town"] == tk)
            meta["carePrograms"] = sum(1 for c in all_classes if c["town"] == tk and c.get("category") == "care")

    aud = {}
    for c in all_classes:
        aud[c.get("audience", "youth")] = aud.get(c.get("audience", "youth"), 0) + 1
    out = {
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "totalClasses": len(all_classes),
        "geocodedClasses": geocoded_cnt,
        "audienceCounts": aud,
        "sources": sources,
        "classes": all_classes,
    }

    # Keep generatedAt stable when nothing else changed, so scheduled commits only happen on real changes.
    if os.path.exists(args.out):
        try:
            with open(args.out, "r", encoding="utf-8") as f:
                prev = json.load(f)
            a = dict(prev); b = dict(out)
            a.pop("generatedAt", None); b.pop("generatedAt", None)
            if a == b and prev.get("generatedAt"):
                out["generatedAt"] = prev["generatedAt"]
                log("No data changes since previous output; keeping previous generatedAt")
        except Exception:
            pass

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, args.out)

    log(f"Done in {time.time() - t0:.1f}s -> {args.out} ({len(all_classes)} classes, {geocoded_cnt} geocoded)")

    if args.html:
        refresh_html(args.html, out)

    if args.strict:
        bad = [k for k, v in sources.items() if not v.get("ok") or v.get("count", 0) == 0]
        if bad:
            log(f"STRICT CHECK FAILED for towns: {', '.join(bad)}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
