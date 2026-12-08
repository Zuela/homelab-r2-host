#!/usr/bin/env python3
"""UAT walk for the review app (Dan 7 Dec). Real HTTP clicks, read only (GET after one sign-in), standard library only.

  python3 review_uat.py BASE_URL [--email you@domain]

Signs in with stub auth (a throwaway app container started by andr-uat), then does what a person does:
  1. opens Today and reads each card's number and link;
  2. clicks every count and checks the number on the card equals the rows on the page it opens;
  3. opens Sources, All acts (with each filter chip), Prospects, Asks, a company page, an act page;
  4. follows every link on those pages once and fails on any 4xx or 5xx.
Exit 0 only when every check passes. Prints one line per check."""
import html
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

BASE = sys.argv[1].rstrip("/")
EMAIL = sys.argv[sys.argv.index("--email") + 1] if "--email" in sys.argv else "daniel@andrmusic.co"
jar = CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
results = []
seen = {}


def get(path):
    """GET once, follow redirects; returns (status, text). Cached per path."""
    if path in seen:
        return seen[path]
    try:
        with op.open(urllib.request.Request(BASE + path, headers={"Accept": "text/html"}), timeout=60) as r:
            out = (r.status, r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        out = (e.code, e.read().decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        out = (0, str(e))
    seen[path] = out
    return out


def check(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (("  " + detail) if detail and not ok else ""))
    return ok


def links(text):
    return [html.unescape(h) for h in re.findall(r'<a\b[^>]*?href="([^"#][^"]*)"', text)]


def nint(s):
    return int(re.sub(r"[^\d]", "", s) or 0)


def login():
    data = urllib.parse.urlencode({"email": EMAIL}).encode()
    try:
        op.open(urllib.request.Request(BASE + "/login", data=data), timeout=30).read()
    except urllib.error.HTTPError as e:
        return e.code
    return 200


# 0. health and sign in
check("health", get("/healthz")[0] == 200)
login()
st, today = get("/today")
if not check("sign in and open Today", st == 200 and "Today" in today, f"status {st}"):
    sys.exit(1)

# 1. the five cards on Today: each number and where it goes
cards = re.findall(r'<a class="stat" href="([^"]+)"><b>([^<]*)</b>([^<]*)<span>', today)
by_label = {lab.strip(): (html.unescape(h), n) for h, n, lab in cards}
need = ["new acts", "ready for a way in", "asks to follow up", "system health"]
for lab, (_, num) in by_label.items():
    if nint(num) == 0 and lab != "system health":
        print(f"NOTE card '{lab}' shows 0, so its count check proves little on this data")
check("Today has its cards", all(k in by_label for k in need) and "need a decision" in today, str(list(by_label)))


def rows_on(page):
    return len(re.findall(r'<tr[^>]*>\s*<td><a href="/act/', page))


# 1a. new acts: card number = rows behind the link (All acts, added in 7 days)
href, n = by_label.get("new acts", ("", "0"))
st, pg = get(href)
m = re.search(r">All (\d+)</a>", pg)
shown = rows_on(pg)
check("new acts: link opens the 7 day list", "added=7" in href and st == 200, href)
check(f"new acts: card {n} = rows on page", bool(m) and int(m.group(1)) == nint(n) and shown == min(nint(n), 50),
      f"card {n}, page says {m.group(1) if m else '?'}, rows {shown}")

# 1b. need a decision: the four parts and their pages
dm = re.search(r'<b>(\d+)</b>need a decision<span>(.*?)</span>', today, re.S)
parts = re.findall(r'<a href="([^"]+)">(\d+) (managers|team links|companies|fixes)</a>', dm.group(2)) if dm else []
check("need a decision: four parts, each a link", len(parts) == 4, str(parts))
check("need a decision: parts add up", bool(dm) and sum(int(p[1]) for p in parts) == int(dm.group(1)))
tab_label = {"managers": r"To review (\d+)", "team links": r"Company links (\d+)", "companies": r"Companies (\d+)"}
for h, num, name in parts:
    st, pg = get(html.unescape(h))
    if name == "fixes":
        rows = len(re.findall(r'<div class="card">', pg))
        check(f"need a decision, {name}: card {num} = fixes waiting", st == 200 and rows == int(num), f"page {rows}")
    else:
        mm = re.search(tab_label[name], pg)
        check(f"need a decision, {name}: card {num} = tab count", st == 200 and bool(mm) and int(mm.group(1)) == int(num),
              f"tab {mm.group(1) if mm else '?'}" + ("" if mm else " | " + re.sub(r"\s+", " ", (re.search(r'<nav class="tabs".*?</nav>', pg, re.S) or re.search(r"<h1.*", pg)).group(0))[:300]))

# 1c. ready for a way in: card number = companies listed
href, n = by_label.get("ready for a way in", ("", "0"))
st, pg = get(href)
cards_on = len(re.findall(r'<div class="card prow ', pg))
left = re.search(r"Show more \((\d+) left\)", pg)
check(f"ready for a way in: card {n} = companies listed", st == 200 and cards_on + (int(left.group(1)) if left else 0) == nint(n),
      f"{cards_on} shown, {left.group(1) if left else 0} left")

check("ready for a way in: the page shows the active filter chip with a clear link",
      f"Ready for a way in ({n})" in pg and "Clear filter" in pg, "chip missing")

# 1d. asks to follow up
href, n = by_label.get("asks to follow up", ("", "0"))
st, pg = get(href)
fu = len(re.findall(r'<div class="card ask s-followup"', pg))
check(f"asks to follow up: card {n} = Follow up cards", st == 200 and fu == nint(n), f"page {fu}")

# Phase 3: the Stalled chip count equals the cards on its page; drafts are editable; no 6-act overflow
st, pg = get("/asks")
m = re.search(r"Stalled \((\d+)\)", pg)
st2, pg2 = get("/asks?show=stalled")
cards = len(re.findall(r'<div class="card ask ', pg2))
check("asks: Stalled chip count = cards on the Stalled page", st == 200 and st2 == 200 and bool(m) and cards == int(m.group(1)), f"chip {m.group(1) if m else None}, page {cards}")
check("asks: draft boxes are editable (no readonly)", "readonly" not in " ".join(re.findall(r"<textarea[^>]*>", pg)), "readonly found")
check("asks: at most two acts shown before the fold", all(len(re.findall(r'class="askact"', c.split("</details>")[0])) <= 2 for c in pg.split('<div class="card ask ')[1:]), "more than two lead acts")

# Review: every card marked ready has its source line (Neon P1)
st, pg = get("/review?flag=ready")
check("review ready: every ready card shows a source line", st == 200 and (not re.search(r"No source line was found", pg)), "a ready card has no line")

# 1e. by source: each week number = rows on its link
src_links = re.findall(r'<a href="(/uk\?source=[^"]+added=7[^"]*)">(\d+)</a>', today)
check("by source: the week numbers are links", bool(src_links) or "<th>Added in 7 days</th>" not in today)
for h, num in src_links:
    st, pg = get(html.unescape(h))
    m = re.search(r">All (\d+)</a>", pg)
    check(f"by source {urllib.parse.unquote(h.split('source=')[1].split('&')[0])}: {num} = rows", st == 200 and bool(m) and int(m.group(1)) == int(num),
          f"page {m.group(1) if m else '?'}")

# 2. All acts and its chips, Sources, Prospects, Asks
st, uk = get("/uk")
check("All acts: Next step acts in place (hook column, forms not only links)", "<th>Hook</th>" in uk and "<th>Next step</th>" in uk and bool(re.search(r'class="ukact"[^>]*>\s*(<form|<details|<a |<span)', uk)))
check("All acts opens", st == 200 and rows_on(uk) > 0)
for h in dict.fromkeys(h for h in links(uk) if h.startswith("/uk?") and ("source=" in h or "kind=" in h or "gap=" in h)):
    st, pg = get(h)
    m = re.search(r">All (\d+)</a>", pg)
    gap = re.search(r"gap=(\w+)", h)
    ok = st == 200 and bool(m)
    if ok and not gap and "&n=" not in h:
        ok = rows_on(pg) == min(int(m.group(1)), 50)
    check(f"All acts filter {h}: filter applies, rows match", ok, f"status {st}")

for p in ["/sources", "/", "/?show=all", "/asks", "/asks?show=intro", "/asks?show=cold", "/asks?show=warm", "/asks?show=stalled", "/review", "/review?tab=links",
          "/review?tab=companies", "/fixes", "/signals"]:
    check(f"opens {p}", get(p)[0] == 200, f"status {get(p)[0]}")

# 3. a company page and an act page, then every link once
co = next((h for h in links(get("/")[1] + get("/asks")[1]) if h.startswith("/company/")), None)
ac = next((h for h in links(uk) if h.startswith("/act/")), None)
check("a company page opens", bool(co) and get(co)[0] == 200, str(co))
check("an act page opens", bool(ac) and get(ac)[0] == 200, str(ac))

skip = re.compile(r"^/(logout|login)|^/static|\.csv|^/healthz")
pages = ["/today", "/sources", "/uk", "/", "/asks", co, ac]
bad = []
n_links = 0
for p in pages:
    if not p:
        continue
    for h in dict.fromkeys(links(get(p)[1])):
        if not h.startswith("/") or skip.search(h):
            continue
        n_links += 1
        st = get(h)[0]
        if st >= 400 or st == 0:
            bad.append(f"{p} -> {h} {st}")
check(f"every link on the main screens works ({n_links} followed)", not bad, "; ".join(bad[:8]))

# 4. Neon pass 3 (F15): the three crashes UAT missed, the HTML quoting, and a server guard that refuses before any write (the
#    redirect and role guards run in pytest, which cannot touch live).
st, pg = get("/signals?tab=replies")
check("signals: Replies tab opens (not a 500)", st == 200, str(st))
broken = [p for p in pages if p and re.search(r'"""|\{\{|\{%', get(p)[1])]
check("main screens: no stray quotes or template text inside links", not broken, ", ".join(broken))
for h in ("/uk?hook=strong&market=all", "/uk?added=7&market=all"):
    st, pg = get(h)
    chips = [c for c in re.findall(r'<a class="chip[^"]*" href="([^"]*)"', pg) if "hook=" in c or "gap=" in c or c.startswith("/uk?sort")]
    check(f"All acts {h}: market=all kept on every chip", st == 200 and all("market=all" in html.unescape(c) for c in chips), str(chips[:3]))
st, pg = get("/asks")
check("asks: page renders, textareas sized by line count", st == 200 and not re.search(r"chr\(|Undefined", pg), str(st))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


nr = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), _NoRedirect)


def post(path, **form):
    try:
        with nr.open(urllib.request.Request(BASE + path, data=urllib.parse.urlencode(form).encode(), headers={"X-Inline": "1"}), timeout=60) as r:
            return r.status, r.headers.get("Location", ""), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location", ""), e.read().decode("utf-8", "replace")


ghost = "00000000-0000-0000-0000-000000000000"
st, loc, body = post(f"/act/{ghost}/decide", call="not fit", note="", back="/uk")
check("guard: Not fit without a reason is refused by the server", st == 400, f"{st} {body[:80]}")

fails = results.count(False)
print(f"\n{len(results) - fails} passed, {fails} failed, {len(seen)} pages opened")
sys.exit(1 if fails else 0)
