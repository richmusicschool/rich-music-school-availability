# Rich Music School – Class Finder availability

Plain-Python scraper (no AI) that checks live open seats / waitlist status for the
classes shown in the Class Finder and publishes them as a small JSON file.
GitHub Actions runs it once a day at 9:00 AM EST and commits `docs/availability.json` only when
something changed. GitHub Pages serves that file, and the Class Finder reads it.

## Files

| File | Purpose |
| --- | --- |
| `scrape_availability.py` | The scraper |
| `classes.json` | Class list (codes, register URLs, Noto section ids). **On a session swap, update this file only.** URLs must match the Class Finder register links exactly. |
| `docs/availability.json` | Output, served by GitHub Pages |
| `.github/workflows/update-availability.yml` | Runs daily at 9:00 AM EST + manual "Run workflow" button |
| `requirements.txt` | `curl_cffi` (the town WebTrac sites block plain HTTP clients with Cloudflare; curl_cffi looks like Chrome, no browser needed) |

## Sources

- **Town of Cary** (WebTrac / RecTrac): 13 classes – live counts via HTTP
- **Holly Springs** (WebTrac): 3 classes – live counts via HTTP
- **Fuquay-Varina** (WebTrac): 11 Guitar/Piano + 8 Toddler & Me – live counts via HTTP
- **NetSports (Noto)**: currently `unknown` (see below)

For each town class the scraper opens the class's listing page (to read the
Availability text and the item id), then the "Enrollment Count Details" page
(Overall Max Count / Total Enrolled / On Waitlist).

Scheduled runs skip a class when its start date has already passed, or when
`docs/availability.json` already marks it `Full` or `Waitlist`. The previous
status and seat counts for that class are kept. If every class for a town is
skipped, the scraper makes no request to that town portal. Toddler classes use
the first date in `dates` when `start` is missing. Use **Run workflow** with
**Force a fresh check** enabled, or `python scrape_availability.py --force`, to
ignore both skip rules.

## Output format

```json
{
  "updatedAt": "2026-12-24T07:01:13Z",
  "sources": { "cary": { "ok": true, "checked": 13, "failed": 0 }, "...": {} },
  "byUrl": {
    "<register URL exactly as in the Class Finder>": {
      "status": "open | waitlist | full | unknown",
      "spotsLeft": 2,
      "label": "2 spots left | Waitlist | Full | null"
    }
  },
  "classes": [ "...same data with code/name/venue, for easy reading..." ]
}
```

If a town page fails to load, that class keeps its value from the previous run
(marked `"stale": true`). If every town source fails, the file is left untouched.

## One-time setup

1. Create a GitHub repository and push this folder to `main`.
2. Enable Pages: **Settings → Pages → Build and deployment → Source: Deploy from a branch → Branch: `main`, folder: `/docs` → Save.**
3. After a minute the file is live at
   `https://<your-github-username>.github.io/<repo-name>/availability.json`
   (GitHub Pages sends `Access-Control-Allow-Origin: *`, so the Class Finder on Lovable can read it.)
4. Optional: **Actions → Update class availability → Run workflow** to refresh immediately.
   Leave **Force a fresh check** off for the normal skip rules, or turn it on to re-check every class.
   If the workflow cannot push, check **Settings → Actions → General → Workflow permissions → Read and write permissions**.

## NetSports

Brandon asked not to scrape the 23 individual NetSports Noto forms. The main Noto
self-schedule page (`https://app.withnoto.com/rich-music-school/self-schedule/5ee2606d866b`)
is the *Private In-Home Scheduling Link* and lists no NetSports group sections, so
NetSports classes are written as `"unknown"` and the Class Finder keeps its plain
"Enroll Now" buttons.

If a main NetSports group enrollment form/page exists, set in `classes.json`:

```json
"netsports": { "mode": "mainForm", "mainFormUrl": "https://app.withnoto.com/forms/<main-form-id>" }
```

The scraper then reads that one page and matches sections by the `sectionId` stored
for each NetSports class. (`mode: "forms"` would read the 23 individual forms; each
one exposes its section's capacity and enrollment count.)

## Run locally

```bash
pip install -r requirements.txt
python scrape_availability.py
python scrape_availability.py --force   # re-check started, Full, and Waitlist classes
```
