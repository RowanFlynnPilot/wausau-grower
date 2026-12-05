#!/usr/bin/env python3
"""Regression suite for The Wausau Grower.

Serves the repository on a local port, drives index.html in headless Chromium
with Playwright, and exits non-zero on any broken behavior, WCAG contrast
regression, or console error. The National Weather Service and Google Fonts
are stubbed, so the suite runs offline and can exercise failure paths; the
clock is pinned so date-driven copy is testable in every season.

    pip install playwright
    python -m playwright install chromium
    python tests/smoke_test.py            # --headed to watch it run
"""
import http.server
import json
import os
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
AUDIT_JS = (ROOT / "tests" / "contrast-audit.js").read_text(encoding="utf-8")
TZ = "America/Chicago"


def central(y, m, d, hour=11):
    """A wall-clock time in Wausau, as an aware UTC datetime (17:00Z is 11:00 or 12:00 Central)."""
    return datetime(y, m, d, hour + 6, 0, tzinfo=timezone.utc)


FIXED = central(2026, 9, 24)            # in season, peony window open, spinach windows past


# ---------------------------------------------------------------- harness
class Suite:
    def __init__(self):
        self.passed, self.fails = 0, []

    def check(self, cond, msg):
        if cond:
            self.passed += 1
        else:
            self.fails.append(msg)
            print("    FAIL", msg)

    def no_errors(self, errors, where, allow=()):
        bad = [e for e in errors if not any(a in e for a in allow)]
        self.check(not bad, f"{where}: console clean ({'; '.join(bad)[:300]})")


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT), **kw)

    def log_message(self, *a):
        pass


def serve():
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def nws_name(now, i):
    """period names as NWS writes them: Today, Tonight, Friday, Friday Night, ..."""
    if i < 2:
        return ("Today", "Tonight")[i]
    day = (now + timedelta(days=i // 2)).strftime("%A")
    return day if i % 2 == 0 else f"{day} Night"


def forecast_fixture(now, low):
    # low: tonight's low, or {night: low} for several (0 is tonight, 3 the fourth night); other nights are 55°F
    lows = low if isinstance(low, dict) else {0: low}
    start = now.replace(minute=0, second=0, microsecond=0)
    periods = []
    for i in range(14):
        s = start + timedelta(hours=12 * i)
        day = i % 2 == 0
        periods.append({
            "number": i + 1, "name": nws_name(now, i), "isDaytime": day,
            "temperature": 70 if day else lows.get(i // 2, 55), "temperatureUnit": "F",
            "shortForecast": "Sunny" if day else "Clear",
            "probabilityOfPrecipitation": {"value": 40 if i == 2 else 0},
            "startTime": s.isoformat(), "endTime": (s + timedelta(hours=12)).isoformat(),
        })
    return {"properties": {"updateTime": now.isoformat(), "periods": periods}}


def season_fixture(now, last_spring=(5, 11), first_fall=(10, 16), rain=0.10):
    """the airport's daily record as ACIS returns it: [date, low, rain], March 1 of the growing year through yesterday"""
    year = now.year - (1 if now.month <= 2 else 0)
    day, end, rows = datetime(year, 3, 1), min(datetime(now.year, now.month, now.day) - timedelta(days=1), datetime(year, 11, 30)), []
    while day <= end:
        md = (day.month, day.day)
        low = 29 if md == last_spring else 28 if md < last_spring else 30 if md >= first_fall else 52
        rows.append([day.strftime("%Y-%m-%d"), str(low), "T" if day.day == 1 else f"{rain:.2f}"])
        day += timedelta(days=1)
    return {"meta": {"name": "WAUSAU ASOS"}, "data": rows}


def soil_fixture(now, temps=((51, 54), (52, 55), (52, 56))):
    """Wisconet's daily 4-inch soil temperatures: one row a day, stamped the morning after"""
    t0 = int(now.timestamp())
    return {"fieldlist": [{"id": 38, "standard_name": "daily_soil_temp_f_max@4in"}, {"id": 39, "standard_name": "daily_soil_temp_f_min@4in"}],
            "data": [{"collection_time": t0 - (len(temps) - 1 - i) * 86400 - 3600, "measures": [[38, hi], [39, lo]]} for i, (lo, hi) in enumerate(temps)]}


def stub_network(page, now, nws="ok", low=48, local=None):
    calls = {"points": 0, "forecast": 0, "mode": nws, "alerts": 0, "soil": 0, "season": 0}
    local = local or {}

    def feed(name, body):
        def handler(route):
            calls[name] += 1
            if local.get(name) == "fail":
                return route.fulfill(status=503, body="{}")
            route.fulfill(status=200, content_type="application/json", headers={"Access-Control-Allow-Origin": "*"}, body=json.dumps(body()))
        return handler

    page.route("https://api.weather.gov/alerts/**", feed("alerts", lambda: {"type": "FeatureCollection", "features": [{"properties": a} for a in (local.get("alerts") or [])]}))
    page.route("https://wisconet.wisc.edu/**", feed("soil", lambda: soil_fixture(now, local["soil"]) if isinstance(local.get("soil"), (list, tuple)) else soil_fixture(now)))
    page.route("https://data.rcc-acis.org/**", feed("season", lambda: season_fixture(now, **(local["season"] if isinstance(local.get("season"), dict) else {}))))
    page.route("https://fonts.googleapis.com/**", lambda r: r.fulfill(status=200, content_type="text/css", body=""))

    def points(route):
        calls["points"] += 1
        if calls["mode"] == "fail":
            return route.fulfill(status=500, body="{}")
        route.fulfill(status=200, content_type="application/geo+json",
                      body=json.dumps({"properties": {"forecast": "https://api.weather.gov/gridpoints/GRB/1,1/forecast"}}))

    def forecast(route):
        calls["forecast"] += 1
        if calls["mode"] == "fail":
            return route.fulfill(status=500, body="{}")
        route.fulfill(status=200, content_type="application/geo+json", body=json.dumps(forecast_fixture(now, low)))

    page.route("https://api.weather.gov/points/**", points)
    page.route("https://api.weather.gov/gridpoints/**", forecast)
    return calls


def open_page(browser, base, path="/index.html", scheme="light", when=FIXED, nws="ok", low=48,
              viewport=None, mobile=False, storage=None, locale="en-US", local=None):
    ctx = browser.new_context(color_scheme=scheme, timezone_id=TZ, is_mobile=mobile, has_touch=mobile, locale=locale,
                              viewport=viewport or {"width": 1280, "height": 900}, accept_downloads=True)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    page.on("console", lambda m: errors.append(f"console.error: {m.text}") if m.type == "error" else None)
    page.clock.set_fixed_time(when)
    calls = stub_network(page, when, nws, low, local)
    if storage:
        page.add_init_script(
            "if (!sessionStorage.getItem('__seeded')) { sessionStorage.setItem('__seeded', '1');"
            f" Object.entries({json.dumps(storage)}).forEach(([k, v]) => localStorage.setItem(k, v)); }}")
    page.goto(base + path)
    page.wait_for_function("() => document.querySelectorAll('.pcard').length > 0")
    page.wait_for_function("() => document.querySelector('#wx-forecast .wx-grid, #wx-forecast .wx-error')")
    return ctx, page, errors, calls


def audit(page, scope):
    page.evaluate(AUDIT_JS)
    return page.evaluate("s => __contrastAudit(s)", scope)


def fmt_fails(fails):
    seen = {}
    for f in fails:
        seen.setdefault(f"{f['el']} '{f['text']}' {f['ratio']}:1 (needs {f['need']})", 0)
    return "; ".join(list(seen)[:6])


# ---------------------------------------------------------------- tests
def test_boot(s, browser, base):
    ctx, page, errors, calls = open_page(browser, base)
    q = page.evaluate
    n = q("PLANTS.length")
    s.check(n >= 76, f"boot: the full plant list loads ({n} plants)")
    s.check(q("document.querySelectorAll('.pcard').length") == n, "boot: a card for every plant")
    s.check(q("document.querySelectorAll('.cal-group:not(.pin) .cal-row').length") == n, "boot: a calendar row for every plant")
    s.check(q("[...document.querySelectorAll('.cal-group:not(.pin) .cal-group-h')].map(h => h.firstChild.textContent.trim()).join('|')") == "Vegetables|Herbs|Flowers",
            "boot: the calendar is grouped by category")
    pin = q("""() => { const g = document.querySelector('#cal-grid .cal-group.pin'); return g && { head: (h => { const c = h.cloneNode(true); c.querySelectorAll('.sr-only').forEach(x => x.remove()); return c.textContent.trim(); })(g.querySelector('.cal-group-h')), sr: (g.querySelector('.cal-group-h .sr-only') || {}).textContent,
      ids: [...g.querySelectorAll('.cal-name')].map(e => e.dataset.open).join(), due: [...g.querySelectorAll('.cal-due')].map(e => e.textContent).join('|'),
      first: document.querySelector('#cal-grid .cal-group') === g }; }""")
    s.check(pin and pin["first"] and pin["head"] == "Open now 2" and pin["sr"] == ", each also listed in its group below" and pin["ids"] == "solomons-seal,peony"
            and pin["due"] == ", open now: Plant through Sep 25|, open now: Plant through Oct 15",
            f"boot: what's open now leads the full calendar, closing soonest first, each with its deadline ({pin})")
    s.check(q("document.querySelectorAll('.tab').length") == 5 and q("document.querySelectorAll('.tab:not([hidden])').length") == 4,
            "boot: launch mode shows 4 tabs (Community waits for a photo endpoint)")
    s.check(q("document.querySelectorAll('.post').length") == 0, "boot: launch mode never shows the demo posts")
    s.check(q("document.getElementById('dateline-date').textContent") == "Thursday, September 24, 2026", "boot: dateline")
    s.check("Day 133 of the frost-free season" in q("document.getElementById('season-pulse').textContent"), "boot: season pulse")
    s.check(q("document.querySelectorAll('.wx-card').length") == 7, "boot: 7 daily forecast cards")
    s.check(q("document.getElementById('kicker-proto').hidden") is True and q("CONFIG.askEmail") == "aamgncwi@gmail.com"
            and q("!!document.querySelector('#ask-form textarea')"), "boot: launch mode: no prototype label, and Ask questions go to the Master Gardeners")
    s.no_errors(errors, "boot")
    ctx.close()


def test_contrast(s, browser, base):
    for scheme in ("light", "dark"):
        ctx, page, errors, _ = open_page(browser, base, scheme=scheme, low=34,
                                         storage={"wg:visit": json.dumps((FIXED - timedelta(days=30)).isoformat())})
        fails = []
        for panel in ("calendar", "guides", "weather", "community", "ask"):
            page.evaluate("id => showPanel(id, false)", panel)
            fails += audit(page, "main")
        fails += audit(page, "header") + audit(page, "footer")
        page.evaluate("() => { calView = 'list'; renderCalendar(); showPanel('calendar', false); }")
        fails += audit(page, "#panel-calendar")
        page.evaluate("() => { calView = 'chart'; renderCalendar(); openModal('broccoli'); }")
        fails += audit(page, "#modal")
        page.evaluate("() => { closeModalUI(); openModal('daylily'); }")  # Safety line
        fails += audit(page, "#modal")
        page.evaluate("() => { closeModalUI(); document.getElementById('share-btn').click(); }")
        fails += audit(page, "#modal")
        page.evaluate("() => { closeModalUI(); CONFIG.sponsorUpsell = true; renderMastSponsor(); renderAsk(); showPanel('ask', false); }")
        fails += audit(page, "header") + audit(page, "#panel-ask")
        s.check(page.evaluate("!!document.querySelector('.welcome')"), f"contrast/{scheme}: welcome strip rendered for a returning reader")
        s.check(not fails, f"contrast/{scheme}: all text meets WCAG AA ({fmt_fails(fails)})")
        s.no_errors(errors, f"contrast/{scheme}")
        ctx.close()
    # sponsor preview mode: ribbon + lockups
    for scheme in ("light", "dark"):
        ctx, page, errors, _ = open_page(browser, base, path="/index.html?demo=Test%20Garden%20Club", scheme=scheme)
        page.evaluate("() => showPanel('ask', false)")
        fails = audit(page, "body")
        s.check(page.evaluate("document.querySelector('.lockup .name').textContent") == "Test Garden Club", f"demo/{scheme}: lockup shows the preview name")
        s.check(not fails, f"demo/{scheme}: preview mode meets WCAG AA ({fmt_fails(fails)})")
        s.no_errors(errors, f"demo/{scheme}")
        ctx.close()


def test_tabs_history_modal(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    s.check(page.locator("#tab-community").is_hidden(), "tabs: Community stays hidden at launch")
    for tab in ("guides", "weather", "ask", "calendar"):
        page.click(f"#tab-{tab}")
        s.check(page.evaluate("document.querySelector('.panel.active').id") == "panel-" + tab and page.url.endswith("#" + tab), f"tabs: {tab} panel + hash")
    page.focus("#tab-calendar")
    page.keyboard.press("End")
    s.check(page.evaluate("document.activeElement.id") == "tab-ask" and page.evaluate("currentPanel") == "ask", "tabs: End key moves to the last tab")
    page.keyboard.press("Home")
    s.check(page.evaluate("currentPanel") == "calendar", "tabs: Home key moves to the first tab")
    page.keyboard.press("ArrowRight")
    s.check(page.evaluate("currentPanel") == "guides", "tabs: ArrowRight")

    page.click('.cardbtn[data-open="kale"]')
    s.check(page.evaluate("isModalOpen()") and page.url.endswith("#plant/kale"), "modal: opens with a deep link")
    s.check(page.title().startswith("Kale"), "modal: document title names the plant")
    s.check(page.evaluate("document.querySelector('main').inert"), "modal: background is inert")
    page.evaluate("history.back()")
    page.wait_for_function("() => !isModalOpen()")
    s.check(page.evaluate("currentPanel") == "guides" and page.url.startswith(base), "modal: Back closes the guide and stays on the page")
    s.check(page.title() == "The Wausau Grower — Wausau Pilot & Review", "modal: title restored")

    page.click('.cardbtn[data-open="kale"]')
    page.click("#modal-close")
    page.wait_for_function("() => !isModalOpen()")
    s.check(not page.url.endswith("#plant/kale") and page.evaluate("document.activeElement.dataset.open") == "kale", "modal: close button closes it and returns focus to the opener")

    page.click('.cardbtn[data-open="tomato"]')
    page.keyboard.press("Escape")
    page.wait_for_function("() => !isModalOpen()")
    s.check(True, "modal: Escape closes it")

    page.click('.cardbtn[data-open="tomato"]')
    page.click(".rel-chip")
    s.check(page.evaluate("isModalOpen()") and not page.url.endswith("#plant/tomato"), "modal: related chip navigates inside the dialog")
    page.click("[data-ask]")
    s.check(page.evaluate("currentPanel") == "ask" and not page.evaluate("isModalOpen()"), "modal: ask link switches to Ask a Gardener")
    s.check(page.evaluate("document.getElementById('ask-q').value").endswith(": "), "modal: ask link pre-fills the question")
    page.evaluate("history.back()")
    page.wait_for_function("() => currentPanel === 'guides'")
    s.check(True, "history: Back from the ask handoff returns to the guides")

    page.goto(base + "/index.html?deeplink=2#weather")
    s.check(page.evaluate("currentPanel") == "weather" and page.evaluate("scrollY") == 0, "deep link: #weather opens the tab without jumping past the masthead")
    page.goto(base + "/index.html?deeplink=1#plant/garlic")
    page.wait_for_function("() => isModalOpen()")
    s.check(page.evaluate("document.getElementById('modal-title').textContent") == "Garlic", "deep link: #plant/garlic opens on load")
    page.click("#modal-close")
    page.wait_for_function("() => !isModalOpen()")
    s.check(page.url.endswith("#guides"), "deep link: closing leaves #guides")
    s.no_errors(errors, "tabs/history/modal")
    ctx.close()


def test_calendar(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    herbs = page.evaluate("PLANTS.filter(p => p.cat === 'herb').length")
    page.click('#cal-filters .fbtn[data-cat="herb"]')
    s.check(page.locator(".cal-row").count() == herbs and page.locator(".cal-group-h").count() == 0,
            "calendar: herb filter (one category, no group headings)")
    page.click('#cal-filters .fbtn[data-view="list"]')
    s.check(page.locator(".cal-trow").count() == herbs, "calendar: list view")
    page.click('#cal-filters .fbtn[data-view="chart"]')
    page.click('#cal-filters .fbtn[data-cat="all"]')
    s.check(page.locator(".cal-group:not(.pin) .cal-row .mband").count() == page.evaluate("PLANTS.length") * 4, "calendar: month bands on every row")
    s.check(page.locator(".cal-group:not(.pin) .cal-months:not(.rep)").count() == 3 and page.locator(".cal-group.pin .cal-months").count() == 1,
            "calendar: each group, the open-now one included, has its own month axis")
    reps = page.evaluate("""() => [...document.querySelectorAll('.cal-group:not(.pin)')].map(g => [g.dataset.cat, g.querySelectorAll('.cal-row').length,
      g.querySelectorAll('.cal-months.rep').length, g.querySelectorAll('.cal-key').length])""")
    want = [[c, n, max(0, (n - 4) // 12), (1 if i else 0) + max(0, (n - 4) // 12)] for i, (c, n, _, _) in enumerate(reps)]
    s.check(reps == want and sum(r[2] for r in reps) > 0, f"calendar: long groups repeat the months and color key every dozen rows ({reps})")
    s.check(page.locator(".cal-name small").count() == 0, "calendar: rows don't repeat their group's category label")
    s.check(page.evaluate("[...document.querySelectorAll('#cal-filters .seg .fbtn')].map(b => b.dataset.view).join()") == "chart,list",
            "calendar: Chart and List form one control")
    summary = page.evaluate("document.querySelector('.cal-group:not(.pin) .cal-track .sr-only').textContent")
    s.check(summary.startswith("Harvest now, through Sep 30. Next: start indoors from Apr 10 next year. Start seeds indoors Apr 10 to Apr 25"),
            f"calendar: screen-reader summary per row, status first ({summary[:80]})")
    page.hover('.cal-bar[data-plant="tomato"]')
    s.check(page.evaluate("getComputedStyle(tip).display") == "block" and "Tomato" in page.evaluate("tip.textContent"), "calendar: bar tooltip")
    page.click('.cal-bar[data-plant="peony"]')
    s.check(page.evaluate("document.getElementById('modal-title').textContent") == "Peony", "calendar: bar click opens the guide")
    page.keyboard.press("Escape")
    page.focus('.cal-name[data-open="dill"]')
    page.keyboard.press("Enter")
    s.check(page.evaluate("document.getElementById('modal-title').textContent") == "Dill", "calendar: Enter on a plant name opens it")
    mini = page.evaluate("""() => ({ bars: document.querySelectorAll('#modal .mini-cal .cal-bar').length, want: PLANTS.find(p => p.id === 'dill').bars.length,
      key: document.querySelector('#modal .mc-key').textContent, first: document.querySelector('#modal .mini-cal').compareDocumentPosition(document.querySelector('#modal .spec-grid')) & 4 })""")
    s.check(mini["bars"] == mini["want"] and "Direct sow outdoors" in mini["key"] and mini["first"], f"guide: a timeline of the plant's windows leads the guide ({mini})")
    page.keyboard.press("Escape")
    s.check(page.evaluate("document.querySelector('.tabs').scrollHeight <= document.querySelector('.tabs').clientHeight"), "layout: tab strip has no vertical overflow (Windows scrollbar artifact)")
    s.no_errors(errors, "calendar")
    ctx.close()


def test_guides_favorites_notes(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    page.click("#tab-guides")
    page.fill("#guide-search", "pickle")
    page.evaluate("window.__tomatoCard = document.querySelector('.pcard[data-open=tomato]')")
    s.check(page.locator(".pcard:not([hidden])").count() == 1 and page.evaluate("document.querySelector('.pcard:not([hidden])').dataset.open") == "dill", "guides: search reaches tips")
    s.check(page.evaluate("document.contains(window.__tomatoCard)"), "guides: searching filters the cards in place instead of rebuilding them")
    s.check(page.evaluate("document.getElementById('guide-count').textContent") == "1 match", "guides: result count")
    page.fill("#guide-search", "")
    page.focus('.star[data-fav="basil"]')
    page.keyboard.press("Enter")
    s.check(page.evaluate("document.activeElement.dataset.fav") == "basil", "guides: focus stays on the star after the grid re-renders")
    s.check(page.evaluate("document.activeElement.getAttribute('aria-pressed')") == "true", "guides: star exposes aria-pressed")
    s.check("basil" in json.loads(page.evaluate("localStorage.getItem('wg:favs')")), "guides: favorite persisted")
    s.check("(1)" in page.evaluate("document.querySelector('#guide-filters .fbtn[data-cat=fav]').textContent"), "guides: favorite count")
    page.click('.cardbtn[data-open="basil"]')
    s.check(page.evaluate("document.getElementById('modal-star').getAttribute('aria-pressed')") == "true", "modal: save button reflects the star")
    page.click("#modal .notes summary")
    page.fill("#plant-note", "Genovese by the south fence")
    page.keyboard.press("Escape")
    page.reload()
    page.wait_for_function("() => document.querySelectorAll('.pcard').length === PLANTS.length")
    page.evaluate("() => openModal('basil', false)")
    s.check(page.evaluate("document.getElementById('plant-note').value") == "Genovese by the south fence", "modal: notes persist across reloads")
    s.check(page.evaluate("document.querySelector('.star[data-fav=basil]').classList.contains('on')"), "guides: star persists across reloads")
    s.no_errors(errors, "guides")
    ctx.close()


def test_weather(s, browser, base):
    ctx, page, errors, calls = open_page(browser, base, low=34)
    page.click("#tab-weather")
    s.check(page.locator(".wx-card.frosty").count() == 1 and page.locator(".wx-card.cold-low").count() == 1, "weather: frost-risk night flagged, its low in red")
    s.check(page.evaluate("document.querySelector('.wx-status h3').textContent.replace(/\\u00a0/g, ' ')") == "Frost possible tonight — cover and pick", "weather: September frost advice names the night")
    s.check(page.locator(".wx-card .rain").count() == 1, "weather: rain chance shown")
    s.check("frost risk" in page.locator(".wx-card.frosty").text_content(), "weather: frost card labeled, not color alone")
    s.check(page.evaluate("document.querySelector('.wx-card .temp').textContent.replace(/\\s+/g, ' ').trim()") == "High 70°, low 34°", "weather: high and overnight low on one card")
    pairs = page.evaluate("""() => dailyCards([{name:'Tonight',isDaytime:false,temp:40,pop:null,cond:'Clear'},
      {name:'Friday',isDaytime:true,temp:70,pop:null,cond:'Sunny'},{name:'Friday Night',isDaytime:false,temp:50,pop:null,cond:'Clear'}])
      .map(d => [d.name, !!d.day, !!d.night])""")
    s.check(pairs == [["Tonight", False, True], ["Friday", True, True]], f"weather: evening fetch starts with a lone Tonight card ({pairs})")
    s.check("peony" in page.evaluate("document.getElementById('wx-windows').textContent").lower(), "weather: open planting windows listed")
    first_points = calls["points"]
    page.reload()
    page.wait_for_function("() => document.querySelectorAll('.wx-card').length === 7")
    s.check(calls["points"] == first_points, "weather: cached forecast URL skips the /points lookup")
    calls["mode"] = "fail"
    page.reload()
    page.wait_for_function("() => document.querySelector('.wx-note, .wx-error')")
    s.check(page.locator(".wx-note").count() == 1 and page.locator(".wx-card").count() == 7, "weather: falls back to the last forecast when NWS fails")
    note = page.locator(".wx-note").text_content()
    s.check("fetch" not in note.lower() and "responded" not in note and "(" not in note, f"weather: the fallback note explains itself in plain language ({note[:90]})")
    page.evaluate("() => localStorage.removeItem('wg:nws-last')")
    page.reload()
    page.click("#tab-weather")
    page.wait_for_function("() => document.querySelector('.wx-error')")
    s.check(page.locator("#wx-retry").count() == 1, "weather: error state offers a retry")
    err = page.locator(".wx-error").text_content()
    s.check("fetch" not in err.lower() and "responded" not in err and "api.weather.gov" not in err and "goes by the date alone" in err,
            f"weather: the error explains itself in plain language ({err[:90]})")
    calls["mode"] = "ok"
    page.click("#wx-retry")
    page.wait_for_function("() => document.querySelectorAll('.wx-card').length === 7")
    s.check(True, "weather: retry recovers")
    s.no_errors(errors, "weather", allow=("Failed to load resource",))
    ctx.close()


SEASONS = [
    (central(2027, 1, 15), 48, "Seed-ordering season", "time to order seeds"),
    (central(2027, 3, 20), 48, "Seed-starting season", "seed-starting season"),
    (central(2027, 4, 20), 48, "Early season — hardy crops only", "until Wausau’s ~May 15 last-frost date"),
    # before mid-April nothing is outside yet, so a cold night stays on the front; from then on it leads everywhere
    (central(2027, 4, 10), 28, "Seed-starting season", "seed-starting season"),
    (central(2027, 4, 28), 27, "Hard freeze tonight — bring seedlings in", "Hard freeze tonight (27°F): bring seedlings in"),
    (central(2027, 5, 9), 48, "Early season — hardy crops only", "last-frost date — hardy crops only"),
    (central(2027, 5, 9), 30, "Frost possible tonight — bring seedlings in", "Frost possible tonight (30°F): bring seedlings in"),
    (central(2027, 5, 20), 50, "Past the frost date — tender crops from May 25", "Day 6 of the frost-free season"),
    (central(2027, 6, 3), 50, "Clear to plant frost-tender crops", "of the frost-free season"),
    (central(2027, 5, 20), 34, "Frost possible tonight — hold off on tender crops", "Frost possible tonight (34°F): hold off on tender crops"),
    (central(2027, 7, 20), 34, "Frost possible tonight — cover tender crops", "Frost possible tonight (34°F): cover tender plants"),
    (central(2026, 9, 24), 48, "Late season — harvest and prep for frost", "of the frost-free season"),
    (central(2026, 10, 10), 48, "No frost this week — tender crops can stay out", "still open for planting: garlic and peony"),
    (central(2026, 10, 28), 48, "No frost this week — tender crops can stay out", "this year’s planting windows have closed"),
    (central(2026, 10, 10), 34, "Frost possible tonight — cover and pick", "Frost possible tonight (34°F): cover tender plants"),
    (central(2026, 11, 10), 48, "Plan next year’s garden", "until next spring’s ~May 15 last-frost date"),
]


def test_seasons(s, browser, base):
    for when, low, head, pulse in SEASONS:
        tag = when.strftime("%b %d %Y") + f" low {low}"
        ctx, page, errors, _ = open_page(browser, base, when=when, low=low)
        got_head = page.evaluate("document.querySelector('.wx-status h3').textContent.replace(/\\u00a0/g, ' ')")
        got_pulse = page.evaluate("document.getElementById('season-pulse').textContent")
        s.check(got_head == head, f"seasons/{tag}: advice '{got_head}'")
        s.check(pulse in got_pulse, f"seasons/{tag}: pulse '{got_pulse}'")
        month = when.month
        if month in (1, 11):
            s.check(f"First up {'this' if when.month < 6 else 'next'} spring" in page.evaluate("document.getElementById('wx-windows').textContent"), f"seasons/{tag}: off-season windows")
            s.check(page.evaluate("getComputedStyle(document.getElementById('legend-today')).display") == "none", f"seasons/{tag}: no today marker")
        if month == 3:
            body = page.evaluate("document.querySelector('.wx-status p').textContent")
            s.check("petunia" in body and "parsley" in body, f"seasons/{tag}: indoor starts named from the database")
        if month == 1:
            s.check("Road to spring" in page.evaluate("document.getElementById('wx-tiles').textContent"), f"seasons/{tag}: the road to spring takes the box before the season")
        body = page.evaluate("document.querySelector('.wx-status p').textContent")
        s.check("bulbs" not in body + got_pulse, f"seasons/{tag}: no promise of bulbs the guides don't cover")
        if month == 9:
            s.check("Still open for planting: peony and Solomon’s seal." in body, f"seasons/{tag}: fall advice names what's open ({body[-80:]})")
        if month == 10 and low > 36:
            want = "Still open for planting: garlic and peony." if when.day == 10 else None
            s.check((want in body) if want else "Still open" not in body, f"seasons/{tag}: fall advice names what's open, or nothing once it closes")
        if month == 10:
            tiles = page.evaluate("document.getElementById('wx-tiles').textContent")
            s.check("Coldest night ahead" in tiles and f"{low}°F" in tiles and ("Frost possible" in tiles) == (low <= 36),
                    f"seasons/{tag}: October tiles follow the forecast")
            if low > 36:
                s.check(f"{low}°F" in page.evaluate("document.querySelector('.wx-status p').textContent"), f"seasons/{tag}: advice names the coldest night")
        if month in (5, 7) and low <= 36:
            s.check("Frost possible" in page.evaluate("document.getElementById('wx-tiles').textContent"), f"seasons/{tag}: a frost week puts the frost rows in the box")
        if month == 11:
            s.check("Road to spring" in page.evaluate("document.getElementById('wx-tiles').textContent"), f"seasons/{tag}: the road to spring takes the box after the season")
        s.no_errors(errors, f"seasons/{tag}")
        ctx.close()


def test_tasks(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    page.click("#tab-weather")
    page.click("#wx-tasks .task >> nth=0")
    deco = page.evaluate("getComputedStyle(document.querySelector('#wx-tasks .task.done > span')).textDecorationLine")
    s.check("line-through" in deco, "tasks: a checked task is struck through")
    s.check(page.evaluate("document.getElementById('task-count').textContent") == "1 of 3 done", "tasks: count")
    page.reload()
    page.wait_for_function("() => document.querySelector('#wx-tasks input')")
    s.check(page.evaluate("document.querySelector('#wx-tasks input').checked"), "tasks: checked state persists")
    s.no_errors(errors, "tasks")
    ctx.close()


def test_reminders(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    page.evaluate("() => { FAVS.add('spinach'); FAVS.add('peony'); saveFavs(); }")
    with page.expect_download() as dl:
        page.click("#ics-btn")
    download = dl.value
    s.check(download.suggested_filename == "wausau-grower-my-plants.ics", "reminders: download named")
    raw = Path(download.path()).read_bytes()
    text = raw.decode("utf-8")
    uids = re.findall(r"UID:([^\r\n]+)", text)
    s.check(len(uids) == len(set(uids)), f"reminders: every event has its own UID ({uids})")
    starts = dict(zip(uids, re.findall(r"DTSTART;VALUE=DATE:(\d{8})", text)))
    s.check(starts.get("wg-spinach-0-2027@wausaupilotandreview.com") == "20270415"
            and starts.get("wg-spinach-2-2027@wausaupilotandreview.com") == "20270801", "reminders: both spinach sowings kept")
    s.check(starts.get("wg-peony-0-closes-2026@wausaupilotandreview.com") == "20261012", "reminders: nudge before an open window closes")
    s.check(starts.get("wg-peony-0-2027@wausaupilotandreview.com") == "20270915", "reminders: open window's next opening")
    s.check(starts.get("wg-last-frost-2027@wausaupilotandreview.com") == "20270515"
            and starts.get("wg-first-frost-2026@wausaupilotandreview.com") == "20261001", "reminders: frost dates")
    lines = text.split("\r\n")
    s.check(all(len(l.encode("utf-8")) <= 75 for l in lines) and "\n" not in text.replace("\r\n", ""), "reminders: RFC 5545 folding + CRLF")
    s.no_errors(errors, "reminders")
    ctx.close()


def test_community(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    page.evaluate("() => { CONFIG.prototype = true; applyPrototype(); renderPosts(); }")   # the demo is prototype-only
    page.click("#tab-community")
    like = page.locator('.likebtn[data-like="p1"]')
    before = int(like.locator(".likes").text_content())
    like.click()
    s.check(like.get_attribute("aria-pressed") == "true" and int(like.locator(".likes").text_content()) == before + 1, "community: like toggles on")
    like.click()
    s.check(int(like.locator(".likes").text_content()) == before, "community: like toggles off")
    page.locator('.cform[data-post="p1"] input').fill("Lovely!")
    page.locator('.cform[data-post="p1"] button').click()
    page.click("#share-btn")
    form = page.locator("#share-form")
    form.get_by_label("Your name").fill("Pat M.")
    form.get_by_label("Neighborhood").fill("Weston")
    form.get_by_label("Caption").fill("First dahlias of the year.")
    form.locator("button[type=submit]").click()
    s.check(page.locator(".post").count() == 7 and page.evaluate("document.querySelector('.post .who').textContent") == "Pat M.", "community: shared post appears")
    s.check("Lovely!" in page.locator('.post[data-post="p1"] .comments').text_content(), "community: comments survive a re-render")
    page.click("#share-btn")
    page.evaluate("() => { document.getElementById('sh-hp').value = 'spam'; }")
    form.get_by_label("Your name").fill("Bot")
    form.get_by_label("Neighborhood").fill("x")
    form.get_by_label("Caption").fill("buy now")
    form.locator("button[type=submit]").click()
    s.check(page.locator(".post").count() == 7, "community: honeypot drops bot submissions")
    s.no_errors(errors, "community")
    ctx.close()


def test_ask(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    page.click("#tab-ask")
    s.check(page.evaluate("CONFIG.askEmail") == "aamgncwi@gmail.com" and page.locator("#ask-form textarea").count() == 1
            and "Prototype" not in page.locator("#ask-fine").text_content(), "ask: launch mode routes questions to the Master Gardeners' inbox")
    hand = page.evaluate("""() => ({ btn: document.querySelector('#ask-form button[type=submit]').textContent, req: document.getElementById('ask-email').required,
      label: document.querySelector('label[for=ask-email]').textContent, how: document.getElementById('ask-how').hidden ? '' : document.getElementById('ask-how').textContent })""")
    s.check(hand["btn"] == "Email my question" and not hand["req"] and "optional" in hand["label"]
            and "opens your email app" in hand["how"] and "aamgncwi@gmail.com" in hand["how"],
            f"ask: before the tap, the form says it opens the reader's email app, and the reply address is optional ({hand})")
    page.evaluate("() => { CONFIG.prototype = true; CONFIG.askEmail = null; renderAsk(); }")
    s.check(page.evaluate("[document.querySelector('#ask-form button[type=submit]').textContent, document.getElementById('ask-email').required, document.getElementById('ask-how').hidden]")
            == ["Send my question", True, True], "ask: with a server (or in the prototype) the form sends, and needs an email for the reply")
    page.fill("#ask-q", "Why are my tomato leaves curling?")
    page.fill("#ask-name", "Pat M.")
    page.fill("#ask-email", "pat@example.org")
    page.click("#ask-form button[type=submit]")
    s.check(page.locator("#ask-form .form-msg.ok").count() == 1, "ask: prototype submission confirms")
    s.check(page.evaluate("document.activeElement.matches('#ask-form .form-msg.ok')"), "ask: focus moves to the confirmation, not the page body")
    page.click("#ask-again")
    s.check(page.evaluate("document.activeElement.id") == "ask-q", "ask: 'Ask another question' restores the form")
    s.check(page.evaluate("[document.getElementById('ask-name').value, document.getElementById('ask-q').value]") == ["Pat M.", ""],
            "ask: a new question keeps the reader's name and email")

    posted = []
    cors = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Content-Type", "Access-Control-Allow-Methods": "POST"}

    def endpoint(route):
        if route.request.method == "POST":
            posted.append(route.request.post_data_json)
        route.fulfill(status=200, headers=cors, content_type="application/json", body="{}")
    page.route("https://example.test/ask", endpoint)
    page.evaluate("() => { CONFIG.askEndpoint = 'https://example.test/ask'; renderAsk(); }")
    page.fill("#ask-q", "When do I plant garlic?")
    page.fill("#ask-name", "Pat M.")
    page.fill("#ask-email", "pat@example.org")
    page.click("#ask-form button[type=submit]")
    page.wait_for_function("() => document.querySelector('#ask-form .form-msg.ok')")
    body = posted[0] if posted else {}
    s.check(body.get("question") == "When do I plant garlic?" and body.get("source") == "wausau-grower" and "submittedAt" in body, f"ask: endpoint receives the question with metadata ({list(body)})")
    page.click("#ask-again")
    page.evaluate("() => { document.getElementById('ask-hp').value = 'spam'; }")
    page.fill("#ask-q", "spam")
    page.fill("#ask-name", "Bot")
    page.fill("#ask-email", "bot@example.org")
    page.click("#ask-form button[type=submit]")
    s.check(len(posted) == 1, "ask: honeypot never reaches the endpoint")

    page.click("#ask-again")
    page.evaluate("""() => {
      CONFIG.askEndpoint = null; CONFIG.askEmail = 'help@example.org'; renderAsk();
      window.__mailto = null;
      const orig = HTMLAnchorElement.prototype.click;
      HTMLAnchorElement.prototype.click = function () { if (this.href.startsWith('mailto:')) { window.__mailto = this.href; return; } return orig.call(this); };
    }""")
    page.fill("#ask-q", "Hostas and deer?")
    page.fill("#ask-name", "Pat M.")
    page.fill("#ask-email", "")
    page.click("#ask-form button[type=submit]")
    mailto = page.evaluate("window.__mailto") or ""
    s.check(mailto.startswith("mailto:help@example.org?subject=") and "Hostas%20and%20deer" in mailto and "Reply%20to" not in mailto,
            "ask: email mode opens a pre-filled message, with no reply line when the email is left blank")
    s.check(page.locator("#ask-copy").count() == 1, "ask: email mode offers a copy fallback")
    s.check(page.locator("#ask-again").text_content() == "Back to the form", "ask: after the hand-off, the button goes back rather than starting over")
    page.click("#ask-again")
    s.check(page.evaluate("document.getElementById('ask-q').value") == "Hostas and deer?", "ask: going back keeps the question, since nothing was sent")

    page.evaluate("() => { CONFIG.askEmail = null; CONFIG.prototype = false; renderAsk(); }")
    s.check("Questions open soon" in page.locator("#ask-form").text_content(), "ask: launch mode with nowhere to send hides the form")
    s.no_errors(errors, "ask")
    ctx.close()


def test_launch_mode(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    page.evaluate("() => { CONFIG.prototype = false; applyPrototype(); renderPosts(); }")
    q = page.evaluate
    s.check(q("document.getElementById('kicker-proto').hidden") and q("document.getElementById('demo-note').hidden"), "launch: prototype labels hidden")
    s.check(q("document.getElementById('share-btn').hidden"), "launch: share button hidden with no submitEndpoint")
    s.check(q("document.querySelectorAll('.post').length") == 0, "launch: demo posts never shown as real")
    s.check(q("document.getElementById('tab-community').hidden"), "launch: Community tab hidden while readers can't send photos")
    q("() => { location.hash = '#community'; }")
    page.wait_for_timeout(100)
    s.check(q("currentPanel") != "community", "launch: a #community link doesn't open the hidden tab")
    q("""() => { CONFIG.submitEndpoint = 'https://example.test/share'; applyPrototype();
      POSTS.push({ id: 'r1', who: 'Pat M.', where: 'Weston', when: 'Jun 2', plant: 'peony', hue1: '#e87ba4', hue2: '#8f3060', cap: 'First peony.', likes: 3, comments: [] });
      renderPosts(); }""")
    s.check(not q("document.getElementById('tab-community').hidden") and not q("document.getElementById('share-btn').hidden"),
            "launch: Community returns once photos can be sent")
    s.check(q("document.querySelectorAll('.post').length") == 1 and q("document.querySelectorAll('.post .likebtn, .post .cform').length") == 0,
            "launch: real posts show without likes or comments (no backend)")
    s.check(q("document.getElementById('foot-about').textContent") == "The Wausau Grower is a reader tool from Wausau Pilot & Review.", "launch: footer copy")
    s.no_errors(errors, "launch")
    ctx.close()


def test_storage_tamper(s, browser, base):
    bad = {"wg:favs": "5", "wg:likes": '{"a":1}', "wg:note:tomato": "[1,2]", "wg:tasks:2026-9": '"oops"',
           "wg:visit": '"not-a-date"', "wg:nws-url": '{"url":"javascript:alert(1)","at":1}',
           "wg:nws-last": '{"periods":"x"}', "wg:hint-star": "{{{"}
    ctx, page, errors, calls = open_page(browser, base, storage=bad)
    s.check(page.evaluate("document.querySelectorAll('.pcard').length === PLANTS.length"), "tamper: page renders with corrupted storage")
    s.check(page.evaluate("document.querySelectorAll('.wx-card').length") == 7 and calls["points"] >= 1, "tamper: bad cached forecast URL is ignored")
    page.evaluate("() => openModal('tomato', false)")
    s.check(page.evaluate("document.getElementById('plant-note').value") == "", "tamper: non-string note ignored")
    s.no_errors(errors, "tamper")
    ctx.close()


def test_embedded(s, browser, base):
    ctx = browser.new_context(color_scheme="dark", timezone_id=TZ, viewport={"width": 1100, "height": 900})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    page.on("console", lambda m: errors.append(f"console.error: {m.text}") if m.type == "error" else None)
    page.clock.set_fixed_time(FIXED)
    stub_network(page, FIXED)
    page.set_content(f"""<!doctype html><html><body style="margin:0;background:#fff;font-family:sans-serif">
      <h1>Ask a Master Gardener</h1><p style="height:400px">Article text.</p>
      <iframe id="wausau-grower" src="{base}/index.html" style="width:100%;height:900px;border:0"
              allow="clipboard-write; web-share"></iframe><p>After the embed.</p>
      <script>
        window.__msgs = [];
        addEventListener('message', e => {{
          if (!e.data || e.data.id !== 'wausau-grower') return;
          __msgs.push(e.data);
          if (e.data.type === 'wpr-embed-height') document.getElementById('wausau-grower').style.height = e.data.height + 'px';
        }});
      </script></body></html>""")
    page.wait_for_function("() => __msgs.some(m => m.type === 'wpr-embed-height')")
    frame = next(f for f in page.frames if f.url.startswith(base))
    frame.wait_for_function("() => document.querySelectorAll('.pcard').length === PLANTS.length")
    s.check(frame.evaluate("document.documentElement.classList.contains('force-light')"), "embed: forced light inside a light host")
    s.check(frame.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(247, 247, 247)", "embed: light palette despite a dark OS")
    s.check(frame.evaluate("getComputedStyle(document.getElementById('bookmark-btn')).display") == "none", "embed: bookmark button hidden")
    s.check(frame.evaluate("['.brandbar', '.rule-double', '.dateline', '.kicker'].every(sel => getComputedStyle(document.querySelector(sel)).display === 'none')")
            and frame.evaluate("getComputedStyle(document.querySelector('.masthead h1')).display") != "none",
            "embed: the article's own masthead isn't repeated (tool title stays)")
    short = frame.evaluate("document.querySelectorAll('#cal-grid .cal-row, #cal-grid .cal-trow').length")
    s.check(0 < short < frame.evaluate("PLANTS.length") and frame.locator('#cal-filters .fbtn[data-cat="short"].on').count() == 1,
            f"embed: the calendar opens on a short list ({short} plants)")
    s.check(frame.evaluate("document.querySelector('.cal-wrap').classList.contains('is-list')") == (short <= 4)
            and frame.evaluate("document.querySelector('#cal-filters .fbtn[data-view=list]').classList.contains('on')") == (short <= 4),
            f"embed: four or fewer plants show as a list, more as the chart ({short})")
    s.check(frame.evaluate("getComputedStyle(document.querySelector('.deck')).display") == "none"
            and frame.evaluate("getComputedStyle(document.getElementById('season-pulse')).display") != "none",
            "embed: no deck under the article's headline; the season line leads")
    s.check(frame.evaluate("getComputedStyle(document.getElementById('print-btn')).display") == "none"
            and frame.evaluate("document.getElementById('ics-btn').hidden"),
            "embed: no Print, and Reminders waits until something is starred")
    s.check(frame.evaluate("getComputedStyle(document.querySelector('.foot-actions [data-act=share]')).display") != "none"
            and frame.evaluate("getComputedStyle(document.querySelector('.foot-actions [data-act=bookmark]')).display") == "none",
            "embed: Share sits in the footer; Bookmark stays hidden")
    frame.click("[data-showall]")
    s.check(frame.evaluate("document.querySelectorAll('#cal-grid .cal-group:not(.pin) .cal-row').length === PLANTS.length")
            and frame.locator('#cal-filters .fbtn[data-cat="all"].on').count() == 1, "embed: Show all brings back every plant")
    frame.click("#tab-guides")
    page.wait_for_function("() => parseInt(document.getElementById('wausau-grower').style.height) > 2000")
    star = frame.locator('.star[data-fav="lilac"]')
    star.click()
    s.check(not frame.evaluate("document.getElementById('ics-btn').hidden"), "embed: Reminders appears once a plant is starred")
    star_top = frame.evaluate("document.querySelector('.star[data-fav=lilac]').getBoundingClientRect().top + scrollY")
    toast_top = frame.evaluate("document.getElementById('toast').getBoundingClientRect().top + scrollY")
    s.check(0 < toast_top - star_top < 160, f"embed: toast appears beside the control (star {star_top:.0f}, toast {toast_top:.0f})")
    card = frame.locator('.cardbtn[data-open="lilac"]')
    card.click()
    geo = frame.evaluate("""() => { const m = document.getElementById('modal').getBoundingClientRect();
      const c = document.querySelector('.pcard[data-open=lilac]').getBoundingClientRect();
      return { modalTop: m.top + scrollY, modalBottom: m.bottom + scrollY, cardTop: c.top + scrollY,
               nested: document.getElementById('modal-back').scrollHeight > document.getElementById('modal-back').clientHeight + 2 }; }""")
    s.check(abs(geo["modalTop"] - geo["cardTop"]) < 300, f"embed: dialog opens beside the clicked card ({geo})")
    s.check(frame.evaluate("getComputedStyle(document.querySelector('#modal .tip-close')).display") != "none",
            "embed: a second close sits after the tip, since nothing can pin the top one")
    s.check(not geo["nested"], "embed: no nested scrollbar inside the dialog overlay")
    page.wait_for_function(f"() => __msgs.filter(m => m.type === 'wpr-embed-height').pop().height >= {int(geo['modalBottom'])}")
    s.check(True, "embed: iframe grows to fit the dialog")
    frame.click("[data-ask]")
    page.wait_for_function("() => __msgs.some(m => m.type === 'wpr-embed-scroll')")
    s.check(True, "embed: asks the host to scroll when a link switches tabs")
    s.check(page.evaluate("__msgs.some(m => m.type === 'wpr-embed-event' && m.name === 'plant_open')"), "embed: analytics events reach the host")
    s.no_errors(errors, "embed")
    ctx.close()
    ctx = browser.new_context(color_scheme="dark", timezone_id=TZ)
    page = ctx.new_page()
    stub_network(page, FIXED)
    page.set_content(f'<iframe src="{base}/index.html?theme=auto" style="width:900px;height:600px"></iframe>')
    page.wait_for_timeout(300)
    frame = next(f for f in page.frames if f.url.startswith(base))
    frame.wait_for_function("() => document.body")
    s.check(not frame.evaluate("document.documentElement.classList.contains('force-light')"), "embed: ?theme=auto follows the reader's theme")
    ctx.close()


def test_mobile(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base, viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    s.check(q("document.documentElement.scrollWidth <= innerWidth"), "mobile: no sideways page scroll")
    s.check(q("document.querySelector('.tabs').scrollHeight <= document.querySelector('.tabs').clientHeight"), "mobile: tab strip has no vertical overflow")
    s.check(q("document.querySelector('.tabs').scrollWidth <= document.querySelector('.tabs').clientWidth + 1"), "mobile: all five tabs fit without sideways scrolling")
    # heights depend on the face that loads (CI renders without Oswald), so check structure plus a loose budget
    mast = q("""[Math.round(document.querySelector('.masthead').getBoundingClientRect().height),
      getComputedStyle(document.querySelector('.zone-chip .zl')).display, getComputedStyle(document.querySelector('.zone-chip')).paddingTop]""")
    s.check(mast[0] <= 580 and mast[1] == "none" and mast[2] == "0px", f"mobile: the zone boxes collapse to one quiet line and the masthead leaves room for the tool ({mast})")
    s.check(q("document.querySelector('#cal-filters .fbtn[data-cat=short]').classList.contains('on')")
            and q("getComputedStyle(document.querySelector('#cal-filters .fbtn[data-cat=now]')).display") == "none",
            "mobile: a standalone phone opens the calendar on Now & next, as embeds do")
    page.click('#cal-filters .fbtn[data-cat="all"]')
    first = q("""() => { const c = document.querySelector('#cal-filters .chips'), t = document.querySelector('#cal-filters .cal-tools');
      const vis = sel => getComputedStyle(document.querySelector(sel)).display !== 'none';
      return { chipRows: Math.round(c.getBoundingClientRect().height), scrolls: c.scrollWidth > c.clientWidth,
               toolsTop: Math.round(t.getBoundingClientRect().top - c.getBoundingClientRect().bottom), toolsH: Math.round(t.getBoundingClientRect().height),
               mast: vis('.mast-actions'), foot: vis('.foot-actions'), longIntro: vis('#panel-calendar .sub .t-long'), shortIntro: vis('#panel-calendar .sub .t-short') }; }""")
    s.check(first["chipRows"] <= 56 and first["scrolls"] and first["toolsH"] == 0,
            f"mobile: the category chips take the full row and scroll sideways; the chart tools move into the calendar card ({first})")
    s.check(not first["mast"] and first["foot"], f"mobile: Bookmark and Share move from the masthead to the footer ({first})")
    s.check(not first["longIntro"] and first["shortIntro"], "mobile: the calendar's intro is one line")
    top = q("""() => { const vis = sel => getComputedStyle(document.querySelector(sel)).display !== 'none', lg = document.querySelector('.legend');
      return { deck: vis('.deck'), legendH: Math.round(lg.getBoundingClientRect().height), legendScrolls: lg.scrollWidth > lg.clientWidth,
               firstBar: Math.round(document.querySelector('#cal-grid .cal-row').getBoundingClientRect().top + scrollY) }; }""")
    s.check(not top["deck"] and top["legendH"] <= 34 and top["legendScrolls"] and top["firstBar"] <= 780,
            f"mobile: no deck or star tip on a phone, a one-line color key, and the first chart row near the top ({top})")
    geo = q("""() => { const w = document.querySelector('.cal-scroll'), n = document.querySelector('.cal-name').getBoundingClientRect(),
      r = w.getBoundingClientRect(), l = document.querySelector('.legend').getBoundingClientRect();
      return { scrolled: w.scrollLeft, nameLeft: n.left, scrollerLeft: r.left, legendLeft: l.left, legendRight: l.right }; }""")
    s.check(geo["scrolled"] > 0, "mobile: calendar scrolls to today")
    s.check(abs(geo["nameLeft"] - geo["scrollerLeft"]) <= 1, f"mobile: plant names pinned to the scroller's edge ({geo})")
    s.check(geo["legendLeft"] >= 0 and geo["legendRight"] <= 375, f"mobile: legend stays on screen ({geo})")
    page.goto(page.url.split("#")[0] + "#ask")
    page.wait_for_function("() => currentPanel === 'ask'")
    tab = q("() => { const t = document.getElementById('tab-ask').getBoundingClientRect(), b = document.querySelector('.tabs').getBoundingClientRect(); return t.left >= b.left - 1 && t.right <= b.right + 1; }")
    s.check(tab, "mobile: the active tab is scrolled into view")
    read = q("""() => { showPanel('calendar', false); const fs = sel => parseFloat(getComputedStyle(document.querySelector(sel)).fontSize);
      return { sub: fs('#panel-calendar .sub'), search: fs('#guide-search'), ask: fs('#ask-q'), name: fs('#ask-name'),
               pill: Math.round(document.querySelector('#cal-filters .fbtn[data-cat="all"]').getBoundingClientRect().height),
               row: Math.round(document.querySelector('.cal-row').getBoundingClientRect().height) }; }""")
    s.check(read["sub"] >= 16 and min(read["search"], read["ask"], read["name"]) >= 16,
            f"mobile: 16px reading text and form fields, so iOS doesn't zoom ({read})")
    s.check(read["pill"] >= 44 and read["row"] >= 44, f"mobile: buttons and calendar rows are at least 44px tall ({read})")
    audit13 = q("""() => {
      const out = new Set();
      const scan = root => { for (const el of root.querySelectorAll('*')) {
        if (!el.offsetParent && getComputedStyle(el).position !== 'fixed') continue;
        if (el.closest('.dateline, .fb-tag, .sr-only, .hp, .print-note')) continue;
        const own = [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
        if (own && parseFloat(getComputedStyle(el).fontSize) < 13) out.add(`${el.className || el.tagName} "${el.textContent.trim().slice(0, 24)}" ${getComputedStyle(el).fontSize}`);
      } };
      for (const id of ['calendar', 'guides', 'weather', 'ask']) { showPanel(id, false); scan(document.body); }
      openModal('tomato', false); scan(document.getElementById('modal'));
      const save = document.getElementById('modal-star').getBoundingClientRect(), close = document.getElementById('modal-close').getBoundingClientRect();
      closeModalUI();
      return { small: [...out], targets: [Math.round(save.height), Math.round(close.width), Math.round(close.height)] };
    }""")
    s.check(not audit13["small"], f"mobile: no text under 13px outside WPR's flag ({audit13['small'][:5]})")
    s.check(min(audit13["targets"]) >= 44, f"mobile: guide buttons are at least 44px ({audit13['targets']})")
    s.no_errors(errors, "mobile")
    ctx.close()


def test_print(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base, path="/index.html?demo")
    page.emulate_media(media="print")
    q = page.evaluate
    s.check(q("getComputedStyle(document.querySelector('.tabs')).display") == "none" and q("getComputedStyle(document.getElementById('panel-calendar')).display") == "block", "print: calendar only")
    s.check(q("getComputedStyle(document.querySelector('.demo-ribbon')).display") == "none", "print: preview ribbon hidden")
    count = lambda: len(re.findall(rb"/Type\s*/Page[^s]", page.pdf(format="Letter", landscape=True, print_background=True)))
    pages = count()
    s.check(pages == 2, f"print: the full calendar prints on two pages, vegetables and herbs, then flowers ({pages} pages)")
    for cat in ("veg", "herb", "flower"):
        page.emulate_media(media="screen")
        page.click(f'#cal-filters .fbtn[data-cat="{cat}"]')
        page.emulate_media(media="print")
        pages = count()
        s.check(pages == 1, f"print: the {cat} calendar fits one page ({pages} pages)")
    page.emulate_media(media="print", color_scheme="dark")
    ink = q("[getComputedStyle(document.documentElement).getPropertyValue('--ink-1').trim(), getComputedStyle(document.querySelector('.cal-wrap')).backgroundColor]")
    s.check(ink[0] == "#111111" and ink[1] in ("rgb(255, 255, 255)", "rgba(0, 0, 0, 0)"), f"print: a dark-mode reader still prints the light calendar ({ink})")
    page.emulate_media(media="screen", color_scheme="dark")
    s.check(q("getComputedStyle(document.querySelector('.brand .seal')).borderRadius") == "50%", "dark mode: the seal is clipped to its circle, no white tile")
    s.no_errors(errors, "print")
    ctx.close()


def test_polish_v17(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    s.check(q("document.querySelector('#guide-filters .fbtn[data-cat=now]').textContent") == "Open now (2)" and q("document.querySelectorAll('#guide-filters .fbtn[data-cat=now] svg').length") == 1,
            "open now: count on Sep 24 (peony, solomons-seal), with a drawn sprout")
    page.click('#cal-filters .fbtn[data-cat="now"]')
    s.check(q("[...document.querySelectorAll('.cal-name')].map(e => e.dataset.open).sort().join(',')") == "peony,solomons-seal", "open now: calendar filter")
    page.click("#tab-guides")
    page.click('#guide-filters .fbtn[data-cat="now"]')
    s.check(page.locator(".pcard:not([hidden])").count() == 2, "open now: guides filter")
    page.click('#guide-filters .fbtn[data-cat="all"]')
    page.fill("#guide-search", "zzz")
    s.check("zzz" in page.locator("#guide-cards .empty").text_content(), "search: empty state echoes the query")
    page.click("#clear-search")
    s.check(page.locator(".pcard:not([hidden])").count() == q("PLANTS.length") and q("document.activeElement.id") == "guide-search", "search: clear link resets and refocuses")
    page.click('.cardbtn[data-open="kale"]')
    page.click("#modal-star")
    page.click("#modal .notes summary")
    page.fill("#plant-note", "Winterbor by the fence")
    q("() => { window.__shared = null; Object.defineProperty(navigator, 'share', { configurable: true, value: d => { window.__shared = d; return Promise.resolve(); } }); }")
    page.click("#modal-share")
    shared = q("window.__shared") or {}
    s.check(shared.get("url", "") == base + "/plant/kale.html" and "Kale" in shared.get("title", ""), f"share: a single guide shares its own preview page ({shared.get('url')})")
    page.click("#modal-close")
    page.wait_for_function("() => !isModalOpen()")
    s.check(q("document.activeElement.dataset.open") == "kale", "modal: focus returns to the card even after starring re-rendered the grid")
    s.check("Your notes" in page.locator('.pcard[data-open="kale"] .meta').text_content(), "guides: cards flag plants with notes")
    page.goto(base + "/index.html?x=2#plant/not-a-plant")
    page.wait_for_function("() => currentPanel === 'guides'")
    s.check(not q("isModalOpen()") and q("getComputedStyle(document.getElementById('toast')).display") == "block", "deep link: unknown plant lands on the guides with a note")
    s.no_errors(errors, "polish v1.7")
    ctx.close()


# The sources page's cross-check table is built from PLANTS; these checks keep the two from drifting apart.
WINDOWS_JS = """() => {
  const M = ['', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const rng = b => b.s[0] === b.e[0] ? `${M[b.s[0]]} ${b.s[1]}–${b.e[1]}` : `${M[b.s[0]]} ${b.s[1]}–${M[b.e[0]]} ${b.e[1]}`;
  const of = (p, t) => p.bars.filter(b => b.t === t).map(rng).join(', ');
  return Object.fromEntries(PLANTS.map(p => [p.id, {
    plant: [['i', 'Indoors'], ['t', 'Plant'], ['s', 'Sow']].filter(([t]) => of(p, t)).map(([t, l]) => `${l} ${of(p, t)}`).join(' · '),
    crop: `${p.hLabel || (p.cat === 'flower' ? 'Bloom' : 'Harvest')} ${of(p, 'h')}`, src: p.src }]));
}"""
ROWS_JS = """() => Object.fromEntries([...document.querySelectorAll('tr[data-plant]')].map(r => [r.dataset.plant, {
  id: r.id, src: r.dataset.src, plant: r.querySelector('.w-plant').textContent.trim(),
  crop: r.querySelector('.w-crop').textContent.trim(), status: r.querySelector('.status').textContent.trim(),
  listed: (r.dataset.src || '').split(' ').every(k => document.getElementById('src-' + k)) }]))"""


def test_sources_page(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    want = page.evaluate(WINDOWS_JS)
    q = page.evaluate
    s.check(q("document.getElementById('plant-count').textContent") == str(q("PLANTS.length")), "guides: the intro's plant count matches the data")
    credit = "Plant list expanded with suggestions from the North Central Wisconsin Master Gardeners Association."
    s.check(credit in q("document.querySelector('#panel-guides .credit-line').textContent") and credit in q("document.querySelector('footer').textContent"),
            "credit: the guides and footer credit the Master Gardeners for the plant suggestions")
    page.evaluate("location.hash = '#plant/hosta'")
    page.wait_for_function("() => isModalOpen()")
    link = page.locator(".srcline a")
    s.check(link.get_attribute("href") == "sources.html#check-hosta"
            and "University of Minnesota Extension" in page.locator(".srcline").text_content(),
            "sources: a guide names its sources and links to its own cross-check row")
    thin = [pid for pid, w in want.items() if len((w["src"] or "").split()) < 2]
    s.check(not thin, f"sources: every plant cites at least two institutions ({thin})")
    page.goto(base + "/sources.html")
    rows = page.evaluate(ROWS_JS)
    s.check(sorted(rows) == sorted(want), f"sources: one cross-check row per plant ({len(rows)} rows)")
    drift = [f"{pid}: page '{rows[pid]['plant']} / {rows[pid]['crop']}', tool '{w['plant']} / {w['crop']}'"
             for pid, w in want.items() if pid in rows and (rows[pid]["plant"], rows[pid]["crop"]) != (w["plant"], w["crop"])]
    s.check(not drift, "sources: the cross-check table matches the tool's dates" + ("; " + "; ".join(drift[:3]) if drift else ""))
    srcs = [pid for pid, w in want.items() if pid in rows and rows[pid]["src"] != w["src"]]
    s.check(not srcs, f"sources: each row names the same institutions as the plant's src ({srcs})")
    s.check(all(r["id"] == "check-" + pid and r["listed"] for pid, r in rows.items()),
            "sources: rows are linkable and every institution is in the source list")
    open_items = [pid for pid, r in rows.items() if not r["status"].startswith(("Confirmed", "Changed"))]
    s.check(not open_items, f"sources: every window is confirmed ({open_items})")
    s.check("Not yet reviewed" not in page.locator("main").text_content(), "sources: no pending-review notice")
    fails = audit(page, "main")
    ctx.close()
    ctx, page, _, _ = open_page(browser, base, scheme="dark")
    page.goto(base + "/sources.html#check-spinach")
    fails += audit(page, "main")
    s.check(not fails, "sources: WCAG AA contrast, light and dark" + (f" — {fmt_fails(fails)}" if fails else ""))
    s.no_errors(errors, "sources")
    ctx.close()


# The safety rule (sources.html#safety; changed October 22, 2026): a flower, herb, or native that NC State Extension
# rates High or the University of California's toxic-plant list rates Class 1 carries a red Poisonous warning at the
# top of its guide and on its card. Plants people misuse as drugs stay out (datura and its relatives), and so do the
# classic garden poisons on those lists no one has reviewed yet; the check keeps them out of later batches until
# someone does, and keeps the warned plants warned.
EXCLUDED_GENERA = ["Datura", "Brugmansia", "Nicotiana", "Aconitum", "Digitalis", "Delphinium", "Consolida", "Convallaria",
                   "Colchicum", "Helleborus", "Ricinus", "Nerium", "Taxus", "Daphne", "Gloriosa", "Lantana", "Rhododendron",
                   "Vinca", "Ipomoea", "Abrus", "Atropa", "Hyoscyamus", "Cicuta", "Conium"]
# kept since October 22 with a Poisonous warning: rated High or Class 1, reviewed, and not misused as drugs
WARNED_GENERA = ["Podophyllum", "Sanguinaria", "Lupinus", "Actaea", "Cimicifuga"]
# NC State rates Japanese anemone High (its current page, Eriocapitella x hybrida); other anemones rate lower
WARNED_SPECIES = [r"(Anemone|Eriocapitella)\s*[×x]\s*hybrida"]


def test_safety(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    plants = q("PLANTS.map(p => ({ id: p.id, name: p.name, latin: p.latin, cat: p.cat, warn: p.warn || '', poison: p.poison || '' }))")
    banned = [p["id"] for p in plants if p["cat"] != "veg" and any(re.search(rf"\b{g}\b", p["latin"]) for g in EXCLUDED_GENERA)]
    s.check(not banned, f"safety: no flower, herb, or native from a genus left out (datura and the unreviewed garden poisons) ({banned})")
    rated = [p for p in plants if p["cat"] != "veg" and (any(re.search(rf"\b{g}\b", p["latin"]) for g in WARNED_GENERA)
                                                        or any(re.search(x, p["latin"]) for x in WARNED_SPECIES))]
    s.check(sorted(p["id"] for p in rated) == ["bloodroot", "bugbane", "japanese-anemone", "lupine", "mayapple"]
            and all(p["poison"] and not p["warn"] for p in rated),
            f"safety: the five plants rated High or Class 1 are kept, each with a Poisonous warning ({[(p['id'], bool(p['poison'])) for p in rated]})")
    unrated = [p["id"] for p in plants if p["poison"] and p not in rated]
    s.check(not unrated, f"safety: the Poisonous warning is kept for the plants the rule names ({unrated})")
    warned = [p for p in plants if p["warn"]]
    s.check(len(warned) >= 7, f"safety: guides for hazardous plants carry a Safety line ({len(warned)})")
    page.evaluate("location.hash = '#plant/daylily'")
    page.wait_for_function("() => isModalOpen()")
    box = page.locator("#modal .warnbox")
    s.check(box.count() == 1 and "cats" in box.text_content() and box.locator("a").get_attribute("href") == "sources.html#safety",
            "safety: the daylily guide warns cat owners and links to the safety section")
    q("() => { closeModalUI(); openModal('zinnia'); }")
    s.check(page.locator("#modal .warnbox").count() == 0, "safety: guides without a hazard show no Safety line")
    q("() => { closeModalUI(); openModal('mayapple'); }")
    pz = q("""() => { const b = document.querySelector('#modal .warnbox.poison'), lat = document.querySelector('#modal .latin'), mini = document.querySelector('#modal .mini-cal');
      return b && [b.querySelector('.pz-h').textContent, [...b.querySelectorAll('.pz dt')].map(d => d.textContent).join('|'), b.textContent.includes('wear gloves'),
        b.querySelector('a').getAttribute('href'), lat.compareDocumentPosition(b) === 4 && b.compareDocumentPosition(mini) === 4, getComputedStyle(b).borderTopColor,
        !!b.querySelector('details.pz-sym:not([open]) summary')]; }""")
    color = lambda v: q(f"(() => {{ const i = document.createElement('i'); i.style.color = getComputedStyle(document.documentElement).getPropertyValue('{v}'); document.body.appendChild(i); const c = getComputedStyle(i).color; i.remove(); return c; }})()")
    s.check(pz and pz[:5] == ["Poisonous", "Parts|If eaten|On skin|Keep away", True, "sources.html#safety", True]
            and pz[5] == color("--poison") and pz[5] != color("--status-warn") and pz[6],
            f"safety: a poisonous plant's guide opens with a short Poisonous block in its own color (not the frost red), symptoms folded away ({pz})")
    flags = q("[...document.querySelectorAll('.pcard .poison-flag')].map(f => f.closest('.pcard').dataset.open).sort()")
    s.check(flags == ["bloodroot", "bugbane", "japanese-anemone", "lupine", "mayapple"], f"safety: their cards say Poisonous too ({flags})")
    # v1.76: a Safety line sits in the same top place, and its card says what it's about, in amber
    q("() => { closeModalUI(); openModal('daylily'); }")
    top = q("""() => { const b = document.querySelector('#modal .warnbox:not(.poison)'), lat = document.querySelector('#modal .latin'), mini = document.querySelector('#modal .mini-cal');
      return !!b && lat.compareDocumentPosition(b) === 4 && b.compareDocumentPosition(mini) === 4; }""")
    tags = q("Object.fromEntries([...document.querySelectorAll('.pcard .warn-flag')].map(f => [f.closest('.pcard').dataset.open, f.textContent]))")
    s.check(top and tags == {"tomato": "Leaves are toxic", "beans": "Cook dry beans", "potato": "Green parts toxic", "parsnip": "Sap burns skin",
                             "daylily": "Toxic to cats", "st-johns-wort": "Sap irritates skin", "wild-ginger": "Don’t eat",
                             "onion": "Toxic to pets", "garlic": "Toxic to pets", "chives": "Toxic to pets"},
            f"safety: a Safety line sits at the top of its guide too, and its card names the hazard ({top}, {tags})")
    label = q("document.querySelector('.pcard[data-open=daylily] .cardbtn').getAttribute('aria-label')")
    s.check(label == "Daylily, toxic to cats — open growing guide", f"safety: screen readers hear the card's mark with its name ({label})")
    page.goto(base + "/sources.html#safety")
    rows = q("[...document.querySelectorAll('table.safety tbody tr:not(.grp) th')].map(th => th.textContent.trim().toLowerCase())")
    missing = [p["id"] for p in warned + rated if not any(r.startswith(p["name"].lower()) for r in rows)]
    s.check(not missing, f"safety: every Safety line has a row in the sources page's safety table ({missing})")
    s.no_errors(errors, "safety")
    ctx.close()

def test_small_fixes(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    page.keyboard.press("Tab")
    s.check(q("document.activeElement.id") == "skip-link" and q("document.getElementById('skip-link').getBoundingClientRect().top") >= 0,
            "a11y: the first Tab lands on a skip link, and it shows on screen")
    page.keyboard.press("Enter")
    s.check(q("document.activeElement === document.querySelector('.panel.active h2')"), "a11y: the skip link moves focus to the open section")
    s.check(q("""[...document.querySelectorAll('#cal-filters .fbtn, #guide-filters .fbtn, #bookmark-btn')].every(b =>
      [...b.childNodes].every(n => n.nodeType !== 3 || !/[\\u2600-\\u27BF\\u{1F300}-\\u{1FAFF}]/u.test(n.textContent)))"""),
            "a11y: emoji and stars in buttons are hidden from screen readers")
    s.check(q("document.getElementById('cal-hint') === null"), "reminders: the star tip lives in the empty My garden view, not above the calendar")
    page.click(".zone-about summary")
    body = q("document.querySelector('.zone-about').open ? document.querySelector('.za-body').textContent : ''")
    s.check("May 21" in body and q("document.querySelector('.za-body a').getAttribute('href')") == "sources.html#climate",
            "zone: tapping 'What these mean' explains the dates and links to the sources")
    cols = q("() => ['veg', 'flower', 'herb'].map(c => getComputedStyle(document.querySelector('.pcard .cat.' + c)).color)")
    bars = q("""() => ['--t-indoor', '--t-plant', '--t-sow', '--t-harvest'].map(v => { const d = document.createElement('span');
      d.style.color = `var(${v})`; document.body.appendChild(d); const c = getComputedStyle(d).color; d.remove(); return c; })""")
    s.check(len(set(cols)) == 1 and cols[0] not in bars, f"guides: category labels don't reuse the calendar's colors ({cols[0]})")
    s.no_errors(errors, "small fixes")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    q("() => openModal('tomato', false)")
    q("() => { const b = document.getElementById('modal-back'); b.scrollTop = b.scrollHeight; }")
    page.wait_for_timeout(150)
    top = q("document.getElementById('modal-close').getBoundingClientRect().top")
    s.check(0 <= top <= 40, f"phone: the guide's close button stays on screen while scrolling ({top:.0f}px from the top)")
    page.click(".mclose[data-close-modal]")
    s.check(not q("isModalOpen()"), "phone: a close button waits at the end of the guide")
    s.no_errors(errors, "small fixes / phone")
    ctx.close()

def test_newspaper(s, browser, base):
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    # calendar: NOAA's frost-risk band behind every row, solid where frost is near-certain
    band = q("""() => { const b = document.querySelectorAll('#cal-grid .cal-row')[0].querySelectorAll('.frost-band');
      const sp = b[0].style, fa = b[1].style;
      return { n: document.querySelectorAll('#cal-grid .cal-group:not(.pin) .cal-row .frost-band').length, rows: PLANTS.length,
               spring: [parseFloat(sp.left), parseFloat(sp.width), parseFloat(sp.getPropertyValue('--solid'))],
               fall: [parseFloat(fa.left), parseFloat(fa.width)], want: [pct(4, 24), pct(5, 21), pct(9, 21)] }; }""")
    s.check(band["n"] == band["rows"] * 2, f"calendar: a frost-risk band in spring and fall on every row ({band['n']})")
    s.check(band["spring"][0] == 0 and abs(band["spring"][1] - band["want"][1]) < 0.01 and abs(band["spring"][2] - band["want"][0] / band["want"][1] * 100) < 0.1
            and abs(band["fall"][0] - band["want"][2]) < 0.01, f"calendar: the bands follow NOAA's 9-in-10 and 1-in-10 dates ({band})")
    s.check("Frost risk" in q("document.querySelector('.legend').textContent"), "calendar: the legend names the frost-risk band")
    page.locator("#cal-grid .cal-row .frost-band.fall").first.hover()
    s.check("Oct 18" in q("tip.textContent"), "calendar: hovering the band gives NOAA's odds")
    # weather: a dated front with a headline, lede, and frost box; drawn forecast icons
    page.click("#tab-weather")
    front = q("""() => ({ date: document.getElementById('front-date').textContent, h: document.querySelector('#panel-weather h2').textContent,
      head: !!document.querySelector('.front .wx-status h3'), box: document.querySelector('#wx-tiles h4').textContent,
      rows: document.querySelectorAll('#wx-tiles .wxr').length, svgs: document.querySelectorAll('.wx-card .wxi svg').length,
      text: [...document.querySelectorAll('.wx-card .wxi')].map(e => e.textContent).join('') })""")
    s.check(front["date"] == "Thursday, September 24, 2026" and front["h"] == "This Week in the Garden" and front["head"],
            f"weather: a dated 'This Week in the Garden' front ({front['date']})")
    s.check(front["box"] == "Frost outlook" and front["rows"] == 3, "weather: the front's Frost outlook box")
    s.check(front["svgs"] == 7 and front["text"] == "", "weather: forecast icons are drawn, not emoji")
    # NWS words count, and a dawn frost belongs to the night before it: "Friday: Patchy Frost then
    # Sunny" after a 37°F night means cover tonight (the Oct 4, 2026 forecast had this shape)
    def frost_case(periods):
        q(f"() => renderForecast({periods}, new Date().toISOString())")
        return q("""() => ({ head: document.querySelector('.wx-status h3').textContent.replace(/\\u00a0/g, ' '), body: document.querySelector('.wx-status p').textContent,
          box: document.getElementById('wx-tiles').textContent,
          cards: [...document.querySelectorAll('.wx-card')].map(c => [c.querySelector('.day').textContent, c.classList.contains('frosty'), c.classList.contains('cold-low')]),
          tags: [...document.querySelectorAll('.wx-card')].map(c => ((c.querySelector('.frost') || c.querySelector('.dawn') || {}).textContent || '').replace(/^ · /, '')),
          emoji: /❄/.test(document.getElementById('wx-forecast').textContent), flakes: document.querySelectorAll('.wx-card .frost svg').length })""")
    dawn = frost_case("""[{ name: 'Today', isDaytime: true, temp: 65, cond: 'Sunny', pop: null },
      { name: 'Tonight', isDaytime: false, temp: 37, cond: 'Mostly Clear', pop: null },
      { name: 'Friday', isDaytime: true, temp: 63, cond: 'Patchy Frost then Sunny', pop: null },
      { name: 'Friday Night', isDaytime: false, temp: 45, cond: 'Clear', pop: null }]""")
    s.check(dawn["head"] == "Frost possible tonight — cover and pick"
            and "patchy frost early Friday morning, after tonight’s low of 37°F" in dawn["body"] and "plants tonight" in dawn["body"]
            and "coldest low" not in dawn["body"], f"weather: a dawn frost is tied to the night before it ({dawn['body'][:110]})")
    s.check(dawn["cards"] == [["Today", True, True], ["Friday", False, False]],
            f"weather: the flag and the red low go on the card holding that night ({dawn['cards']})")
    s.check("NWS expects patchy frost early Friday morning" in dawn["box"], "weather: the Frost outlook box says when")
    s.check(not dawn["emoji"] and dawn["flakes"] == 1, "weather: the frost tag's snowflake is drawn, not an emoji")
    s.check(dawn["tags"] == ["frost by Friday dawn", "frost at dawn: cover the night before"],
            f"weather: the night card says which dawn; the day card says to cover the night before ({dawn['tags']})")
    s.check(q("document.querySelector('.wx-status h3').textContent.includes('\\u00a0—')"), "weather: the headline's dash stays with the word before it")
    lone = frost_case("""[{ name: 'Tonight', isDaytime: false, temp: 37, cond: 'Mostly Clear', pop: null },
      { name: 'Friday', isDaytime: true, temp: 63, cond: 'Patchy Frost then Sunny', pop: null },
      { name: 'Friday Night', isDaytime: false, temp: 45, cond: 'Clear', pop: null }]""")
    s.check(lone["cards"][:2] == [["Tonight", True, True], ["Friday", False, False]] and lone["tags"][0] == "frost by Friday dawn",
            f"weather: an evening fetch flags the lone Tonight card ({lone['cards']}, {lone['tags']})")
    later = frost_case("""[{ name: 'Today', isDaytime: true, temp: 60, cond: 'Sunny', pop: null },
      { name: 'Tonight', isDaytime: false, temp: 30, cond: 'Clear', pop: null },
      { name: 'Friday', isDaytime: true, temp: 58, cond: 'Sunny', pop: null },
      { name: 'Friday Night', isDaytime: false, temp: 38, cond: 'Patchy Frost', pop: null }]""")
    s.check(later["head"] == "Frost possible tonight — cover and pick" and "patchy frost Friday night, with a low of 38°F" in later["body"]
            and "coldest low in the forecast is 30°F tonight" in later["body"] and "plants tonight" in later["body"]
            and later["cards"] == [["Today", True, True], ["Friday", True, True]],
            f"weather: the headline names the first night to protect; both risky nights are flagged ({later['body'][:120]})")
    s.check(later["tags"] == ["frost risk", "frost risk"], f"weather: frost on a cold or frosty night keeps the plain tag ({later['tags']})")
    morning = frost_case("""[{ name: 'Today', isDaytime: true, temp: 55, cond: 'Areas of Frost then Sunny', pop: null },
      { name: 'Tonight', isDaytime: false, temp: 41, cond: 'Clear', pop: null }]""")
    s.check(morning["head"] == "Frost possible this morning — cover and pick" and "areas of frost this morning" in morning["body"]
            and morning["cards"] == [["Today", True, False]], f"weather: a frost this morning flags today ({morning['body'][:100]})")
    # Ask: published column answers replace the examples, with bylines
    q("""() => { COLUMN.push({ q: 'Can I still plant garlic?', a: 'Yes, through October.', asker: 'Pat, Weston',
      answeredBy: 'a Master Gardener volunteer', date: 'Oct 12, 2026', url: 'https://wausaupilotandreview.com/' }); renderAsk(); }""")
    col = q("() => [document.querySelector('.ask-side h3').textContent, document.querySelector('#ask-samples .qa .by').textContent]")
    s.check(col[0] == "From the Ask a Master Gardener column" and "Answered by a Master Gardener volunteer" in col[1] and "Read the column" in col[1],
            f"ask: published column answers show with bylines ({col[1][:80]})")
    q("() => { COLUMN.length = 0; renderAsk(); }")
    s.check(q("document.querySelector('.ask-side h3').textContent") == "Example answers", "ask: without column answers, the examples are labeled as examples")
    s.no_errors(errors, "newspaper")
    ctx.close()

def test_desktop_type(s, browser, base):
    # the month row tags its lines; on Oct 4 "Today" and the ~Oct 1 frost tag sit on opposite sides
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 4), viewport={"width": 1280, "height": 900})
    q = page.evaluate
    tags = q("""() => { const row = document.querySelector('#cal-grid .cal-months'), r = e => e.getBoundingClientRect();
      const t = row.querySelector('.am.today'), f = row.querySelectorAll('.am.frost')[1];
      const tl = document.querySelector('#cal-grid .cal-row .today-line'), fl = document.querySelector('#cal-grid .cal-row .frost-line[data-frost=first]');
      return { today: t.textContent, frost: f.textContent, tSide: t.classList.contains('r'), fSide: f.classList.contains('l'),
               gap: r(t).left - r(f).right, tFromLine: r(t).left - r(tl).left, fFromLine: r(fl).left - r(f).right,
               rows: document.querySelectorAll('#cal-grid .cal-months .axis-marks').length, months: document.querySelectorAll('#cal-grid .cal-months').length }; }""")
    s.check(tags["today"] == "Today" and tags["frost"] == "~Oct 1 frost" and tags["tSide"] and tags["fSide"]
            and tags["gap"] > 0 and -1 <= tags["tFromLine"] <= 8 and -1 <= tags["fFromLine"] <= 8 and tags["rows"] == tags["months"],
            f"calendar: the month row tags Today and the frost line, on opposite sides of a 3-day gap ({tags})")
    # no screen text under 13px on desktop either, except WPR's flag
    page.click('#cal-filters .fbtn[data-view="list"]')
    small = q("""() => {
      const out = new Set();
      const scan = root => { for (const el of root.querySelectorAll('*')) {
        if (!el.offsetParent && getComputedStyle(el).position !== 'fixed') continue;
        if (el.closest('.dateline, .tagline, .fb-tag, .sr-only, .hp, .print-note')) continue;
        const own = [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
        if (own && parseFloat(getComputedStyle(el).fontSize) < 13) out.add(`${el.className || el.tagName} "${el.textContent.trim().slice(0, 24)}" ${getComputedStyle(el).fontSize}`);
      } };
      for (const id of ['calendar', 'guides', 'weather', 'ask']) { showPanel(id, false); scan(document.body); }
      openModal('tomato', false); scan(document.getElementById('modal')); closeModalUI();
      return [...out]; }""")
    s.check(not small, f"desktop: no label under 13px outside WPR's flag ({small[:6]})")
    s.check(q("parseFloat(getComputedStyle(document.querySelector('.cal-trow .nm')).fontSize)") == 14
            and q("parseFloat(getComputedStyle(document.querySelector('#panel-calendar .sub')).fontSize)") == 15,
            "desktop: plant names at 14px, reading text at 15px")
    q("() => openModal('tomato', false)")
    link = q("""() => { const a = getComputedStyle(document.querySelector('#modal .ask-link'));
      return [a.color, a.marginTop, a.fontWeight, a.textDecorationLine, a.textAlign, a.fontSize]; }""")
    s.check(link == ["rgb(43, 101, 93)", "12px", "700", "none", "left", "13px"],
            f"guide: the Ask a gardener link keeps its teal, bold, spaced style over .linkish ({link})")
    q("() => closeModalUI()")
    s.no_errors(errors, "desktop type")
    ctx.close()

def test_frost_alert(s, browser, base):
    # a spring frost night reaches past This Week: the season line, the tab, and "Plant now"
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 28), low=34)
    q = page.evaluate
    pulse = q("document.getElementById('season-pulse').textContent")
    s.check(pulse.startswith("Frost possible tonight (34°F): hold off on tender crops") and "This Week" in pulse,
            f"frost alert: the season line becomes the warning ({pulse[:80]})")
    s.check(not q("document.querySelector('#tab-weather .tab-alert').hidden")
            and "frost possible tonight" in q("document.getElementById('tab-weather').textContent"),
            "frost alert: the This Week tab carries a frost mark, with words for screen readers")
    chips = q("() => ['tomato', 'hosta'].map(id => { const c = document.querySelector(`.pcard[data-open=${id}] .now-chip`); return c ? c.textContent : ''; })")
    s.check(chips == ["Wait: frost tonight", "Open now"], f"frost alert: an after-frost window says wait; an earlier one doesn't ({chips})")
    s.check("wait: frost tonight" in q("document.getElementById('wx-windows').textContent"), "frost alert: This Week's open windows say wait too")
    page.click("#season-pulse [data-goto]")
    s.check(q("currentPanel") == "weather", "frost alert: the season line's link opens This Week")
    q("""() => renderForecast([{ name: 'Tonight', isDaytime: false, temp: 50, cond: 'Clear', pop: null },
      { name: 'Saturday', isDaytime: true, temp: 72, cond: 'Sunny', pop: null }, { name: 'Saturday Night', isDaytime: false, temp: 52, cond: 'Clear', pop: null }], new Date().toISOString())""")
    calm = q("""() => [document.getElementById('season-pulse').textContent, document.querySelector('#tab-weather .tab-alert').hidden,
      document.querySelector('.pcard[data-open=tomato] .now-chip').textContent]""")
    s.check(calm[0].startswith("Day ") and calm[1] and calm[2] == "Open now", f"frost alert: a frost-free forecast puts it all back ({calm})")
    s.no_errors(errors, "frost alert")
    ctx.close()
    # before May 15 too: from mid-April hardy crops are in and seedlings go out to harden off, so an early-May frost
    # night leads the masthead, marks the tab and is announced, while hardy crops' own open windows don't wait
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 9), low=30)
    q = page.evaluate
    pulse = q("document.getElementById('season-pulse').textContent")
    s.check(pulse.startswith("Frost possible tonight (30°F): bring seedlings in") and "This Week" in pulse,
            f"frost alert: an early-May frost night leads the masthead too ({pulse[:80]})")
    s.check(not q("document.querySelector('#tab-weather .tab-alert').hidden"), "frost alert: an early-May frost night marks the This Week tab")
    page.wait_for_function("() => document.getElementById('sr-live').textContent.length > 0")
    said = q("document.getElementById('sr-live').textContent")
    s.check(said == "Frost possible tonight (30°F): bring seedlings in.", f"frost alert: an early-May frost night is announced ({said})")
    lede = q("document.querySelector('.wx-status').textContent")
    s.check("Bring in seedlings you’re hardening off tonight" in lede and "can take a light frost" in lede,
            f"frost alert: the front says what to protect before May 15 ({lede[:120]})")
    chips = q("() => [...document.querySelectorAll('.pcard .now-chip')].map(c => c.textContent)")
    s.check(bool(chips) and not any(c.startswith("Wait") for c in chips), f"frost alert: hardy crops' open windows don't wait ({chips[:4]})")
    s.no_errors(errors, "frost alert (early May)")
    ctx.close()
    # inside an article too: the embed keeps the season line, so the warning leads there
    ctx = browser.new_context(timezone_id=TZ)
    page = ctx.new_page()
    # the clock pinned to the forecast's own date, or once that date has passed the forecast reads as stale
    page.clock.set_fixed_time(central(2026, 10, 10))
    stub_network(page, central(2026, 10, 10), low=34)
    page.set_content(f'<iframe src="{base}/index.html" style="width:375px;height:900px;border:0"></iframe>')
    frame = None
    for _ in range(50):
        frame = next((f for f in page.frames if f.url.startswith(base)), None)
        if frame:
            break
        page.wait_for_timeout(100)
    frame.wait_for_function("() => document.getElementById('season-pulse').classList.contains('alert')", timeout=10000)
    s.check(frame.evaluate("document.body.classList.contains('embedded')")
            and frame.evaluate("document.getElementById('season-pulse').textContent").startswith("Frost possible tonight (34°F): cover tender plants"),
            "frost alert: an article embed leads with the warning")
    ctx.close()

def test_pressed_states(s, browser, base):
    # filter chips and view buttons say which is on; the calendar says what it now shows
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    s.check(q("document.querySelector('#cal-filters .fbtn[data-cat=all]').getAttribute('aria-pressed')") == "true"
            and q("document.querySelector('#cal-filters .fbtn[data-cat=veg]').getAttribute('aria-pressed')") == "false"
            and q("document.querySelector('#cal-filters .fbtn[data-view=chart]').getAttribute('aria-pressed')") == "true"
            and q("document.getElementById('ics-btn').hasAttribute('aria-pressed')") is False,
            "a11y: chips and view buttons report aria-pressed; action buttons don't")
    page.click('#cal-filters .fbtn[data-cat="veg"]')
    veg = q("PLANTS.filter(p => p.cat === 'veg').length")
    live = q("document.getElementById('cal-live').textContent")
    s.check(q("document.querySelector('#cal-filters .fbtn[data-cat=veg]').getAttribute('aria-pressed')") == "true"
            and q("document.querySelector('#cal-filters .fbtn[data-cat=all]').getAttribute('aria-pressed')") == "false"
            and live == f"Showing {veg} vegetables.",
            f"a11y: choosing Vegetables updates the pressed state and announces it ({live})")
    page.click('#cal-filters .fbtn[data-view="list"]')
    s.check(q("document.getElementById('cal-live').textContent") == f"Showing {veg} vegetables, as a list."
            and q("document.querySelector('#cal-filters .fbtn[data-view=list]').getAttribute('aria-pressed')") == "true",
            "a11y: the List view is announced and pressed")
    page.click('#cal-filters .fbtn[data-cat="fav"]')
    s.check(q("document.getElementById('cal-live').textContent") == "Nothing in your garden yet."
            and "Reminders" in q("document.querySelector('#cal-grid .empty').textContent"),
            "a11y: an empty My garden view says so, and explains starring and Reminders")
    page.click("#tab-guides")
    page.click('#guide-filters .fbtn[data-cat="herb"]')
    s.check(q("document.querySelector('#guide-filters .fbtn[data-cat=herb]').getAttribute('aria-pressed')") == "true"
            and q("document.querySelector('#guide-filters .fbtn[data-cat=all]').getAttribute('aria-pressed')") == "false",
            "a11y: guide chips report aria-pressed too")
    s.no_errors(errors, "pressed states")
    ctx.close()

def test_new_plants(s, browser, base):
    # the Oct 4 additions: drawn, sourced, and coleus shows a leaf-color season rather than a bloom window
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    ids = ["brunnera", "tall-sedum", "coleus"]
    s.check(q(f"{ids}.every(id => PLANT_BY_ID[id] && ART[id])") and q("PLANTS.length") == 84
            and q("document.getElementById('plant-count').textContent") == "84",
            "new plants: brunnera, tall sedum, and coleus are in, each with its own drawing (84 plants)")
    # Oct 22: bugbane and Japanese anemone went in under the new safety rule, drawn, sourced, and warned
    s.check(q("['bugbane', 'japanese-anemone'].every(id => PLANT_BY_ID[id] && ART[id] && PLANT_BY_ID[id].poison)"), "new plants: bugbane and Japanese anemone are in, each drawn and warned")
    page.click('#cal-filters .fbtn[data-view="list"]')
    row = q("[...document.querySelectorAll('.cal-trow')].find(r => r.querySelector('.nm').dataset.open === 'coleus').textContent")
    s.check("Leaf color: Jun 1 – Sep 30" in row and "Harvest" not in row, f"new plants: coleus lists a leaf-color season ({row.strip()[:90]})")
    q("() => openModal('coleus', false)")
    key = q("document.querySelector('#modal .mc-key').textContent")
    s.check("Leaf color" in key and "Harvest" not in key, "new plants: the coleus guide's timeline says Leaf color")
    s.no_errors(errors, "new plants")
    ctx.close()

def test_harvest_labels_and_bulbs(s, browser, base):
    # vegetables and herbs harvest, flowers bloom, and next year's harvest says so; plain-word "harden off";
    # bulb searches say bulbs aren't in the guides; names keep their proper nouns mid-sentence
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    page.click('#cal-filters .fbtn[data-view="list"]')
    rows = q("Object.fromEntries(['garlic', 'parsnip', 'tomato', 'peony', 'basil'].map(id => [id, [...document.querySelectorAll('.cal-trow')].find(r => r.querySelector('.nm').dataset.open === id).textContent.replace(/\\s+/g, ' ')]))")
    s.check("Harvest the following summer: Jul 10 – Jul 31" in rows["garlic"] and "bloom" not in rows["garlic"].lower(),
            f"labels: garlic's harvest is the following summer ({rows['garlic'][-60:]})")
    pr = rows["parsnip"]
    s.check("Harvest: Oct 10 – Oct 31" in pr and pr.find("Direct sow") < pr.find("Harvest the following spring"),
            f"labels: overwintered parsnips list after the sowing ({pr[-110:]})")
    s.check("Harvest: " in rows["tomato"] and "bloom" not in rows["tomato"].lower() and "Bloom: Jun 1 – Jun 25" in rows["peony"] and "Harvest: " in rows["basil"],
            "labels: vegetables and herbs harvest, flowers bloom")
    keys = {}
    for pid in ("tomato", "peony", "basil", "chives"):
        q(f"() => openModal('{pid}', false)")
        keys[pid] = q("[...document.querySelectorAll('#modal .spec .k')].map(k => k.textContent).join('|')")
        page.keyboard.press("Escape")
    s.check("Time to harvest" in keys["tomato"] and "Time to harvest" in keys["basil"] and "Season" in keys["peony"] and "Season" in keys["chives"]
            and not any("bloom" in v for v in keys.values()), f"labels: the guide's timing box says harvest or season ({keys})")
    s.check("a little longer each day" in q("PLANT_BY_ID.tomato.tip") and "a little longer each day" in q("MONTH_TASKS[5].join(' ')")
            and "harden off" not in q("MONTH_TASKS[8].join(' ')") and "bulbs" not in q("MONTH_TASKS[9].join(' ')"),
            "copy: harden off is explained where it's used; September tasks don't promise bulbs")
    names = q("['st-johns-wort', 'black-eyed-susan', 'brussels-sprouts', 'cuphea', 'solomons-seal', 'pepper'].map(id => sentenceName(PLANT_BY_ID[id]))")
    s.check(names == ["St. John’s wort", "black-eyed Susan", "Brussels sprouts", "cigar plant (Cuphea)", "Solomon’s seal", "bell pepper"],
            f"copy: plant names mid-sentence keep their proper nouns ({names})")
    q("() => showPanel('guides', false)")
    page.fill("#guide-search", "tulip")
    empty = q("() => { const e = document.querySelector('#guide-cards .empty'); return [e.hidden, e.textContent, !!e.querySelector('#clear-search'), Math.round(e.getBoundingClientRect().width)]; }")
    s.check(not empty[0] and "Spring bulbs like tulips and daffodils aren’t in the guides yet" in empty[1] and empty[2] and empty[3] > 600,
            f"search: tulip says spring bulbs aren't in the guides yet, across the grid ({empty[1][:70]}, {empty[3]}px)")
    page.fill("#guide-search", "bulb")
    shown = q("() => [document.querySelector('#guide-cards .empty').hidden, document.querySelectorAll('#guide-cards .pcard:not([hidden])').length]")
    s.check(not shown[0] and shown[1] > 0, f"search: bulb shows the note above the guides that mention bulbs ({shown})")
    page.fill("#guide-search", "")
    s.check(q("document.querySelector('#guide-cards .empty').hidden"), "search: clearing it hides the note")
    s.no_errors(errors, "harvest labels")
    ctx.close()
    # phone: the first-star toast spans the screen, is centered, and stays at least 6 s
    ctx, page, errors, _ = open_page(browser, base, viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    q("() => showPanel('guides', false)")
    q("() => toggleFav('garlic')")
    tb = q("() => { const r = document.getElementById('toast').getBoundingClientRect(); return [Math.round(r.left), Math.round(r.width), getComputedStyle(document.getElementById('toast')).transform, toastLeft]; }")
    s.check(tb[1] >= 330 and abs(tb[0] - (375 - tb[1]) / 2) <= 1 and tb[2] == "none" and tb[3] >= 6000,
            f"toast: on phones it spans the screen, centered, and stays at least 6 s ({tb})")
    page.dispatch_event("#toast", "pointerenter")
    held = q("() => toastLeft")
    page.dispatch_event("#toast", "pointerleave")
    s.check(held >= 1500 and q("getComputedStyle(document.getElementById('toast')).display") == "block", "toast: it holds while pressed, then counts down again")
    s.no_errors(errors, "toast")
    ctx.close()

def test_open_now_group(s, browser, base):
    # All leads with what's open now: taller pinned rows whose bands stay continuous, deadline lines, the
    # List too, "See all" past six, no group in other filters or in print
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    geo = q("""() => { const r = document.querySelector('#cal-grid .cal-row.pin'), t = r.querySelector('.cal-track'), m = r.querySelector('.mband'),
      reg = document.querySelector('#cal-grid .cal-group:not(.pin) .cal-row'), rr = r.getBoundingClientRect(), mb = m.getBoundingClientRect();
      return { row: Math.round(rr.height), band: Math.round(mb.height), regular: Math.round(reg.getBoundingClientRect().height),
               due: getComputedStyle(r.querySelector('.cal-due')).fontSize, label: r.querySelector('.cal-name').textContent.replace(/\\s+/g, ' ').trim() }; }""")
    s.check(geo["row"] == 44 and abs(geo["band"] - geo["row"]) <= 1 and geo["regular"] == 30 and geo["due"] == "13px" and geo["label"] == "Solomon’s Seal, open now: Plant through Sep 25",
            f"open now: pinned rows are 44px with bands to match; the name cell reads its deadline ({geo})")
    page.click('#cal-filters .fbtn[data-view="list"]')
    lst = q("() => { const g = document.querySelector('#cal-grid .cal-group.pin'); return g && [...g.querySelectorAll('.cal-trow')].map(r => r.textContent.replace(/\\s+/g, ' ').trim().slice(0, 60)); }")
    s.check(lst and len(lst) == 2 and lst[1].startswith("Peony, open now: Plant through Oct 15 Plant bare-root"), f"open now: the List leads with the same group ({lst})")
    page.click('#cal-filters .fbtn[data-view="chart"]')
    for cat in ("veg", "now", "fav"):
        page.click(f'#cal-filters .fbtn[data-cat="{cat}"]')
        s.check(q("!document.querySelector('#cal-grid .cal-group.pin')"), f"open now: no pinned group in the {cat} filter")
    page.click('#cal-filters .fbtn[data-cat="all"]')
    page.emulate_media(media="print")
    s.check(q("getComputedStyle(document.querySelector('#cal-grid .cal-group.pin')).display") == "none", "open now: the fridge printout leaves the group out")
    page.emulate_media(media="screen")
    s.no_errors(errors, "open now")
    ctx.close()
    # late May: more than six open, so the group shows the six closing soonest and links to the rest
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20))
    q = page.evaluate
    more = q("""() => { const g = document.querySelector('#cal-grid .cal-group.pin'), b = g.querySelector('[data-showcat]');
      return { rows: g.querySelectorAll('.cal-row').length, head: g.querySelector('.cal-group-h span').textContent, link: b && b.textContent,
               open: PLANTS.filter(p => openBarsFor(p).length).length }; }""")
    s.check(more["rows"] == 6 and more["open"] > 6 and more["head"] == f"6 of {more['open']}" and more["link"] == f"See all {more['open']} open now",
            f"open now: past six, the group links to every open window ({more})")
    last = q("() => [document.querySelector('#cal-grid .cal-group.pin .cal-due').textContent, getComputedStyle(document.querySelector('#cal-grid .cal-group.pin .cal-group-h span')).textTransform]")
    s.check(last == [", open now: Plant through today", "none"], f"open now: a window's last day says today, and the count isn't shouted ({last})")
    page.click("#cal-grid [data-showcat]")
    s.check(q("calCat") == "now" and q("document.querySelector('#cal-filters .fbtn[data-cat=now]').classList.contains('on')")
            and q("document.querySelectorAll('#cal-grid .cal-row').length") == more["open"], "open now: See all switches to the Open now filter")
    s.no_errors(errors, "open now (May)")
    ctx.close()

def test_keyboard_path(s, browser, base):
    # a way past the chart, names described by their status, a keyboard-reachable Mar–Jul cue, focus that
    # lands somewhere after a linked guide closes, and the teal ring on List names too
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    page.focus("#print-btn")
    page.keyboard.press("Tab")
    skip = q("() => { const a = document.activeElement, r = a.getBoundingClientRect(); return [a.id, a.textContent, Math.round(r.width), Math.round(r.height)]; }")
    s.check(skip[0] == "cal-skip" and skip[1] == "Skip past the calendar (84 plants)" and skip[2] > 150 and skip[3] >= 30,
            f"keyboard: right after the toolbar, a visible link skips the calendar ({skip})")
    page.keyboard.press("Enter")
    s.check(q("document.activeElement.id") == "page-foot" and q("location.hash") != "#page-foot" and q("currentPanel") == "calendar",
            "keyboard: the skip link lands on the footer and leaves the tab alone")
    page.keyboard.press("Tab")
    s.check(q("!!document.activeElement.closest('footer')"), "keyboard: the next Tab continues in the footer")
    sums = q("""() => Object.fromEntries([['garlic', '.cal-group:not(.pin) .cal-name[data-open=garlic]'], ['peony', '.cal-group:not(.pin) .cal-name[data-open=peony]'],
      ['pin', '.cal-group.pin .cal-name[data-open=peony]'], ['tomato', '.cal-group:not(.pin) .cal-name[data-open=tomato]']].map(([k, sel]) => {
        const n = document.querySelector(sel); return [k, document.getElementById(n.getAttribute('aria-describedby')).textContent]; }))""")
    s.check(sums["garlic"].startswith("Next: plant cloves from Oct 1. Plant cloves Oct 1 to Oct 25")
            and sums["peony"].startswith("Open now: plant bare-root divisions through Oct 15. Plant bare-root divisions Sep 15 to Oct 15")
            and sums["pin"].startswith("Plant bare-root divisions Sep 15 to Oct 15") and sums["tomato"].startswith("Harvest now, through Sep 30. Next: start indoors from Apr 10 next year."),
            f"screen readers: each calendar name is described by its status, then its windows ({sums})")
    page.keyboard.press("Tab")
    q("() => document.querySelector('.cal-group:not(.pin) .cal-name').focus()")
    s.check(q("getComputedStyle(document.activeElement).outlineOffset") == "-2px", "keyboard: the chart's name ring sits inside the pinned column")
    page.click('#cal-filters .fbtn[data-view="list"]')
    lst = q("""() => { const n = document.querySelector('.cal-group:not(.pin) .cal-trow .nm[data-open=garlic]'), row = n.closest('.cal-trow');
      return [document.getElementById(n.getAttribute('aria-describedby')).textContent.slice(0, 40), [...row.querySelectorAll('.win')].every(w => w.getAttribute('aria-hidden') === 'true')]; }""")
    s.check(lst[0].startswith("Next: plant cloves from Oct 1.") and lst[1], f"screen readers: the List says the same, once ({lst})")
    page.keyboard.press("Tab")
    ring = q("""() => { document.querySelector('.cal-trow .nm').focus(); const t = document.createElement('i'); t.style.color = 'var(--accent)'; document.body.appendChild(t);
      const acc = getComputedStyle(t).color; t.remove(); const cs = getComputedStyle(document.activeElement); return [cs.outlineStyle, cs.outlineColor === acc]; }""")
    s.check(ring == ["solid", True], f"keyboard: List names get the teal focus ring ({ring})")
    page.click('#cal-filters .fbtn[data-cat="now"]')
    s.check(q("document.getElementById('cal-skip').hidden"), "keyboard: a short calendar needs no skip link")
    s.no_errors(errors, "keyboard path")
    ctx.close()
    # a guide opened from a link hands focus to the tab's heading when it closes
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#plant/garlic")
    page.wait_for_function("() => isModalOpen()")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !isModalOpen()")
    s.check(page.evaluate("document.activeElement.matches('.panel.active h2')"), "keyboard: closing a linked guide focuses the tab's heading")
    s.no_errors(errors, "keyboard path (deep link)")
    ctx.close()
    # phone: the Mar–Jul cue is a real button, the only one exposed in the month rows
    ctx, page, errors, _ = open_page(browser, base, viewport={"width": 375, "height": 812}, mobile=True)
    page.click('#cal-filters .fbtn[data-cat="all"]')
    page.wait_for_function("() => !document.querySelector('#cal-grid .cal-back').hidden")
    cue = page.evaluate("""() => { const b = document.querySelector('#cal-grid .cal-back'), m = b.closest('.cal-months');
      return { tag: b.tagName, label: b.textContent.includes('Scroll the chart back to March'), rowHidden: m.hasAttribute('aria-hidden'),
               cellsHidden: [...m.children].slice(1).every(c => c.getAttribute('aria-hidden') === 'true'),
               others: [...document.querySelectorAll('#cal-grid .cal-months')].slice(1).every(r => r.getAttribute('aria-hidden') === 'true' && r.querySelector('.cal-back').tagName === 'SPAN') }; }""")
    s.check(cue == {"tag": "BUTTON", "label": True, "rowHidden": False, "cellsHidden": True, "others": True}, f"keyboard: the first Mar–Jul cue is a named button; the rest stay decoration ({cue})")
    page.focus("#cal-grid button.cal-back")
    page.keyboard.press("Enter")
    page.wait_for_function("() => document.querySelector('.cal-scroll').scrollLeft < 2")
    s.check(page.evaluate("document.activeElement.matches('.cal-name')"), "keyboard: Enter on the cue scrolls back to March and keeps focus in the chart")
    s.no_errors(errors, "keyboard path (phone)")
    ctx.close()

def test_round6_fixes(s, browser, base):
    # guides close where you left them, Tab stays in an open guide, starred plants lead the pinned group,
    # Guides follow the season, phone List rows read as text, the Open now chip names its filter
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    page.click("#tab-guides")
    pid = q("() => { const c = document.querySelectorAll('#guide-cards .pcard')[30]; c.scrollIntoView({block: 'center'}); return c.dataset.open; }")
    # off-screen guide cards are laid out at an estimated height until they're drawn: let the jump settle first
    q("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    page.wait_for_timeout(150)
    before = q("Math.round(scrollY)")
    card_top = lambda: q(f"Math.round(document.querySelector('.pcard[data-open=\"{pid}\"]').getBoundingClientRect().top)")
    top_before = card_top()
    s.check(before > 600 and q("location.hash") == "#guides", f"close: reader is well down the Guides tab ({before})")
    page.click(f'.pcard[data-open="{pid}"] .cardbtn')
    page.wait_for_function("() => isModalOpen()")
    s.check(q("document.getElementById('skip-link').inert") is True, "close: with a guide open, the page's skip link is out of the Tab order too")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !isModalOpen()")
    page.wait_for_timeout(200)
    after, top_after = q("Math.round(scrollY)"), card_top()
    # what the reader sees: the card stays where it was on screen (the raw offset may differ by a few pixels when
    # off-screen cards above settle from their estimated height)
    s.check(abs(top_after - top_before) <= 4 and abs(after - before) <= 12 and q(f"!!document.activeElement.closest('.pcard[data-open=\"{pid}\"]')") and not q("document.getElementById('skip-link').inert"),
            f"close: closing a guide leaves the page where it was, focus on its card ({pid}: card top {top_before} -> {top_after}, scroll {before} -> {after})")
    order = q("[...document.querySelectorAll('#guide-cards .pcard')].slice(0, 3).map(c => c.dataset.open).join()")
    s.check(order == "solomons-seal,peony,garlic" and q("document.getElementById('guide-count').textContent") == "84 plants, soonest first",
            f"guides: cards follow the season, open now first, then the next to open ({order})")
    page.click('.pcard[data-open="peony"] .star')
    q("() => showPanel('calendar', false)")
    ids = q("[...document.querySelectorAll('#cal-grid .cal-group.pin .cal-name')].map(e => e.dataset.open).join()")
    s.check(ids == "peony,solomons-seal", f"open now: starred plants lead the pinned group ({ids})")
    s.no_errors(errors, "round 6 (desktop)")
    ctx.close()
    # phone: List windows read as text; See all lands on a visible, pressed Open now chip
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 5), viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    win = q("""() => { const w = [...document.querySelectorAll('#cal-grid .cal-trow .win')].find(x => x.textContent.includes('Harvest the following summer'));
      const b = w.querySelector('b'); return [getComputedStyle(w).display, Math.round(b.getBoundingClientRect().height), b.getClientRects().length]; }""")
    s.check(win[0] == "block" and win[2] == 1 and win[1] <= 22, f"phone list: a window wraps as text and keeps its dates on one line ({win})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    page.click('#cal-filters .fbtn[data-cat="all"]')
    page.click("#cal-grid [data-showcat]")
    chip = q("() => { const c = document.querySelector('#cal-filters .fbtn[data-cat=now]'); return [getComputedStyle(c).display !== 'none', c.classList.contains('on'), c.getAttribute('aria-pressed')]; }")
    s.check(chip == [True, True, "true"], f"phone: See all lands on a visible, pressed Open now chip ({chip})")
    page.click('#cal-filters .fbtn[data-cat="all"]')
    s.check(q("getComputedStyle(document.querySelector('#cal-filters .fbtn[data-cat=now]')).display") == "none", "phone: the chip steps back once another filter is chosen")
    s.no_errors(errors, "round 6 (phone)")
    ctx.close()
    # a returning reader whose starred window closes today hears "closes today", not "closes in 0 days"
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 9, 25),
                                     storage={"wg:visit": json.dumps((FIXED - timedelta(days=30)).isoformat()), "wg:favs": json.dumps(["solomons-seal"])})
    welcome = page.evaluate("(document.querySelector('.welcome') || {}).textContent || ''")
    s.check("plant through today" in welcome and "0 days" not in welcome, f"welcome: a window's last day says so ({' '.join(welcome.split())[-90:]})")
    ctx.close()

def test_phone_first_screen(s, browser, base):
    # late May on a phone: one toolbar row, a one-line note, folded zone facts, Reminders/Print in the footer,
    # and the first plant row in reach; a returning reader's note stays two lines with starred windows first
    may = central(2027, 5, 20)
    ctx, page, errors, _ = open_page(browser, base, when=may, viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    geo = q("""() => { const R = s => document.querySelector(s).getBoundingClientRect(), vis = s => getComputedStyle(document.querySelector(s)).display !== 'none';
      return { row: Math.round(R('#cal-grid .cal-row').top + scrollY), note: Math.round(R('.cal-short-note').height), noteText: document.querySelector('.cal-short-note .t-short').textContent,
               zone: Math.round(R('.zone-strip').height), chipsTop: Math.round(R('#cal-filters .chips').top), chipsW: Math.round(R('#cal-filters .chips').width),
               head: document.querySelector('.cal-head .cal-count').textContent, headSeg: !!document.querySelector('.cal-head .seg [data-view=list]'), tools: vis('#cal-filters .cal-tools'),
               toolbarActs: document.querySelector('#cal-filters .cal-acts').getClientRects().length > 0, footIcs: vis('.foot-actions [data-act=ics]'), footPrint: vis('.foot-actions [data-act=print]'),
               summary: document.querySelector('.zone-about summary').textContent }; }""")
    # CI renders without the web fonts, which makes the masthead taller: measure from the toolbar, plus a loose budget
    s.check(geo["row"] - geo["chipsTop"] <= 225 and geo["row"] <= 720 and geo["zone"] <= 46 and geo["chipsW"] >= 340 and not geo["tools"] and geo["headSeg"],
            f"phone: in late May the first plant row is on the first screen: one toolbar row, a one-line note, folded zone facts ({geo})")
    s.check(geo["noteText"] == "8 of 57 open now · 4 soon" and geo["head"] == geo["noteText"] and "Zone 4b / 5a and frost dates" in geo["summary"],
            f"phone: the note and the zone disclosure say what they hold ({geo['noteText']} / {geo['summary']})")
    s.check(not geo["toolbarActs"] and geo["footIcs"] and geo["footPrint"], f"phone: Reminders and Print move to the footer actions ({geo})")
    short = q("() => [document.querySelectorAll('#cal-grid .cal-group').length, document.querySelectorAll('#cal-grid .cal-group-h').length, (o => o.indexOf(false) < 0 || o.slice(o.indexOf(false)).every(x => !x))([...document.querySelectorAll('#cal-grid .cal-name')].map(e => openBarsFor(PLANT_BY_ID[e.dataset.open]).length > 0))]")
    s.check(short == [1, 0, True], f"phone: Now & next is one list with no category heads: open windows first, then what opens next ({short})")
    page.click('.foot-actions [data-act="ics"]')
    s.check("Add a few plants to your garden first" in q("document.getElementById('toast').textContent"), "phone: the footer's Reminders works like the toolbar's")
    page.click("#tab-weather")
    wx = q("""() => { const el = document.getElementById('wx-windows'), h4 = el.querySelector('h4');
      const openRows = [...el.querySelectorAll('.task')].filter(r => !h4 || (r.compareDocumentPosition(h4) & 4)).length;
      const soonRows = h4 ? [...el.querySelectorAll('h4 ~ .task')].length : 0;
      return { openRows, soonRows, see: (el.querySelector('[data-see-open]') || {}).textContent, more: (el.querySelector('[data-more-soon]') || {}).textContent,
               openPlants: PLANTS.filter(p => openBarsFor(p).length).length, h: Math.round(el.getBoundingClientRect().height) }; }""")
    s.check(wx["openRows"] == 6 and wx["soonRows"] == 4 and wx["see"] == f"See all {wx['openPlants']} open in the calendar →" and (wx["more"] or "").startswith("Show ")
            and wx["h"] < 1200, f"this week: six open windows and four opening, with ways to the rest ({wx})")
    page.click("#wx-windows [data-more-soon]")
    more = q("() => [document.querySelectorAll('#wx-windows h4 ~ .task').length, !!document.querySelector('#wx-windows [data-more-soon]'), document.activeElement.matches('#wx-windows h4 ~ .task [data-open]')]")
    s.check(more[0] > 4 and not more[1] and more[2], f"this week: Show more reveals every window opening soon and keeps focus there ({more})")
    page.click("#wx-windows [data-see-open]")
    s.check(q("currentPanel") == "calendar" and q("calCat") == "now" and q("document.querySelector('#cal-filters .fbtn[data-cat=now]').classList.contains('on')"),
            "this week: See all opens the calendar's Open now view")
    s.no_errors(errors, "phone first screen")
    ctx.close()
    # returning reader in late May with starred plants: urgent first, two lines on a phone
    ctx, page, errors, _ = open_page(browser, base, when=may, viewport={"width": 375, "height": 812}, mobile=True,
                                     storage={"wg:visit": json.dumps("2027-04-01T12:00:00"), "wg:favs": json.dumps(["broccoli", "pepper", "basil"])})
    w = page.evaluate("""() => { const t = document.querySelector('.welcome .wtext'), lh = parseFloat(getComputedStyle(t).lineHeight) || 22;
      return { text: t.textContent.replace(/\\s+/g, ' ').trim(), lines: Math.round(t.getBoundingClientRect().height / lh), row: Math.round(document.querySelector('#cal-grid .cal-row, #cal-grid .cal-trow').getBoundingClientRect().top + scrollY) }; }""")
    s.check(w["text"].startswith("Welcome back. ★ Broccoli — plant through today") and w["lines"] <= 3,
            f"welcome: starred windows closing soon lead, and the note stays two lines on a phone ({w})")
    s.no_errors(errors, "phone first screen (returning)")
    ctx.close()
    # desktop keeps its toolbar Reminders and Print, and the footer copies stay hidden
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    d = q("() => ['#ics-btn', '#print-btn', '.foot-actions [data-act=ics]', '.zone-chip'].map(s => getComputedStyle(document.querySelector(s)).display !== 'none')")
    s.check(d == [True, True, False, False], f"desktop: Reminders and Print stay in the toolbar; the zone facts fold into the season line ({d})")
    ctx.close()

def test_round7_fixes(s, browser, base):
    # guides open at the top; focus returns to what was tapped; See all / Show all keep focus on the filter;
    # phone chips get their row back with Chart/List on the card's first line; Reminders carry alerts
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    page.click("#tab-guides")
    page.click('.pcard[data-open="garlic"] .art', force=True)      # the card's link covers its picture: a tap there opens it
    page.wait_for_function("() => isModalOpen()")
    q("() => { document.getElementById('modal-back').scrollTop = 500; }")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !isModalOpen()")
    s.check(q("document.activeElement.matches('.pcard[data-open=garlic] .cardbtn')"), "focus: a guide opened by tapping its card returns focus to that card")
    page.click('.pcard[data-open="peony"] .art', force=True)
    page.wait_for_function("() => isModalOpen()")
    s.check(q("document.getElementById('modal-back').scrollTop") == 0, "guides: the next guide opens at its top, not at the last one's scroll")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !isModalOpen()")
    q("() => { FAVS.add('garlic'); }")
    ics = q("() => buildICS(new Date(2026, 8, 24)).ics")
    s.check(ics.count("BEGIN:VALARM") == ics.count("BEGIN:VEVENT") > 0 and "TRIGGER:-P2DT15H" in ics
            and "Garlic: plant cloves Oct 1 – Oct 25 in Wausau" in ics.replace("\r\n ", ""),
            "reminders: every event carries an alert, and descriptions read forward")
    q("() => { FAVS.delete('garlic'); }")
    s.no_errors(errors, "round 7 (desktop)")
    ctx.close()
    # late May: See all (pinned and This Week) keeps focus on the pressed chip
    may = central(2027, 5, 20)
    ctx, page, errors, _ = open_page(browser, base, when=may)
    q = page.evaluate
    page.click("#cal-grid [data-showcat]")
    s.check(q("document.activeElement.matches('#cal-filters .fbtn[data-cat=now].on')"), "focus: the pinned group's See all lands on the pressed Open now chip")
    page.click('#cal-filters .fbtn[data-cat="all"]')
    page.click("#tab-weather")
    page.click("#wx-windows [data-see-open]")
    s.check(q("currentPanel") == "calendar" and q("document.activeElement.matches('#cal-filters .fbtn[data-cat=now].on')"),
            "focus: This Week's See all opens the calendar with focus on the pressed chip")
    s.no_errors(errors, "round 7 (May)")
    ctx.close()
    # phone: chips keep the row; Chart/List on the card's first line; pressed chip in view; My garden moves up
    ctx, page, errors, _ = open_page(browser, base, when=may, viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    page.click('#cal-filters .fbtn[data-cat="all"]')
    page.click("#cal-grid [data-showcat]")
    chip = q("() => { const s = document.querySelector('#cal-filters .chips').getBoundingClientRect(), c = document.querySelector('#cal-filters .fbtn[data-cat=now]').getBoundingClientRect(); return [Math.round(c.left), Math.round(c.right), Math.round(s.right)]; }")
    s.check(chip[0] >= 0 and chip[1] <= chip[2], f"phone: after See all the pressed chip scrolls fully into view ({chip})")
    page.click('#cal-head [data-view="list"]')
    s.check(q("calView") == "list" and q("document.activeElement.matches('#cal-head [data-view=list].on')")
            and q("document.querySelector('#cal-head .cal-count').textContent") == "57 open now",
            "phone: the card's Chart/List switch works, keeps focus, and names what's shown")
    page.click('#cal-head [data-view="chart"]')
    q("() => showPanel('guides', false)")
    page.click('.pcard[data-open="tomato"] .star')
    order = q("[...document.querySelectorAll('#cal-filters .chips .fbtn')].map(b => b.dataset.cat).slice(0, 3).join()")
    s.check(order == "short,fav,all", f"phone: once something is starred, My garden sits beside Now & next ({order})")
    page.click('.pcard[data-open="tomato"] .star')
    order = q("[...document.querySelectorAll('#cal-filters .chips .fbtn')].map(b => b.dataset.cat).join()")
    s.check(order.endswith("herb,fav"), f"phone: with nothing starred, it goes back to the end ({order})")
    s.no_errors(errors, "round 7 (phone)")
    ctx.close()
    # phone today: Show all lands focus on the All chip
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 5), viewport={"width": 375, "height": 812}, mobile=True)
    page.click("#cal-grid [data-showall]")
    s.check(page.evaluate("document.activeElement.matches('#cal-filters .fbtn[data-cat=all].on')"), "focus: Show all lands on the pressed All chip")
    s.no_errors(errors, "round 7 (phone today)")
    ctx.close()

def test_now_next_status(s, browser, base):
    # Now & next rows say where each plant stands; late May leaves room for what's next; the phone note owns up
    # to starred plants; frost nights refresh the descriptions; the phone chart keeps today across views
    may = central(2027, 5, 20)
    ctx, page, errors, _ = open_page(browser, base, when=may, viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    rows = q("[...document.querySelectorAll('#cal-grid .cal-row.stat')].map(r => [r.querySelector('.cal-name').dataset.open, r.querySelector('.cal-due').textContent])")
    through = [r for r in rows if "through" in r[1]]
    nxt = [r for r in rows if " from " in r[1]]
    s.check(len(rows) == 12 and len(through) == 8 and len(nxt) == 4 and ["tomato", ", next window: Plant from May 25"] in rows,
            f"now & next: eight open windows with deadlines, then four coming up, each with its step ({rows})")
    s1 = q("document.querySelector('.cal-scroll').scrollLeft")
    page.click('#cal-head [data-view="list"]')
    page.click('#cal-head [data-view="chart"]')
    s2 = q("document.querySelector('.cal-scroll').scrollLeft")
    s.check(s1 > 50 and abs(s2 - s1) <= 4, f"phone chart: a List round-trip brings the chart back to today ({s1} -> {s2})")
    s.no_errors(errors, "now & next (May)")
    ctx.close()
    # October phone, a starred tomato: the note says plus starred; My garden after the list opens at today
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 5), viewport={"width": 375, "height": 812}, mobile=True,
                                     storage={"wg:favs": json.dumps(["tomato", "peony"])})
    q = page.evaluate
    head = q("document.querySelector('#cal-head .cal-count').textContent")
    s.check(head == "2 open now, plus yours", f"now & next: the phone note owns up to starred plants ({head})")
    page.click('#cal-filters .fbtn[data-cat="fav"]')
    view = q("() => [calView, Math.round(document.querySelector('.cal-scroll').scrollLeft)]")
    s.check(view[0] == "chart" and view[1] > 50, f"phone chart: My garden opens at today, not on an empty March ({view})")
    s.no_errors(errors, "now & next (October)")
    ctx.close()
    # a spring frost night: descriptions and status lines follow the forecast once it lands
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 28), low=34)
    q = page.evaluate
    page.wait_for_function("() => currentAlert")
    desc = q("document.getElementById('sum-tomato').textContent")
    s.check(desc.startswith("Open now, but wait: frost tonight."), f"frost night: the calendar's descriptions say wait, like the cards ({desc[:60]})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 28), low=34, viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    page.wait_for_function("() => currentAlert")
    waits = q("[...document.querySelectorAll('#cal-grid .cal-row.stat .cal-due, #cal-grid .cal-trow .cal-due')].map(e => e.textContent).filter(t => t.includes('wait: frost tonight')).length")
    s.check(waits > 0, f"frost night: Now & next rows say wait too ({waits})")
    s.no_errors(errors, "now & next (frost night)")
    ctx.close()

def test_round8_fixes(s, browser, base):
    # This Week's spring headline speaks from the tender crops' windows and says "clear" only with a forecast; chart
    # rows run unbroken, axis tags never clip, the count leads the phone card; Ask fields autofill and ring teal;
    # small touch controls get 44px hit areas; frost lines reach 3:1
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), low=50)
    q = page.evaluate
    body = q("document.querySelector('.wx-status p').textContent.replace(/\\u00a0/g, ' ')")
    s.check("Tomatoes, beans, squash, and zinnias go in May 25; basil and cucumbers Jun 1; peppers Jun 5." in body and "harden off" in body
            and "Transplant tomatoes" not in body, f"this week: before the tender windows open, the lede says when each goes in ({body})")
    bad = q("""() => { const bad = [];
      for (let d = new Date(2027, 4, 15, 12); d <= new Date(2027, 6, 1, 12); d.setDate(d.getDate() + 1)) {
        const day = new Date(d), a = adviceFor(day, 50), head = a.head.replace(/\\u00a0/g, ' ');
        const openPart = head.startsWith('Past the frost date') ? '' : a.body.split(' Next: ')[0];
        const anyOpen = TENDER_LEAD.some(([id]) => openBarsFor(PLANT_BY_ID[id], day).length > 0);
        for (const [id, word] of TENDER_LEAD) {
          const open = openBarsFor(PLANT_BY_ID[id], day).length > 0;
          if (open !== new RegExp('\\\\b' + word + '\\\\b', 'i').test(openPart)) bad.push(day.toDateString() + ': ' + word + (open ? ' open, not named' : ' named, not open'));
        }
        const go = head.startsWith('Clear to plant') || head.startsWith('Last call for');
        const last = TENDER_LEAD.every(([id]) => openBarsFor(PLANT_BY_ID[id], day).every(o => o.daysLeft <= 10));
        if (go !== anyOpen || (anyOpen && head.startsWith('Last call for') !== last)) bad.push(day.toDateString() + ': ' + head);
      }
      return bad; }""")
    s.check(not bad, f"this week: from May 15 to Jul 1 the headline names exactly the tender crops whose windows are open, and calls the last 10 days a last call ({bad[:4]})")
    jun = q("() => adviceFor(new Date(2027, 5, 3, 12), 50)")
    jun["body"] = jun["body"].replace("\u00a0", " ")
    s.check(jun["head"] == "Clear to plant frost-tender crops" and "Tomatoes and zinnias can go in through Jun 10; basil through Jun 15; cucumbers and squash through Jun 20; beans through Jul 1. Next: peppers Jun 5." in jun["body"],
            f"this week: in June the lede says what can go in, until when, and what's next ({jun['body']})")
    s.no_errors(errors, "round 8 (May)")
    ctx.close()
    # no forecast (NWS down, nothing cached): no "clear", and the error line doesn't vouch for a date-only headline
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 28), nws="fail")
    q = page.evaluate
    head = q("document.querySelector('.wx-status h3').textContent.replace(/\\u00a0/g, ' ')")
    err = q("document.querySelector('.wx-error').textContent")
    s.check(head == "Time for tender crops — check tonight’s low first" and "goes by the date alone, so check tonight’s low before setting out tender plants" in err,
            f"this week: without a forecast the front says to check tonight's low ({head} / {err[:120]})")
    s.no_errors(errors, "round 8 (no forecast)", allow=("Failed to load resource",))
    ctx.close()
    # phone, All: bands run each row's full height; no axis tag clipped under the names; the count leads the card
    ctx, page, errors, _ = open_page(browser, base, viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    page.click('#cal-filters .fbtn[data-cat="all"]')
    rows = q("""() => [...document.querySelectorAll('#cal-grid .cal-row')].slice(0, 30).map(r => {
      const b = r.getBoundingClientRect(), m = r.querySelector('.cal-track .mband').getBoundingClientRect();
      return [r.querySelector('.cal-name').dataset.open, Math.round(b.height), Math.round(m.height)]; })""")
    gaps = [r for r in rows if r[1] - r[2] > 2]
    s.check(len(rows) == 30 and not gaps, f"phone chart: month bands and frost lines run each row's full height, no dashes ({gaps[:4]})")
    tags = q("""() => { const lab = document.querySelector('#cal-grid .cal-months .rowlab').getBoundingClientRect(), w = document.querySelector('.cal-scroll').getBoundingClientRect();
      const all = [...document.querySelectorAll('#cal-grid .axis-marks .am')];
      const shown = all.filter(el => getComputedStyle(el).visibility !== 'hidden').map(el => el.getBoundingClientRect());
      return [shown.filter(r => r.width && (r.left < lab.right - 1 || r.right > w.right + 1)).length, all.length - shown.length]; }""")
    s.check(tags[0] == 0 and tags[1] > 0, f"phone chart: a frost tag under the pinned names steps aside instead of reading 'ay 15 frost' ({tags})")
    head = q("""() => { const h = document.getElementById('cal-head'), l = document.querySelector('.legend');
      return [h.hidden, getComputedStyle(h).display, h.getBoundingClientRect().bottom <= l.getBoundingClientRect().top, l.getAttribute('role'), l.getAttribute('aria-label')]; }""")
    s.check(head == [False, "flex", True, "group", "Color key"], f"phone: the count and Chart/List lead the card, above a named color key ({head})")
    s.check(q("getComputedStyle(document.querySelector('#cal-grid .frost-line')).opacity") == "0.8", "chart: frost lines drawn at 3:1")
    cue = q("""() => { const c = document.querySelector('#cal-grid .cal-back:not([hidden])'); if (!c) return null; window.scrollTo(0, c.getBoundingClientRect().top + scrollY - 300); const r = c.getBoundingClientRect();
      const hit = document.elementFromPoint(r.left + r.width / 2, r.bottom + 8); return [Math.round(r.height), !!(hit && hit.closest('.cal-back'))]; }""")
    s.check(cue and cue[1], f"phone chart: the Mar–Jul cue answers taps a finger's width around it ({cue})")
    page.click("#tab-weather")
    row = q("""() => { const t = document.querySelector('#wx-windows .task [data-open]').closest('.task'); window.scrollTo(0, t.getBoundingClientRect().top + scrollY - 300); const r = t.getBoundingClientRect();
      const hit = document.elementFromPoint(r.right - 12, r.top + r.height / 2); return [Math.round(r.height), hit && hit.closest('[data-open]') ? hit.closest('[data-open]').dataset.open : null]; }""")
    s.check(row[0] >= 44 and row[1], f"this week: a window row opens its guide from anywhere on the row ({row})")
    s.no_errors(errors, "round 8 (phone)")
    ctx.close()
    # 480px and up (large phones, 720px article embeds): a wider name column
    for width, want in ((375, 112), (600, 150)):
        ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), viewport={"width": width, "height": 900}, mobile=True)
        got = page.evaluate("Math.round(document.querySelector('#cal-grid .cal-row .cal-name').getBoundingClientRect().width)")
        s.check(got == want, f"phone chart: the name column is {want}px at {width}px ({got})")
        ctx.close()
    # Ask: autocomplete, the optional field marked like the email, and the teal ring on fields
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#ask")
    q = page.evaluate
    a = q("() => ['ask-name', 'ask-where', 'ask-email'].map(id => document.getElementById(id).autocomplete).concat(document.querySelector('label[for=ask-where]').textContent)")
    s.check(a == ["name", "address-level2", "email", "Town (optional)"], f"ask: fields autofill, and the optional one says so ({a})")
    page.focus("#ask-name")
    ring = q("""() => { const c = getComputedStyle(document.getElementById('ask-name')), t = document.createElement('i'); t.style.color = 'var(--accent)'; document.body.append(t);
      const accent = getComputedStyle(t).color; t.remove(); return [c.outlineStyle, c.outlineWidth, c.outlineColor === accent]; }""")
    s.check(ring == ["solid", "2px", True], f"ask: fields take the teal focus ring ({ring})")
    s.no_errors(errors, "round 8 (ask)")
    ctx.close()

def test_returning_reader(s, browser, base):
    # a returning reader's first screen: the note sits under the title in the deck's place (beside it on wide screens),
    # deadline first, whole, and frost-aware; the season line and the zone facts share a line; the phone count is short
    may = central(2027, 5, 20)
    rr = {"wg:visit": json.dumps("2027-04-01T12:00:00"), "wg:favs": json.dumps(["broccoli", "pepper", "basil"])}
    ctx, page, errors, _ = open_page(browser, base, when=may, viewport={"width": 1280, "height": 800}, storage=rr)
    q = page.evaluate
    d = q("""() => { const R = s => document.querySelector(s).getBoundingClientRect(), w = document.querySelector('#welcome .wtext');
      return { inMast: !!document.querySelector('.masthead .mast-title #welcome .welcome') && !document.querySelector('main .welcome'),
               deck: getComputedStyle(document.querySelector('.deck')).display, text: w.textContent.replace(/\\s+/g, ' ').trim(),
               beside: R('#welcome').left > R('.mast-title h1').right && R('#welcome').top < R('.mast-title h1').bottom,
               clamped: w.scrollHeight > w.clientHeight + 1, sameLine: Math.abs(R('.zone-about summary').top - R('#season-pulse').top) < 16,
               chips: getComputedStyle(document.querySelector('.zone-chip')).display, row: Math.round(R('#cal-grid .cal-row').top),
               toolbar: Math.round(R('#cal-filters').top), vh: innerHeight }; }""")
    s.check(d["inMast"] and d["deck"] == "none" and d["beside"] and not d["clamped"]
            and d["text"].startswith("Welcome back. ★ Broccoli — plant through today · ") and d["text"].endswith("See what’s open →"),
            f"returning reader: the note sits beside the title in the deck's place, deadline first and whole ({d['text']})")
    s.check(d["sameLine"] and d["chips"] == "none", f"masthead: the season line and the zone facts share one line ({d})")
    s.check(d["row"] - d["toolbar"] <= 210 and d["row"] + 44 <= d["vh"], f"returning reader: plant rows on the first desktop screen ({d['row']})")
    page.click("#welcome .dismiss")
    s.check(q("document.getElementById('welcome').innerHTML === '' && getComputedStyle(document.querySelector('.deck')).display !== 'none'"),
            "returning reader: dismissing the note brings the deck back")
    s.no_errors(errors, "returning reader (desktop)")
    ctx.close()
    # a new reader on a wide screen: the deck sits beside the title
    ctx, page, errors, _ = open_page(browser, base, when=may, viewport={"width": 1280, "height": 800})
    side = page.evaluate("() => { const h = document.querySelector('.mast-title h1').getBoundingClientRect(), dk = document.querySelector('.deck').getBoundingClientRect(); return dk.left > h.right && dk.top < h.bottom; }")
    s.check(side, "masthead: on wide screens the deck sits beside the title")
    ctx.close()
    # phone: the whole deadline, the news left to This Week, the short count, no box between masthead and calendar
    ctx, page, errors, _ = open_page(browser, base, when=may, viewport={"width": 375, "height": 812}, mobile=True, storage=rr)
    ph = page.evaluate("""() => { const w = document.querySelector('#welcome .wtext');
      return { clamped: w.scrollHeight > w.clientHeight + 1, news: getComputedStyle(w.querySelector('.w-news')).display,
               visible: w.innerText.replace(/\\s+/g, ' ').trim(), count: document.getElementById('cal-count').textContent, inMain: !!document.querySelector('main .welcome') }; }""")
    s.check(not ph["clamped"] and ph["news"] == "none" and ph["visible"] == "★ Broccoli — plant through today. See what’s open →"
            and ph["count"] == "9 of 57 open now · 6 soon, plus yours" and not ph["inMain"],
            f"returning reader (phone): the whole deadline shows and the count is short ({ph})")
    s.no_errors(errors, "returning reader (phone)")
    ctx.close()
    # October: the season line names what's open, so the note gives the count
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 5),
                                     storage={"wg:visit": json.dumps("2026-09-05T12:00:00"), "wg:favs": json.dumps(["tomato", "peony"])})
    oc = page.evaluate("() => [document.querySelector('#welcome .wtext').innerText.replace(/\\s+/g, ' ').trim(), document.getElementById('season-pulse').textContent]")
    s.check(oc[0] == "Welcome back. 2 planting windows have opened since your last visit. See what’s open →" and "garlic and peony" in oc[1],
            f"returning reader: in October the note doesn't repeat the season line's names ({oc})")
    ctx.close()
    # a spring frost night: a starred window closing this week says wait, as the calendar does
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 6, 5), low=34,
                                     storage={"wg:visit": json.dumps("2027-05-01T12:00:00"), "wg:favs": json.dumps(["tomato"])})
    page.wait_for_function("() => currentAlert")
    fr = page.evaluate("document.querySelector('#welcome .wtext').textContent.replace(/\\s+/g, ' ')")
    s.check("★ Tomato — wait: frost tonight" in fr, f"returning reader: on a spring frost night the note says wait ({fr[:80]})")
    s.no_errors(errors, "returning reader (frost)")
    ctx.close()

def test_newsletter_link(s, browser, base):
    # the newsletter box describes WPR's real newsletters and its button opens the signup page in a new tab,
    # standalone and inside an article embed (the tool's own analytics event fires too)
    signup = "https://wausaupilotandreview.com/sign-up/"
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather")
    ctx.route("https://wausaupilotandreview.com/**", lambda r: r.fulfill(status=200, content_type="text/html", body="<title>Subscribe for free</title>"))
    q = page.evaluate
    box = q("""() => { const a = document.getElementById('cta-news-link');
      return { text: document.querySelector('#cta-news .txt').textContent, href: a.href, target: a.target, rel: a.rel, config: CONFIG.newsletterUrl }; }""")
    s.check(box["href"] == signup and box["config"] == signup and box["target"] == "_blank" and "noopener" in box["rel"],
            f"newsletter: the button points at WPR's signup page and opens a new tab ({box})")
    s.check("every morning, afternoon or both" in box["text"] and "Frost warnings" not in box["text"] and "This week in the garden" not in box["text"],
            f"newsletter: the box describes the real newsletters, not a garden email ({box['text']})")
    q("() => { window.dataLayer = []; }")
    with ctx.expect_page() as pop:
        page.click("#cta-news-link")
    tab = pop.value
    tab.wait_for_load_state()
    s.check(tab.url == signup and q("window.dataLayer.some(e => e.event === 'newsletter_click')"),
            f"newsletter: clicking opens the signup page and counts the click ({tab.url})")
    s.no_errors(errors, "newsletter (standalone)")
    ctx.close()
    ctx = browser.new_context(viewport={"width": 1100, "height": 900})
    ctx.route("https://wausaupilotandreview.com/**", lambda r: r.fulfill(status=200, content_type="text/html", body="<title>Subscribe for free</title>"))
    ctx.route("https://api.weather.gov/**", lambda r: r.abort())
    ctx.route("https://fonts.googleapis.com/**", lambda r: r.fulfill(status=200, content_type="text/css", body=""))
    page = ctx.new_page()
    page.set_content(f'<iframe src="{base}/index.html#weather" style="width:900px;height:1600px;border:0" allow="clipboard-write; web-share"></iframe>')
    frame = page.frame_locator("iframe")
    frame.locator("#cta-news-link").wait_for()
    with ctx.expect_page() as pop:
        frame.locator("#cta-news-link").click()
    tab = pop.value
    tab.wait_for_load_state()
    s.check(tab.url == signup, f"newsletter: inside an article embed the button opens the signup page in a new tab ({tab.url})")
    ctx.close()

def test_steady_load(s, browser, base):
    # v1.37: main and the footer stay unpainted until the boot has built the tool; guide cards are drawn only near
    # the screen; the chart's scroll handler measures before it writes and runs once a frame
    ctx, page, errors, _ = open_page(browser, base, viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    st = q("""() => { const vis = s => getComputedStyle(document.querySelector(s)).visibility;
      const after = [document.documentElement.classList.contains('booting'), vis('main'), vis('#page-foot')];
      document.documentElement.classList.add('booting');
      const during = [vis('main'), vis('#page-foot'), vis('.masthead'), vis('#modal-back')];
      document.documentElement.classList.remove('booting');
      return { after, during }; }""")
    s.check(st["after"] == [False, "visible", "visible"] and st["during"] == ["hidden", "hidden", "visible", "visible"],
            f"load: main and the footer wait for the boot; the masthead and dialog never do ({st})")
    head = q("document.head.innerHTML.includes(\"classList.add('booting')\") && document.head.innerHTML.includes(\"addEventListener('load'\")")
    s.check(head, "load: the head marks the page as booting, with the load event as a backstop")
    q("() => showPanel('guides', false)")
    cards = q("""() => { const c = [...document.querySelectorAll('#guide-cards .pcard')], g = document.getElementById('guide-cards').getBoundingClientRect();
      return { cv: getComputedStyle(c[0]).contentVisibility, fit: c.every(x => { const r = x.getBoundingClientRect(); return r.left >= g.left - 1 && r.right <= g.right + 1; }),
               twoUp: Math.round(c[0].getBoundingClientRect().top) === Math.round(c[1].getBoundingClientRect().top) }; }""")
    s.check(cards["cv"] == "auto" and cards["fit"] and cards["twoUp"], f"guides: cards are drawn only near the screen, still two across on a phone ({cards})")
    last = q("() => { const c = [...document.querySelectorAll('#guide-cards .pcard')].at(-1); c.scrollIntoView(); return Math.round(c.querySelector('.art').getBoundingClientRect().height); }")
    s.check(last > 50, f"guides: a card scrolled into view draws its art ({last}px)")
    q("() => showPanel('calendar', false)")
    page.click('#cal-filters .fbtn[data-cat="all"]')
    calls = q("""async () => { let n = 0; const orig = window.markHiddenMonths; window.markHiddenMonths = () => { n++; orig(); };
      const w = document.querySelector('.cal-scroll');
      for (let i = 1; i <= 12; i++) { w.scrollLeft = i * 15; w.dispatchEvent(new Event('scroll')); }
      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
      window.markHiddenMonths = orig;
      return { n, cue: document.querySelector('#cal-grid .cal-back').hidden ? '' : document.querySelector('#cal-grid .cal-back .t').textContent }; }""")
    s.check(1 <= calls["n"] <= 2 and calls["cue"] != "", f"chart: a burst of scroll events updates the cue once a frame ({calls})")
    s.no_errors(errors, "steady load")
    ctx.close()

def test_keyboard_sr(s, browser, base):
    # v1.38: focus is never hidden or clipped, decorative arrows stay silent, and what changes out of sight is
    # announced (frost alerts, forecast retries, copies); dismissing the welcome note keeps focus
    ARROWS = """() => { const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT), bad = []; let n;
      while ((n = w.nextNode())) { const c = n.parentElement.closest('button, a'); if (n.nodeValue.includes('→') && c && !n.parentElement.closest('[aria-hidden="true"]')) bad.push(c.textContent.trim().slice(0, 40)); }
      return bad; }"""
    ctx, page, errors, _ = open_page(browser, base, viewport={"width": 1280, "height": 800})
    q = page.evaluate
    q("() => openModal('tomato', false)")
    page.wait_for_function("() => isModalOpen()")
    q("() => { const m = document.getElementById('modal-back'); m.scrollTop = m.scrollHeight; m.dispatchEvent(new Event('scroll')); }")
    page.wait_for_timeout(150)
    q("() => { const f = [...document.querySelectorAll('#modal button, #modal a, #modal summary, #modal textarea')].filter(e => e.getClientRects().length); f.at(-1).focus(); }")
    under = []
    for _ in range(14):
        page.keyboard.press("Shift+Tab")
        r = q("""() => { const a = document.activeElement, m = document.getElementById('modal'); if (!m.contains(a) || a.closest('.modal-bar') || !m.classList.contains('stuck')) return null;
          const bar = parseFloat(getComputedStyle(m).getPropertyValue('--bar-h')), r = a.getBoundingClientRect(); return r.top < bar - 1 ? [a.textContent.trim().slice(0, 30), Math.round(r.top)] : null; }""")
        if r:
            under.append(r)
    s.check(not under, f"keyboard: walking a long guide, focus never lands under its sticky close strip ({under})")
    s.check(not q(ARROWS), f"screen readers: arrows inside a guide are decoration ({q(ARROWS)})")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !isModalOpen()")
    page.focus("#tab-calendar")
    page.keyboard.press("ArrowRight")
    tab = q("""() => { const t = document.activeElement, st = getComputedStyle(t), b = document.querySelector('.tabs').getBoundingClientRect(), r = t.getBoundingClientRect(), o = parseFloat(st.outlineOffset) + parseFloat(st.outlineWidth);
      return r.top - o >= b.top - 0.5 && r.bottom + o <= b.bottom + 0.5 && st.outlineStyle === 'solid'; }""")
    s.check(tab, "keyboard: a tab's focus ring sits inside the tab bar instead of being clipped by it")
    page.keyboard.press("ArrowLeft")
    q("() => showPanel('guides', false)")
    page.keyboard.press("Shift")
    q("() => document.querySelector('.pcard .cardbtn').focus()")
    s.check(q("getComputedStyle(document.querySelector('.pcard')).outlineStyle") == "solid", "keyboard: a focused card is ringed as a whole")
    q("() => showPanel('calendar', false)")
    page.focus("#print-btn")
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    s.check(q("document.activeElement.id === 'page-foot' && getComputedStyle(document.activeElement).outlineStyle === 'solid'"),
            "keyboard: Skip past the calendar lands on the footer with a visible ring")
    page.keyboard.press("Shift")
    rings = q("""() => ['.brand', '.zone-about summary'].map(s => { const e = document.querySelector(s); e.focus(); return getComputedStyle(e).outlineStyle; })""")
    s.check(rings == ["solid", "solid"], f"keyboard: the brand link and the zone toggle wear the teal ring, not the browser's ({rings})")
    s.check(q("document.querySelector('.cal-group.pin .cal-group-h .sr-only') !== null"), "screen readers: the pinned group says its plants also appear below")
    dirs = q("""() => { const d = document.createElement('div'); d.innerHTML = lockupHTML({ name: 'Test Nursery', url: 'https://example.org', address: '1 Main St, Wausau', tagline: 'Plants — Wausau' }, 'Presented by', 'ask');
      const a = d.querySelector('a.dir'); return !!a && !!a.getAttribute('href') && !a.closest('a.lockup-main') && !d.querySelector('[role=button]'); }""")
    s.check(dirs, "keyboard: a sponsor's Directions is a link of its own, not a button inside a link")
    s.no_errors(errors, "keyboard + screen readers (desktop)")
    ctx.close()
    # a spring frost night for a returning reader: the alert is announced once; the note's and windows' arrows stay silent
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 28), low=34,
                                     storage={"wg:visit": json.dumps("2027-05-01T12:00:00"), "wg:favs": json.dumps(["broccoli"])})
    q = page.evaluate
    page.wait_for_function("() => document.getElementById('sr-live').textContent.length > 0")
    said = q("document.getElementById('sr-live').textContent")
    s.check(said.startswith("Frost possible tonight (34°F): hold off on tender crops"), f"screen readers: a frost alert that arrives with the forecast is announced ({said})")
    s.check(not q(ARROWS), f"screen readers: arrows in the masthead, note and windows are decoration ({q(ARROWS)})")
    page.keyboard.press("Shift")
    q("() => document.querySelector('#welcome .dismiss').focus()")
    page.keyboard.press("Enter")
    s.check(q("document.activeElement.classList.contains('deck')"), "keyboard: dismissing the welcome note moves focus to the deck that takes its place")
    s.no_errors(errors, "keyboard + screen readers (frost night)")
    ctx.close()
    # "Try again": focus and an announcement either way
    ctx, page, errors, calls = open_page(browser, base, nws="fail")
    ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
    q = page.evaluate
    page.click("#tab-weather")
    page.focus("#wx-retry")
    page.keyboard.press("Enter")
    page.wait_for_function("() => document.getElementById('sr-live').textContent.startsWith('Live forecast unavailable')", timeout=15000)
    s.check(q("document.activeElement.id") == "wx-retry", "keyboard: a failed retry puts focus on the new Try again button")
    calls["mode"] = "ok"
    page.keyboard.press("Enter")
    page.wait_for_function("() => document.getElementById('sr-live').textContent === 'Forecast updated.'", timeout=15000)
    s.check(q("document.activeElement.classList.contains('wx-h')"), "keyboard: a successful retry puts focus on the forecast's heading")
    page.click("#tab-ask")
    page.click("#ask-copy-addr")
    page.wait_for_function("() => /copied|blocked|available/i.test(document.getElementById('sr-live').textContent)")
    s.check(True, "screen readers: copying the address is announced")
    s.no_errors(errors, "keyboard + screen readers (retry)", allow=("Failed to load resource",))
    ctx.close()
    # phone: the scrolling color key is a focus stop with the teal ring
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), viewport={"width": 375, "height": 812}, mobile=True)
    page.focus('#cal-head [data-view="list"]')
    page.keyboard.press("Tab")
    key = page.evaluate("() => { const a = document.activeElement; return a.classList.contains('legend') ? [a.getAttribute('aria-label'), getComputedStyle(a).outlineStyle] : null; }")
    # browsers that make scroll areas keyboard-focusable stop on the key; when they do, it's named and ringed
    s.check(key in (None, ["Color key", "solid"]), f"keyboard: the phone's scrolling color key, when it takes focus, is named and wears the teal ring ({key})")
    ctx.close()

def test_touch(s, browser, base):
    # v1.39: hover styles only for a mouse or trackpad (on touch a tapped element kept its hover look), no tap flash,
    # taps without the double-tap wait, no label selection on long-press, scroll containment, theme-color per scheme
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    ungated = q("""() => { const bad = [];
      const walk = (rules, gated) => { for (const r of rules) {
        if (r instanceof CSSMediaRule) walk(r.cssRules, gated || /hover:\\s*hover/.test(r.conditionText || r.media.mediaText));
        else if (r.selectorText && r.selectorText.includes(':hover') && !gated) bad.push(r.selectorText); } };
      for (const sh of document.styleSheets) { try { walk(sh.cssRules, false); } catch (e) {} }
      return bad; }""")
    s.check(not ungated, f"touch: every hover style waits for a mouse or trackpad ({ungated[:4]})")
    s.check(q("matchMedia('(hover: hover) and (pointer: fine)').matches") is False, "touch: a phone doesn't get the hover styles")
    st = q("""() => { const cs = s => getComputedStyle(document.querySelector(s));
      return { flash: getComputedStyle(document.documentElement).webkitTapHighlightColor,
               manip: ['#cal-filters .fbtn', '#cal-grid .cal-name', '.tab', '#guide-cards .pcard', 'footer a'].map(s => cs(s).touchAction),
               select: [cs('#cal-filters .fbtn').userSelect, cs('.tab').userSelect, cs('#cal-grid .cal-name').userSelect, cs('.panel .sub').userSelect],
               modal: cs('#modal-back').overscrollBehaviorY, strips: ['.cal-scroll', '#cal-filters .chips', '.legend', '.tabs'].map(s => cs(s).overscrollBehaviorX),
               page: getComputedStyle(document.documentElement).overscrollBehaviorY,
               theme: [...document.querySelectorAll('meta[name=theme-color]')].map(m => [m.media, m.content]) }; }""")
    s.check(st["flash"] in ("rgba(0, 0, 0, 0)", "transparent"), f"touch: no gray flash on tap ({st['flash']})")
    s.check(all(v == "manipulation" for v in st["manip"]), f"touch: controls answer a tap at once, without the double-tap-zoom wait ({st['manip']})")
    s.check(st["select"][:3] == ["none", "none", "none"] and st["select"][3] != "none", f"touch: holding a control doesn't select its label; reading text stays selectable ({st['select']})")
    s.check(st["modal"] == "contain" and all(v == "contain" for v in st["strips"]) and st["page"] == "auto",
            f"touch: the guide and the sideways strips keep their scroll; the page keeps pull-to-refresh ({st['modal']}, {st['strips']}, {st['page']})")
    s.check(st["theme"] == [["(prefers-color-scheme: light)", "#ffffff"], ["(prefers-color-scheme: dark)", "#1a1a19"]],
            f"touch: the browser bar matches the masthead in light and dark ({st['theme']})")
    s.no_errors(errors, "touch")
    ctx.close()
    # a mouse still gets hover; an embedded (forced-light) page keeps a light browser bar
    ctx, page, errors, _ = open_page(browser, base)
    s.check(page.evaluate("matchMedia('(hover: hover) and (pointer: fine)').matches") is True, "touch: a mouse still gets the hover styles")
    ctx.close()
    ctx = browser.new_context(viewport={"width": 900, "height": 900})
    ctx.route("https://api.weather.gov/**", lambda r: r.abort())
    page = ctx.new_page()
    page.set_content(f'<iframe src="{base}/index.html" style="width:860px;height:800px;border:0"></iframe>')
    frame = page.frame_locator("iframe")
    frame.locator("#cal-grid :is(.cal-row, .cal-trow)").first.wait_for()
    forced = page.frames[1].evaluate("[...document.querySelectorAll('meta[name=theme-color]')].map(m => m.content)")
    s.check(forced == ["#ffffff", "#ffffff"], f"touch: a forced-light (embedded) page keeps a light browser bar ({forced})")
    ctx.close()

def test_links_and_address(s, browser, base):
    # v1.40: what opens a guide or switches a tab is a real link (Ctrl/Cmd-click, a middle click, and "Open in new tab"
    # work; a plain click stays in the page), and the address keeps the calendar's filter and view and the guides'
    # filter and search, so a reload, a bookmark, or a copied link opens on the same view
    may = central(2027, 5, 20)
    ctx, page, errors, _ = open_page(browser, base, path="/index.html?ref=story", when=may, low=30,
                                     storage={"wg:visit": json.dumps("2027-04-01T12:00:00")})
    q = page.evaluate
    # new tabs aren't stubbed: they load offline, without a forecast
    ctx.route("https://api.weather.gov/**", lambda r: r.abort())
    ctx.route("https://fonts.googleapis.com/**", lambda r: r.fulfill(status=200, content_type="text/css", body=""))
    links = q("""() => [...document.querySelectorAll('#cal-grid [data-open], #guide-cards .cardbtn, #wx-windows [data-open], #ask-samples [data-open]')]
      .map(el => [el.tagName, el.getAttribute('href'), el.dataset.open, el.getAttribute('tabindex')])""")
    bad = [x for x in links if x[0] != "A" or x[1] != f"#plant/{x[2]}" or x[3] != "0"]
    s.check(len(links) > 150 and not bad, f"links: every guide opener is a link to its guide, in the Tab order ({len(links)}; {bad[:3]})")
    go = q("() => [...document.querySelectorAll('[data-goto]')].map(a => [a.tagName, a.getAttribute('href'), a.getAttribute('tabindex')])")
    s.check(go == [["A", "#weather", "0"]] * 2, f"links: the frost line's and the welcome note's arrows to This Week are links ({go})")
    s.check(q("document.querySelectorAll('[role=button]').length") == 0, "links: no stand-in buttons left (calendar names were divs acting as buttons)")
    page.click("#tab-guides")
    hit = q("""() => { const c = document.querySelector('.pcard[data-open=kale]'); c.scrollIntoView({block: 'center'});
      const at = el => { const r = el.getBoundingClientRect(); return document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2); };
      return [at(c.querySelector('.art')).matches('.cardbtn'), at(c.querySelector('.meta')).matches('.cardbtn'), at(c.querySelector('.star')).matches('.star')]; }""")
    s.check(hit == [True, True, True], f"links: the whole card is its guide's link, with the star still on top ({hit})")
    # what the page itself decides: a modified click (Ctrl, Cmd, Shift, a middle button) is left to the browser, which
    # opens a new tab or window, on every kind of guide and tab link; a spy on window sees the verdict, then stops the
    # synthetic click from navigating
    fire = """([sel, init]) => { let seen = null; const spy = e => { seen = e.defaultPrevented; e.preventDefault(); };
      window.addEventListener('click', spy);
      document.querySelector(sel).dispatchEvent(new MouseEvent('click', Object.assign({ bubbles: true, cancelable: true, view: window }, init)));
      window.removeEventListener('click', spy);
      return [seen, isModalOpen()]; }"""
    for sel in ('.cardbtn[data-open="kale"]', '#cal-grid .cal-group:not(.pin) .cal-name[data-open="dill"]', '#wx-windows .task [data-open]',
                '#ask-samples [data-open]', '#season-pulse [data-goto]', '#welcome [data-goto]'):
        mods = [q(fire, [sel, init]) for init in ({"ctrlKey": True}, {"metaKey": True}, {"shiftKey": True}, {"button": 1})]
        s.check(all(m == [False, False] for m in mods), f"links: a modified click on {sel} is left to the browser ({mods})")
    # and one real Ctrl-click, end to end: a guide in a background tab (a busy machine gets a second try at the tab)
    for attempt in range(2):
        try:
            with ctx.expect_page(timeout=15000) as pop:
                page.click('.cardbtn[data-open="kale"]', modifiers=["Control"])
            break
        except Exception:
            if attempt:
                raise
    tab = pop.value
    # a background tab draws no frames and runs throttled timers: bring it forward to check it (it opened behind, which
    # is what was being tested), poll on a timer, and give this page the front back when it closes
    tab.bring_to_front()
    tab.wait_for_function("() => typeof isModalOpen === 'function' && isModalOpen()", polling=250)
    s.check(tab.url.endswith("/index.html?ref=story#plant/kale") and tab.evaluate("document.getElementById('modal-title').textContent") == "Kale",
            f"links: Ctrl/Cmd-click on a card opens its guide in a new tab ({tab.url})")
    s.check(not q("isModalOpen()") and page.url.endswith("#guides"), f"links: ...and leaves this page as it was ({page.url})")
    tab.close()
    page.bring_to_front()
    page.click("#tab-calendar")

    # the address
    page.click('#cal-filters .fbtn[data-cat="veg"]')
    page.click('#cal-filters .fbtn[data-view="list"]')
    s.check(page.url.endswith("/index.html?ref=story&calendar=vegetables&view=list#calendar"),
            f"address: the calendar's filter and view join the address, beside its own parameters ({page.url})")
    page.click("#tab-guides")
    page.click('#guide-filters .fbtn[data-cat="herb"]')
    page.fill("#guide-search", "basil")
    page.wait_for_function("() => location.search.includes('q=basil')")
    s.check(page.url.endswith("?ref=story&calendar=vegetables&view=list&guides=herbs&q=basil#guides"), f"address: so do the guides' filter and search ({page.url})")
    page.click('.cardbtn[data-open="basil"]')
    page.wait_for_function("() => isModalOpen()")
    s.check("&q=basil#plant/basil" in page.url, f"address: an open guide keeps the view behind it ({page.url})")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !isModalOpen()")
    s.check(page.url.endswith("&q=basil#guides"), f"address: closing the guide returns to the same view ({page.url})")
    page.reload()
    page.wait_for_function("() => document.querySelectorAll('.pcard').length > 0")
    st = q("""() => ({ panel: currentPanel, cal: document.querySelector('#cal-filters .fbtn.on[data-cat]').dataset.cat,
      list: document.querySelector('.cal-wrap').classList.contains('is-list'),
      rows: [...document.querySelectorAll('#cal-grid .cal-trow .nm')].every(n => PLANT_BY_ID[n.dataset.open].cat === 'veg'),
      guides: document.querySelector('#guide-filters .fbtn.on').dataset.cat, box: document.getElementById('guide-search').value,
      cards: [...document.querySelectorAll('#guide-cards .pcard:not([hidden])')].map(c => c.dataset.open).sort().join(),
      want: PLANTS.filter(p => p.cat === 'herb' && [p.name, p.latin, p.desc, p.tip, p.warn || ''].some(t => t.toLowerCase().includes('basil'))).map(p => p.id).sort().join() })""")
    s.check(st["panel"] == "guides" and st["cal"] == "veg" and st["list"] and st["rows"] and st["guides"] == "herb" and st["box"] == "basil"
            and "basil" in st["cards"] and st["cards"] == st["want"], f"address: a reload opens on the same tab, filters, view, and search ({st})")
    page.click('#guide-filters .fbtn[data-cat="all"]')
    page.fill("#guide-search", "")
    page.wait_for_function("() => !location.search.includes('q=')")
    page.click("#tab-calendar")
    page.click('#cal-filters .fbtn[data-cat="all"]')
    page.click('#cal-filters .fbtn[data-view="chart"]')
    s.check(page.url.endswith("/index.html?ref=story#calendar"), f"address: back on the defaults, only the page's own parameters remain ({page.url})")

    # sharing: the view, except "My garden" (it lives on this device); a guide's link, reminders, and submissions: none
    page.click('#cal-filters .fbtn[data-cat="fav"]')
    page.click("#tab-guides")
    page.click('#guide-filters .fbtn[data-cat="herb"]')
    u = q("() => [location.search, shareUrl(), ownUrl(), toolUrl(), buildICS(new Date(2027, 4, 20)).ics.replace(/\\r\\n /g, '')]")
    s.check(u[0] == "?ref=story&calendar=my-plants&guides=herbs" and u[1] == base + "/index.html?ref=story&guides=herbs#guides",
            f"share: a shared link keeps the view but not My garden ({u[0]} -> {u[1]})")
    s.check(u[2] == base + "/index.html?ref=story" and u[3] == u[2] and f"URL:{u[2]}\r\n" in u[4],
            f"share: a guide's own link and the reminders point to the tool without the view ({u[2]}, {u[3]})")

    # This Week's "See all N open in the calendar" is a link to that view; a plain click switches in place
    page.click("#tab-weather")
    see = q("() => { const a = document.querySelector('#wx-windows [data-see-open]'); return a && [a.tagName, a.getAttribute('href'), a.getAttribute('tabindex')]; }")
    s.check(see == ["A", "?calendar=open-now#calendar", "0"], f"links: This Week's See all is a link to the calendar's Open now view ({see})")
    page.click("#wx-windows [data-see-open]")
    s.check(q("[currentPanel, calCat]") == ["calendar", "now"] and page.url.endswith("?ref=story&calendar=open-now&guides=herbs#calendar"),
            f"links: ...and a plain click switches the calendar in place ({page.url})")

    # hand-made links: chip names or short keys, any case; anything else is ignored and dropped
    page.goto(base + "/index.html?calendar=HERB&view=List#calendar")
    hm = q("() => [calCat, document.querySelector('.cal-wrap').classList.contains('is-list'), location.search]")
    s.check(hm == ["herb", True, "?calendar=herbs&view=list"], f"address: a hand-made link opens that view, and the address settles on the chip's name ({hm})")
    page.goto(base + "/index.html?calendar=constructor&view=sideways&guides=now-and-next&q=%20&ref=x#guides")
    hm = q("() => [calCat, calView, guideCat, location.search, location.hash, currentPanel]")
    s.check(hm == ["all", "chart", "all", "?ref=x", "#guides", "guides"], f"address: unknown values are ignored and dropped ({hm})")
    page.goto(base + "/index.html?calendar=now-and-next")
    s.check(q("[calCat, location.search]") == ["all", ""], "address: Now & next, the phone and article list, isn't forced on a desktop")
    s.no_errors(errors, "links and address")
    ctx.close()

    # a phone: Now & next is its default, so it stays out of the address; a chosen view survives a reload
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 5), viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    s.check(q("[calCat, document.querySelector('.cal-wrap').classList.contains('is-list'), location.search]") == ["short", True, ""],
            "address (phone): October's short Now & next list, the phone's default, leaves the address clean")
    page.click('#cal-head .fbtn[data-view="chart"]')
    s.check(page.url.endswith("/index.html?view=chart"), f"address (phone): picking Chart over the short list is kept ({page.url})")
    page.reload()
    page.wait_for_function("() => document.querySelectorAll('#cal-grid .cal-row').length > 0")
    s.check(q("[calCat, document.querySelector('.cal-wrap').classList.contains('is-list')]") == ["short", False], "address (phone): ...through a reload")
    page.click('#cal-filters .fbtn[data-cat="all"]')
    s.check(page.url.endswith("/index.html?calendar=all"), f"address (phone): All is kept; Chart is All's own view, so it drops out ({page.url})")
    s.no_errors(errors, "links and address (phone)")
    ctx.close()

    # an article can embed one view: ?calendar=herbs on the frame's src
    ctx = browser.new_context(viewport={"width": 900, "height": 900}, timezone_id=TZ)
    ctx.route("https://api.weather.gov/**", lambda r: r.abort())
    ctx.route("https://fonts.googleapis.com/**", lambda r: r.fulfill(status=200, content_type="text/css", body=""))
    page = ctx.new_page()
    page.set_content(f'<iframe src="{base}/index.html?calendar=herbs#calendar" style="width:860px;height:800px;border:0"></iframe>')
    page.frame_locator("iframe").locator("#cal-grid [data-open]").first.wait_for()
    emb = page.frames[1].evaluate("() => [calCat, [...document.querySelectorAll('#cal-grid [data-open]')].every(n => PLANT_BY_ID[n.dataset.open].cat === 'herb'), document.body.classList.contains('embedded')]")
    s.check(emb == ["herb", True, True], f"address: an article can embed one view of the calendar ({emb})")
    ctx.close()

def test_forms(s, browser, base):
    # v1.41: every field names itself and says what the browser may fill, placeholders end with an ellipsis, and
    # nothing a reader writes is lost: the Ask question is kept on the device until it goes out, a Community Garden
    # post survives closing its dialog, and where writing can't be kept, leaving the page asks first
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    leaving = "() => { const ev = new Event('beforeunload', { cancelable: true }); dispatchEvent(ev); return ev.defaultPrevented; }"
    a = q("""() => { const at = (id, ...names) => names.map(n => document.getElementById(id).getAttribute(n));
      return { search: at('guide-search', 'name', 'autocomplete', 'enterkeyhint'), q: at('ask-q', 'name', 'autocomplete'),
               name: at('ask-name', 'autocomplete', 'autocapitalize'), where: at('ask-where', 'autocomplete', 'autocapitalize'),
               email: at('ask-email', 'type', 'autocomplete', 'spellcheck', 'autocapitalize') }; }""")
    s.check(a == {"search": ["q", "off", "search"], "q": ["question", "off"], "name": ["name", "words"], "where": ["address-level2", "words"],
                  "email": ["email", "email", "false", "none"]},
            f"forms: each field names itself and says what the browser may fill; email skips spellcheck and capitals ({a})")
    page.evaluate("() => openModal('tomato', false)")
    s.check(q("['name', 'autocomplete'].map(n => document.getElementById('plant-note').getAttribute(n))") == ["note", "off"], "forms: a guide's notes are never autofilled")
    page.keyboard.press("Escape")
    q("() => { CONFIG.prototype = true; applyPrototype(); renderPosts(); }")
    page.click("#tab-community")
    page.click("#share-btn")
    sh = q("""() => ({ where: document.getElementById('sh-where').getAttribute('autocomplete'), cap: document.getElementById('sh-cap').getAttribute('autocomplete'),
      who: document.getElementById('sh-who').getAttribute('autocapitalize'), comment: [...document.querySelectorAll('.cform input')].every(i => i.name === 'comment' && i.autocomplete === 'off'),
      unnamed: [...document.querySelectorAll('input:not([type=checkbox]):not([type=hidden]), textarea, select')].filter(el => !el.name).map(el => el.id || el.className),
      holders: [...document.querySelectorAll('[placeholder]')].map(el => el.placeholder).filter(p => !p.includes('…')) })""")
    s.check(sh["where"] == "address-level2" and sh["cap"] == "off" and sh["who"] == "words" and sh["comment"] and not sh["unnamed"],
            f"forms: the Community Garden's fields follow suit, and no field goes unnamed ({sh})")
    s.check(not sh["holders"], f"forms: every placeholder ends with an ellipsis, an example to continue ({sh['holders']})")

    # a Community Garden post survives closing its dialog; it lives only in the page, so leaving asks first
    page.fill("#sh-cap", "Half-finished caption")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !isModalOpen()")
    s.check(q(leaving), "forms: leaving with an unposted Community Garden caption asks first")
    page.click("#share-btn")
    s.check(q("document.getElementById('sh-cap').value") == "Half-finished caption", "forms: closing the share dialog keeps what was typed")
    page.fill("#sh-who", "Pat M.")
    page.fill("#sh-where", "Weston")
    page.click("#share-form button[type=submit]")
    page.wait_for_function("() => !isModalOpen()")
    page.click("#share-btn")
    s.check(q("document.getElementById('sh-cap').value") == "" and not q(leaving), "forms: once posted, the dialog opens empty and leaving doesn't ask")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !isModalOpen()")

    # the Ask question is kept on this device as it's typed, put back on the next visit, and cleared once it goes out
    page.click("#tab-ask")
    s.check(q("document.getElementById('ask-draft').hidden"), "ask draft: no note when there's nothing saved")
    page.fill("#ask-q", "Why do my peppers drop their flowers?")
    page.wait_for_function("() => (localStorage.getItem('wg:ask-draft') || '').includes('peppers')")
    s.check(not q(leaving), "ask draft: a question the device keeps doesn't hold up leaving the page")
    page.reload()
    page.wait_for_function("() => document.querySelectorAll('.pcard').length > 0")
    page.click("#tab-ask")
    d = q("() => [document.getElementById('ask-q').value, document.getElementById('ask-draft').hidden, document.getElementById('ask-draft').textContent]")
    s.check(d[0] == "Why do my peppers drop their flowers?" and d[1] is False and "saved on this device" in d[2],
            f"ask draft: after a reload the unsent question is back, and the form says why ({d})")
    page.click("#ask-draft-clear")
    d = q("() => [document.getElementById('ask-q').value, document.getElementById('ask-draft').hidden, localStorage.getItem('wg:ask-draft'), document.activeElement.id]")
    s.check(d == ["", True, None, "ask-q"], f"ask draft: Clear it empties the box and forgets the draft ({d})")
    q("() => askAbout('tomato')")
    page.wait_for_timeout(450)
    s.check(q("[document.getElementById('ask-q').value, localStorage.getItem('wg:ask-draft')]") == ["Tomato: ", None],
            "ask draft: a guide's 'Tomato: ' start alone isn't saved as writing")
    page.fill("#ask-q", "Tomato: when do I pinch suckers?")
    page.fill("#ask-name", "Pat M.")
    page.wait_for_function("() => (localStorage.getItem('wg:ask-draft') || '').includes('suckers')")
    q("""() => { window.__mailto = null; const orig = HTMLAnchorElement.prototype.click;
      HTMLAnchorElement.prototype.click = function () { if (this.href.startsWith('mailto:')) { window.__mailto = this.href; return; } return orig.call(this); }; }""")
    page.click("#ask-form button[type=submit]")
    kept = q("() => { const d = JSON.parse(localStorage.getItem('wg:ask-draft') || 'null'); return [!!window.__mailto, d && d.q, !!(d && d.handed)]; }")
    s.check(kept == [True, "Tomato: when do I pinch suckers?", True], f"ask draft: handed to the email app, the question is kept, marked as handed off ({kept})")
    page.click("#ask-again")
    s.check(q("document.getElementById('ask-q').value") == "Tomato: when do I pinch suckers?" and q("document.getElementById('ask-draft').hidden"),
            "ask draft: Back to the form still has the question, without the saved-draft note")
    s.no_errors(errors, "forms")
    ctx.close()

    # a draft over two weeks old is forgotten; a tampered one is ignored
    old = int(FIXED.timestamp() * 1000) - 15 * 86400000
    for label, val in (("old", json.dumps({"q": "From last month", "plant": "tomato", "at": old})), ("number", "5"), ("wrong type", '{"q":5,"at":1}'), ("garbage", "{{{")):
        ctx, page, errors, _ = open_page(browser, base, storage={"wg:ask-draft": val})
        page.click("#tab-ask")
        d = page.evaluate("() => [document.getElementById('ask-q').value, document.getElementById('ask-draft').hidden]")
        s.check(d == ["", True], f"ask draft: a {label} draft isn't put back ({d})")
        if label == "old":
            s.check(page.evaluate("localStorage.getItem('wg:ask-draft')") is None, "ask draft: and the stale one is forgotten")
        s.no_errors(errors, f"ask draft ({label})")
        ctx.close()

    # where this browser keeps nothing, leaving with an unsent question asks first
    ctx, page, errors, _ = open_page(browser, base)
    page.add_init_script("Object.defineProperty(window, 'localStorage', { get() { throw new DOMException('blocked', 'SecurityError'); } });")
    page.reload()
    page.wait_for_function("() => document.querySelectorAll('.pcard').length > 0")
    page.click("#tab-ask")
    s.check(page.evaluate("store.available") is False, "ask draft (no storage): the page knows it can't keep anything")
    page.fill("#ask-q", "Can I grow figs here?")
    page.wait_for_timeout(450)
    s.check(page.evaluate(leaving), "ask draft (no storage): leaving with an unsent question asks first")
    page.fill("#ask-q", "")
    page.wait_for_timeout(450)
    s.check(not page.evaluate(leaving), "ask draft (no storage): an empty form lets the reader go")
    s.no_errors(errors, "ask draft (no storage)")
    ctx.close()

def test_locale(s, browser, base):
    # v1.42: dates come from Intl in the page's language (U.S. English, like the copy around them), never from typed
    # lists or the browser's language; names a translation tool would mangle are marked translate="no"
    src = (ROOT / "index.html").read_text(encoding="utf-8")
    s.check(not re.search(r"\[\s*'(Jan|Mar)'\s*,|'January'|'Sept?'\s*,\s*'Oct'|toLocale(Date|Time)?String\(", src),
            "locale: no month names typed into the code, and no date formatted in the browser's language")
    seen = {}
    for loc in ("en-US", "de-DE"):
        ctx, page, errors, _ = open_page(browser, base, locale=loc)
        q = page.evaluate
        q("() => window.dispatchEvent(new Event('beforeprint'))")
        seen[loc] = q("""() => ({ lang: navigator.language, dateline: document.getElementById('dateline-date').textContent,
          front: document.getElementById('front-date').textContent, months: MONTHS.join(),
          axis: [...document.querySelectorAll('#cal-grid .cal-months')[0].children].slice(1, 9).map(d => d.textContent).join(),
          when: [...document.querySelectorAll('#guide-cards .pcard .when .wd')].slice(0, 4).map(e => e.textContent).join(' | '),
          bar: document.querySelector('.cal-bar').getAttribute('aria-label') || document.querySelector('.cal-group:not(.pin) .sr-only').textContent,
          src: document.querySelector('#wx-forecast .wx-src').textContent, tasks: document.querySelector('#wx-tasks h3').firstChild.textContent,
          print: document.getElementById('print-note').textContent, ics: (FAVS.add('peony'), buildICS(new Date(2026, 8, 24))).ics.replace(/\\r\\n /g, '').match(/DESCRIPTION:Peony[^\\r]*/)[0] })""")
        s.no_errors(errors, f"locale ({loc})")
        ctx.close()
    en, de = seen["en-US"], seen["de-DE"]
    s.check(de["lang"] == "de-DE", f"locale: the second run really is a German browser ({de['lang']})")
    s.check(en["dateline"] == "Thursday, September 24, 2026" and en["front"] == en["dateline"] and en["months"] == "Mar,Apr,May,Jun,Jul,Aug,Sep,Oct"
            and en["tasks"] == "This September in the garden" and "printed September 24, 2026 · The Wausau Grower" in en["print"]
            and re.search(r"updated Thu \d{1,2}:\d{2} (AM|PM)\.", en["src"]), f"locale: dates read as before, now from Intl ({en})")
    same = [k for k in en if k != "lang" and en[k] != de[k]]
    s.check(not same, f"locale: a German browser gets the same English dates in every place ({[(k, de[k]) for k in same][:3]})")

    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    q("() => openModal('tomato', false)")
    no = q("""() => { const ok = sel => [...document.querySelectorAll(sel)].length > 0 && [...document.querySelectorAll(sel)].every(el => el.closest('[translate=no]'));
      return { wordmark: ok('.brand .wordmark'), title: ok('.mast-title h1'), latin: ok('#guide-cards .latin') && ok('#modal .latin'),
               foot: ok('.fb-name') && ok('.ver') && [...document.querySelectorAll('#foot-about [translate=no]')].map(e => e.textContent).join() === 'The Wausau Grower,Wausau Pilot & Review',
               nws: [...document.querySelectorAll('footer [translate=no]')].some(e => e.textContent === 'api.weather.gov'),
               samples: [...document.querySelectorAll('#ask-samples .by [translate=no]')].every(e => e.textContent === 'The Wausau Grower'),
               inbox: (document.querySelector('#ask-how [translate=no]') || {}).textContent,
               names: [...document.querySelectorAll('#guide-cards h3, #cal-grid .cal-name, #modal-title')].some(el => el.closest('[translate=no]')) }; }""")
    s.check(no["wordmark"] and no["title"] and no["latin"] and no["foot"] and no["nws"] and no["samples"] and no["inbox"] == "aamgncwi@gmail.com",
            f"translate: WPR's name, the tool's name, Latin names, and the web and email addresses are left as they are ({no})")
    s.check(not no["names"], "translate: plant names and the copy around them still translate")
    s.no_errors(errors, "translate")
    ctx.close()

def test_typography(s, browser, base):
    # v1.43: curly apostrophes and quotes wherever a reader can see or hear them (every panel, all 79 guides, the
    # sources page), inches spelled out, WPR's name never split at its ampersand (a no-wrap span, so its spaces stay
    # plain), a number and its unit kept together, the guide key's dates on tabular figures, and balanced headings
    scan = """(root) => { const bad = [];
      const tw = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, { acceptNode: n => n.parentElement && !n.parentElement.closest('script, style, noscript') ? 1 : 2 });
      let n; while ((n = tw.nextNode())) if (/['"]|\\.\\.\\./.test(n.nodeValue) || (/Pilot &|& Review/.test(n.nodeValue) && getComputedStyle(n.parentElement).whiteSpace !== 'nowrap'))
        bad.push(n.nodeValue.trim().slice(0, 70));
      root.querySelectorAll('[title], [placeholder], [alt]').forEach(el => ['title', 'placeholder', 'alt'].forEach(a => {
        const v = el.getAttribute(a); if (v && /['"]/.test(v)) bad.push(a + ': ' + v.slice(0, 60)); }));
      return bad; }"""
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    q("() => { CONFIG.prototype = true; applyPrototype(); renderPosts(); renderAsk(); }")
    bad = q(f"() => ({scan})(document.body)")
    guides = q(f"() => {{ const out = []; for (const p of PLANTS) {{ openModal(p.id, false); out.push(...({scan})(document.getElementById('modal')).map(t => p.id + ': ' + t)); }} closeModalUI(); return out; }}")
    s.check(not bad, f"typography: no straight quotes, three-dot ellipses, or breakable WPR names in the page ({bad[:4]})")
    s.check(not guides, f"typography: none in any of the 79 guides either ({guides[:4]})")
    data = q("() => PLANTS.flatMap(p => ['spacing', 'water', 'tip', 'desc', 'warn', 'days'].map(k => p[k] || '')).filter(v => /[\"']/.test(v))")
    s.check(not data, f"typography: the plant data writes inches out, with curly apostrophes ({data[:3]})")
    q("() => openModal('tomato', false)")
    spec = q("() => [...document.querySelectorAll('#modal .spec .v')].map(v => v.textContent)")
    s.check("24–36\u00a0inches" in spec and "1–2\u00a0inches per week, consistent" in spec, f"typography: a number and its unit stay on one line ({spec})")
    st = q("""() => ({ title: document.title, h2: getComputedStyle(document.querySelector('.panel h2')).textWrapStyle,
      h3: getComputedStyle(document.querySelector('#modal h3')).textWrapStyle, p: getComputedStyle(document.querySelector('.panel .sub')).textWrapStyle,
      key: getComputedStyle(document.querySelector('#modal .mc-key .v')).fontVariantNumeric, phone: getComputedStyle(document.querySelector('.fb-name .nw')).whiteSpace })""")
    s.check(st["h2"] == "balance" and st["h3"] == "balance" and st["p"] == "pretty", f"typography: headings balance their lines; paragraphs avoid one-word last lines ({st})")
    s.check(st["key"] == "tabular-nums" and st["phone"] == "nowrap", f"typography: the guide key's dates line up; the footer's phone number stays whole ({st})")
    s.check("\u00a0" not in st["title"], f"typography: the browser tab's title keeps plain spaces ({st['title']!r})")
    s.no_errors(errors, "typography")
    page.goto(base + "/sources.html")
    bad = q(f"() => ({scan})(document.body)")
    s.check(not bad, f"typography: the sources page too ({bad[:4]})")
    ctx.close()

AXIS_JS = """() => {
  const lab = document.querySelector('#cal-grid .cal-months .rowlab').getBoundingClientRect().right;
  const wr = document.querySelector('.cal-scroll').getBoundingClientRect().right;
  const row = document.querySelector('#cal-grid .cal-months'), track = document.querySelector('#cal-grid .cal-row .cal-track');
  const x = sel => { const e = track.querySelector(sel); return e ? e.getBoundingClientRect().left : null; };
  const box = e => { const r = e.getBoundingClientRect(); return { text: e.textContent, l: r.left, r: r.right, shown: getComputedStyle(e).visibility !== 'hidden' }; };
  return { lab, wr, lines: [x('[data-frost=last]'), x('[data-frost=first]')], today: x('[data-today]'),
    tags: [...row.querySelectorAll('.axis-marks .am')].map(box), months: [...row.querySelectorAll('.mn')].map(box) };
}"""


def axis_problems(a):
    """what's wrong with a month row's labels: a visible frost line without a tag, a tag under the names, past the
    card's edge, or over Today, and a month name cut by the names or crowding the next one"""
    bad = []
    today = next((t for t in a["tags"] if t["text"] == "Today"), None)
    for i, x in enumerate(a["lines"]):
        t = a["tags"][i]
        if a["lab"] + 2 < x < a["wr"] - 2 and not t["shown"]:
            bad.append(f"frost line at {x:.0f} has no tag")
        if t["shown"]:
            if t["l"] < a["lab"] - 1 or t["r"] > a["wr"] + 1:
                bad.append(f"'{t['text']}' at {t['l']:.0f}-{t['r']:.0f} is cut ({a['lab']:.0f}-{a['wr']:.0f})")
            if today and today["shown"] and t["l"] < today["r"] and t["r"] > today["l"]:
                bad.append(f"'{t['text']}' overlaps Today")
            if a["today"] is not None and t["l"] - 2 < a["today"] < t["r"] + 2:
                bad.append(f"'{t['text']}' crosses the Today line")
    shown = [m for m in a["months"] if m["shown"]]
    for m in shown:
        if m["l"] < a["lab"] - 1:
            bad.append(f"month '{m['text']}' is cut by the names")
    for m, n in zip(shown, shown[1:]):
        if n["l"] - m["r"] < 8:
            bad.append(f"months '{m['text']}' and '{n['text']}' crowd each other")
    return bad


def test_phone_chart_and_status(s, browser, base):
    # v1.45: on a phone chart scrolled to today, every frost line in view keeps a tag (its far side, or "Frost"), and
    # month names never show cut ("IAY") or crowded ("APR MAY"); a line scrolled out of view loses its tag
    for w in (375, 430):
        for (y, m, d) in [(2027, 5, 12), (2027, 5, 20), (2027, 5, 26), (2027, 6, 3), (2027, 7, 15), (2026, 9, 15), (2026, 10, 6)]:
            ctx, page, errors, _ = open_page(browser, base, path="/index.html?calendar=all", when=central(y, m, d),
                                             viewport={"width": w, "height": 812}, mobile=True)
            page.wait_for_timeout(150)
            a = page.evaluate(AXIS_JS)
            bad = axis_problems(a)
            s.check(not bad, f"phone chart {w}px {m}/{d}: the frost lines and months are labeled cleanly ({bad})")
            if (m, d) == (5, 20) and w == 375:
                s.check(a["tags"][0]["shown"] and a["tags"][0]["text"] in ("Frost", "~May 15 frost"),
                        f"phone chart: the May 15 line keeps a tag when today is just past it ({a['tags'][0]})")
            if (m, d) == (7, 15):
                s.check(not a["tags"][0]["shown"] and not a["tags"][1]["shown"] and a["tags"][2]["shown"],
                        f"phone chart: lines out of view lose their tags, Today keeps its own ({[t['shown'] for t in a['tags']]})")
            s.no_errors(errors, f"phone chart {w}px {m}/{d}")
            ctx.close()
    # scrolled by hand to the far left, the names' edge still cuts nothing
    ctx, page, errors, _ = open_page(browser, base, path="/index.html?calendar=all", when=central(2027, 6, 3),
                                     viewport={"width": 375, "height": 812}, mobile=True)
    for left in (40, 75, 110):
        page.evaluate(f"() => {{ document.querySelector('.cal-scroll').scrollLeft = {left}; markHiddenMonths(); }}")
        bad = axis_problems(page.evaluate(AXIS_JS))
        s.check(not bad, f"phone chart scrolled to {left}px: labels stay clean ({bad})")
    ctx.close()
    # desktop: nothing scrolls, so every tag keeps its full wording
    ctx, page, errors, _ = open_page(browser, base, path="/index.html?calendar=all", when=central(2027, 5, 20))
    a = page.evaluate(AXIS_JS)
    s.check([t["text"] for t in a["tags"]] == ["~May 15 frost", "~Oct 1 frost", "Today"] and all(t["shown"] for t in a["tags"]),
            f"desktop chart: full tags, all shown ({a['tags']})")
    ctx.close()

    # phones say one thing under the title: a frost alert, else the returning reader's note, else the season line
    lead = """() => { const v = s => { const e = document.querySelector(s); return !!e && e.getClientRects().length > 0; };
      const links = [...document.querySelectorAll('.mast-title a, .mast-meta .pulse a')].filter(a => a.getClientRects().length).length;
      return { lead: document.querySelector('.masthead').dataset.lead, note: v('#welcome .welcome'), pulse: v('#season-pulse'), links,
               hello: v('#welcome .wtext > b'), dateline: v('.dateline'), kicker: v('.kicker'),
               pulseText: document.getElementById('season-pulse').textContent }; }"""
    back = {"wg:visit": json.dumps("2027-05-01T12:00:00")}
    phone = {"width": 375, "height": 812}
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), viewport=phone, mobile=True, storage=back)
    st = page.evaluate(lead)
    s.check(st["lead"] == "note" and st["note"] and not st["pulse"] and st["links"] == 1 and not st["hello"],
            f"phone masthead: a returning reader's news takes the season line's place, one link, no greeting ({st})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), low=34, viewport=phone, mobile=True, storage=back)
    st = page.evaluate(lead)
    s.check(st["lead"] == "alert" and not st["note"] and st["pulse"] and st["links"] == 1 and st["pulseText"].startswith("Frost possible tonight"),
            f"phone masthead: on a frost night the alert is the one status line ({st})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 6), viewport=phone, mobile=True,
                                     storage={"wg:visit": json.dumps("2026-09-20T12:00:00")})
    st = page.evaluate(lead)
    s.check(st["lead"] == "season" and not st["note"] and "garlic and peony" in st["pulseText"] and st["dateline"] and st["kicker"],
            f"phone masthead: in October the season line, which names what's open, outranks the note's count ({st})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), viewport={"width": 320, "height": 640}, mobile=True)
    st = page.evaluate(lead)
    s.check(not st["dateline"] and not st["kicker"] and st["pulse"], f"phone masthead: at 320px the title follows WPR's flag directly ({st})")
    ctx.close()
    # wide screens are unchanged: the note beside the title and the season line under it
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), storage=back)
    st = page.evaluate(lead)
    s.check(st["note"] and st["pulse"] and st["hello"], f"desktop masthead: the note and the season line both show ({st})")
    s.no_errors(errors, "phone status line")
    ctx.close()


def test_wording_table(s, browser, base):
    # v1.46: one way to word a deadline ("through May 10", "through today", plus "3 days left" inside a week, never
    # "closing soon" or "last day to"), "Open now" for what's open, the spring frost box counts from May 15, the late-June
    # headline is a last call, Print promises what it prints, and the star and plant wording fits a mouse and a finger
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 7),
                                     storage={"wg:visit": json.dumps("2027-04-20T12:00:00"), "wg:favs": json.dumps(["spinach"])})
    q = page.evaluate
    win = q("document.getElementById('wx-windows').innerText.replace(/\\s+/g, ' ')")
    note = q("document.querySelector('#welcome .wtext').innerText.replace(/\\s+/g, ' ')")
    s.check("Open now for planting" in win and "Spinach — direct sow through May 10 · 3 days left" in win and "closing soon" not in win,
            f"wording: This Week names what's open as the calendar does and counts the days left ({win[:160]})")
    s.check("★ Spinach — sow through May 10 (3 days left)" in note, f"wording: the welcome note words a deadline the same way ({note})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), low=34)
    q = page.evaluate
    win = q("document.getElementById('wx-windows').innerText.replace(/\\s+/g, ' ')")
    card = q("document.querySelector('.pcard[data-open=broccoli]').innerText.replace(/\\s+/g, ' ')")
    tiles = q("[...document.querySelectorAll('#wx-tiles .wxr')].map(r => r.querySelector('dt').textContent + ' ' + r.querySelector('.v').textContent).join(' / ')")
    s.check("Broccoli — plant out through today" in win and "through May 20" not in win, f"wording: a window's last day reads 'through today' on This Week ({win[:120]})")
    s.check("through today" in card, f"wording: ...and on its guide card ({card[:120]})")
    s.check("Days since last-frost date 5" in tiles and "first-frost" not in tiles,
            f"wording: a late-May frost box counts from the May 15 date, not toward October ({tiles})")
    heads = q("""() => [[5, 25], [6, 1]].map(([mo, d]) => adviceFor(new Date(2027, mo, d, 12), 55).head.replace(/\\u00a0/g, ' '))""")
    s.check(heads == ["Last call for beans — through Jul 1", "Last call for beans — through today"],
            f"wording: when only beans are left the headline is a last call, through their last day ({heads})")
    s.check(q("document.getElementById('print-btn').title") == "Print the calendar for the fridge: a category fits one page, the full list takes two",
            "wording: Print says what it prints")
    old = sorted(set(re.findall(r"\b(weather tab|tap the ☆|tap any|click any|closing soon|last day to)\b", page.content().lower())))
    s.check(not old, f"wording: no 'Weather tab' (it's This Week), no 'closing soon', and no touch- or mouse-only instructions ({old})")
    s.no_errors(errors, "wording table")
    ctx.close()


MAILTO_SPY = """() => { window.__mailto = null; const orig = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () { if (this.href.startsWith('mailto:')) { window.__mailto = this.href; return; } return orig.call(this); }; }"""


def test_ask_send(s, browser, base):
    # v1.47: a missing or malformed field says so under itself (no browser bubble); a question handed to the email app
    # stays on the device for a day, or until the reader says it went; the town field is one line
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#ask")
    q = page.evaluate
    q(MAILTO_SPY)
    lab = q("() => { const a = document.getElementById('ask-name').getBoundingClientRect(), b = document.getElementById('ask-where').getBoundingClientRect(); return [document.querySelector('label[for=ask-where]').textContent, Math.round(a.top), Math.round(b.top)]; }")
    s.check(lab[0] == "Town (optional)" and lab[1] == lab[2], f"ask: the town label fits one line, so the name and town fields line up ({lab})")
    s.check("first name and town" in q("document.querySelector('.ask-consent').textContent"), "ask: the consent line names the same field")
    page.click("#ask-form button[type=submit]")
    st = q("""() => ({ mail: window.__mailto, focus: document.activeElement.id, errs: [...document.querySelectorAll('#ask-form .field-err')].map(p => p.id + ': ' + p.textContent),
      inv: document.getElementById('ask-q').getAttribute('aria-invalid'), desc: document.getElementById('ask-q').getAttribute('aria-describedby') })""")
    s.check(st["mail"] is None and st["focus"] == "ask-q" and st["inv"] == "true" and st["desc"] == "ask-q-err"
            and st["errs"] == ["ask-q-err: Write your question first.", "ask-name-err: Add your name. A first name is fine."],
            f"ask: an empty form says what's missing under each field and focuses the first ({st})")
    page.fill("#ask-q", "Why do my peppers drop their flowers?")
    s.check(q("[!document.getElementById('ask-q-err'), document.getElementById('ask-q').getAttribute('aria-invalid')]") == [True, None],
            "ask: a field's message goes away as soon as it's fixed")
    page.fill("#ask-name", "Pat")
    page.fill("#ask-email", "pat@")
    page.click("#ask-form button[type=submit]")
    st = q("() => [window.__mailto, document.activeElement.id, (document.getElementById('ask-email-err') || {}).textContent]")
    s.check(st[0] is None and st[1] == "ask-email" and st[2] == "Check this address. It needs an @ and a domain, as in pat@example.com.",
            f"ask: an optional email, if given, has to be a real address ({st})")
    page.fill("#ask-email", "")
    page.click("#ask-form button[type=submit]")
    done = q("() => [!!window.__mailto, document.querySelector('#ask-form .form-msg').textContent, JSON.parse(localStorage.getItem('wg:ask-draft') || 'null')]")
    s.check(done[0] and "A copy stays on this device for a day in case it doesn’t send." in done[1] and done[2] and done[2]["q"] == "Why do my peppers drop their flowers?" and done[2]["handed"],
            f"ask: handed to the email app, the question is kept a day, and the confirmation says so ({done[1][-90:]})")
    page.reload()
    page.wait_for_function("() => document.querySelectorAll('.pcard').length > 0")
    q("() => showPanel('ask', false)")
    back = q("() => [document.getElementById('ask-q').value, document.getElementById('ask-draft').hidden, document.querySelector('#ask-draft .ad-t').textContent]")
    s.check(back == ["Why do my peppers drop their flowers?", False, "This question went to your email app. It’s kept here for a day in case it didn’t send."],
            f"ask: after a reload the handed-off question is back, and the form says why ({back})")
    q(MAILTO_SPY)
    page.fill("#ask-name", "Pat")
    page.click("#ask-form button[type=submit]")
    page.click("#ask-sent")
    gone = q("() => [localStorage.getItem('wg:ask-draft'), document.querySelector('.ask-kept').textContent.trim()]")
    s.check(gone == [None, "✓ The saved copy is cleared."], f"ask: 'Sent it? Clear the copy' forgets it ({gone})")
    s.no_errors(errors, "ask send")
    ctx.close()
    # a handed-off copy is forgotten after a day; an unsent draft still keeps two weeks
    day = int(FIXED.timestamp() * 1000) - 25 * 3600000
    for label, d, restored in (("handed off a day ago", {"q": "Old handed question", "plant": "", "at": day, "handed": day}, False),
                               ("unsent a day ago", {"q": "Old unsent question", "plant": "", "at": day}, True)):
        ctx, page, errors, _ = open_page(browser, base, path="/index.html#ask", storage={"wg:ask-draft": json.dumps(d)})
        v = page.evaluate("document.getElementById('ask-q').value")
        s.check((v == d["q"]) == restored, f"ask: a draft {label} is {'kept' if restored else 'forgotten'} ({v!r})")
        ctx.close()


def test_planting_verbs(s, browser, base):
    # plants name their own planting step where "Transplant / plant out" isn't what you do
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    win = q("document.getElementById('wx-windows').textContent").replace("\n", " ")
    s.check("plant bare-root divisions through Oct 15" in " ".join(win.split()) and "plant cloves opens Oct 1" in " ".join(win.split()),
            "verbs: This Week says peonies go in as bare-root divisions and garlic as cloves")
    page.click('#cal-filters .fbtn[data-view="list"]')
    rows = q("Object.fromEntries([...document.querySelectorAll('.cal-trow')].map(r => [r.querySelector('.nm').dataset.open, r.textContent.replace(/\\s+/g, ' ')]))")
    s.check("Plant cloves: Oct 1 – Oct 25" in rows["garlic"] and "Plant seed potatoes: May 1 – May 25" in rows["potato"]
            and "Plant sets:" in rows["onion"] and "Transplant / plant out: May 25 – Jun 10" in rows["tomato"],
            "verbs: the List view names each plant's step, and transplants still say transplant")
    s.check("Plant or divide rhizomes" in rows["iris"] and "Plant or divide" in rows["hosta"] and "Transplant / plant out" in rows["columbine"],
            "verbs: perennials that are divided say so; columbine, which isn't, doesn't")
    q("() => openModal('garlic', false)")
    s.check("Plant cloves" in q("document.querySelector('#modal .mc-key').textContent"), "verbs: the garlic guide's timeline says Plant cloves")
    s.check("Plant cloves Oct 1 to Oct 25" in q("rowSummary(PLANT_BY_ID.garlic)"), "verbs: the screen-reader row summary uses the plant's step")
    s.no_errors(errors, "planting verbs")
    ctx.close()

def test_guide_ending(s, browser, base):
    # Save and Share sit under the timeline; notes fold into one line until there's something in them
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    q("() => openModal('tomato', false)")
    s.check(q("document.querySelector('#modal .mini-cal').nextElementSibling.matches('.m-acts')")
            and q("document.querySelector('#modal .m-acts #modal-star') !== null && document.querySelector('#modal .m-acts #modal-share') !== null"),
            "guide: Save and Share sit right under the timeline")
    s.check(not q("document.querySelector('#modal .notes').open") and q("document.querySelector('#modal .notes summary').textContent") == "Add a note about Tomato",
            "guide: with no note yet, notes are one 'Add a note' line")
    page.click("#modal .notes summary")
    try:
        page.wait_for_function("() => document.activeElement.id === 'plant-note'", timeout=3000)
    except Exception:
        pass
    s.check(q("document.querySelector('#modal .notes').open") and q("document.activeElement.id") == "plant-note", "guide: opening the notes puts the cursor in them")
    page.fill("#plant-note", "Early Girl, south bed")
    q("() => { closeModalUI(); openModal('tomato', false); }")
    s.check(q("document.querySelector('#modal .notes').open") and q("document.querySelector('#modal .notes summary').textContent") == "My notes on Tomato",
            "guide: a guide with a note opens with it showing")
    s.check(q("getComputedStyle(document.querySelector('#modal .tip-close')).display") == "none", "guide: the mid-guide close is for embeds only")
    s.no_errors(errors, "guide ending")
    ctx.close()
    # on a phone, once the picture scrolls away the close button sits in a solid strip, not over the text
    ctx, page, errors, _ = open_page(browser, base, viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    q("() => openModal('tomato', false)")
    s.check(not q("document.getElementById('modal').classList.contains('stuck')"), "guide: no strip while the picture is in view")
    q("() => { const t = document.querySelector('#modal .tipbox'); modalBack.scrollTop += t.getBoundingClientRect().top - 30; }")
    page.wait_for_function("() => document.getElementById('modal').classList.contains('stuck')")
    hit = q("""() => { const x = document.getElementById('modal-close').getBoundingClientRect();
      const el = document.elementFromPoint(x.left - 14, x.top + x.height / 2);
      return { strip: !!(el && el.closest('.modal-bar')), title: getComputedStyle(document.querySelector('#modal .bar-title')).display }; }""")
    s.check(hit["strip"] and hit["title"] != "none", f"guide: on a phone, text scrolls under a solid strip with the plant's name, not under the button ({hit})")
    s.no_errors(errors, "guide strip")
    ctx.close()

def test_readability(s, browser, base):
    # fields readers type in have a visible edge; the chart's light bars are deeper; card tags have room
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    edges = q("[getComputedStyle(document.getElementById('guide-search')).borderTopColor, getComputedStyle(document.getElementById('ask-q')).borderTopColor]")
    s.check(edges == ["rgb(138, 138, 138)", "rgb(138, 138, 138)"], f"fields: the search box and Ask fields have a 3:1 edge ({edges})")
    toks = q("['--c-plant', '--c-sow'].map(v => getComputedStyle(document.documentElement).getPropertyValue(v).trim())")
    s.check(toks == ["#c86a8d", "#c98900"], f"chart: the light-mode pink and amber bars are deeper ({toks})")
    cards = q("Object.fromEntries(['garlic', 'peony', 'tomato'].map(id => [id, document.querySelector(`.pcard[data-open=${id}] .when`).textContent.replace(/\\u00a0/g, ' ')]))")
    s.check(cards == {"garlic": "Plant cloves · Oct 1–25", "peony": "Plant bare-root divisions · through Oct 15", "tomato": "Harvest now · through Sep 30"},
            f"guides: each card leads with its status in Wausau, a harvest under way or the next planting step ({cards})")
    s.check(q("getComputedStyle(document.querySelector('.pcard[data-open=garlic] .when')).color") == "rgb(176, 52, 106)"
            and q("document.querySelector('.pcard[data-open=tomato] .meta').firstChild.textContent.trim()") == "Moderate · Full sun",
            "guides: the step wears its bar's text color; difficulty and sun follow as one quiet line")
    order = q("[...document.querySelectorAll('#cal-filters .chips .fbtn')].map(b => b.dataset.cat).join()")
    s.check(order == "short,all,now,veg,flower,herb,fav", f"calendar: Open now sits right after All ({order})")
    zone = q("() => { const z = document.querySelector('.zone-strip'), c = document.querySelector('.zone-chip'); return [Math.round(z.getBoundingClientRect().height), getComputedStyle(c).backgroundColor]; }")
    s.check(zone[0] <= 40 and zone[1] == "rgba(0, 0, 0, 0)", f"masthead: the zone facts are one quiet line on desktop too ({zone})")
    ctx.close()
    # on a phone: 14px names, the whole cell as the tap target, and a cue for months off to the left
    ctx, page, errors, _ = open_page(browser, base, viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    q("() => showPanel('guides', false)")
    two = q("() => { const c = [...document.querySelectorAll('#guide-cards .pcard')].slice(0, 2).map(e => e.getBoundingClientRect()); return [Math.round(c[0].top), Math.round(c[1].top), Math.round(c[0].width)]; }")
    s.check(two[0] == two[1] and two[2] < 180, f"guides: phones show two cards across ({two})")
    wd = q("() => { const w = document.querySelector('.pcard[data-open=tomato] .when'); return [getComputedStyle(w.querySelector('.sep')).display, getComputedStyle(w.querySelector('.wd')).display]; }")
    s.check(wd == ["none", "block"], f"guides: on phones a card's dates take their own line ({wd})")
    q("() => showPanel('calendar', false)")
    page.click('#cal-filters .fbtn[data-cat="all"]')
    name = q("() => { const n = document.querySelector('#cal-grid .cal-name'), r = n.getBoundingClientRect(); return [getComputedStyle(n).fontSize, Math.round(r.height)]; }")
    s.check(name[0] == "14px" and name[1] >= 44, f"chart: phone plant names are 14px and the whole 44px cell is the target ({name})")
    page.wait_for_function("() => !document.querySelector('#cal-grid .cal-back').hidden")
    cue = q("document.querySelector('#cal-grid .cal-back').textContent")
    s.check(cue.startswith("Mar–") and q("document.querySelector('.cal-scroll').classList.contains('scrolled')"),
            f"chart: the pinned column names the months off to the left ({cue})")
    page.click("#cal-grid .cal-back")
    page.wait_for_function("() => document.querySelector('.cal-scroll').scrollLeft === 0")
    try:   # the cue updates on the next animation frame after the last scroll event
        page.wait_for_function("() => document.querySelector('#cal-grid .cal-back').hidden", timeout=2000)
        stepped = True
    except Exception:
        stepped = False
    s.check(stepped, "chart: tapping the cue scrolls back to March, and the cue steps aside")
    s.no_errors(errors, "readability")
    ctx.close()

GUIDE_TOP = """() => {
  const art = document.querySelector('#modal .modal-art'), svg = art.querySelector('svg'), ab = art.getBoundingClientRect();
  // the drawing is everything but the sky, its stars, the far field and the bed
  const els = [...svg.querySelectorAll('*')].filter(k => !k.closest('defs') && !['g', 'defs', 'stop'].includes(k.tagName) && !k.matches('.sky, .stars, .ground'));
  let top = 1e9, bottom = -1e9, left = 1e9, right = -1e9;
  els.forEach(k => { const r = k.getBoundingClientRect(); if (!r.width && !r.height) return;
    top = Math.min(top, r.top); bottom = Math.max(bottom, r.bottom); left = Math.min(left, r.left); right = Math.max(right, r.right); });
  const mc = document.querySelector('#modal .mini-cal'), rail = mc.querySelector('.mc-track'), rr = rail.getBoundingClientRect();
  const tags = [...mc.querySelectorAll('.mc-marks .am')].map(t => { const b = t.getBoundingClientRect();
    return { t: t.textContent, l: b.left, r: b.right, hide: t.classList.contains('under'), today: t.classList.contains('today'), side: t.classList.contains('l') ? 'l' : 'r', below: t.classList.contains('below') }; });
  const shown = tags.filter(t => !t.hide);
  const line = rail.querySelector('[data-today]'), lr = line ? line.getBoundingClientRect() : null, tt = tags.find(t => t.today);
  const inner = [...rail.children].filter(c => !c.classList.contains('cal-bar')).map(c => c.getBoundingClientRect());
  return { art: [ab.width, ab.height], fit: svg.getAttribute('preserveAspectRatio'),
    drawingInside: top >= ab.top - 1 && bottom <= ab.bottom + 1 && left >= ab.left - 1 && right <= ab.right + 1, drawing: [top - ab.top, ab.bottom - bottom],
    status: (mc.querySelector('.mc-now') || {}).textContent || null,
    overlap: shown.some((a, i) => shown.some((b, j) => i < j && a.below === b.below && a.l < b.r + 1 && b.l < a.r + 1)),
    outside: shown.filter(t => t.l < rr.left - 12.5 || t.r > rr.right + 12.5).map(t => t.t),
    today: tt ? { side: tt.side, hide: tt.hide, gap: tt.side === 'r' ? tt.l - lr.right : lr.left - tt.r } : null,
    tags: tags.map(t => t.t + (t.hide ? ' (hidden)' : '')),
    clipped: getComputedStyle(rail).overflow === 'hidden' && inner.every(r => r.top >= rr.top - 0.5 && r.bottom <= rr.bottom + 0.5),
    nextYr: [...mc.querySelectorAll('.mc-track .cal-bar.next-yr, .mc-key i.next-yr')].length };
}"""


def test_guide_picture_and_timeline(s, browser, base):
    # v1.55: a guide shows its whole drawing (16:9 on a phone, 260px tall on a wider dialog, the sky and ground running
    # on past its sides); its timeline is one rail with the calendar's own tags for Today and the frost dates, a status
    # line in the calendar's words, and next year's harvest hatched
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 10))
    q = page.evaluate
    for pid in ("garlic", "tomato", "carrot", "sunflower"):
        q(f"openModal('{pid}')")
        g = q(GUIDE_TOP)
        s.check(g["drawingInside"], f"guide art: the whole {pid} drawing shows in its picture (top/bottom room {g['drawing']})")
        if pid == "garlic":
            s.check(g["fit"] == "xMidYMid meet" and abs(g["art"][1] - 260) < 1 and g["art"][0] > 600,
                    f"guide art: on a desktop dialog the picture is 260px tall, full width, and fits the drawing rather than cutting it ({g['art']}, {g['fit']})")
            s.check(g["status"] == "Open now: plant cloves through Oct 25.", f"timeline: the garlic guide leads with its open window ({g['status']})")
            s.check(g["nextYr"] == 2, f"timeline: next summer's garlic harvest is hatched on the rail and in the key ({g['nextYr']})")
            s.check(g["tags"] == ["~May 15 frost", "~Oct 1 frost", "Today"] and not g["overlap"] and not g["outside"],
                    f"timeline: the calendar's tags name the frost lines and Today, clear of each other and the dialog's edges ({g['tags']})")
            s.check(g["today"] and not g["today"]["hide"] and -1 <= g["today"]["gap"] <= 6,
                    f"timeline: the Today tag hangs beside its own line ({g['today']})")
            s.check(g["clipped"], "timeline: the month washes, frost shading and lines stay inside the rail")
        if pid == "tomato":
            s.check(g["status"] == "Next: start indoors from Apr 10 next year." and g["nextYr"] == 0,
                    f"timeline: a guide with nothing open names the next window, and nothing is hatched ({g['status']}, {g['nextYr']})")
        q("closeModal()")
    s.no_errors(errors, "guide picture and timeline")
    ctx.close()
    # phones, as narrow as 320px: the picture keeps the drawing's 16:9, and the tags still fit and never touch
    for w, when, low in ((390, central(2026, 10, 10), 48), (320, central(2027, 3, 3), 30), (320, central(2026, 9, 26), 48),
                         (320, central(2026, 10, 30), 48), (320, central(2027, 5, 12), 33)):
        ctx, page, errors, _ = open_page(browser, base, when=when, viewport={"width": w, "height": 800}, mobile=True)
        q = page.evaluate
        for pid in ("garlic", "pansy"):
            q(f"openModal('{pid}')")
            g = q(GUIDE_TOP)
            day = when.strftime("%b %d")
            s.check(abs(g["art"][1] - g["art"][0] * 9 / 16) < 1.5 and g["drawingInside"],
                    f"guide art ({w}px, {pid}): a phone picture is the drawing's 16:9, whole ({g['art']}, {g['drawing']})")
            s.check(not g["overlap"] and not g["outside"] and g["today"] and not g["today"]["hide"],
                    f"timeline ({w}px, {day}, {pid}): the tags fit beside the rail without touching, Today always shown ({g['tags']}, {g['outside']}, {g['today']})")
            q("closeModal()")
        if when.month == 5:
            q("openModal('pansy')")
            st = q("document.querySelector('#modal .mc-now').textContent")
            s.check(st == "Open now: plant out through May 15 (3 days left).", f"timeline: inside a week, the status counts the days left ({st})")
            q("closeModal()")
        if when.month == 10 and when.day == 30:
            q("openModal('garlic')")
            s.check(q(GUIDE_TOP)["today"]["side"] == "l", "timeline: at the end of October the Today tag turns to the left of its line")
            q("closeModal()")
        s.no_errors(errors, f"guide timeline {w}px")
        ctx.close()
    # a spring frost alert: the status waits, as the calendar's own status does
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), low=34)
    page.evaluate("openModal('sunflower')")
    st = page.evaluate("document.querySelector('#modal .mc-now').textContent")
    s.check(st.startswith("Open now, but wait: frost"), f"timeline: during a frost alert a tender crop's status says to wait ({st})")
    ctx.close()


GROW_T0 = """(c) => { const m = document.getElementById('modal'), as = m.getAnimations();
  as.forEach(a => { a.pause(); a.currentTime = 0; });
  const a = m.querySelector('.modal-art').getBoundingClientRect();
  const out = { open: isModalOpen(), n: as.length, dx: Math.abs(a.left + a.width / 2 - c[0]), dy: Math.abs(a.top + a.height / 2 - c[1]),
    scale: Math.min(a.width / 320, a.height / 180) / Math.max(c[2] / 320, c[3] / 180) };
  as.forEach(x => x.finish());
  return out; }"""
CARD_ART = """id => { const a = document.querySelector(`.pcard[data-open="${id}"] .art`).getBoundingClientRect(); return [a.left + a.width / 2, a.top + a.height / 2, a.width, a.height]; }"""


def test_motion(s, browser, base):
    # v1.56: the chart draws itself in once, the first time it's in view; a guide grows out of its card and runs back
    # into it (the dialog itself opens and closes at once: only what's drawn moves); a star just set sends up a sprout;
    # dark mode's skies carry stars; readers who ask for less motion get none of the movement
    ctx, page, errors, _ = open_page(browser, base, path="/index.html?calendar=all", when=central(2026, 10, 10))
    q = page.evaluate
    try:
        page.wait_for_function("() => document.getElementById('cal-grid').classList.contains('draw-in')", timeout=4000)
        started = True
    except Exception:
        started = False
    n = q("[...document.querySelectorAll('#cal-grid .cal-row .cal-bar')].filter(b => getComputedStyle(b).animationName === 'bar-draw').length")
    s.check(started and n > 20, f"motion: the chart in view at load draws its bars in ({n} drawing)")
    page.wait_for_function("() => !/draw-/.test(document.getElementById('cal-grid').className)", timeout=4000)
    s.check(q("getComputedStyle(document.querySelector('#cal-grid .cal-row .cal-bar')).clipPath") == "none",
            "motion: once drawn, the bars are whole (no clip left behind)")
    q("renderCalendar()")
    s.check(not q("/draw-/.test(document.getElementById('cal-grid').className)"), "motion: a redraw (a star, a filter, the forecast) doesn't play it again")
    # a guide grows out of its card
    page.click("#tab-guides")
    q("document.getElementById('toast') && document.getElementById('toast').remove()")
    page.locator('.pcard[data-open="tomato"] .cardbtn').scroll_into_view_if_needed()
    c = q(CARD_ART, "tomato")
    page.click('.pcard[data-open="tomato"] .cardbtn')
    g = q(GROW_T0, c)
    s.check(g["open"] and g["n"] >= 1, f"motion: the guide is open on the tap, and grows from its card ({g['n']} animations)")
    s.check(g["dx"] < 1.5 and g["dy"] < 1.5 and abs(g["scale"] - 1) < 0.02,
            f"motion: it starts with its picture over the card's, the drawing at the card's size ({g})")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !isModalOpen()")
    gh = q("() => { const g = document.querySelector('.modal.ghost'); return { n: document.querySelectorAll('.modal.ghost').length, ids: g ? g.querySelectorAll('[id]').length + (g.id ? 1 : 0) : -1, inert: g ? g.inert : null, role: g ? g.getAttribute('role') : 'none' }; }")
    s.check(gh["n"] == 1 and gh["ids"] == 0 and gh["inert"] is True and gh["role"] is None,
            f"motion: closing, a copy runs back into the card: one copy, inert, no ids or dialog role ({gh})")
    try:
        page.wait_for_function("() => !document.querySelector('.modal.ghost, .modal-ghost-back')", timeout=2000)
        gone = True
    except Exception:
        gone = False
    s.check(gone and q("document.activeElement.matches('.pcard[data-open=tomato] .cardbtn')"),
            "motion: the copy is gone within a moment, and focus is back on the card")
    # a guide opened any other way opens and closes plainly
    q("openModal('kale')")
    s.check(q("document.getElementById('modal').getAnimations().length") == 0, "motion: a guide opened from a link or the calendar doesn't fly in")
    q("closeModal()")
    page.wait_for_function("() => !isModalOpen()")
    s.check(q("document.querySelectorAll('.modal.ghost').length") == 0, "motion: ...or fly out")
    # a star just set sends up a sprout; the count says the same as ever
    page.click('.pcard[data-open="kale"] .star')
    s.check(q("document.querySelectorAll('.sprout-pop').length") == 1, "motion: starring a plant sends up a sprout")
    try:
        page.wait_for_function("() => !document.querySelector('.sprout-pop')", timeout=2000)
        gone = True
    except Exception:
        gone = False
    s.check(gone and q("document.querySelector('#guide-filters .fbtn[data-cat=fav]').textContent") == "★ My garden (1)",
            "motion: the sprout clears itself, and the My garden count reads as before")
    page.click('.pcard[data-open="kale"] .star')
    s.check(q("document.querySelectorAll('.sprout-pop').length") == 0, "motion: un-starring sends nothing up")
    s.check(q("getComputedStyle(document.querySelector('.pcard .plant-art .stars')).display") == "none", "night sky: no stars in light mode")
    s.no_errors(errors, "motion")
    # less motion: the finished chart, a plain open and close, no sprout
    page.emulate_media(reduced_motion="reduce")
    page.goto(base + "/index.html?calendar=all")
    page.wait_for_function("() => document.querySelectorAll('.pcard').length > 0")
    page.wait_for_timeout(300)
    s.check(not q("/draw-/.test(document.getElementById('cal-grid').className)") and q("document.getAnimations().length") == 0,
            "less motion: the chart shows finished, with nothing moving")
    page.click("#tab-guides")
    page.click('.pcard[data-open="tomato"] .cardbtn')
    s.check(q("isModalOpen() && document.getElementById('modal').getAnimations().length === 0"), "less motion: a guide opens without growing")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !isModalOpen()")
    page.click('.pcard[data-open="kale"] .star')
    s.check(q("document.querySelectorAll('.modal.ghost, .sprout-pop').length") == 0, "less motion: no copy on close, no sprout on a star")
    ctx.close()
    # dark mode's skies have stars; an article's embed (always light) doesn't
    ctx, page, errors, _ = open_page(browser, base, scheme="dark", when=central(2026, 10, 10))
    q = page.evaluate
    st = q("() => { const u = [...document.querySelectorAll('.pcard .plant-art .stars')]; return { n: u.length, shown: u.filter(x => getComputedStyle(x).display !== 'none').length, xs: new Set(u.map(x => x.getAttribute('x'))).size }; }")
    s.check(st["n"] == len(q("PLANTS")) and st["shown"] == st["n"] and st["xs"] > 20,
            f"night sky: in dark mode every card's sky has stars, each card its own stretch ({st})")
    q("openModal('garlic')")
    s.check(q("document.querySelectorAll('#modal .plant-art .stars').length") == 2, "night sky: a guide's wider picture carries the sky across")
    s.no_errors(errors, "night sky")
    ctx.close()


RIME = """() => { const art = document.querySelector('.pcard .art'), g = art.querySelector('.ground');
  return { night: document.documentElement.classList.contains('frost-night'), veil: getComputedStyle(art, '::after').opacity,
    soil: getComputedStyle(g).fill, rim: getComputedStyle(g).strokeOpacity,
    plain: getComputedStyle(document.documentElement).getPropertyValue('--art-soil').trim() }; }"""


def test_frost_rime(s, browser, base):
    # v1.57: on a frost night (the forecast's alert) frost settles on every picture: the ground turns pale with a white
    # rim and rime gathers in the top corners; on an ordinary night, nothing changes
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#guides", when=central(2026, 10, 10), low=33)
    page.wait_for_timeout(1200)
    r = page.evaluate(RIME)
    s.check(r["night"] and float(r["veil"]) > 0.95 and float(r["rim"]) > 0.8, f"frost: a frost night frosts the pictures ({r})")
    page.evaluate("openModal('tomato')")
    page.wait_for_timeout(1000)
    s.check(float(page.evaluate("getComputedStyle(document.querySelector('#modal .modal-art'), '::after').opacity")) > 0.95,
            "frost: ...the guide's picture too")
    s.check(page.evaluate("getComputedStyle(document.querySelector('.pcard .now-chip')).zIndex") == "1", "frost: the Plant now chip stays above the rime")
    s.no_errors(errors, "frost rime")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#guides", when=central(2026, 10, 10), low=48)
    page.wait_for_timeout(1200)
    r = page.evaluate(RIME)
    s.check(not r["night"] and float(r["veil"]) < 0.05 and float(r["rim"]) < 0.05, f"frost: an ordinary night leaves the pictures as drawn ({r})")
    ctx.close()


def jpeg_size(path):
    """(width, height) from a JPEG's frame header, without an imaging library"""
    with open(path, "rb") as f:
        data = f.read()
    i = 2
    while i < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker, length = data[i + 1], int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + length
    return None


def test_link_previews(s, browser, base):
    # v1.58: each guide has its own preview page (plant/<id>.html, built by tools/build_previews.py) with its own title,
    # description and picture, which forwards to the guide; Share sends it. Pages that have fallen behind the plant data
    # fail here: rebuild them.
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import build_previews as bp
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    facts = q(bp.FACTS)
    src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
    m = re.search(r'<meta property="og:image" content="([^"]*)og-image\.jpg">', src)
    pub = m.group(1) if m else None
    s.check(pub and os.path.exists(os.path.join(ROOT, "og-image.jpg")) and jpeg_size(os.path.join(ROOT, "og-image.jpg")) == (1200, 630),
            f"previews: the tool's own preview picture is published beside it, 1200x630 ({pub})")
    stale, missing, bad_img = [], [], []
    for d in facts:
        page_path, img = os.path.join(ROOT, "plant", d["id"] + ".html"), os.path.join(ROOT, "plant", "img", d["id"] + ".jpg")
        if not os.path.exists(page_path):
            missing.append(d["id"])
            continue
        if open(page_path, encoding="utf-8").read() != bp.plant_page(pub or "", d):
            stale.append(d["id"])
        if not os.path.exists(img) or jpeg_size(img) != (1200, 630):
            bad_img.append(d["id"])
    extra = sorted({f[:-5] for f in os.listdir(os.path.join(ROOT, "plant")) if f.endswith(".html")} - {d["id"] for d in facts})
    s.check(not missing and not stale and not extra,
            f"previews: every guide has its preview page, up to date with its windows (run python tools/build_previews.py): missing {missing[:5]}, stale {stale[:5]}, leftover {extra[:5]}")
    s.check(not bad_img, f"previews: every guide's picture is there, 1200x630 ({bad_img[:5]})")
    ctx.close()
    # a preview page sends the reader straight on to its guide, keeping the link's query
    ctx, page, errors, _ = open_page(browser, base, path="/plant/garlic.html?ref=story")
    q = page.evaluate
    s.check(q("isModalOpen() && document.getElementById('modal-title').textContent") == "Garlic" and page.url.endswith("/?ref=story#plant/garlic"),
            f"previews: a guide's page forwards to the guide ({page.url})")
    q("() => { window.__shared = null; Object.defineProperty(navigator, 'share', { configurable: true, value: d => { window.__shared = d; return Promise.resolve(); } }); }")
    q("CONFIG.plantPages = false")
    page.click("#modal-share")
    shared = q("window.__shared") or {}
    s.check(shared.get("url", "").endswith("#plant/garlic") and "plant/garlic.html" not in shared.get("url", ""),
            f"previews: with plantPages off, Share sends the #plant/ link ({shared.get('url')})")
    s.no_errors(errors, "link previews")
    ctx.close()


def test_short_list_count(s, browser, base):
    # v1.59: in peak season Now & next holds fewer open plants than are open (eight, closing soonest): it says how many of
    # how many, and ends with "See all N open now" beside "Show all 84 plants"; with everything open in it, as before
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    r = q("""() => ({ open: PLANTS.filter(p => openBarsFor(p).length).length, inList: [...document.querySelectorAll('#cal-grid .cal-row .cal-name')].filter(n => openBarsFor(PLANT_BY_ID[n.dataset.open]).length).length,
      head: document.getElementById('cal-count').textContent, more: [...document.querySelectorAll('#cal-grid .cal-more')].map(b => b.textContent) })""")
    s.check(r["head"].startswith(f"{r['inList']} of {r['open']} open now") and r["more"] == [f"See all {r['open']} open now", "Show all 84 plants"],
            f"now & next: a capped list says how many of how many are open, and offers them all ({r})")
    page.click('#cal-grid .cal-more[data-showcat="now"]')
    s.check(q("calCat") == "now" and q("document.querySelectorAll('#cal-grid .cal-row').length") == r["open"]
            and q("document.activeElement.matches('#cal-filters .fbtn.on[data-cat=now]')"), "now & next: See all opens every open plant, on the Open now chip")
    s.no_errors(errors, "short list count")
    ctx.close()


MINI_TAGS = """() => { const m = document.getElementById('modal').getBoundingClientRect();
  return [...document.querySelectorAll('#modal .mc-marks .am')].map(t => { const b = t.getBoundingClientRect();
    return [t.textContent, t.classList.contains('l') ? 'l' : 'r', t.classList.contains('under'), b.left >= m.left - 0.5 && b.right <= m.right + 0.5]; }); }"""


def test_guide_dialog_fixes(s, browser, base):
    # v1.60: a guide grown out of its card places its timeline's tags at its own size, as one opened by link does (the
    # grow drew it scaled while they were measured); opening a guide puts away the first-visit star tip
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#guides", when=central(2026, 10, 10), viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    tip = q("document.getElementById('toast').style.display")
    page.locator('.pcard[data-open="garlic"] .cardbtn').scroll_into_view_if_needed()
    page.click('.pcard[data-open="garlic"] .cardbtn')
    s.check(tip == "block" and q("document.getElementById('toast').style.display") == "none",
            f"guide: the first-visit star tip goes away when a guide opens ({tip})")
    page.wait_for_function("() => !document.getElementById('modal').getAnimations().length", timeout=3000)
    page.wait_for_timeout(100)
    grown = q(MINI_TAGS)
    q("closeModalUI()")
    q("openModal('garlic')")
    linked = q(MINI_TAGS)
    s.check(grown == linked and all(t[3] for t in grown if not t[2]),
            f"guide: grown from its card, the timeline's tags sit as they do opened by link, all inside the dialog ({grown} vs {linked})")
    q("closeModalUI()")
    q("toast('A test note', 6000)")
    page.click("#toast")
    s.check(q("document.getElementById('toast').style.display") == "none", "toast: a click or tap puts it away")
    s.no_errors(errors, "guide dialog fixes")
    ctx.close()


def test_spring_frost_clarity(s, browser, base):
    # v1.61: on a frost night after May 15 the front says what needn't wait (windows that open before the frost date,
    # closing soonest first), leaning on the "wait" mark every view gives the windows that must
    for when, low, lead in ((central(2027, 5, 20), 34, "Anything open now that isn’t marked “wait” can still go in, like broccoli, cauliflower, and Swiss chard: "),
                            (central(2027, 5, 26), 33, "Anything open now that isn’t marked “wait” can still go in, like ")):
        ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=when, low=low)
        body = page.evaluate("document.querySelector('#wx-advice .wx-status').textContent")
        waits = page.evaluate("document.querySelectorAll('#guide-cards .now-chip.wait').length")
        s.check(lead in body and "can take a light frost" in body and "Delay transplanting frost-tender crops" in body and (waits > 0) == ("“wait”" in lead),
                f"spring frost: the front names what can still go in ({when.date()}, {waits} marked wait: {body[-190:]})")
        s.no_errors(errors, f"spring frost {when.date()}")
        ctx.close()


CHIPS = """() => [...document.querySelectorAll('#guide-cards .pcard:not([hidden])')].map(c => {
  const on = [...c.querySelectorAll('.now-chip')].filter(x => x.getClientRects().length), a = c.querySelector('.art').getBoundingClientRect();
  return on.map(x => { const r = x.getBoundingClientRect(); return { text: x.textContent, inArt: !!x.closest('.art'), overArt: r.top < a.bottom - 0.5 && r.bottom > a.top }; });
}).filter(l => l.length)"""


def test_phone_chip_and_picture(s, browser, base):
    # v1.62: on phones the open-now chip sits in the card's text, off its drawing ("Open now", or "Wait: frost" on a
    # spring frost night, the "when" line beneath naming the step); wide cards keep it on the picture. A guide's picture
    # is never more than 40% of the screen's height (a phone held sideways, a page zoomed to 200%)
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#guides", when=central(2027, 5, 26), low=33, viewport={"width": 375, "height": 812}, mobile=True)
    cards = page.evaluate(CHIPS)
    flat = [x for l in cards for x in l]
    texts = {x["text"] for x in flat}
    s.check(flat and all(len(l) == 1 for l in cards) and not any(x["inArt"] or x["overArt"] for x in flat) and texts == {"Open now", "Wait: frost"},
            f"phone cards: one chip each, in the text and off the drawing, Open now or Wait: frost ({len(flat)} chips, {texts})")
    s.no_errors(errors, "phone chips")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#guides", when=central(2027, 5, 26), low=33)
    flat = [x for l in page.evaluate(CHIPS) for x in l]
    s.check(flat and all(x["inArt"] for x in flat) and any(x["text"] == "Wait: frost tonight" for x in flat),
            f"desktop cards: the chip stays on the picture, in full ({len(flat)}, {sorted({x['text'] for x in flat})[:3]})")
    ctx.close()
    for w, h, mob in ((640, 400, False), (844, 390, True)):
        ctx, page, errors, _ = open_page(browser, base, path="/index.html#plant/garlic", when=central(2026, 10, 10), viewport={"width": w, "height": h}, mobile=mob)
        g = page.evaluate(GUIDE_TOP)
        s.check(g["art"][1] <= h * 0.4 + 1 and g["drawingInside"], f"guide art ({w}x{h}): the picture keeps to 40% of the screen's height, drawing whole ({g['art']})")
        ctx.close()


def test_smaller_items_v163(s, browser, base):
    # v1.63: Keep exploring leads with what the reader can act on now; the desktop frost line is as large as the phone's;
    # sources.html prose keeps to a reading measure
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 10), low=33)
    q = page.evaluate
    rel = lambda pid: q(f"() => {{ openModal('{pid}'); const r = [...document.querySelectorAll('#modal .rel-chip')].map(c => c.textContent); closeModalUI(); return r; }}")
    g = rel("garlic")
    s.check(g and g[0] == "Peony · open now", f"keep exploring: October's garlic suggests what's open now first ({g})")
    page.wait_for_timeout(600)
    s.check(q("getComputedStyle(document.querySelector('#season-pulse.alert, .pulse.alert')).fontSize") == "16px", "frost alert: the desktop masthead line is 16px, as on phones")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20))
    t = page.evaluate("() => { openModal('tomato'); return [...document.querySelectorAll('#modal .rel-chip')].map(c => c.textContent); }")
    s.check(len(t) == 3 and all(c.endswith("open now") for c in t), f"keep exploring: in May, tomato suggests three plants open now ({t})")
    s.no_errors(errors, "keep exploring")
    ctx.close()
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    page = ctx.new_page()
    page.goto(base + "/sources.html")
    w = page.evaluate("Math.max(...[...document.querySelectorAll('main > p')].map(p => p.getBoundingClientRect().width))")
    s.check(w <= 15 * 35 + 1, f"sources: paragraphs keep to about 75 characters a line ({w:.0f}px)")
    ctx.close()


RAIL_AT = """([m, d]) => { const r = document.querySelector('#modal .mc-track').getBoundingClientRect(); return [r.left + (dayIndex(m, d) + 0.5) / TOTAL_DAYS * r.width, r.top + r.height / 2]; }"""
TIP_TEXT = """() => { const t = document.getElementById('tip'); return t.style.display === 'block' ? [...t.children].map(c => c.textContent) : null; }"""


def test_rail_tip(s, browser, base):
    # v1.64: over a guide's timeline rail, a tip names the day under the pointer, the window that day (or the next), and
    # that date's frost odds from the NOAA normals; a mouse's hover or a finger's tap, gone when it leaves or taps away
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 10))
    q = page.evaluate
    q("openModal('garlic')")
    want = {(7, 20): ["Jul 20", "Harvest the following summer, Jul 10 – Jul 31"],
            (10, 10): ["Oct 10 · Today", "Plant cloves, Oct 1 – Oct 25", "More than half of years have had a frost by this date."],
            (4, 1): ["Apr 1", "Next: harvest from Jul 10.", "More than 9 years in 10 bring a frost after this date."],
            (5, 10): ["May 10", "Next: harvest from Jul 10.", "Fewer than half of years bring a frost after this date."],
            (10, 30): ["Oct 30", "Next: harvest from Jul 10 next year.", "More than 9 years in 10 have had a frost by this date."]}
    for md, lines in want.items():
        page.mouse.move(*q(RAIL_AT, list(md)))
        got = q(TIP_TEXT)
        s.check(got == lines, f"rail tip: {md[0]}/{md[1]} reads {lines} ({got})")
    below = q("() => document.getElementById('tip').getBoundingClientRect().top >= document.querySelector('#modal .mc-track').getBoundingClientRect().bottom")
    s.check(below and q("!document.querySelector('#modal .mc-hover').hidden"), "rail tip: a mouse's tip hangs below the rail (the months and tags stay in view), with a hairline on the day")
    page.mouse.move(5, 5)
    s.check(q(TIP_TEXT) is None and q("document.querySelector('#modal .mc-hover').hidden"), "rail tip: it goes when the mouse leaves")
    s.no_errors(errors, "rail tip")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 10), viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    q("openModal('tomato')")
    page.touchscreen.tap(*q(RAIL_AT, [6, 1]))
    got = q(TIP_TEXT)
    above = q("() => document.getElementById('tip').getBoundingClientRect().bottom <= document.querySelector('#modal .mc-track').getBoundingClientRect().top")
    s.check(got and got[0] == "Jun 1" and got[1] == "Transplant / plant out, May 25 – Jun 10" and above, f"rail tip (phone): a tap names the day and its window, above the rail ({got})")
    page.touchscreen.tap(30, 760)
    s.check(q(TIP_TEXT) is None, "rail tip (phone): a tap elsewhere puts it away")
    page.touchscreen.tap(*q(RAIL_AT, [6, 1]))
    q("closeModalUI()")
    s.check(q(TIP_TEXT) is None, "rail tip: closing the guide takes it too")
    ctx.close()


def test_embed_guide_in_view(s, browser, base):
    # v1.65: inside an article, a guide tapped low on a phone's screen opens beside its card, and the frame asks the
    # article to bring the guide's top into view; one that opens near the top of the screen stays put
    ctx = browser.new_context(viewport={"width": 375, "height": 740}, is_mobile=True, has_touch=True, timezone_id=TZ)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    when = central(2026, 10, 10)
    page.clock.set_fixed_time(when)
    stub_network(page, when)
    page.set_content(f"""<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head>
      <body style="margin:0;font-family:sans-serif"><p style="height:1200px;margin:0">Article text.</p>
      <iframe id="wausau-grower" src="{base}/index.html#guides" style="width:100%;height:900px;border:0"></iframe><p style="height:1600px">After.</p>
      <script>window.__scrolls = [];
        addEventListener('message', e => {{ if (!e.data || e.data.id !== 'wausau-grower') return; const f = document.getElementById('wausau-grower');
          if (e.data.type === 'wpr-embed-height') f.style.height = e.data.height + 'px';
          if (e.data.type === 'wpr-embed-scroll') {{ __scrolls.push(e.data.top); window.scrollTo({{ top: f.getBoundingClientRect().top + window.scrollY + e.data.top - 12 }}); }} }});</script></body></html>""")
    frame = page.frame_locator("#wausau-grower")
    f = next(x for x in page.frames if x.url.startswith(base))
    f.wait_for_function("() => document.querySelectorAll('.pcard').length > 0")
    f.evaluate("document.getElementById('toast') && (document.getElementById('toast').style.display = 'none')")
    # the garlic card low on the reader's screen
    cy = f.evaluate("(() => { const r = document.querySelector('.pcard[data-open=garlic]').getBoundingClientRect(); return r.top + 40; })()")
    page.evaluate(f"window.scrollTo(0, document.getElementById('wausau-grower').getBoundingClientRect().top + scrollY + {cy} - 640)")
    page.wait_for_timeout(300)
    frame.locator('.pcard[data-open="garlic"] .cardbtn').tap()
    page.wait_for_function("() => window.__scrolls.length > 0", timeout=3000)
    page.wait_for_timeout(300)
    top = page.evaluate("(() => { const f = document.getElementById('wausau-grower').getBoundingClientRect(); return f.top; })()") + f.evaluate("document.getElementById('modal').getBoundingClientRect().top")
    s.check(0 <= top <= 40, f"embed: a guide tapped low on a phone's screen is brought to the top of it ({top:.0f}px from the top)")
    f.evaluate("closeModalUI()")
    page.wait_for_timeout(200)
    # a card near the top of the screen: the guide opens in view and nothing scrolls
    page.evaluate("window.__scrolls = []")
    cy = f.evaluate("(() => { const r = document.querySelector('.pcard[data-open=peony]').getBoundingClientRect(); return r.top; })()")
    page.evaluate(f"window.scrollTo(0, document.getElementById('wausau-grower').getBoundingClientRect().top + scrollY + {cy} - 90)")
    page.wait_for_timeout(300)
    frame.locator('.pcard[data-open="peony"] .cardbtn').tap()
    page.wait_for_timeout(600)
    s.check(page.evaluate("window.__scrolls.length") == 0 and f.evaluate("isModalOpen()"), "embed: a guide that opens near the top of the screen stays put")
    s.check(not errors, f"embed guide: no errors ({errors[:2]})")
    ctx.close()


def test_one_status_language(s, browser, base):
    # v1.66: a guide's status leads with what's happening in the garden today (a harvest or bloom under way or near), then
    # the next planting, in the words the calendar and the timeline's tip share; red on This Week is for frost alone
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 7, 15))
    q = page.evaluate
    st = {pid: q(f"() => {{ openModal('{pid}'); const t = document.querySelector('#modal .mc-now').textContent; closeModalUI(); return t; }}") for pid in ("tomato", "zucchini", "garlic", "zinnia")}
    s.check(st == {"tomato": "Harvest from Jul 25. Next: start indoors from Apr 10 next year.", "zucchini": "Harvest now, through Sep 20. Next: direct sow from May 25 next year.",
                   "garlic": "Harvest now, through Jul 31. Next: plant cloves from Oct 1.", "zinnia": "Blooms from Jul 25. Next: direct sow from May 25 next year."},
            f"status: July guides lead with the harvest or bloom, then the next planting ({st})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=central(2027, 5, 26), low=33)
    q = page.evaluate
    red = q("""() => { const warn = getComputedStyle(document.documentElement).getPropertyValue('--status-warn').trim(), probe = document.createElement('i');
      probe.style.color = warn; document.body.appendChild(probe); const w = getComputedStyle(probe).color; probe.remove();
      return [...document.querySelectorAll('#wx-windows .task span')].filter(el => getComputedStyle(el).color === w).map(el => el.className || el.textContent).filter((v, i, a) => a.indexOf(v) === i); }""")
    s.check(red == ["wait"], f"This Week: red marks frost waits only, not deadlines ({red})")
    chips = q("[...new Set([...document.querySelectorAll('.pcard .now-chip:not(.wait)')].map(c => c.textContent))]")
    s.check(chips == ["Open now"], f"cards: every open-now chip says Open now, as the filter does ({chips})")
    s.no_errors(errors, "one status language")
    ctx.close()


def test_small_misfires_v167(s, browser, base):
    # v1.67: Keep exploring says when an off-season pick opens; on an October phone the ~Oct 1 frost tag, with no room
    # above the rail beside Today, sits under it instead of hiding
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 10), viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    q("openModal('garlic')")
    chips = q("[...document.querySelectorAll('#modal .rel-chip')].map(c => c.textContent)")
    s.check(chips[0] == "Peony · open now" and all(" · from " in c for c in chips[1:]), f"keep exploring: off-season picks say when they open ({chips})")
    tags = q("""() => { const m = document.getElementById('modal').getBoundingClientRect();
      return [...document.querySelectorAll('#modal .mc-marks .am')].map(t => { const b = t.getBoundingClientRect();
        return [t.textContent, t.classList.contains('below'), t.classList.contains('under'), b.left >= m.left && b.right <= m.right]; }); }""")
    fall = next((t for t in tags if t[0] == "~Oct 1 frost"), None)
    s.check(fall and fall[1] and not fall[2] and fall[3], f"timeline: on an October phone the ~Oct 1 frost tag sits under the rail, in the dialog ({tags})")
    key = q("document.querySelector('#modal .mc-key').getBoundingClientRect().top - document.querySelector('#modal .mc-marks .am.below').getBoundingClientRect().bottom")
    s.check(key >= 0, f"timeline: the key makes room for it ({key:.0f}px)")
    s.no_errors(errors, "small misfires")
    ctx.close()


def test_frost_cover_help(s, browser, base):
    # v1.68: wherever a frost night's front says to cover, it says how and until when, from Extension guidance cited on
    # sources.html#covering; v1.69: as three steps under the lede, linked to those sources, and on a hard-freeze forecast
    # (28°F or colder) after the lede's own note that covers buy only a few degrees
    steps = ["Before sundown: cover plants with old sheets, blankets, or cardboard boxes.",
             "Overnight: keep the covers propped off the leaves and weighted to the ground, and keep plastic off the foliage.",
             "Next morning: take them off once it’s above freezing."]
    limit = "Covers buy only a few degrees; below about 28°F they usually won’t save tender plants."
    for when, low, hard in ((central(2026, 10, 10), 33, False), (central(2026, 10, 10), 27, True), (central(2027, 5, 26), 33, False), (central(2027, 5, 9), 30, False)):
        ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=when, low=low)
        f = page.evaluate("""() => { const a = document.querySelector('#wx-advice .wx-status'), src = a.querySelector('.cover-src a');
          return { lede: a.querySelector('p').textContent, steps: [...a.querySelectorAll('.cover-how li')].map(l => l.textContent),
            src: src && [src.getAttribute('href'), src.target, src.textContent] }; }""")
        s.check(f["steps"] == steps and f["src"] == ["sources.html#covering", "_blank", "How we know"] and (limit in f["lede"]) == hard,
                f"frost help ({when.date()}, {low}°F): three cover steps linked to their sources, and the 28°F limit in the lede only when it applies ({f})")
        ctx.close()
    src = open(os.path.join(ROOT, "sources.html"), encoding="utf-8").read()
    sec = src[src.index('id="covering"'):src.index('id="vegetables"')]
    inst = [k for k in ("UW–Madison Extension", "Iowa State University Extension", "Colorado State University Extension", "University of Illinois Extension", "Purdue Extension", "Penn State Extension") if k in sec]
    s.check(len(inst) == 6 and "none of them reviewed this tool" in sec, f"sources: the cover advice is cited to six Extension services, none presented as reviewing the tool ({inst})")


def test_hard_freeze_and_cards(s, browser, base):
    # v1.69: a night of 28°F or colder is a hard freeze, past what covers can usually do for tender plants. The headline,
    # the masthead, the tab and the frost box say so; the lede leads with what still helps (pick what's ripe, or bring
    # seedlings and pots in) with covers second, and the light-frost reassurance gives way to what a hard freeze leaves
    # standing. Guide cards speak the guide's status: a July tomato card says its harvest, not next April.
    cases = ((central(2026, 9, 25), 26, "Hard freeze tonight — pick what’s ripe", "Hard freeze tonight (26°F): pick what’s ripe.", "FALL_FREEZE_HARDY"),
             (central(2027, 5, 10), 26, "Hard freeze tonight — bring seedlings in", "Hard freeze tonight (26°F): bring seedlings in.", "SPRING_FREEZE_HARDY"),
             (central(2027, 5, 26), 27, "Hard freeze tonight — hold off on tender crops", "Hard freeze tonight (27°F): hold off on tender crops.", None))
    for when, low, head, pulse, hardy in cases:
        ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=when, low=low)
        f = page.evaluate("""() => { const a = document.querySelector('#wx-advice .wx-status');
          return { head: a.querySelector('h3').textContent.replace(/\u00a0/g, ' '), lede: a.querySelector('p').textContent, text: a.textContent,
            steps: a.querySelectorAll('.cover-how li').length, pulse: document.getElementById('season-pulse').textContent,
            tile: document.getElementById('wx-tiles').textContent, tab: document.querySelector('#tab-weather .tab-alert .sr-only').textContent }; }""")
        tag = f"{when.date()}, {low}°F"
        s.check(f["head"] == head and f["pulse"].startswith(pulse) and f["tab"] == ", hard freeze tonight",
                f"hard freeze ({tag}): the headline, masthead and tab name it ({f['head']} | {f['pulse']} | {f['tab']})")
        s.check("Hard freeze" in f["tile"] and "a night at 28°F or colder is forecast" in f["tile"], f"hard freeze ({tag}): the frost box says so ({f['tile'][:160]})")
        s.check("can take a light frost" not in f["text"] and f["steps"] == 3, f"hard freeze ({tag}): no light-frost reassurance; the cover steps follow the lede ({f['text'][:200]}…)")
        lead = "Pick ripe and nearly ripe" if when.month >= 7 else "Bring seedlings" if when.day < 15 else "Hold off on transplanting"
        s.check(lead in f["lede"] and f["lede"].index(lead) < f["lede"].index("Covers buy only a few degrees"),
                f"hard freeze ({tag}): the lede leads with what still helps, covers second ({f['lede']})")
        if hardy:
            s.check(page.evaluate(hardy) in f["text"], f"hard freeze ({tag}): it names what a hard freeze leaves standing")
        else:
            s.check("there’s still time to replant: tomatoes" in f["text"], f"hard freeze ({tag}): after May 15 it says how long tender crops' windows stay open")
        if when.month == 9:
            s.check("Pick ripe and nearly ripe tomatoes" in f["lede"] and "(full-size, glossy green tomatoes ripen indoors)" in f["lede"],
                    f"hard freeze ({tag}): in fall it names the crops being picked, and which green tomatoes will ripen ({f['lede']})")
        s.no_errors(errors, f"hard freeze ({tag})")
        ctx.close()
    # a frost tonight with a hard freeze later in the week: tonight's front, plus a sentence for the colder night
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=central(2026, 9, 25), low=33)
    a = page.evaluate("() => { const a = adviceFor(new Date(2026, 8, 25, 12), 26, 'Saturday Night', null, 'tonight', 33); return [a.head, a.hard || false, a.after]; }")
    s.check(a[0].replace("\u00a0", " ") == "Frost possible tonight — cover and pick" and not a[1]
            and a[2].startswith("Before Saturday night, pick what’s ripe: covers usually won’t save tender plants below about 28°F."),
            f"hard freeze later in the week: tonight's frost leads, and the colder night gets its own sentence ({a})")
    ctx.close()
    # cards: July's harvests and blooms say so, next year's steps say "next year" in every month, Keep exploring too
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 7, 15))
    q = page.evaluate
    when = lambda: q("Object.fromEntries(['tomato', 'zucchini', 'zinnia', 'garlic', 'aster'].map(id => [id, document.querySelector(`.pcard[data-open=${id}] .when`).textContent.replace(/\u00a0/g, ' ')]))")
    w = when()
    s.check(w == {"tomato": "Harvest · from Jul 25", "zucchini": "Harvest now · through Sep 20", "zinnia": "Blooms · from Jul 25",
                  "garlic": "Harvest now · through Jul 31", "aster": "Plant out · May 10–Jun 15 next year"},
            f"cards: in July, a card says what the plant is doing now, as its guide does ({w})")
    q("openModal('tomato')")
    st = q("document.querySelector('#modal .mc-now').textContent")
    s.check(st.startswith("Harvest from Jul 25."), f"cards: the tomato card and its guide agree ({st})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 10))
    q = page.evaluate
    t = q("document.querySelector('.pcard[data-open=tomato] .when').textContent.replace(/\u00a0/g, ' ')")
    q("openModal('garlic')")
    chips = q("[...document.querySelectorAll('#modal .rel-chip')].map(c => c.textContent.replace(/\u00a0/g, ' '))")
    s.check(t == "Start indoors · Apr 10–25 next year" and all(c.endswith("next year") for c in chips[1:]),
            f"cards: in October, next year's steps still say so, on cards and Keep exploring chips ({t} | {chips})")
    s.no_errors(errors, "card status")
    ctx.close()



def test_keyboard_paths_v170(s, browser, base):
    # v1.70: the phone's date tip stays inside the dialog wherever it was last shown; Tab wraps inside an open guide;
    # the timeline rail is a slider the keyboard can walk (and a screen reader hears) day by day; the guides grid has
    # a skip link, as the calendar does
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 7, 15), viewport={"width": 375, "height": 812}, mobile=True)
    q = page.evaluate
    q("openModal('zucchini')")
    page.wait_for_timeout(600)
    out = []
    for f in (0.15, 0.55, 0.9, 0.98):
        x, y = q(f"(() => {{ const r = document.querySelector('#modal .mc-track').getBoundingClientRect(); return [r.left + {f} * r.width, r.top + r.height / 2]; }})()")
        page.touchscreen.tap(x, y)
        page.wait_for_timeout(60)
        e = q("() => { const t = document.getElementById('tip').getBoundingClientRect(), m = document.getElementById('modal').getBoundingClientRect(); return [t.left - m.left, m.right - t.right]; }")
        if min(e) < 7.5:
            out.append((f, e))
    s.check(not out, f"rail tip: tapped across the rail after an earlier tap, a finger's tip stays inside the dialog ({out})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 7, 15))
    q = page.evaluate
    q("() => showPanel('guides', false)")
    page.focus('#guide-search')
    page.keyboard.press("Tab")
    sk = q("(() => { const a = document.activeElement; return [a.id, a.textContent, getComputedStyle(a).position, Math.round(a.getBoundingClientRect().height)]; })()")
    s.check(sk == ["guide-skip", "Skip past the guides (84 plants)", "absolute", sk[3]] and sk[3] >= 30, f"keyboard: past the search box, a link skips the guides' 158 Tab stops ({sk})")
    page.keyboard.press("Enter")
    s.check(q("document.activeElement.id") == "page-foot", "keyboard: Skip past the guides lands on the footer")
    q("() => document.querySelector('#guide-filters [data-cat=fav]').click()")
    s.check(q("document.getElementById('guide-skip').hidden"), "keyboard: a short guide list needs no skip link")
    q("() => document.querySelector('#guide-filters [data-cat=all]').click()")
    page.focus('.pcard[data-open="tomato"] .cardbtn')
    page.keyboard.press("Enter")
    page.wait_for_function("() => isModalOpen()")
    page.wait_for_timeout(500)
    left = []
    for _ in range(30):
        page.keyboard.press("Tab")
        if not q("document.getElementById('modal').contains(document.activeElement)"):
            left.append(q("document.activeElement.tagName"))
    page.focus("#modal-close")
    page.keyboard.press("Shift+Tab")
    last = q("(() => { const a = document.activeElement; return a.classList.contains('rel-chip') && !a.nextElementSibling; })()")
    s.check(not left and last, f"keyboard: Tab and Shift+Tab wrap around inside an open guide ({left[:3]}, last chip: {last})")
    page.focus("#modal-close")
    for _ in range(4):
        page.keyboard.press("Tab")
        if q("document.activeElement.classList.contains('mc-track')"):
            break
    r = q("""() => { const a = document.activeElement; return [a.getAttribute('role'), a.getAttribute('aria-valuenow'), a.getAttribute('aria-valuetext'),
      document.getElementById('tip').style.display, getComputedStyle(a).outlineStyle]; }""")
    today = q("String(dayIndex(7, 15))")
    s.check(r[:4] == ["slider", today, "Jul 15, today. Next: harvest from Jul 25.", "block"] and r[4] == "solid",
            f"keyboard: Tab reaches the timeline as a slider on today, ringed, with its tip shown ({r})")
    page.keyboard.press("ArrowRight")
    page.keyboard.press("PageUp")
    r = q("() => { const a = document.activeElement; return [a.getAttribute('aria-valuenow'), a.getAttribute('aria-valuetext'), document.getElementById('tip').innerText.split(String.fromCharCode(10))[0]]; }")
    s.check(r == [str(int(today) + 8), "Jul 23. Next: harvest from Jul 25.", "Jul 23"], f"keyboard: arrows step a day and Page Up a week, the tip and the value alike ({r})")
    page.keyboard.press("End")
    r = q("() => { const a = document.activeElement, t = document.getElementById('tip').getBoundingClientRect(), m = document.getElementById('modal').getBoundingClientRect(), k = a.getBoundingClientRect(); return [a.getAttribute('aria-valuetext'), t.top >= k.bottom || (t.bottom <= k.top && k.bottom + 10 + t.height > innerHeight - 8), t.right <= m.right]; }")
    s.check(r == ["Oct 31. Next: start indoors from Apr 10 next year. More than 9 years in 10 have had a frost by this date.", True, True],
            f"keyboard: End goes to Oct 31, its frost odds in words; the tip hangs below the rail (above it only without room), inside the dialog ({r})")
    page.keyboard.press("Tab")
    s.check(q("document.getElementById('tip').style.display") == "none", "keyboard: leaving the rail puts its tip away")
    s.no_errors(errors, "keyboard paths")
    ctx.close()



def test_freeze_later_and_marks_v171(s, browser, base):
    # v1.71: a frost tonight with a hard freeze later in the week gives both lows, and says what to do before the freeze
    # and what it leaves standing, never the light-frost reassurance; on a spring hard-freeze night every plant-out
    # window waits ("wait: hard freeze tonight"), and the forecast card names it; card dates never run past a card
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 10, 10))
    q = page.evaluate
    adv = lambda y, mo, d, low, night, risk: q(f"() => {{ const a = adviceFor(new Date({y}, {mo - 1}, {d}, 12), {low}, '{night}', null, 'tonight', {risk}); return [a.head.replace(/\\u00a0/g, ' '), a.body, a.after || '']; }}")
    fall = adv(2026, 10, 10, 26, "Tuesday Night", 33)
    hardy = q("FALL_FREEZE_HARDY")
    s.check(fall[0] == "Frost possible tonight — cover and pick"
            and fall[1].startswith("The National Weather Service expects a low of 33°F tonight, and 26°F Tuesday night, a hard freeze. Cover tomatoes")
            and fall[2] == "Before Tuesday night, pick what’s ripe: covers usually won’t save tender plants below about 28°F. " + hardy,
            f"frost, then freeze (fall): tonight leads, both lows in the lede, and what the freeze leaves standing ({fall})")
    spring = adv(2027, 5, 10, 26, "Tuesday Night", 31)
    late = adv(2027, 5, 26, 27, "Saturday Night", 33)
    s.check("light frost" not in spring[2] and q("SPRING_FREEZE_HARDY") in spring[2] and spring[2].startswith("Before Tuesday night, bring seedlings and potted plants inside"),
            f"frost, then freeze (early May): no light-frost line; bring them in before the freeze ({spring[2]})")
    s.check("can still go in" not in late[2] and "there’s still time to replant" in late[2] and "a low of 33°F tonight, and 27°F Saturday night" in late[1],
            f"frost, then freeze (late May): nothing invited in ahead of it; how long there is to replant ({late})")
    plain = adv(2026, 10, 10, 33, "Tonight", 33)
    s.check(plain[2] == "Kale, carrots, and brassicas can stay — light frost improves them." and "The coldest low in the forecast is 33°F tonight." in plain[1],
            f"frost, no freeze: the front reads as before ({plain})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=central(2027, 5, 10), low=26)
    q = page.evaluate
    rows = q("Object.fromEntries([...document.querySelectorAll('#wx-windows .windows .task')].map(t => [t.querySelector('[data-open]') ? t.querySelector('[data-open]').textContent : t.textContent.split(' —')[0], t.textContent]))")
    s.check("wait: hard freeze tonight" in rows.get("Cabbage", "") and "wait: hard freeze tonight" in rows.get("Onions (sets)", "")
            and "wait" not in rows.get("Spinach", "x wait"),
            f"hard freeze (May 10, 26°F): plant-out windows wait, seed sowing doesn't ({rows})")
    card = q("[...document.querySelectorAll('.wx-card.frosty .frost')].map(c => c.textContent)")
    chips = q("[...new Set([...document.querySelectorAll('.pcard .now-chip.wait')].map(c => c.textContent))].sort()")
    s.check([c.strip() for c in card] == ["· hard freeze"] and chips == ["Wait: freeze", "Wait: hard freeze tonight"],
            f"hard freeze: the forecast card and the cards' chips name it ({card} | {chips})")
    q("openModal('cabbage')")
    st = q("document.querySelector('#modal .mc-now').textContent")
    s.check(st == "Open now, but wait: hard freeze tonight.", f"hard freeze: the cabbage guide says to wait too ({st})")
    s.no_errors(errors, "hard freeze marks")
    ctx.close()
    clip = {}
    for w in (1280, 1600):
        ctx, page, errors, _ = open_page(browser, base, path="/index.html#guides", when=central(2026, 10, 11), viewport={"width": w, "height": 900})
        clip[w] = page.evaluate("""() => [...document.querySelectorAll('#guide-cards .pcard:not([hidden]) .when')].filter(w => { const c = w.closest('.pbody').getBoundingClientRect();
          return [...w.querySelectorAll('span')].some(s => s.getBoundingClientRect().right > c.right + 0.5); }).map(w => w.closest('.pcard').dataset.open)""")
        ctx.close()
    s.check(not any(clip.values()), f"cards: on a four-across desktop grid, no card's dates run past its edge in October ({clip})")



def test_text_and_links_v172(s, browser, base):
    # v1.72: October's frost-free front doesn't send readers to tomatoes after their season; a front with a hard freeze
    # in it links what it says survives to sources.html#freeze, and the cover steps are a list to screen readers; the
    # keyboard's date tip sits under the timeline's key; Save and Share wear the teal ring
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=central(2026, 10, 11))
    body = page.evaluate("document.querySelector('#wx-advice .wx-status p').textContent")
    s.check("Keep picking whatever’s still ripening and keep row covers handy." in body and "tomatoes" not in body,
            f"October: a frost-free week names nothing the tool says is done ({body})")
    ctx.close()
    for when, low, freeze in ((central(2026, 9, 25), 26, True), (central(2026, 9, 25), 31, False), (central(2027, 5, 26), 27, True)):
        ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=when, low=low)
        f = page.evaluate("""() => { const a = document.querySelector('#wx-advice .wx-status'), z = a.querySelector('a[href="sources.html#freeze"]');
          return [a.querySelector('.cover-how ol').getAttribute('role'), !!z && z.target === '_blank' && z.closest('p') === a.lastElementChild]; }""")
        s.check(f == ["list", freeze], f"frost front ({when.date()}, {low}°F): the steps are a list; a hard freeze's list links its sources ({f})")
        ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 7, 15))
    q = page.evaluate
    q("() => showPanel('guides', false)")
    page.focus('.pcard[data-open="tomato"] .cardbtn')
    page.keyboard.press("Enter")
    page.wait_for_function("() => isModalOpen()")
    page.wait_for_timeout(500)
    for _ in range(4):   # a Safety line's link may come before the rail
        page.keyboard.press("Tab")
        if q("document.activeElement.classList.contains('mc-track')"):
            break
    page.keyboard.press("ArrowRight")
    g = q("""() => { const t = document.getElementById('tip').getBoundingClientRect(), k = document.querySelector('#modal .mc-key').getBoundingClientRect();
      return [document.activeElement.classList.contains('mc-track'), t.top >= k.bottom || t.bottom <= k.top || t.bottom > innerHeight - 8]; }""")
    s.check(g == [True, True], f"keyboard: the rail's tip sits clear of the key it's read against ({g})")
    rings = []
    for _ in range(2):
        page.keyboard.press("Tab")
        rings.append(q("[document.activeElement.id, getComputedStyle(document.activeElement).outlineStyle, getComputedStyle(document.activeElement).outlineWidth]"))
    s.check(rings == [["modal-star", "solid", "2px"], ["modal-share", "solid", "2px"]], f"keyboard: Save and Share wear the 2px teal ring ({rings})")
    s.no_errors(errors, "text and links")
    ctx.close()
    src = open(os.path.join(ROOT, "sources.html"), encoding="utf-8").read()
    toc = src[src.index('<nav class="toc"'):src.index('</nav>')]
    s.check('href="#covering"' in toc and "<b>What a hard freeze leaves standing.</b>" in src, "sources: frost nights are in the contents; the hard-freeze section reads in two paragraphs")



def test_later_freeze_alert_v173(s, browser, base):
    # v1.73: a hard freeze later in the week reaches the masthead line, the tab and the announcement ("Frost tonight
    # (33°F), hard freeze Tuesday night (26°F): cover tonight, pick before Tuesday night."), and in spring the plant-out
    # windows wait for it; the monthly checklist agrees with the front, and its planting items carry the same wait mark;
    # on touch screens the frost path's text links reach 44px
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=central(2026, 10, 10), low={0: 33, 3: 26})
    q = page.evaluate
    page.wait_for_function("() => document.getElementById('sr-live').textContent.length > 0")
    a = q("[document.getElementById('season-pulse').textContent, document.querySelector('#tab-weather .tab-alert .sr-only').textContent, document.getElementById('sr-live').textContent]")
    msg = "Frost tonight (33°F), hard freeze Tuesday night (26°F): cover tonight, pick before Tuesday night."
    s.check(a[0].startswith(msg) and a[1] == ", frost tonight, hard freeze Tuesday night" and a[2] == msg,
            f"later freeze: the masthead, tab and announcement name both nights ({a})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=central(2027, 5, 10), low={0: 31, 3: 26})
    q = page.evaluate
    rows = q("Object.fromEntries([...document.querySelectorAll('#wx-windows .windows .task')].map(t => [t.querySelector('[data-open]') ? t.querySelector('[data-open]').textContent : '', t.textContent.replace(/\\s+/g, ' ')]))")
    tasks = q("[...document.querySelectorAll('#wx-tasks .task')].map(t => t.textContent.replace(/\\s+/g, ' ').trim())")
    pulse = q("document.getElementById('season-pulse').textContent")
    s.check(pulse.startswith("Frost tonight (31°F), hard freeze Thursday night (26°F): bring seedlings in tonight and Thursday night.")
            and "wait: hard freeze Thursday night" in rows.get("Cabbage", "") and "wait: hard freeze Thursday night" in rows.get("Onions (sets)", "")
            and "wait" not in rows.get("Spinach", "wait"),
            f"later freeze (May 10): plant-out windows wait for Thursday's hard freeze; seed sowing doesn't ({pulse} | {rows})")
    s.check(tasks[1] == "Plant potatoes, onion sets, and hardy perennials once the hard freeze Thursday night passes."
            and "until their planting windows open in late May and early June" in tasks[2] and "~May 15" not in tasks[2],
            f"checklist (May): its planting item waits for the freeze; tender crops wait for their windows, not a date already past ({tasks})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=central(2027, 6, 5), low=33)
    tasks = page.evaluate("[...document.querySelectorAll('#wx-tasks .task')].map(t => t.textContent.replace(/\\s+/g, ' ').trim())")
    s.check(tasks[0].endswith(", once the frost tonight passes.") and tasks[1].endswith(", once the frost tonight passes.") and "passes" not in tasks[2],
            f"checklist (June frost night): the tender-crop items wait, as the planting list does ({tasks})")
    sep = page.evaluate("MONTH_TASKS[9][0]")
    s.check(sep == "Watch nighttime lows — cover tomatoes and peppers for a light frost, and pick them before a hard freeze.",
            f"checklist (September): covers for a light frost, picking before a hard freeze, as the front says ({sep})")
    ctx.close()
    coarse = browser.browser_type.launch(args=["--blink-settings=primaryPointerType=2,availablePointerTypes=2,primaryHoverType=1,availableHoverTypes=1"])
    try:
        ctx, page, errors, _ = open_page(coarse, base, when=central(2026, 10, 10), low={0: 33, 3: 26}, viewport={"width": 375, "height": 812}, mobile=True)
        q = page.evaluate
        t = q("""() => { const hit = (a, x, y) => { const e = document.elementFromPoint(x, y); return !!e && (e === a || a.contains(e)); };
          const go = document.querySelector('.pulse .pa-go'), z = document.querySelector('.zone-about summary'), r = go.getBoundingClientRect(), zr = z.getBoundingClientRect(), x = r.left + r.width / 2;
          const ask = document.getElementById('tab-ask').getBoundingClientRect();
          return { coarse: matchMedia('(pointer: coarse)').matches, reach: hit(go, x, r.top - 20) && hit(go, x, r.bottom + 3), zone: hit(z, x, zr.top + 1),
            ask: Math.round(ask.width), tabsFit: document.querySelector('.tabs').scrollWidth <= document.querySelector('.tabs').clientWidth }; }""")
        s.check(t == {"coarse": True, "reach": True, "zone": True, "ask": t["ask"], "tabsFit": True} and t["ask"] >= 44,
                f"touch: the masthead's This Week link reaches 44px without taking the zone row's taps; the Ask tab is 44px wide ({t})")
        q("() => { const a = document.querySelector('footer .web-only > a'); a.scrollIntoView({ block: 'center' }); }")
        f = q("""() => { const a = document.querySelector('footer .web-only > a'), r = a.getBoundingClientRect(), x = r.left + r.width / 2, hit = y => { const e = document.elementFromPoint(x, y); return !!e && (e === a || a.contains(e)); };
          return [Math.round(r.height), hit(r.top - 12), hit(r.bottom + 12)]; }""")
        s.check(f[1] and f[2], f"touch: the footer's Sources & methodology link reaches 44px ({f})")
        q("openModal('garlic')")
        page.wait_for_timeout(500)
        c = q("(() => { const c = document.querySelector('#modal .rel-chip'), st = getComputedStyle(c); return [Math.round(c.getBoundingClientRect().height), st.alignItems]; })()")
        s.check(c == [44, "center"], f"touch: Keep exploring chips center their labels in the 44px pill ({c})")
        s.no_errors(errors, "later freeze, touch")
        ctx.close()
    finally:
        coarse.close()



def test_warnings_v176(s, browser, base):
    # v1.76: on a phone a poisonous plant's guide reaches its timeline on the first screen; the warnings' links reach
    # 44px on touch; plant names keep their capitals in sentences ("Japanese anemone")
    coarse = browser.browser_type.launch(args=["--blink-settings=primaryPointerType=2,availablePointerTypes=2,primaryHoverType=1,availableHoverTypes=1"])
    try:
        ctx, page, errors, _ = open_page(coarse, base, when=central(2026, 10, 22), viewport={"width": 375, "height": 812}, mobile=True)
        q = page.evaluate
        q("openModal('mayapple')")
        page.wait_for_timeout(600)
        # the box was 261px before v1.76 and took the first screen at 320px wide; the timeline's rail now ends on the
        # first screen of a 375px phone (CI has no web fonts, so the bound is loose)
        g = q("""() => { const b = document.querySelector('#modal .warnbox.poison').getBoundingClientRect(), r = document.querySelector('#modal .mini-cal .mc-track').getBoundingClientRect();
          return [Math.round(b.height), Math.round(r.bottom)]; }""")
        s.check(g[0] <= 215 and g[1] <= 812, f"phone: the Poisonous block stays short and the timeline's rail ends on the first screen ({g})")
        hit = q("""() => [...document.querySelectorAll('#modal .warnbox a, #modal .srcline a')].map(a => { a.scrollIntoView({ block: 'center' }); const r = a.getBoundingClientRect(), x = r.left + r.width / 2;
          return [r.top - 11, r.bottom + 10].every(y => { const e = document.elementFromPoint(x, y); return !!e && (e === a || a.contains(e)); }); })""")
        s.check(hit and all(hit), f"touch: the warning's and the sources line's links reach 44px ({hit})")
        s.no_errors(errors, "warnings v1.76")
        ctx.close()
    finally:
        coarse.close()
    ctx, page, errors, _ = open_page(browser, base)
    n = page.evaluate("sentenceName(PLANT_BY_ID['japanese-anemone'])")
    s.check(n == "Japanese anemone", f"copy: Japanese keeps its capital in a sentence ({n})")
    ctx.close()



def test_warnings_v178(s, browser, base):
    # v1.78: an amber box leads with its own hazard ("Toxic to cats:") in one sentence, never "poisonous", and is never
    # taller than the Poisonous box; poison's color stays apart from the calendar's in both themes; a window that
    # closes on a frost night says to plant tomorrow instead; "Symptoms" has a touch target of its own
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    amber = q("PLANTS.filter(p => p.warn).map(p => [p.id, p.warnTag, p.warn])")
    heads = {}
    for pid, tag, text in amber:
        q(f"() => {{ closeModalUI(); openModal('{pid}'); }}")
        heads[pid] = q("document.querySelector('#modal .warnbox b').textContent")
    s.check(all(heads[pid] == tag + ":" for pid, tag, _ in amber) and not [pid for pid, _, t in amber if "poison" in t.lower()],
            f"warnings: each amber box leads with its own hazard and never says poisonous ({heads})")
    ctx.close()
    for scheme in ("light", "dark"):
        ctx, page, errors, _ = open_page(browser, base, scheme=scheme)
        c = page.evaluate("""() => { const cs = getComputedStyle(document.documentElement), rgb = v => { const i = document.createElement('i'); i.style.color = cs.getPropertyValue(v); document.body.appendChild(i); const m = getComputedStyle(i).color.match(/\\d+/g).map(Number); i.remove(); return m; };
          const P = rgb('--poison'); return ['--t-indoor', '--t-plant', '--t-sow', '--t-harvest', '--status-warn'].map(v => { const T = rgb(v); return Math.round(Math.hypot(P[0] - T[0], P[1] - T[1], P[2] - T[2])); }); }""")
        s.check(min(c) >= 60, f"warnings ({scheme}): poison's color stays well apart from the calendar's and frost's colors (RGB distances {c})")
        ctx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=central(2027, 6, 5), low=33)
    rows = page.evaluate("[...document.querySelectorAll('#wx-windows .windows .task')].map(t => t.textContent.replace(/\\s+/g, ' ').trim())")
    last = [r for r in rows if "through today" in r and "wait:" in r]
    s.check(last and all(r.endswith("wait: frost tonight; plant tomorrow instead") for r in last),
            f"frost night: a window's last day says to plant tomorrow instead of an impossible wait ({last[:2]})")
    ctx.close()
    coarse = browser.browser_type.launch(args=["--blink-settings=primaryPointerType=2,availablePointerTypes=2,primaryHoverType=1,availableHoverTypes=1"])
    try:
        for w, h in ((375, 812), (320, 640)):
            ctx, page, errors, _ = open_page(coarse, base, viewport={"width": w, "height": h}, mobile=True)
            q = page.evaluate
            q("openModal('mayapple')")
            page.wait_for_timeout(400)
            poison = q("Math.round(document.querySelector('#modal .warnbox.poison').getBoundingClientRect().height)")
            t = q("""() => { const sm = document.querySelector('#modal .pz-sym summary'), a = document.querySelector('#modal .pz-foot a'); sm.scrollIntoView({ block: 'center' });
              const r = sm.getBoundingClientRect(), x = r.left + r.width / 2, who = y => { const e = document.elementFromPoint(x, y); return e && (e === sm || sm.contains(e)) ? 'sym' : e && (e === a || a.contains(e)) ? 'link' : 'other'; };
              return [r.top - 9, r.bottom + 9].map(who); }""")
            tallest = 0
            for pid in ("tomato", "beans", "potato", "parsnip", "daylily", "st-johns-wort", "wild-ginger", "onion", "garlic", "chives"):
                q(f"() => {{ closeModalUI(); openModal('{pid}'); }}")
                tallest = max(tallest, q("Math.round(document.querySelector('#modal .warnbox').getBoundingClientRect().height)"))
            s.check(t == ["sym", "sym"] and tallest <= poison, f"touch ({w}px): Symptoms reaches 44px on its own, and no amber box outweighs the Poisonous one ({t}, {tallest} vs {poison})")
            ctx.close()
    finally:
        coarse.close()



AXE = ROOT / "tests" / "vendor" / "axe.min.js"
AXE_RUN = """async () => { const r = await axe.run(document, { runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] } });
  return r.violations.map(v => `${v.id} (${v.impact}): ${v.nodes.slice(0, 3).map(n => n.target.join(' ')).join(', ')}`); }"""
# the focused element is under something else at its center and two corners (WCAG 2.2, 2.4.11 Focus Not Obscured)
FOCUS_HIDDEN = """() => { const a = document.activeElement; if (!a || a === document.body) return null;
  const r = a.getBoundingClientRect(); if (!r.width || !r.height) return null;
  const pts = [[r.left + r.width / 2, r.top + r.height / 2], [r.left + 3, r.top + 3], [r.right - 3, r.bottom - 3]].filter(([x, y]) => x >= 0 && y >= 0 && x < innerWidth && y < innerHeight);
  if (!pts.length) return null;
  const under = pts.filter(([x, y]) => { const e = document.elementFromPoint(x, y); return e && e !== a && !a.contains(e) && !e.contains(a); });
  return under.length === pts.length ? `${a.id || a.className} under ${(document.elementFromPoint(...pts[0]) || {}).id || ''}` : null; }"""


def test_quick_wins_v179(s, browser, base):
    # v1.79: axe-core (vendored, pinned) finds no WCAG 2.2 A/AA failures in any view; Tab never lands on something
    # hidden under the tool's own messages; ★ My garden travels as a link (?plants=…) that opens just those plants
    phone = {"viewport": {"width": 375, "height": 812}, "mobile": True}
    views = [("desktop", {}, None), ("dark", {"scheme": "dark"}, None), ("phone", phone, None),
             ("guide", {}, "openModal('mayapple')"), ("dark guide", {"scheme": "dark"}, "openModal('daylily')"),
             ("frost week", {"path": "/index.html#weather", "when": central(2026, 10, 10), "low": {0: 33, 3: 26}}, None),
             ("guides", {"path": "/index.html#guides"}, None), ("ask", {"path": "/index.html#ask"}, None),
             ("shared list", {"path": "/index.html?plants=tomato,garlic#guides"}, None)]
    for name, kw, act in views:
        ctx, page, errors, _ = open_page(browser, base, **kw)
        if act:
            page.evaluate(act)
        page.wait_for_timeout(700)
        page.add_script_tag(path=str(AXE))
        v = page.evaluate(AXE_RUN)
        s.check(not v, f"axe ({name}): no WCAG 2.2 A/AA violations ({'; '.join(v[:4])})")
        ctx.close()
    for name, kw in (("desktop", {}), ("phone", phone)):
        for path in ("/index.html", "/index.html#guides", "/index.html#weather"):
            ctx, page, errors, _ = open_page(browser, base, path=path, **kw)
            page.wait_for_timeout(400)
            hidden = []
            for _ in range(140):
                page.keyboard.press("Tab")
                r = page.evaluate(FOCUS_HIDDEN)
                if r:
                    hidden.append(r)
            s.check(not hidden, f"focus ({name} {path}): Tab never lands on something hidden under a message or bar ({hidden[:3]})")
            ctx.close()

    # Share my list: only on My garden with something starred; the link names the starred plants with plain commas
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#guides", storage={"wg:favs": json.dumps(["garlic", "tomato"])})
    q = page.evaluate
    btn = "document.getElementById('share-list-btn').hidden"
    before = q(btn)
    page.click('#guide-filters .fbtn[data-cat="fav"]')
    after, url = q(btn), q("listUrl()")
    s.check(before and not after and url.endswith("?plants=tomato,garlic#guides"),
            f"shared list: Share my list shows on My garden once something's starred, and links those plants ({before}, {after}, {url})")
    ctx.close()
    coarse = browser.browser_type.launch(args=["--blink-settings=primaryPointerType=2,availablePointerTypes=2,primaryHoverType=1,availableHoverTypes=1"])
    try:
        ctx, page, errors, _ = open_page(coarse, base, path="/index.html#guides", **phone)
        d = page.evaluate("getComputedStyle(document.getElementById('share-list-btn')).display")
        s.check(d == "none", f"touch: a hidden Share my list stays hidden (and out of the Tab order) on a phone ({d})")
        ctx.close()
    finally:
        coarse.close()

    # a shared link opens just those plants (unknown names dropped), says what it is, and keeps them on request
    ctx, page, errors, _ = open_page(browser, base, path="/index.html?plants=tomato,garlic,notaplant,LUPINE")
    q = page.evaluate
    st = q("""() => ({ tab: document.querySelector('.tab[aria-selected="true"]').dataset.panel, cards: [...document.querySelectorAll('.pcard:not([hidden])')].map(c => c.dataset.open).sort().join(),
      note: document.getElementById('shared-note').textContent, search: location.search, hash: location.hash,
      on: document.querySelectorAll('#guide-filters .fbtn.on').length })""")
    s.check(st["tab"] == "guides" and st["cards"] == "garlic,lupine,tomato" and st["note"].startswith("A shared list of 3 plants: ") and st["on"] == 0
            and st["search"] == "?plants=tomato,garlic,lupine" and st["hash"] == "#guides",
            f"shared list: a ?plants= link opens the guides on just those plants and says so ({st})")
    page.click('#shared-note [data-shared="add"]')
    page.wait_for_timeout(200)
    kept = q("""() => ({ favs: JSON.parse(localStorage.getItem('wg:favs') || '[]').sort().join(), cat: guideCat, note: document.getElementById('shared-note').hidden,
      search: location.search, toast: document.getElementById('toast').textContent })""")
    s.check(kept["favs"] == "garlic,lupine,tomato" and kept["cat"] == "fav" and kept["note"] and "plants=" not in kept["search"]
            and kept["toast"].startswith("Added 3 plants to ★ My garden"),
            f"shared list: Add them keeps the list in My garden and leaves the shared view ({kept})")
    s.check(not errors, f"shared list: no console errors ({errors[:3]})")
    ctx.close()



def test_launch_state_v180(s, browser, base):
    # v1.80, the pre-launch review. The tool goes live in late November, a state no earlier round looked at:
    # the phone calendar header fits, the winter forecast calls snow snow and keeps its frost flags for the growing
    # season, an embed never fights its own scrollbar, and the guide text matches what its sources say.
    winter = central(2026, 11, 26)
    for w in (390, 375, 360, 320):
        ctx, page, errors, _ = open_page(browser, base, when=winter, low=14, viewport={"width": w, "height": 740}, mobile=True)
        m = page.evaluate("""() => { const d = document.documentElement, seg = document.querySelector('.cal-head .seg').getBoundingClientRect(),
          card = document.querySelector('.cal-head').parentElement.getBoundingClientRect();
          return { over: d.scrollWidth - d.clientWidth, out: Math.round(seg.right - card.right), count: document.querySelector('.cal-head .cal-count').textContent }; }""")
        s.check(m["over"] <= 0 and m["out"] <= 0 and m["count"] == "First 6 to open next spring",
                f"off-season phone ({w}px): the count wraps and Chart/List stays inside its card, no sideways scroll ({m})")
        ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 1, 12), low=5, viewport={"width": 375, "height": 740}, mobile=True)
    jan = page.evaluate("[document.querySelector('.cal-head .cal-count').textContent, document.getElementById('season-pulse').textContent]")
    s.check(jan[0] == "First 6 to open this spring", f"after New Year the spring ahead is this spring ({jan})")
    ctx.close()

    # the winter forecast: lows without flags, and precipitation named for what's falling
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=winter, low=14)
    q = page.evaluate
    cards = q("[...document.querySelectorAll('.wx-card')].map(c => [c.className, c.textContent.replace(/\\s+/g, ' ').trim()])")
    s.check(not [c for c in cards if "frosty" in c[0] or "cold-low" in c[0] or "freeze" in c[1] or "frost" in c[1]],
            f"winter forecast: no frost or freeze flags while nothing tender is out ({cards[0]})")
    wet = q("""() => { const P = (name, day, temp, cond, pop) => ({ name, isDaytime: day, temp, cond, pop });
      renderForecast([P('Today', true, 30, 'Snow Likely', 60), P('Tonight', false, 12, 'Chance Snow Showers', 40),
        P('Friday', true, 34, 'Mostly Sunny', 10), P('Friday Night', false, 27, 'Freezing Rain then Light Rain', 90),
        P('Saturday', true, 40, 'Rain Showers', 50), P('Saturday Night', false, 33, 'Cloudy', 10)], new Date().toISOString(), null);
      return [...document.querySelectorAll('.wx-card')].map(c => (c.querySelector('.rain') || { textContent: '' }).textContent.replace(/^\\s*·\\s*/, '')); }""")
    s.check(wet[:3] == ["snow 60%", "precip 90% overnight", "rain 50%"], f"forecast: snow is snow, a mix is precip, and a night's chance says overnight ({wet})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=central(2026, 10, 10), low={0: 33, 3: 26})
    fall = page.evaluate("""({ flags: [...document.querySelectorAll('.wx-card.frosty')].length, text: document.querySelector('.wx-status').textContent })""")
    s.check(fall["flags"] == 2 and "Bring in pumpkins and winter squash, stems on, before the freeze." in fall["text"]
            and "carrots keep in the ground under a straw mulch" in fall["text"],
            f"fall freeze: the flags are back in season, and the front brings in squash and leaves carrots ({fall['flags']})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=central(2027, 4, 16), low=45)
    early = page.evaluate("document.querySelector('.wx-status').textContent")
    s.check("Spinach can go out" in early and "potatoes" not in early, f"early season: the front names only crops whose windows are open ({early[:160]})")
    ctx.close()

    # an embed's frame is never a fraction of a pixel short: no inner scrollbar, no resize loop, at 125% and 150%
    for dsf in ("1.25", "1.5"):
        scaled = browser.browser_type.launch(ignore_default_args=["--hide-scrollbars"], args=["--force-device-scale-factor=" + dsf])
        try:
            # a host article the suite writes itself (the embed test page in the project folder isn't published)
            ctx, page, errors, _ = open_page(scaled, base, when=winter, low=14)
            page.set_content(f"""<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head>
              <body style="margin:0;background:#fff;font-family:sans-serif"><div style="max-width:900px;margin:0 auto;padding:40px 20px">
              <h1>Ask a Master Gardener</h1><p>Article text.</p>
              <iframe id="wausau-grower" src="{base}/index.html" style="width:100%;min-height:900px;border:0" allow="clipboard-write; web-share"></iframe>
              <p>After the embed.</p></div>
              <script>
                window.__heights = [];
                addEventListener('message', e => {{
                  if (!e.data || e.data.id !== 'wausau-grower' || e.data.type !== 'wpr-embed-height') return;
                  __heights.push(e.data.height); document.getElementById('wausau-grower').style.height = e.data.height + 'px';
                }});
              </script></body></html>""")
            page.wait_for_function("() => __heights.length > 0")
            frame = next(f for f in page.frames if f is not page.main_frame and f.url.startswith(base))
            frame.wait_for_function("() => document.querySelectorAll('.pcard').length === PLANTS.length")
            page.wait_for_timeout(2200)
            bad = []
            for tab in ("tab-calendar", "tab-weather", "tab-ask"):
                frame.click("#" + tab)
                page.wait_for_timeout(1200)
                n0 = page.evaluate("__heights.length")
                page.wait_for_timeout(1500)
                inner = frame.evaluate("({ bar: innerWidth - document.documentElement.clientWidth, h: document.body.getBoundingClientRect().height })")
                m = {"msgs": page.evaluate("__heights.length") - n0, "bar": inner["bar"],
                     "short": round(inner["h"] - page.evaluate("document.getElementById('wausau-grower').getBoundingClientRect().height"), 2)}
                if m["msgs"] > 1 or m["bar"] > 0 or m["short"] > 0.01:
                    bad.append((tab, m))
            s.check(not bad, f"embed at {dsf}x: the frame is as tall as its page on every tab, with no scrollbar and no resize loop ({bad})")
            ctx.close()
        finally:
            scaled.close()

    # guide text and labels that now match their sources
    ctx, page, errors, _ = open_page(browser, base)
    q = page.evaluate
    data = q("""() => { const P = id => PLANT_BY_ID[id]; return {
      days: (openModal('tomato'), [...document.querySelectorAll('#modal .spec')].map(x => x.textContent).find(t => t.startsWith('Time to harvest'))),
      geranium: barLabel(P('geranium'), P('geranium').bars[0]), begonia: barLabel(P('begonia'), P('begonia').bars[0]),
      marigold: P('marigold').bars.map(b => b.t).join(''), mayapple: P('mayapple').poison.parts, bloodroot: P('bloodroot').poison.eaten,
      bugbane: P('bugbane').poison.symptoms, garlic: P('garlic').desc, march: MONTH_TASKS[3].join(' '), october: MONTH_TASKS[10].join(' ') }; }""")
    s.check(data["days"] == "Time to harvest60–80\u00a0days from transplant", f"guides: time to harvest carries its unit ({data['days']!r})")
    s.check(data["geranium"] == "Pot up stored plants" and data["begonia"] == "Start tubers indoors" and data["marigold"] == "itsh",
            f"calendar: an indoor start that isn't seed says what it is, and marigold seedlings get a plant-out window ({data['geranium']}, {data['begonia']}, {data['marigold']})")
    s.check("seeds" in data["mayapple"] and data["bloodroot"] == "Can be fatal" and "NC State warns that large amounts can be fatal" in data["bugbane"],
            f"safety: the Poisonous boxes say what their sources say ({data['mayapple']}; {data['bloodroot']})")
    s.check("6–8 weeks before the ground freezes" in data["garlic"] and "eppers wait for early April" in data["march"] and "Plant garlic" in data["october"],
            "text: garlic timing and the checklist agree with the calendar")
    meta = q("[document.querySelector('meta[name=description]').content, document.querySelector('script[type=\"application/ld+json\"]').textContent].join(' ')")
    s.check("showcase" not in meta, "meta: the description promises only what launch mode shows")
    ctx.close()

    # the phone List view: a plant's name is a full-height target
    coarse = browser.browser_type.launch(args=["--blink-settings=primaryPointerType=2,availablePointerTypes=2,primaryHoverType=1,availableHoverTypes=1"])
    try:
        ctx, page, errors, _ = open_page(coarse, base, path="/index.html?calendar=all&view=list", viewport={"width": 390, "height": 844}, mobile=True)
        t = page.evaluate("""() => { const a = document.querySelector('.cal-trow .nm'); a.scrollIntoView({ block: 'center' });
          const r = a.getBoundingClientRect(), x = r.left + 40, hit = y => { const e = document.elementFromPoint(x, y); return !!e && (e === a || a.contains(e)); };
          return [hit(r.top - 10), hit(r.top + r.height / 2), hit(r.bottom + 10)]; }""")
        s.check(t == [True, True, True], f"touch: a plant's name in the List view is a 44px target ({t})")
        ctx.close()
    finally:
        coarse.close()



def test_planning_season_v181(s, browser, base):
    # v1.81: November through February the Calendar leads with a board for picking next year's plants (each pick is a
    # star), This Week swaps its Frost outlook box for the road to spring, and the list prints as a named calendar.
    winter = central(2026, 11, 26)
    ctx, page, errors, _ = open_page(browser, base, when=winter, low=14)
    q = page.evaluate
    board = q("""() => { const p = document.getElementById('plan'); return { hidden: p.hidden, h: document.getElementById('plan-h').textContent,
      tiles: [...p.querySelectorAll('.plan-tile')].map(t => t.textContent.trim()), pressed: p.querySelectorAll('.plan-tile[aria-pressed="true"]').length,
      mine: document.getElementById('plan-mine').textContent.replace(/\\s+/g, ' ').trim(), before: p.compareDocumentPosition(document.getElementById('cal-filters')) === 4 }; }""")
    s.check(not board["hidden"] and board["h"] == "Plan your 2027 garden" and len(board["tiles"]) == 12 and board["tiles"][0] == "Tomatoes"
            and board["pressed"] == 0 and "Nothing picked yet" in board["mine"] and board["before"],
            f"planning season: the Calendar leads with a board of twelve plants to pick, ahead of the chart ({board['h']}, {len(board['tiles'])})")
    page.click('.plan-tile[data-plan-id="pepper"]')
    page.click('.plan-tile[data-plan-id="tomato"]')
    page.click('.plan-tile[data-plan-id="garlic"]') if q("!!document.querySelector('.plan-tile[data-plan-id=\"garlic\"]')") else None
    page.click('.plan-tile[data-plan-id="zinnia"]')
    got = q("""() => ({ favs: JSON.parse(localStorage.getItem('wg:favs') || '[]').sort().join(), pressed: [...document.querySelectorAll('.plan-tile[aria-pressed="true"]')].map(t => t.dataset.planId).sort().join(),
      mine: document.getElementById('plan-mine').textContent.replace(/\\s+/g, ' ').trim(), steps: [...document.querySelectorAll('.pm-steps li')].map(l => l.textContent.replace(/\\s+/g, ' ').trim()),
      chip: document.querySelector('#cal-filters .fbtn[data-cat="fav"]').textContent.trim(), star: document.querySelector('.pcard .star[data-fav="tomato"]').getAttribute('aria-pressed'),
      acts: [...document.querySelectorAll('.pm-acts > *')].map(b => b.textContent), keep: [...document.querySelectorAll('#plan-keep .mbtn')].map(b => b.textContent),
      keepOpen: document.getElementById('plan-keep').open })""")
    s.check(got["favs"] == "pepper,tomato,zinnia" and got["pressed"] == "pepper,tomato,zinnia" and got["mine"].startswith("Your 2027 garden 3 plants picked. Your first date is May 25, 180 days away.")
            and got["steps"] == ["May 25 Tomato: plant out (or start indoors Apr 10)", "May 25 Zinnia: direct sow", "Jun 5 Bell Pepper: plant out (or start indoors Apr 1)"]
            and got["chip"] == "★ My garden (3)" and got["star"] == "true"
            and got["acts"] == ["See my calendar", "Print my 2027 calendar"] and got["keep"] == ["Send it to myself", "Add the dates to my calendar", "Get WPR’s free newsletter"]
            and got["keepOpen"] and "Saved in this browser. Send it to yourself so it can’t get lost." in got["mine"],
            f"planning season: each pick is a star; the strip gives first dates for plants the reader buys, and ways to keep the plan ({got})")
    page.click('.plan-tile[data-plan-id="zinnia"]')
    s.check(q("JSON.parse(localStorage.getItem('wg:favs')).sort().join()") == "pepper,tomato", "planning season: tapping a picked plant takes it back out")

    # the named calendar: a name for the top of the page, the year, every date under the chart
    q("() => { window.print = () => { window.__printed = (window.__printed || 0) + 1; }; }")
    page.click('[data-plan-act="print"]')
    page.fill('#plan-name', 'The Kowalski garden')
    page.click('#plan-print button[type="submit"]')
    pr = q("""() => ({ n: window.__printed, plan: document.body.classList.contains('print-plan'), title: document.getElementById('print-title').textContent,
      dates: [...document.querySelectorAll('#print-dates p')].map(x => x.textContent), cat: calCat, kept: JSON.parse(localStorage.getItem('wg:garden')) })""")
    s.check(pr["n"] == 1 and pr["plan"] and pr["title"] == "The Kowalski garden · 2027 planting calendar" and pr["cat"] == "fav" and pr["kept"] == "The Kowalski garden"
            and pr["dates"] == ["Tomato Transplant / plant out May 25–Jun 10 · Harvest Jul 25–Sep 30",
                                "Bell Pepper Transplant / plant out Jun 5–Jun 15 · Harvest Aug 1–Sep 25"],
            f"print: the reader's calendar prints under their own name and year, with every date beneath the chart ({pr})")
    page.emulate_media(media="print")
    shown = q("""[getComputedStyle(document.getElementById('print-title')).display, getComputedStyle(document.getElementById('print-dates')).display,
      getComputedStyle(document.querySelector('#panel-calendar > h2')).display, getComputedStyle(document.getElementById('plan')).display]""")
    s.check(shown == ["block", "block", "none", "none"], f"print: the named title replaces the heading, and the board stays off the page ({shown})")
    page.emulate_media(media="screen")
    page.click('#print-btn')
    s.check(not q("document.body.classList.contains('print-plan')"), "print: the ordinary Print button goes back to the ordinary page")

    # This Week: the road to spring, the reader's own dates on it, and the way back to the board
    q("showPanel('weather', false)")
    road = q("""() => ({ label: document.getElementById('wx-tiles').getAttribute('aria-label'), h: document.querySelector('#wx-tiles h4').textContent,
      stops: [...document.querySelectorAll('.road li')].map(l => l.textContent.replace(/\\s+/g, ' ').trim()), now: document.querySelectorAll('.road li.now').length,
      go: document.querySelector('.road-go').textContent.trim(), head: document.querySelector('.wx-status h3').textContent,
      arts: document.querySelectorAll('.front-plan .fp-art').length, front: document.querySelector('.front-plan .plan-go').textContent.trim(),
      win: document.getElementById('wx-windows').textContent.replace(/\\s+/g, ' ') })""")
    s.check(road["label"] == "Road to spring" and road["h"] == "Road to spring" and road["now"] == 1
            and road["stops"] == ["~Oct 1 First-frost date 56 days ago", "Today Nov 26", "Apr 15 Outdoor planting begins 140 days", "~May 15 Last-frost date 170 days",
                                  "May 25 ★ Yours: Tomato: plant out 180 days", "Jun 5 ★ Yours: Bell Pepper: plant out 191 days"]
            and road["go"].startswith("Your 2027 garden"), f"road to spring: today sits between the two frost dates, with the reader's first dates on it ({road['stops']})")
    s.check(road["head"] == "Plan next year’s garden" and road["arts"] == 2 and road["front"].startswith("2 plants in your 2027 garden")
            and "Your plants’ first dates" in road["win"] and "Bell Pepper — plant out opens Jun 5" in road["win"],
            f"This Week in winter: the front shows the reader's picks and their first dates ({road['head']}, {road['arts']}, {road['front']})")
    page.click('.front-plan .plan-go')
    back = q("[currentPanel, document.activeElement && document.activeElement.id]")
    s.check(back == ["calendar", "plan-h"], f"This Week: the picks lead back to the board ({back})")
    s.check(not errors, f"planning season: no console errors ({errors[:3]})")
    ctx.close()

    # with nothing picked the road names the three most people wait for, and the front offers six to start from
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=winter, low=14)
    empty = page.evaluate("""({ stops: [...document.querySelectorAll('.road li')].map(l => l.textContent.replace(/\\s+/g, ' ').trim()).slice(2),
      go: document.querySelector('.road-go').textContent.trim(), arts: document.querySelectorAll('.front-plan .fp-art').length, win: document.getElementById('wx-windows').textContent })""")
    s.check(empty["stops"] == ["Apr 15 Outdoor planting begins 140 days", "Apr 20 Snap Peas: direct sow 145 days", "~May 15 Last-frost date 170 days",
                               "May 25 Tomato: plant out 180 days", "Jun 5 Bell Pepper: plant out 191 days"]
            and empty["go"].startswith("Pick your 2027 plants") and empty["arts"] == 6 and "First up next spring" in empty["win"],
            f"road to spring: with nothing picked it names peas, tomatoes and peppers by the dates a buyer acts on ({empty['stops']})")
    ctx.close()

    # the winter front follows the month; the board and the road leave when seed-starting begins
    for when, head, year in ((central(2026, 12, 15), "The garden is asleep", "2027"), (central(2027, 1, 12), "Seed-ordering season", "2027"),
                             (central(2027, 2, 22), "Almost seed-starting season", "2027")):
        ctx, page, errors, _ = open_page(browser, base, when=when, low=5)
        got = page.evaluate("[document.querySelector('.wx-status h3').textContent.replace(/\\u00a0/g, ' '), document.getElementById('plan-h').textContent, document.querySelector('#wx-tiles h4').textContent]")
        s.check(got == [head, f"Plan your {year} garden", "Road to spring"], f"planning season ({when.strftime('%b %d')}): the front follows the month and plans {year} ({got})")
        ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 3, 10), low=30)
    spring = page.evaluate("[document.getElementById('plan').hidden, document.querySelector('#wx-tiles h4').textContent, document.getElementById('wx-tiles').getAttribute('aria-label'), !!document.querySelector('.front-plan')]")
    s.check(spring == [True, "Frost outlook", "Frost outlook", False], f"planning season: in March the board and the road give way to the season ({spring})")
    ctx.close()

    # inside an article a frame can't print itself: the button is a link to the tool's own page, which takes the list in
    ectx = browser.new_context(timezone_id=TZ, viewport={"width": 1100, "height": 900})
    epage = ectx.new_page()
    epage.clock.set_fixed_time(winter)
    stub_network(epage, winter, low=14)
    epage.set_content(f"""<!doctype html><html><body style="margin:0"><iframe id="wausau-grower" src="{base}/index.html" style="width:100%;height:1400px;border:0"></iframe></body></html>""")
    frame = next(f for f in epage.frames if f is not epage.main_frame)
    frame.wait_for_function("() => typeof PLANTS !== 'undefined' && document.querySelectorAll('.pcard').length === PLANTS.length")
    frame.click('.plan-tile[data-plan-id="tomato"]')
    frame.click('.plan-tile[data-plan-id="basil"]')
    link = frame.evaluate("(a => a && [a.tagName, a.getAttribute('href'), a.target])(document.querySelector('[data-plan-act=\"printlink\"]'))")
    s.check(link and link[0] == "A" and link[1] == f"{base}/index.html?plants=tomato,basil&print=plan#calendar" and link[2] == "_blank",
            f"embed: Print my calendar opens the tool's own page with the list in the address ({link})")
    ectx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html?plants=tomato,basil,notaplant&print=plan#calendar", when=winter, low=14)
    took = page.evaluate("""({ favs: JSON.parse(localStorage.getItem('wg:favs') || '[]').sort().join(), form: !document.getElementById('plan-print').hidden,
      search: location.search, cat: calCat, tab: currentPanel })""")
    s.check(took["favs"] == "basil,tomato" and took["form"] and "plants=" not in took["search"] and "print=" not in took["search"] and took["cat"] == "fav" and took["tab"] == "calendar",
            f"print link: the list joins My garden on the tool's own page, with the name field ready ({took})")
    ctx.close()

    # phones and assistive technology
    for w in (390, 320):
        ctx, page, errors, _ = open_page(browser, base, when=winter, low=14, viewport={"width": w, "height": 760}, mobile=True, storage={"wg:favs": json.dumps(["tomato", "pepper", "beans", "garlic", "zinnia", "basil", "lettuce"])})
        m = page.evaluate("""() => { const d = document.documentElement, t = [...document.querySelectorAll('.plan-tile')].map(x => x.getBoundingClientRect());
          return { over: d.scrollWidth - d.clientWidth, small: t.filter(r => r.width < 44 || r.height < 44).length, cols: new Set(t.map(r => Math.round(r.left))).size }; }""")
        s.check(m["over"] <= 0 and m["small"] == 0 and m["cols"] == 3, f"planning season ({w}px): the board fits, every tile a full touch target ({m})")
        ctx.close()
    for name, kw in (("light", {}), ("dark", {"scheme": "dark"})):
        for path in ("/index.html", "/index.html#weather"):
            ctx, page, errors, _ = open_page(browser, base, path=path, when=winter, low=14, storage={"wg:favs": json.dumps(["tomato", "pepper", "zinnia"])}, **kw)
            page.wait_for_timeout(600)
            page.add_script_tag(path=str(AXE))
            v = page.evaluate(AXE_RUN)
            s.check(not v, f"axe (planning season, {name}, {path}): no WCAG 2.2 A/AA violations ({'; '.join(v[:4])})")
            ctx.close()



def test_wordpress_block(s, browser, base):
    # docs/wordpress-embed.md is what the newsroom pastes into WordPress: its block, run as written (the tool's address
    # swapped for this test server), sizes the frame to the tool and passes the page's own view (#weather, ?calendar=)
    doc = (ROOT / "docs" / "wordpress-embed.md").read_text(encoding="utf-8")
    block = re.search(r"```html\n(.*?)```", doc, re.S).group(1)
    live = "https://rowanflynnpilot.github.io/wausau-grower/"
    s.check(block.count(live) == 2 and block.count("<iframe") == 1 and 'allow="clipboard-write; web-share"' in block,
            "wordpress block: one frame at the tool's address, allowed to copy and share, with a plain link to the tool under it")
    ctx = browser.new_context(timezone_id=TZ, viewport={"width": 1100, "height": 900})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    page.clock.set_fixed_time(FIXED)
    stub_network(page, FIXED)
    host = f"""<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head>
      <body style="margin:0"><h1>Garden</h1>{block.replace(live, base + "/index.html")}<p>After the tool.</p></body></html>"""
    page.route("**/garden-page/**", lambda r: r.fulfill(status=200, content_type="text/html", body=host))
    page.goto(base + "/garden-page/?calendar=herbs#weather")
    frame = next(f for f in page.frames if f is not page.main_frame)
    frame.wait_for_function("() => typeof PLANTS !== 'undefined' && document.querySelectorAll('.pcard').length === PLANTS.length")
    page.wait_for_timeout(1500)
    got = {"src": page.evaluate("document.getElementById('wausau-grower').getAttribute('src')"), "tab": frame.evaluate("currentPanel"), "cat": frame.evaluate("calCat"),
           "gap": round(page.evaluate("document.getElementById('wausau-grower').getBoundingClientRect().height") - frame.evaluate("document.body.getBoundingClientRect().height"), 1)}
    s.check(got["src"] == base + "/index.html?calendar=herbs#weather" and got["tab"] == "weather" and got["cat"] == "herb" and 0 <= got["gap"] <= 1 and not errors,
            f"wordpress block: the frame is as tall as the tool and opens on the view the page's address names ({got}, {errors[:2]})")
    s.check(page.evaluate("getComputedStyle(document.getElementById('wausau-grower-link')).display") == "none", "wordpress block: the plain link under the frame goes away once the tool is up")
    # v1.85: the block tells the tool the page's address. Only the newsroom's site is believed; once it is, the links
    # the tool hands out are that page's (this test server stands in for it).
    frame.evaluate("() => { FAVS.add('tomato'); FAVS.add('garlic'); }")
    before = frame.evaluate("[HOST_PAGE, listUrl(), plantShareUrl('tomato')]")
    s.check(before == [None, base + "/index.html?plants=tomato,garlic#guides", base + "/plant/tomato.html"],
            f"host address: a site that isn't the newsroom's is not believed ({before})")
    frame.evaluate("() => { CONFIG.hosts.push(location.origin); }")
    frame.click("#tab-guides")
    frame.wait_for_function("() => HOST_PAGE !== null")
    home = base + "/garden-page/"
    told = frame.evaluate("[HOST_PAGE, listUrl(), plantShareUrl('tomato'), shareUrl(), toolUrl(), buildICS().ics.includes(listUrl())]")
    s.check(told == [home, home + "?plants=tomato,garlic#guides", base + "/plant/tomato.html?to=garden", home + "?calendar=herbs#guides", home, True],
            f"host address: told its page, the tool shares that page's address, on the same view ({told})")
    ctx.close()
    # a guide shared from the newsroom's page: its preview page forwards to the Garden page, and only there
    plant = (ROOT / "plant" / "tomato.html").read_text(encoding="utf-8")
    s.check('/[?&]to=garden(&|$)/.test(location.search) ? "https://wausaupilotandreview.com/garden/#plant/tomato" : "../#plant/tomato"' in plant,
            "host address: a guide's preview page forwards to the Garden page when the link asks, and nowhere else")
    # WPR's caching plugin (LiteSpeed) parks the address in data-src and loads it when the reader scrolls there: the
    # block still opens the view the page names, and the plugin's late swap carries the same address (v1.82)
    ctx = browser.new_context(timezone_id=TZ, viewport={"width": 1100, "height": 900})
    page = ctx.new_page()
    page.clock.set_fixed_time(FIXED)
    stub_network(page, FIXED)
    parked = block.replace(live, base + "/index.html").replace(f'src="{base}/index.html"', f'src="about:blank" data-lazyloaded="1" data-src="{base}/index.html"', 1)
    s.check('data-no-lazy="1"' in block and "about:blank" in parked, "wordpress block: the frame asks the caching plugin to leave it alone")
    page.route("**/garden-page/**", lambda r: r.fulfill(status=200, content_type="text/html", body=f"""<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head>
      <body style="margin:0"><h1>Garden</h1>{parked}</body></html>"""))
    page.goto(base + "/garden-page/#plant/tomato")
    frame = next(f for f in page.frames if f is not page.main_frame)
    frame.wait_for_function("() => typeof isModalOpen === 'function' && isModalOpen()")
    lazy = page.evaluate("[document.getElementById('wausau-grower').getAttribute('src'), document.getElementById('wausau-grower').getAttribute('data-src')]")
    s.check(lazy == [base + "/index.html#plant/tomato"] * 2 and frame.evaluate("document.getElementById('modal-title').textContent") == "Tomato",
            f"wordpress block: behind a lazy-loader, a link to a guide still opens that guide ({lazy})")
    ctx.close()



def test_embed_after_guide_v182(s, browser, base):
    # v1.82: in an article, leaving a guide by its "Ask a gardener" link left the frame as tall as the guide had made
    # it (the closing animation's copy was still on the page when the height was measured): thousands of blank pixels
    # on the live Garden page. Also: the board's Browse link keeps its spaces on touch screens, and tile names fit.
    ctx, page, errors, _ = open_page(browser, base, when=central(2026, 12, 5), low=20)
    page.set_content(f"""<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head>
      <body style="margin:0"><div style="max-width:1152px;margin:0 auto"><p style="height:300px">Article.</p>
      <iframe id="wausau-grower" src="{base}/index.html" style="width:100%;min-height:900px;border:0"></iframe><p>After.</p></div>
      <script>window.__heights = []; addEventListener('message', e => {{ if (!e.data || e.data.id !== 'wausau-grower') return;
        if (e.data.type === 'wpr-embed-height') {{ __heights.push(e.data.height); document.getElementById('wausau-grower').style.height = e.data.height + 'px'; }} }});</script></body></html>""")
    page.wait_for_function("() => __heights.length > 0")
    frame = next(f for f in page.frames if f is not page.main_frame)
    frame.wait_for_function("() => document.querySelectorAll('.pcard').length === PLANTS.length")
    gap = lambda: round(page.evaluate("document.getElementById('wausau-grower').getBoundingClientRect().height") - frame.evaluate("document.body.getBoundingClientRect().height"), 1)
    frame.click("#tab-guides")
    page.wait_for_timeout(1000)
    gaps = {}
    for pid in ("parsley", "garlic"):
        frame.evaluate(f"""() => {{ const c = document.querySelector('.pcard[data-open="{pid}"] .cardbtn'); c.scrollIntoView({{ block: 'center' }}); c.click(); }}""")
        page.wait_for_timeout(1000)
        frame.evaluate("document.querySelector('#modal .ask-link').click()")
        page.wait_for_timeout(1500)
        gaps[pid] = (frame.evaluate("currentPanel"), gap())
        frame.click("#tab-guides")
        page.wait_for_timeout(800)
    s.check(all(v[0] == "ask" and 0 <= v[1] <= 2 for v in gaps.values()), f"embed: after a guide's Ask link the frame is only as tall as the Ask tab ({gaps})")
    ctx.close()
    coarse = browser.browser_type.launch(args=["--blink-settings=primaryPointerType=2,availablePointerTypes=2,primaryHoverType=1,availableHoverTypes=1"])
    try:
        for w in (390, 351, 344):
            ctx, page, errors, _ = open_page(coarse, base, when=central(2026, 12, 5), low=20, viewport={"width": w, "height": 800}, mobile=True)
            m = page.evaluate("""() => ({ link: document.querySelector('.plan-more a').innerText.replace(/\\u00a0/g, ' ').trim(),
              cut: [...document.querySelectorAll('.plan-tile .pt-name')].filter(n => n.scrollWidth > n.clientWidth + 1).map(n => n.textContent) })""")
            s.check(m["link"] == "Browse all 84 plants →" and not m["cut"], f"board ({w}px, touch): the Browse link keeps its spaces and no tile name is cut off ({m})")
            ctx.close()
    finally:
        coarse.close()



def test_garden_all_year_v183(s, browser, base):
    # v1.83: the reader says whether they buy plants or start from seed, and their dates, road, reminders and print
    # follow; from March the board is one line about "Your 2027 garden"; in summer the harvest leads.
    winter, favs = central(2026, 12, 5), {"wg:favs": json.dumps(["tomato", "pepper", "zinnia"])}
    ctx, page, errors, _ = open_page(browser, base, when=winter, low=14, storage=favs)
    q = page.evaluate
    mode = q("[...document.querySelectorAll('#plan-grow .fbtn')].map(b => [b.textContent, b.getAttribute('aria-pressed')])")
    s.check(mode == [["I buy plants", "true"], ["I start from seed", "false"]], f"grow: the board asks how the reader starts plants, and assumes they buy them ({mode})")
    ics = q("buildICS().ics")
    s.check("Tomato: transplant / plant out window opens" in ics and "start seeds indoors" not in ics.lower() and "?plants=tomato,pepper,zinnia#guides" in ics,
            "grow: a buyer's reminders skip seed-starting, and each event links back to the plan")
    page.click('#plan-grow [data-grow="seed"]')
    seed = q("""() => ({ steps: [...document.querySelectorAll('.pm-steps li')].map(l => l.textContent.replace(/\\s+/g, ' ').trim()), kept: JSON.parse(localStorage.getItem('wg:grow')),
      pressed: document.querySelector('#plan-grow [data-grow="seed"]').getAttribute('aria-pressed'), focus: document.activeElement.dataset.grow,
      ics: buildICS().ics.includes('Tomato: start seeds indoors window opens') })""")
    s.check(seed["steps"] == ["Apr 1 Bell Pepper: start indoors", "Apr 10 Tomato: start indoors", "May 25 Zinnia: direct sow"] and seed["kept"] == "seed"
            and seed["pressed"] == "true" and seed["focus"] == "seed" and seed["ics"],
            f"grow: starting from seed moves the first dates, the reminders and the saved choice ({seed})")
    q("showPanel('weather', false)")
    road = q("[...document.querySelectorAll('.road li')].map(l => l.textContent.replace(/\\s+/g, ' ').trim())")
    s.check("Late Feb Onion seeds under lights about 11 weeks" in road and "Apr 1 ★ Yours: Bell Pepper: start indoors 117 days" in road and not [r for r in road if "Outdoor planting begins" in r],
            f"grow: a seed-starter's road to spring has the seed-starting stops ({road})")
    ctx.close()

    # from March the board is a strip: one name, what's next, and the same ways to see, print and keep it
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), low=50, storage=favs)
    q = page.evaluate
    strip = q("""() => { const p = document.getElementById('plan'); return { hidden: p.hidden, strip: p.classList.contains('strip'), h: document.getElementById('plan-h').textContent,
      lead: document.querySelector('.pm-lead').textContent.replace(/\\s+/g, ' ').trim(), tiles: getComputedStyle(document.querySelector('.plan-pick')).display,
      acts: [...document.querySelectorAll('.pm-acts > *')].map(b => b.textContent), keepOpen: document.getElementById('plan-keep').open,
      chip: document.querySelector('#cal-filters .fbtn[data-cat="fav"]').textContent.trim(), tall: Math.round(p.getBoundingClientRect().height) }; }""")
    s.check(not strip["hidden"] and strip["strip"] and strip["h"] == "Your 2027 garden" and strip["lead"] == "3 plants. Next: May 25, Tomato: plant out."
            and strip["tiles"] == "none" and strip["acts"] == ["See my calendar", "Print my 2027 calendar", "Add or change plants"] and not strip["keepOpen"]
            and strip["chip"] == "★ My garden (3)" and strip["tall"] <= 170,
            f"all year: from March the board is one line about the reader's garden, with one name for the list ({strip})")
    page.click('[data-plan-act="edit"]')
    opened = q("[getComputedStyle(document.querySelector('.plan-pick')).display !== 'none', document.querySelector('[data-plan-act=\"edit\"]').textContent, document.activeElement.dataset.planAct]")
    s.check(opened == [True, "Done", "edit"], f"all year: Add or change plants opens the tiles in place ({opened})")
    q("() => { window.print = () => { window.__printed = (window.__printed || 0) + 1; }; }")
    page.click('[data-plan-act="print"]')
    page.click('#plan-print button[type="submit"]')
    s.check(q("[window.__printed, document.getElementById('print-title').textContent]") == [1, "My garden · 2027 planting calendar"], "all year: the named calendar prints in season too")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 20), low=50)
    s.check(page.evaluate("document.getElementById('plan').hidden"), "all year: in season the strip waits until the reader has picked a plant")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=central(2027, 5, 28), low=50, storage=favs)
    lead = page.evaluate("document.querySelector('.pm-lead').textContent.replace(/\\s+/g, ' ').trim()")
    s.check(lead == "3 plants. Open now: Tomato, plant out through Jun 10, and 1 more. Next: Jun 5, Bell Pepper: plant out.", f"all year: with a window open, the strip says so, and what opens next ({lead})")
    ctx.close()

    # summer: the harvest leads This Week, and a calendar row says harvest before next April's seed-starting
    summer = central(2027, 7, 15)
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=summer, low=58, storage={"wg:favs": json.dumps(["tomato", "beans", "pumpkin", "zinnia"])})
    q = page.evaluate
    hv = q("""() => { const cards = [...document.querySelectorAll('#wx-windows .task-list')]; const h = document.querySelector('#wx-windows .harvest');
      return { first: cards[0] === h, head: h.querySelector('h3').textContent, rows: [...h.querySelectorAll('.task')].map(t => t.textContent.replace(/\\s+/g, ' ').trim()),
        sub: (h.querySelector('h4') || {}).textContent }; }""")
    s.check(hv["first"] and hv["head"] == "Ready to pick" and hv["rows"] == ["★ Green Beans — harvest through Sep 20", "★ Tomato — harvest from Jul 25 · in 10 days"]
            and hv["sub"] == "Coming up in your garden",
            f"summer: This Week leads with what's ready to pick in the reader's garden, and what's next ({hv})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=summer, low=58)
    anyone = page.evaluate("[...document.querySelectorAll('#wx-windows .harvest .task')].length")
    s.check(anyone == 6 and page.evaluate("/and \\d+ more in the calendar/.test(document.querySelector('#wx-windows .harvest').textContent)"),
            f"summer: with no garden picked, This Week lists what's in season ({anyone})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, when=summer, low=58, viewport={"width": 390, "height": 844}, mobile=True, storage={"wg:favs": json.dumps(["tomato"])})
    due = page.evaluate("(document.querySelector('#cal-grid .cal-due[data-due=\"tomato\"]') || {}).textContent")
    s.check(due == ", Harvest from Jul 25", f"summer: a calendar row leads with the harvest that's ten days off ({due!r})")
    ctx.close()
    ctx, page, errors, _ = open_page(browser, base, path="/index.html#weather", when=winter, low=14)
    s.check(not page.evaluate("!!document.querySelector('#wx-windows .harvest')"), "summer: the harvest card keeps to the season")
    ctx.close()
    for name, when, kw in (("May strip", central(2027, 5, 20), {}), ("May strip, phone", central(2027, 5, 20), {"viewport": {"width": 390, "height": 844}, "mobile": True}),
                           ("July This Week", summer, {"path": "/index.html#weather"}), ("December board, dark", winter, {"scheme": "dark"})):
        ctx, page, errors, _ = open_page(browser, base, when=when, low=55, storage=favs, **kw)
        page.wait_for_timeout(600)
        page.add_script_tag(path=str(AXE))
        v = page.evaluate(AXE_RUN)
        over = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        s.check(not v and over <= 0, f"axe ({name}): no WCAG 2.2 A/AA violations, no sideways scroll ({'; '.join(v[:4])}; {over})")
        ctx.close()



def test_local_conditions_v184(s, browser, base):
    # v1.84: three public feeds read in the browser, each allowed to fail quietly: the Weather Service's own frost and
    # freeze products, soil temperature at the nearest Wisconet station, and the airport's record for this year's
    # frost dates and the week's rain.
    local = "document.getElementById('wx-local')"
    rows = f"[...{local}.querySelectorAll('.lr')].map(r => [...r.children].map(c => c.textContent.replace(/\\s+/g, ' ').trim()))"
    # May: soil temperature with what it means for sowing, the latest frost, the week's rain against an inch
    ctx, page, errors, calls = open_page(browser, base, path="/index.html#weather", when=central(2027, 5, 20), low=50)
    page.wait_for_function(f"() => !{local}.hidden")
    q = page.evaluate
    may = q(rows)
    s.check(q(f"{local}.querySelector('h3').textContent") == "Measured near Wausau"
            and may[0] == ["Soil at 4 inches", "53°F 3-day average", "Warm enough for cool-season seeds: peas, spinach, lettuce, radishes, carrots, and beets. Heat-lovers wait for 65°F or warmer."]
            and may[1] == ["Rain, past 7 days", "0.70 in.", "Under the inch a week a vegetable garden wants: water deeply to make up the difference."]
            and may[2][:2] == ["Most recent frost", "May 11"] and may[2][2].startswith("29°F at the airport, 9 days ago."),
            f"local: in May the card gives soil temperature, the week's rain and the latest frost, each with what it means ({may})")
    src = q(f"[{local}.querySelector('.local-src').textContent.replace(/\\s+/g, ' ').trim(), {local}.querySelector('.local-how a').getAttribute('href')]")
    s.check("Wisconet (UW–Madison) station at Marshfield, about 27 miles southwest of Wausau" in src[0] and "Wausau airport, from NOAA’s Regional Climate Centers" in src[0] and src[1] == "sources.html#local",
            f"local: the card says where each number was measured and links to how it's used ({src})")
    s.check(calls["alerts"] == 1 and calls["soil"] == 1 and calls["season"] == 1 and not errors, f"local: one request to each feed, no errors ({calls}, {errors[:2]})")
    page.reload()
    page.wait_for_function(f"() => !{local}.hidden")
    s.check(calls["soil"] == 1 and calls["season"] == 1, f"local: a reload within a few hours uses the kept readings ({calls})")
    bands = q("[40, 46, 52, 60, 66, 70, 73].map(soilLine).map(t => t.split(/[:.]/)[0])")
    s.check(bands == ["Too cold for seeds yet", "Warm enough for the hardiest seeds", "Warm enough for cool-season seeds", "Warm enough for cool-season crops and the cabbage family",
                      "Warm enough for cucumbers and peppers", "Warm enough for tomatoes and squash too", "Warm enough for everything, beans and squash included"],
            f"local: soil temperature reads in seven bands ({bands})")
    ctx.close()

    # a Freeze Warning from the Weather Service shows under the front's advice, in its own words
    ends = "2027-05-21T08:00:00-05:00"   # 8 a.m. Central, as the Weather Service writes it
    ctx, page, errors, calls = open_page(browser, base, path="/index.html#weather", when=central(2027, 5, 20), low=30,
                                         local={"alerts": [{"event": "Wind Advisory", "ends": ends}, {"event": "Freeze Warning", "ends": ends, "areaDesc": "Marathon"}]})
    page.wait_for_function("() => !!document.querySelector('.wx-status .nws-official')")
    off = page.evaluate("[...document.querySelectorAll('.wx-status .nws-official')].map(p => p.textContent.replace(/\\s+/g, ' ').trim())")
    s.check(off == ["The National Weather Service has a Freeze Warning in effect for the Wausau area until Fri 8:00 AM."],
            f"local: an official frost or freeze product is quoted under the advice, and other alerts are left out ({off})")
    ctx.close()

    # every feed down: no card, no errors, the rest of This Week as before
    ctx, page, errors, calls = open_page(browser, base, path="/index.html#weather", when=central(2027, 5, 20), low=50, local={"alerts": "fail", "soil": "fail", "season": "fail"})
    page.wait_for_timeout(1200)
    down = page.evaluate(f"[{local}.hidden, !!document.querySelector('.nws-official'), document.querySelectorAll('.wx-card').length, !!document.querySelector('#wx-windows .task-list')]")
    s.check(down == [True, False, 7, True], f"local: with every feed down the card stays away and This Week is whole ({down})")
    ctx.close()

    # summer and fall: the week's rain, then this year's frost dates against the median
    ctx, page, errors, calls = open_page(browser, base, path="/index.html#weather", when=central(2027, 7, 15), low=60, local={"season": {"rain": 0.2}})
    page.wait_for_function(f"() => !{local}.hidden")
    jul = page.evaluate(rows)
    s.check(calls["soil"] == 0 and calls["alerts"] == 1 and jul == [["Rain, past 7 days", "1.40 in.", "At least an inch: most beds can skip watering this week."],
                                                                   ["Last spring frost, 2027", "May 11", "29°F at the airport, 5 days after the median (May 6)."]],
            f"local: in July the card has the week's rain and the year's last spring frost; soil temperature has stepped aside ({jul}, {calls})")
    ctx.close()
    ctx, page, errors, calls = open_page(browser, base, path="/index.html#weather", when=central(2026, 12, 5), low=14)
    page.wait_for_function(f"() => !{local}.hidden")
    dec = page.evaluate(rows)
    s.check(calls["soil"] == 0 and calls["alerts"] == 0 and dec == [["First fall frost, 2026", "Oct 16",
            "30°F at the airport, 12 days after the median (Oct 4). The last spring frost was May 11: 158 frost-free days, against NOAA’s normal of about 150."]],
            f"local: in winter the card is the season that just ended ({dec}, {calls})")
    ctx.close()
    ctx, page, errors, calls = open_page(browser, base, path="/index.html#weather", when=central(2027, 1, 20), low=5)
    page.wait_for_function(f"() => !{local}.hidden")
    s.check(page.evaluate(rows)[0][0] == "First fall frost, 2026", "local: after New Year the card still speaks of last year's season")
    ctx.close()

    # phones, dark mode, and the article frame
    for name, kw in (("phone", {"viewport": {"width": 390, "height": 844}, "mobile": True}), ("dark", {"scheme": "dark"})):
        ctx, page, errors, calls = open_page(browser, base, path="/index.html#weather", when=central(2027, 5, 20), low=30,
                                             local={"alerts": [{"event": "Frost Advisory", "ends": ends}]}, **kw)
        page.wait_for_function(f"() => !{local}.hidden && !!document.querySelector('.nws-official')")
        page.add_script_tag(path=str(AXE))
        v = page.evaluate(AXE_RUN)
        over = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        s.check(not v and over <= 0, f"axe (local conditions, {name}): no WCAG 2.2 A/AA violations, no sideways scroll ({'; '.join(v[:4])}; {over})")
        ctx.close()


TESTS = [test_boot, test_polish_v17, test_contrast, test_tabs_history_modal, test_calendar, test_guides_favorites_notes,
         test_weather, test_seasons, test_tasks, test_reminders, test_community, test_ask, test_launch_mode,
         test_storage_tamper, test_embedded, test_mobile, test_print, test_sources_page, test_safety, test_small_fixes, test_newspaper, test_desktop_type, test_frost_alert, test_pressed_states, test_new_plants, test_planting_verbs, test_guide_ending, test_readability, test_harvest_labels_and_bulbs, test_open_now_group, test_keyboard_path, test_round6_fixes, test_phone_first_screen, test_round7_fixes, test_now_next_status, test_round8_fixes, test_returning_reader, test_newsletter_link, test_steady_load, test_keyboard_sr, test_touch, test_links_and_address, test_forms, test_locale, test_typography, test_phone_chart_and_status, test_wording_table, test_ask_send, test_guide_picture_and_timeline, test_motion, test_frost_rime, test_link_previews, test_short_list_count, test_guide_dialog_fixes, test_spring_frost_clarity, test_phone_chip_and_picture, test_smaller_items_v163, test_rail_tip, test_embed_guide_in_view, test_one_status_language, test_small_misfires_v167, test_frost_cover_help, test_hard_freeze_and_cards, test_keyboard_paths_v170, test_freeze_later_and_marks_v171, test_text_and_links_v172, test_later_freeze_alert_v173, test_warnings_v176, test_warnings_v178, test_quick_wins_v179, test_launch_state_v180, test_planning_season_v181, test_wordpress_block, test_embed_after_guide_v182, test_garden_all_year_v183, test_local_conditions_v184]


def main():
    # Windows consoles default to cp1252; failure messages carry arrows and dashes
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    only = [a for a in sys.argv[1:] if not a.startswith("--")]
    httpd, base = serve()
    suite = Suite()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless="--headed" not in sys.argv)
        for t in TESTS:
            if only and not any(o in t.__name__ for o in only):
                continue
            print(f"- {t.__name__}")
            try:
                t(suite, browser, base)
            except Exception as e:  # a crash is a failure, not an abort of the whole run
                suite.fails.append(f"{t.__name__} crashed: {e!r}"[:400])
                print("    CRASH", repr(e)[:400])
        browser.close()
    httpd.shutdown()
    print(f"\n{suite.passed} checks passed, {len(suite.fails)} failed")
    for f in suite.fails:
        print("  FAIL", f)
    sys.exit(1 if suite.fails else 0)


if __name__ == "__main__":
    main()
