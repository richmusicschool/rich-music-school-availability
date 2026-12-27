#!/usr/bin/env python3
"""
Rich Music School - Class Finder availability scraper (plain Python, no AI).

Reads classes.json, checks each class on its town portal, and writes
docs/availability.json for GitHub Pages.

Sources
  cary          Town of Cary WebTrac (Vermont Systems RecTrac)  nccaryweb.myvscloud.com
  hollySprings  Holly Springs WebTrac                           nchollyspringsweb.myvscloud.com
  fuquayVarina  Fuquay-Varina WebTrac (group + Toddler & Me)     ncfuquayvarinaweb.myvscloud.com
  netsports     Noto (see "netsports" settings in classes.json; mode "sixForms"
                reads one public enrollment form per NetSports class type)

The WebTrac sites sit behind Cloudflare and return 403 to plain HTTP clients, so
requests are made with curl_cffi impersonating Chrome. No browser is needed.

Scheduled runs skip a town class when its start date has already passed, or when
docs/availability.json already marks it Full or Waitlist. NetSports classes use
rolling enrollment, so they keep being checked after they start; Full or Waitlist
NetSports classes are still skipped. Those existing entries are preserved. If
every class for a town is skipped, that town portal is not requested. Use --force
to check every class again.

Usage:  python scrape_availability.py [--out docs/availability.json] [--force]
Exit code 0 normally; 2 if every town source that still needed a live check failed
(previous file is left untouched).
"""
import argparse
import html
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from curl_cffi import requests

HERE = os.path.dirname(os.path.abspath(__file__))
MANIFEST = os.path.join(HERE, "classes.json")
DEFAULT_OUT = os.path.join(HERE, "docs", "availability.json")

WEBTRAC_BASE = {
    "cary": "https://nccaryweb.myvscloud.com/webtrac/web/",
    "hollySprings": "https://nchollyspringsweb.myvscloud.com/webtrac/web/",
    "fuquayVarina": "https://ncfuquayvarinaweb.myvscloud.com/webtrac/web/",
}
TIMEOUT = 40
RETRIES = 2
WORKERS = 1  # sequential requests; parallel hits were triggering Cloudflare 403s

_local = threading.local()


def session(url=None):
    # myvscloud.com sets Cloudflare cookies on a shared parent domain; reusing one
    # session across Cary / Fuquay / Holly Springs caused later hosts to 403.
    host = url.split("/")[2] if url else "default"
    if not hasattr(_local, "sessions"):
        _local.sessions = {}
    if host not in _local.sessions:
        _local.sessions[host] = requests.Session(impersonate="firefox160")
    return _local.sessions[host]


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get(url):
    last = None
    for attempt in range(RETRIES + 1):
        try:
            r = session(url).get(url, timeout=TIMEOUT)
            if r.status_code == 200 and "Just a moment" not in r.text[:3000]:
                return r.text
            last = f"HTTP {r.status_code}"
        except Exception as e:  # network error
            last = repr(e)
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"fetch failed ({last}): {url}")


def text_of(fragment):
    t = re.sub(r"<script.*?<\/script>|<style.*?</style>", " ", fragment, flags=re.S)
    t = html.unescape(re.sub(r"<[^>]+>", " | ", t))
    t = re.sub(r"(\s*\|\s*)+", " | ", t)
    return re.sub(r"\s+", " ", t).strip(" |")


def label_for(status, spots):
    if status == "open" and spots is not None:
        return "1 spot left" if spots == 1 else f"{spots} spots left"
    if status == "waitlist":
        return "Waitlist"
    if status == "full":
        return "Full"
    return None


UNKNOWN = {"status": "unknown", "spotsLeft": None, "label": None}
SKIP_STATUSES = {"full", "waitlist"}


def today_et(override=None):
    if override:
        return override
    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()


def class_start_date(cls):
    """Return YYYY-MM-DD start date from start, or the first toddler dates entry."""
    start = (cls.get("start") or "").strip()
    if start:
        return start[:10]
    dates = (cls.get("dates") or "").strip()
    if dates:
        first = dates.split(",")[0].strip()
        return first[:10] if first else None
    return None


def skip_reason(cls, previous_entry, today_iso, force=False):
    """Why a scheduled run should skip this class, or None if it should be scraped."""
    if force:
        return None
    # Town sessions are fixed; once started they are no longer checked.
    # NetSports uses rolling enrollment, so started classes stay in the daily check.
    rolling = cls.get("source") == "netsports" or cls.get("rolling") is True
    start = class_start_date(cls)
    if not rolling and start and start < today_iso:
        return "started"
    status = (previous_entry or {}).get("status")
    if status in SKIP_STATUSES:
        return status
    return None


def preserved_entry(previous_entry, reason):
    """Keep the previous availability record for a skipped class."""
    if previous_entry:
        return dict(previous_entry)
    return dict(UNKNOWN, note=f"skipped ({reason}); no previous availability entry")


# ---------------------------------------------------------------- WebTrac
def parse_listing_row(page, code):
    """Return (fmid, availability_text, action_text, found) for the row whose Activity # == code."""
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, flags=re.S):
        fields = {}
        for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S):
            h = re.search(r'<span class="mobile-column-header"[^>]*>(.*?)</span>', td, flags=re.S)
            key = text_of(h.group(1)) if h else ""
            val = text_of(re.sub(r'<span class="mobile-column-header"[^>]*>.*?</span>', "", td, flags=re.S))
            fields.setdefault(key, val)
        codes = {v.strip() for k, v in fields.items() if k in ("Activity #", "Activity Number")}
        if code not in codes and not (not codes and code in [v.strip() for v in fields.values()]):
            continue
        fm = re.search(r"FMID=(\d+)", tr)
        avail = fields.get("Availability")
        action = " ".join(html.unescape(x) for x in re.findall(r'aria-label="([^"]*)"', tr))
        return (fm.group(1) if fm else None), avail, action, True
    return None, None, None, False


def parse_counts(page):
    t = text_of(page)
    mx = re.search(r"Overall Max Count:\s*\|?\s*(\d+)", t)
    en = re.search(r"Overall Total Enrolled:\s*\|?\s*(\d+)", t)
    wl = re.search(r"On Waitlist:\s*\|?\s*(\d+)", t)
    return (int(mx.group(1)) if mx else None,
            int(en.group(1)) if en else None,
            int(wl.group(1)) if wl else None)


def scrape_webtrac(cls):
    source = cls["source"]
    base = WEBTRAC_BASE[source]
    code = cls["code"]
    listing = get(cls["url"])
    fmid, avail, action, found = parse_listing_row(listing, code)
    if not found:
        # Not listed: registration not open yet, or the section was removed/renamed.
        if re.search(r"Showing results|Search Results|No records", listing):
            return dict(UNKNOWN, note="class code not found on town listing")
        raise RuntimeError("listing page not recognized")
    spots = enrolled = mx = waitlisted = None
    if fmid:
        counts = get(f"{base}iteminfo.html?Module=AR&FMID={fmid}&option=enrollmentcounts")
        mx, enrolled, waitlisted = parse_counts(counts)
        if mx is not None and enrolled is not None:
            spots = max(mx - enrolled, 0)
    a = (avail or "").lower()
    act = (action or "").lower()
    if "waitlist" in a or "waitlist" in act:
        status = "waitlist"
    elif "cancel" in a:
        status = "unknown"
    elif spots is not None:
        status = "open" if spots > 0 else "full"
    elif a.startswith("available") or a.startswith("almost full"):
        status = "open"
    elif a in ("full", "unavailable", "closed"):
        status = "full"
    else:
        status = "unknown"
    if status == "waitlist" and spots is None:
        spots = 0
    out = {"status": status, "spotsLeft": spots, "label": label_for(status, spots)}
    if mx is not None:
        out["capacity"] = mx
    if enrolled is not None:
        out["enrolled"] = enrolled
    if waitlisted is not None:
        out["onWaitlist"] = waitlisted
    if avail:
        out["portalAvailability"] = avail
    return out


# ---------------------------------------------------------------- Noto
def next_payload(page):
    parts = []
    for c in re.findall(r"self\.__next_f\.push\((\[.*?\])\)<\/script>", page, flags=re.S):
        try:
            arr = json.loads(c)
            if len(arr) > 1 and isinstance(arr[1], str):
                parts.append(arr[1])
        except Exception:
            pass
    return "".join(parts)


def json_array_after(s, key, start=0):
    i = s.find(key, start)
    if i < 0:
        return None, -1
    j = s.find("[", i)
    depth = 0
    in_str = False
    esc = False
    for k in range(j, len(s)):
        ch = s[k]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return s[j:k + 1], k
    return None, -1


def noto_sections(page):
    """All Noto self-enrollment sections embedded in a public Noto page, keyed by section id.

    Each section list is preceded by its service object, whose "capacity" applies to
    sections that have no capacity of their own.
    """
    p = next_payload(page)
    found = {}
    pos = 0
    while True:
        i = p.find('"selfEnrollmentSections":', pos)
        if i < 0:
            break
        raw, end = json_array_after(p, '"selfEnrollmentSections":', i)
        pos = i + 1 if end < 0 else end
        if not raw:
            continue
        try:
            secs = json.loads(raw)
        except Exception:
            continue
        caps = re.findall(r'"capacity":(\d+)', p[max(0, i - 6000):i])
        svc_cap = int(caps[-1]) if caps else None
        for s in secs:
            cap = s.get("capacity") if isinstance(s.get("capacity"), int) else svc_cap
            found[s.get("id")] = {"name": s.get("name"), "capacity": cap,
                                  "enrolled": s.get("enrollmentCount"),
                                  "registrationEnabled": s.get("registrationEnabled", True)}
    return found


def noto_result(sec):
    cap, enrolled = sec.get("capacity"), sec.get("enrolled")
    if not isinstance(cap, int) or not isinstance(enrolled, int):
        return dict(UNKNOWN, note="capacity or enrollment count missing")
    spots = max(cap - enrolled, 0)
    status = "open" if (spots > 0 and sec.get("registrationEnabled", True)) else "full"
    return {"status": status, "spotsLeft": spots, "label": label_for(status, spots),
            "capacity": cap, "enrolled": enrolled, "section": sec.get("name")}


def stale_or_unknown(previous_entry, note):
    """Keep a previous successful count after a failed read; otherwise stay unknown."""
    if previous_entry and previous_entry.get("status") not in (None, "unknown"):
        res = dict(previous_entry)
        res["stale"] = True
        return res
    return dict(UNKNOWN, note=note)


def scrape_netsports(ns_classes, cfg, prev_by_url=None):
    """Return {url: result} for NetSports classes according to classes.json 'netsports' settings.

    mode "unknown" (default): no Noto requests; every class is 'unknown'.
    mode "mainForm": read ONE main Noto group form/page (cfg['mainFormUrl']) that lists the sections.
    mode "sixForms": read one public Noto form per class type; each form lists every
                     section of that same type, covering all 23 classes in six reads.
    mode "forms": read each class's own Noto form (not used unless Brandon approves).
    """
    mode = (cfg or {}).get("mode", "unknown")
    prev_by_url = prev_by_url or {}
    results = {}
    requests_made = 0
    if not ns_classes:
        return results, {"ok": True, "mode": mode, "skippedAll": True, "requests": 0}
    if mode == "unknown":
        for c in ns_classes:
            results[c["url"]] = dict(UNKNOWN, note="NetSports availability not scraped (no main Noto group form configured)")
        return results, {"ok": True, "mode": mode, "requests": 0}
    if mode == "mainForm":
        url = cfg.get("mainFormUrl")
        if not url:
            raise RuntimeError("netsports.mode is mainForm but mainFormUrl is empty")
        requests_made += 1
        secs = noto_sections(get(url))
        for c in ns_classes:
            s = secs.get(c.get("sectionId"))
            results[c["url"]] = noto_result(s) if s else dict(UNKNOWN, note="section not listed on main Noto form")
        return results, {"ok": any(r["status"] != "unknown" for r in results.values()), "mode": mode,
                         "sectionsFound": len(secs), "requests": requests_made}
    if mode == "sixForms":
        forms = cfg.get("forms") or []
        by_service = {}
        for form in forms:
            sid = form.get("serviceId")
            url = form.get("url")
            if sid is None or not url:
                raise RuntimeError("each netsports.forms entry needs serviceId and url")
            by_service[sid] = form
        needed = []
        for c in ns_classes:
            sid = c.get("serviceId")
            if sid not in needed:
                needed.append(sid)
        sections_by_service = {}
        failed_services = set()
        for sid in needed:
            form = by_service.get(sid)
            label = (form or {}).get("type") or sid
            if not form:
                log(f"[netsports] no sixForms URL configured for service {sid}")
                failed_services.add(sid)
                continue
            try:
                requests_made += 1
                page = get(form["url"])
                secs = noto_sections(page)
                if not secs:
                    raise RuntimeError("no self-enrollment sections found")
                sections_by_service[sid] = secs
                log(f"[netsports] read {label}: {len(secs)} sections")
            except Exception as e:
                log(f"[netsports] {label}: {e}")
                failed_services.add(sid)
        failed = 0
        for c in ns_classes:
            sid = c.get("serviceId")
            prev = prev_by_url.get(c["url"])
            if sid in failed_services or sid not in sections_by_service:
                failed += 1
                results[c["url"]] = stale_or_unknown(prev, "NetSports form read failed or missing")
                continue
            s = sections_by_service[sid].get(c.get("sectionId"))
            if not s:
                failed += 1
                results[c["url"]] = dict(UNKNOWN, note="section not listed on Noto form")
                continue
            results[c["url"]] = noto_result(s)
            if results[c["url"]].get("status") == "unknown":
                failed += 1
        known = sum(1 for r in results.values() if r["status"] != "unknown")
        return results, {"ok": failed == 0 and known == len(ns_classes), "mode": mode,
                         "requests": requests_made, "formsRead": requests_made,
                         "failed": failed, "sectionsFound": sum(len(v) for v in sections_by_service.values())}
    if mode == "forms":
        for c in ns_classes:
            try:
                requests_made += 1
                secs = noto_sections(get(c["url"]))
                s = secs.get(c.get("sectionId"))
                results[c["url"]] = noto_result(s) if s else dict(UNKNOWN)
            except Exception as e:
                log(f"[netsports] {c['url']}: {e}")
                results[c["url"]] = stale_or_unknown(prev_by_url.get(c["url"]), "NetSports form read failed")
        return results, {"ok": any(r["status"] != "unknown" for r in results.values()), "mode": mode,
                         "requests": requests_made}
    raise RuntimeError(f"unknown netsports mode {mode!r}")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--manifest", default=MANIFEST)
    ap.add_argument("--force", action="store_true",
                    help="Scrape every class, including started, Full, and Waitlist classes")
    ap.add_argument("--today", default=None, help="Override today's date (YYYY-MM-DD, ET)")
    args = ap.parse_args()

    manifest_doc = json.load(open(args.manifest, encoding="utf-8"))
    manifest = manifest_doc["classes"]
    previous = {}
    if os.path.exists(args.out):
        try:
            previous = json.load(open(args.out, encoding="utf-8"))
        except Exception:
            previous = {}
    prev_by_url = previous.get("byUrl", {})
    today_iso = today_et(args.today)

    t0 = time.time()
    results = {}
    sources = {}

    town = [c for c in manifest if c["source"] in WEBTRAC_BASE]
    to_scrape = []
    skipped_by_source = {src: 0 for src in WEBTRAC_BASE}
    for c in town:
        src = c["source"]
        sources.setdefault(src, {"ok": True, "checked": 0, "failed": 0, "skipped": 0})
        reason = skip_reason(c, prev_by_url.get(c["url"]), today_iso, force=args.force)
        if reason:
            results[c["url"]] = preserved_entry(prev_by_url.get(c["url"]), reason)
            sources[src]["skipped"] += 1
            skipped_by_source[src] += 1
            log(f"[{src}] skip {c.get('code')}: {reason}")
        else:
            to_scrape.append(c)

    towns_needed = sorted({c["source"] for c in to_scrape})
    for src in WEBTRAC_BASE:
        if skipped_by_source[src] and src not in towns_needed:
            log(f"[{src}] all classes skipped; no portal requests")

    if to_scrape:
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futures = {c["url"]: ex.submit(scrape_webtrac, c) for c in to_scrape}
            for c in to_scrape:
                src = c["source"]
                st = sources.setdefault(src, {"ok": True, "checked": 0, "failed": 0, "skipped": 0})
                try:
                    res = futures[c["url"]].result()
                    st["checked"] += 1
                except Exception as e:
                    st["failed"] += 1
                    st["ok"] = False
                    prev = prev_by_url.get(c["url"])
                    if prev and prev.get("status") != "unknown":
                        res = dict(prev)
                        res["stale"] = True  # kept from the previous successful run
                    else:
                        res = dict(UNKNOWN)
                    log(f"[{src}] {c.get('code')}: {e}")
                results[c["url"]] = res

    ns_classes = [c for c in manifest if c["source"] == "netsports"]
    ns_to_scrape = []
    ns_skipped = 0
    for c in ns_classes:
        reason = skip_reason(c, prev_by_url.get(c["url"]), today_iso, force=args.force)
        if reason:
            results[c["url"]] = preserved_entry(prev_by_url.get(c["url"]), reason)
            ns_skipped += 1
            log(f"[netsports] skip {c.get('name')}: {reason}")
        else:
            ns_to_scrape.append(c)
    if ns_classes:
        if not ns_to_scrape:
            log("[netsports] all classes skipped; no portal requests")
            sources["netsports"] = {"ok": True, "checked": 0, "skipped": ns_skipped,
                                    "withCounts": 0, "requests": 0,
                                    "mode": (manifest_doc.get("netsports") or {}).get("mode", "unknown")}
        else:
            try:
                ns_res, ns_meta = scrape_netsports(ns_to_scrape, manifest_doc.get("netsports"), prev_by_url)
            except Exception as e:
                log(f"[netsports] {e}")
                ns_res = {c["url"]: stale_or_unknown(prev_by_url.get(c["url"]),
                                                     "NetSports availability check failed")
                          for c in ns_to_scrape}
                ns_meta = {"ok": False, "requests": 0}
            known = sum(1 for r in ns_res.values() if r["status"] != "unknown")
            sources["netsports"] = {"ok": ns_meta.get("ok", False), "checked": len(ns_to_scrape),
                                    "skipped": ns_skipped, "withCounts": known,
                                    "mode": ns_meta.get("mode", "unknown"),
                                    "requests": ns_meta.get("requests", 0)}
            results.update(ns_res)

    town_sources = [v for k, v in sources.items() if k in WEBTRAC_BASE]
    live_town_sources = [s for s in town_sources if (s.get("checked", 0) + s.get("failed", 0)) > 0]
    if live_town_sources and all(s["checked"] == 0 for s in live_town_sources):
        log("All town sources that needed a live check failed; leaving existing availability.json untouched.")
        return 2

    by_url = {c["url"]: results[c["url"]] for c in manifest}
    classes = [{"source": c["source"], "code": c.get("code"), "name": c.get("name"),
                "venue": c.get("venue"), "url": c["url"], **results[c["url"]]} for c in manifest]

    # Keep updatedAt stable when nothing changed, so the workflow only commits real changes.
    core = {"sources": sources, "byUrl": by_url}
    if previous and {k: previous.get(k) for k in core} == core and previous.get("updatedAt"):
        updated = previous["updatedAt"]
    else:
        updated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    out = {"updatedAt": updated, "sources": sources, "byUrl": by_url, "classes": classes}
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, args.out)
    log(f"Wrote {args.out} in {time.time() - t0:.1f}s: " +
        ", ".join(f"{k} {v['checked']}" + (f"/{v['checked'] + v['failed']}" if 'failed' in v else "")
                  for k, v in sources.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
