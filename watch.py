#!/usr/bin/env python3
"""Alert Watch: LINE alerts for new manga chapters, WEBTOON episodes, Thai-sub anime episodes and every F1 session.
Runs every 5 minutes on GitHub Actions (.github/workflows/watch.yml); `python3 watch.py test` runs the self-checks. See README.md."""
import email.utils, gzip, html, json, os, re, shutil, subprocess, sys, threading, time, traceback, unicodedata, urllib.error, urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urlparse

HERE = Path(__file__).parent
STATE = HERE / os.environ.get("MANGA_STATE", "state.json")  # GitHub Actions keeps its own state file
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


def write(path, text):
    """Write a file whole or not at all: to a copy beside it, then swapped in. A check that is stopped half-way (watch.yml
    ends one that hangs) leaves each file as it was or as it should be, never cut off, and the workflow commits them."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


SAVING = threading.Lock()


def save(state):
    """Save the state: at the end of a check, and during it once cards are out and a wait begins (for a YouTube video, for
    the rest of the check after the F1 cards), so a check stopped in that wait doesn't send them again next time. The F1
    thread and the main one both change the state: a save that catches the other mid-change is tried again."""
    with SAVING:
        for _ in range(20):
            try:
                return write(STATE, json.dumps(state, ensure_ascii=False, indent=1))
            except RuntimeError:  # "dictionary changed size during iteration"
                pass


def chapters(url, html):
    """{chapter id: chapter link} on a series page: sub-links of the page (Madara theme) + data-num items (MangaReader theme)
    or, on comicgo.to (where manga-lc sends most of its series since Dec 2026), its chapter rows, as "ch-94"."""
    if site := re.search(r'<link rel="canonical" href="(https://comicgo\.to/)', html):
        return {"ch-" + n.replace(".", "_"): site[1] + h.lstrip("/") for n, h in re.findall(r'data-ch-num="([\d.]+)"[^>]*><a [^>]*?href="([^"]+)"', html)}
    base = unquote(url).rstrip("/") + "/"
    out, placeholders = {}, set()
    for h, text in re.findall(r'href="([^"#]+)"[^>]*>([^<]*)', html):
        l = unquote(h).rstrip("/")
        if l.startswith(base) and "/feed" not in l:
            out[l[len(base):]] = h
            if "อัพเดท" in text:  # manga-lc lists the next chapter as an "update" placeholder before it is readable
                placeholders.add(l[len(base):])
    for c in placeholders:
        del out[c]
    # ponytail: takes the first link within 300 chars of the data-num tag; use an HTML parser if a theme nests differently
    for num, h in re.findall(r'data-num="([^"{]+)"[^>]*>.{0,300}?href="([^"#]+)"', html, re.S):
        out[num] = h
    return out


WEBTOON_EP = re.compile(r"(?:(?:\bS{1,2}|Season\s*)(\d+)\]?\s*)?Ep\.?\s*(\d+(?:\.\d+)?)", re.I)


def webtoon_ep(title):
    """'S2 Ep.12' -> (2, 12.0), 'SS2 Ep.10' -> (2, 10.0), '[Season 2] Ep.163' -> (2, 163.0), 'Ep.215' -> (1, 215.0); None for a
    notice or a review."""
    found = WEBTOON_EP.search(title)
    return (int(found[1] or 1), float(found[2])) if found else None


def webtoon_rows(list_url, page):
    """[(WEBTOON episode number, title)] on one page of a series' episode list (newest first, 10 a page)."""
    return [(int(n), html.unescape(t).strip()) for n, t in re.findall(r'data-episode-no="(\d+)".*?class="subj"><span>([^<]*)', get(f"{list_url}&page={page}"), re.S)]


def season_start(list_url, season, ep, seasons):
    """How many chapters came before this season (Juvenile Prison's S2 Ep.1 is chapter 101: 100), from the list: the
    chapter just before the season's first episode. Kept per series in seasons ({season: chapters before})."""
    if season <= 1:
        return 0
    if str(season) not in seasons:
        page, rows = max(1, int(ep) // 10), []
        for page in range(page, page + 6):  # the season's first episode is about ep episodes back, 10 a page
            rows += webtoon_rows(list_url, page)
            older = [(n, webtoon_ep(t)) for n, t in rows if webtoon_ep(t) and webtoon_ep(t)[0] < season]
            if older:
                _, (s_prev, last) = max(older)
                seasons[str(season)] = season_start(list_url, s_prev, last, seasons) + last
                break
        else:
            raise RuntimeError(f"season {season}'s start not found")
    return seasons[str(season)]


def webtoon_chapters(url, state):
    """LINE Webtoon: {"EP.112": 112.0}, each free episode's chapter number counted on through the seasons as the manga sites
    count it (Juvenile Prison's "S2 Ep.12" is chapter 112); WEBTOON's own episode number counts notices and extras too.
    Episodes locked behind coins or ads exist only in the WEBTOON app, so they aren't counted."""
    list_url = url.replace("://m.webtoons.com", "://www.webtoons.com").replace("/rss?", "/list?")
    rss = get(webtoon_rss(url))
    seasons = state.setdefault("webtoon_seasons", {}).setdefault(re.search(r"title_no=(\d+)", url)[1], {})
    out = {}
    for title, n in re.findall(r"<item>\s*<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>.*?episode_no=(\d+)", rss, re.S):
        found = webtoon_ep(html.unescape(title))
        if found:
            out[f"EP.{n}"] = season_start(list_url, found[0], found[1], seasons) + found[1]
    return out


def chapter_runs(nums):
    """[340, 341, ..., 345] -> "Chapter 340-345": a run of chapters in a row as one range, gaps and parts (9.1) apart."""
    runs = []
    for n in sorted(nums):
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return "Chapter " + ", ".join(f"{a:g}" if a == b else f"{a:g}-{b:g}" for a, b in runs)


def chapter_number(c):
    """'ซีซั่น-1/ตอนที่-226' -> 226.0, '9_1' -> 9.1: a manga site's chapter id as a number."""
    found = re.search(r"\d+(?:_\d+)?", re.sub(r"^ซี่?ซั่น-\d+/", "", c))
    return float(found[0].replace("_", ".")) if found else 0.0


def webtoon_rss(url):
    """A WEBTOON series' RSS feed (its latest free episodes), from its list or feed address."""
    return url.replace("://m.webtoons.com", "://www.webtoons.com").replace("/list?", "/rss?")


def webtoon(url):
    """LINE Webtoon: {"EP.216": link} from the series' RSS feed, which lists its latest free episodes."""
    rss = get(webtoon_rss(url))
    return {f"EP.{n}": link.replace("&amp;", "&") for link, n in re.findall(r"<link>([^<]*episode_no=(\d+))</link>", rss)}


THAI_MONTHS = "ม.ค. ก.พ. มี.ค. เม.ย. พ.ค. มิ.ย. ก.ค. ส.ค. ก.ย. ต.ค. พ.ย. ธ.ค.".split()


def webtoon_out(rss):
    """When a WEBTOON series' newest free episode came out, from its feed's first date ("พฤ., 19 พ.ย. 2026 15:00:53 GMT"); 0 if none."""
    found = re.search(r"<item>.*?<pubDate>[^,<]*,\s*(\d+) (\S+) (\d{4}) (\d+):(\d+):(\d+) GMT", rss, re.S)
    if not found or found[2] not in THAI_MONTHS:
        return 0
    d, m, y, hh, mm, ss = found.groups()
    return datetime(int(y), THAI_MONTHS.index(m) + 1, int(d), int(hh), int(mm), int(ss), tzinfo=timezone.utc).timestamp()


def webtoon_due(rss, start):
    """When a check starting at `start` should look for a WEBTOON series' next episode: a week on from its newest (two,
    after a week off), at the same time to the 5 minutes (15:01:11 GMT -> 15:00), if that's between the last check's start
    and the next one's. None otherwise, and for a series that has stopped."""
    last = webtoon_out(rss)
    for weeks in (1, 2):
        due = last - last % 300 + weeks * 7 * 86400
        if start - CHECK_EVERY <= due < start + CHECK_EVERY:
            return due


SLOW = set()  # sites that timed out this run: skipped for the rest of it, so one dead site can't hold the run up for 15 minutes
EARLY = {}  # url -> the page being read in the background since the run began (prefetch); get() waits for it
# more threads than any one site's limit: a thread waiting its turn at one site must not keep another site's pages
# waiting behind it (with 8, the manga pages' turns held the WEBTOON feeds up for seconds)
POOL = ThreadPoolExecutor(24)
SITES = {}  # host -> at most 3 requests to one site at a time
SITE_LIMIT = {"www.webtoons.com": 8}  # except WEBTOON, a big site read some 20 times a check: three at a time took 8 seconds


def prefetch(urls):
    """Start reading these pages now, a few per site at a time, while the run does other things: each is read once, and get() takes it."""
    for url in urls:
        EARLY.setdefault(url, POOL.submit(fetch, url))


def get(url):
    early, host = EARLY.get(url), urlparse(url).netloc
    if not early:
        return fetch(url)
    try:  # fetch()'s 20 seconds start again with every bit that arrives: a page that trickled in held all alerts up for 66 (30 Dec 2026)
        return early.result(0 if host in SLOW else 25)
    except TimeoutError:
        SLOW.add(host)
        raise TimeoutError(f"{host}: no whole answer in 25 seconds") from None


def fetch(url):
    host = urlparse(url).netloc
    if host in SLOW:
        raise TimeoutError(f"{host} skipped: it timed out earlier in this run")
    # gzip: a series' page comes at a sixth of its size
    req = urllib.request.Request(quote(url, safe=":/%?&="), headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
    try:
        with SITES.setdefault(host, threading.Semaphore(SITE_LIMIT.get(host, 3))):
            page = urllib.request.urlopen(req, timeout=20).read()
        return (gzip.decompress(page) if page[:2] == b"\x1f\x8b" else page).decode("utf-8", "replace")
    except (TimeoutError, urllib.error.URLError) as e:
        if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
            SLOW.add(host)
        raise


CARD_KIND = {"New episode": ("New episode", "Watch"), "Watch now": ("Watch now", "Watch"), "New special": ("New special", "Watch"),
             "New chapter": ("New chapter", "Read")}
# the anime website's light colours (site/anime/index.html): page, card, text, grey text, accent, the Watch pill's tint
# (its #FF696126 on white) and the empty cover's fill (its #7676801A on white)
SITE = {"bg": "#F5F5F7", "card": "#FFFFFF", "text": "#17171A", "text2": "#6B6B73", "accent": "#B8443E", "tint": "#FFE9E7", "fill": "#F1F1F2"}


def card(title, msg, image, uri=None):
    """A LINE card that looks like a piece of the anime website: on the site's light grey, a bold label like its day
    labels (New episode, New chapter), then one white rounded card holding a row as the site lists an episode: the cover
    with rounded corners, the title, the details in grey, and the site's Watch (or Read) pill. Tapping anywhere opens uri."""
    kind, _, name = title.partition(": ")
    label, verb = CARD_KIND.get(kind, (kind, "Open")) if name else ("", "Open")
    t = lambda x, **k: {"type": "text", "text": x, "wrap": True, **k}
    info = [t(name or title, size="md", weight="bold", color=SITE["text"]), t(msg, size="xs", color=SITE["text2"])]
    if uri:
        info.append({"type": "box", "layout": "horizontal", "margin": "md", "contents": [  # the pill keeps its own width
            {"type": "box", "layout": "horizontal", "flex": 0, "cornerRadius": "999px", "backgroundColor": SITE["tint"],
             "paddingTop": "7px", "paddingBottom": "7px", "paddingStart": "12px", "paddingEnd": "14px",
             "action": {"type": "uri", "label": verb, "uri": uri},
             "contents": [t(f"▷ {verb}", size="sm", weight="bold", color=SITE["accent"], flex=0, wrap=False)]}]})
    row = {"type": "box", "layout": "horizontal", "backgroundColor": SITE["card"], "cornerRadius": "22px", "paddingAll": "14px",
           "spacing": "lg", "alignItems": "center", "contents": [
               {"type": "box", "layout": "vertical", "width": "56px", "flex": 0, "cornerRadius": "12px", "backgroundColor": SITE["fill"], "contents": [
                   {"type": "image", "url": image, "aspectMode": "cover", "aspectRatio": "11:15", "size": "full"}]},
               {"type": "box", "layout": "vertical", "spacing": "xs", "contents": info}]}
    head = [{"type": "box", "layout": "vertical", "paddingStart": "6px", "contents": [t(label, size="md", weight="bold", color=SITE["text"])]}]
    return {"type": "bubble", "size": "mega", **({"action": {"type": "uri", "label": "open", "uri": uri}} if uri else {}),
            "body": {"type": "box", "layout": "vertical", "backgroundColor": SITE["bg"], "paddingAll": "12px", "paddingTop": "16px",
                     "spacing": "md", "contents": (head if label else []) + [row]}}


def notify(title, msg, links, image=None, uri=None):
    """Send one alert. False if LINE took neither the card nor the plain text (LINE down, the month's messages used up):
    the caller then leaves it unrecorded, so the next check sends it. True otherwise, also where there is no LINE to send
    to (on a computer)."""
    if shutil.which("osascript"):  # absent on the GitHub runner
        subprocess.run(["osascript", "-e", f"display notification {json.dumps(msg)} with title {json.dumps(title)}"])
    token = os.environ.get("LINE_TOKEN")  # phone push: LINE official account broadcast; only set on GitHub
    if not token:
        return True
    plain = {"type": "text", "text": f"{title}\n{links}"[:4500]}
    tries = ([{"type": "flex", "altText": f"{title} {msg}"[:400], "contents": card(title, msg, image, uri)}]
             if image and re.search(r"\.(jpe?g|png)$", urlparse(image).path, re.I) else []) + [plain]  # LINE cards show JPEG/PNG only
    for message in tries:  # the card first when there is a cover; plain text if LINE refuses it
        if line_send(token, message):
            return True
    if "ping" in sys.argv:
        sys.exit(1)
    return False


def line_send(token, message):
    """Broadcast one message to the Alert Watch LINE account; False if LINE refused it."""
    # compact: LINE limits each card to 30 KB, and the F1 standings with 22 photos come close
    req = urllib.request.Request("https://api.line.me/v2/bot/message/broadcast", data=json.dumps({"messages": [message]}, separators=(",", ":")).encode(),
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=30)
        return True
    except Exception as e:
        print(f"FAIL line ({message['type']}): {e} {getattr(e, 'read', lambda: b'')()[:300]}", file=sys.stderr)
        return False


OPENF1 = "https://api.openf1.org/v1"  # free F1 timing data: every session's results, driver photos and team colours
# the official F1 logo for card headers (a copy of formula1.com's red logo on the GitHub Pages site)
F1_LOGO_IMAGE = {"type": "image", "url": "https://isaraapae.github.io/alert-watch/f1-logo.png", "size": "64px", "aspectRatio": "4:1", "aspectMode": "fit", "flex": 0}


def f1_time(sec):
    """92.274 -> "1:32.274", 6120.785 -> "1:42:00.785"."""
    h, rem = divmod(sec, 3600)
    m, sec = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{sec:06.3f}" if h else f"{int(m)}:{sec:06.3f}"


def f1_total(sec):
    """A race's total time, hours to thousandths all on colons: 8428.772 -> "2:20:28:772", 6120.785 -> "1:42:00:785"."""
    ms = round(sec * 1000)
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    return f"{h}:{m:02d}:{rem // 1000:02d}:{rem % 1000:03d}" if h else f"{m}:{rem // 1000:02d}:{rem % 1000:03d}"


def f1_rows(results, drivers):
    """[(position, driver, time)] in finishing order: a race's time, gaps and laps down; a qualifying's lap in the last
    part the driver reached (Q3 for the top 10); a practice's best lap and gaps; DNF, DNS or DSQ."""
    rank = lambda x: x["position"] if isinstance(x.get("position"), int) else 99
    rows = []
    for x in sorted(results, key=rank):
        out = next((k.upper() for k in ("dsq", "dns", "dnf") if x.get(k)), None)
        pos = str(x["position"]) if isinstance(x.get("position"), int) else "NC"  # "DNF" doesn't fit the column; the reason is in the time
        dur, gap = x.get("duration"), x.get("gap_to_leader")
        if isinstance(dur, list):  # qualifying: Q1, Q2, Q3
            lap = next((v for v in reversed(dur) if v), None)
            val = f1_time(lap) if lap else out or "No time"
        elif out:
            val = out
        elif not gap and dur:
            val = f1_total(dur) if dur >= 600 else f1_time(dur)  # a race's total time, or a practice's best lap
        elif isinstance(gap, (int, float)):
            val = f"+{gap:.3f}s"
        else:
            val = str(gap or "").replace("LAPS", "Laps").replace("LAP", "Lap") or "No time"  # LINE refuses a card with an empty text
        rows.append((pos, drivers.get(x["driver_number"], {}), val))
    return rows


# drivers formula1.com has no photo of in a season (checked for 2024-2026): the year and team of the photo to use instead,
# as on the F1 Live site (2024: Doohan, Alpine's stand-in for the last race only; his 2025 Alpine photo)
F1_PHOTO_FROM = {(2024, "jacdoo01"): (2025, "alpine")}


def f1_photo(d, px):
    """A driver's face as PNG, from formula1.com's portraits for the current season in their current team's suit
    (OpenF1's own photo links are last season's, in old team suits, and rookies have none)."""
    code = re.search(r"/([A-Z]{6}\d{2})_", d.get("headshot_url") or "")
    if code:
        code = code[1].lower()
    else:  # formula1.com's code: 3 letters of the first name, 3 of the last, 01 (Isack HADJAR: isahad01)
        words = unicodedata.normalize("NFKD", d.get("full_name") or "").encode("ascii", "ignore").decode().split()
        code = f"{words[0][:3]}{words[-1][:3]}01".lower() if len(words) > 1 else ""
    team = re.sub(r"[^a-z0-9]", "", (d.get("team_name") or "").lower())
    if not code or not team:
        return None
    year = d.get("year") or datetime.now(THAI).year
    year, team = F1_PHOTO_FROM.get((year, code), (year, team))
    # c_thumb,g_face: cropped to the face; d_: formula1.com's blank driver if the portrait is missing, never a broken image
    return (f"https://media.formula1.com/image/upload/c_thumb,g_face,z_0.6,w_{px},h_{px}/d_common:f1:{year}:fallback:driver:"
            f"{year}fallbackdriverright.webp/common/f1/{year}/{team}/{code}/{year}{team}{code}right.png")


def f1_logo(team, year):
    """A team's logo for the season as PNG, in its own colours for the cards' light background (as the F1 Live site uses in
    light mode), from formula1.com (Red Bull Racing: .../2026/redbullracing/2026redbullracinglogo)."""
    slug = re.sub(r"[^a-z0-9]", "", (team or "").lower())
    return f"https://media.formula1.com/image/upload/c_fit,w_96,h_96/common/f1/{year}/{slug}/{year}{slug}logo.png" if slug else None


def f1_name(d):
    """"Andrea Kimi ANTONELLI" -> "A. Antonelli"."""
    words = (d.get("full_name") or d.get("name_acronym") or "?").split()
    last = [w for w in words if w.isupper() and len(w) > 1] or words[-1:]
    first = [w for w in words if w not in last]
    return (f"{first[0][0]}. " if first else "") + " ".join(last).title()


def f1_drivers(s, wanted=()):
    """{car number: driver} for a session. OpenF1 can leave a driver out of a session (Lawson, Mexico 2026 Practice 3) or blank
    his name and team (Hirakawa, Ocon's stand-in, in that race), so those come from the weekend's other sessions."""
    drivers = {d["driver_number"]: {**d, "year": s.get("year")} for d in json.loads(get(f"{OPENF1}/drivers?session_key={s['session_key']}"))}
    blank = {n for n, d in drivers.items() if not d.get("team_name")} | (set(wanted) - set(drivers))
    if blank:
        for d in json.loads(get(f"{OPENF1}/drivers?meeting_key={s['meeting_key']}")):
            if d["driver_number"] in blank and d.get("team_name"):
                drivers[d["driver_number"]] = {**d, "year": s.get("year")}
    return drivers


# the F1 Live site's light look (IsaraApae/f1-live, css/app.css and css/calendar.css): its page grey, white cards, rows on
# its "row" grey with the team's colour as a 4px stripe, a colour per kind of session, red for its main buttons and for
# whoever dropped back
F1C = {"panel": "#FFFFFF", "panel2": "#F5F6F9", "row": "#FAFBFC", "line": "#E4E6EC", "chip": "#ECEEF3",
       "text": "#111118", "dim": "#6B6F7C", "red": "#E10600", "red_ink": "#D10500", "green": "#16A34A", "purple": "#9333EA",
       "amber": "#D97706", "blue": "#2563EB"}
F1_MAX = 29000  # LINE takes at most 30 KB a card: a card bigger than this is built again with less in each row


def f1_mix(a, b, share):
    """a mixed into b: share of a (0-1), like the page's color-mix."""
    a, b = a.lstrip("#"), b.lstrip("#")
    return "#" + "".join(f"{round(int(a[i:i + 2], 16) * share + int(b[i:i + 2], 16) * (1 - share)):02X}" for i in (0, 2, 4))


def f1_size(card):
    return len(json.dumps(card, separators=(",", ":")))


def f1_send(token, plain, alt, build):
    """Send an F1 card (build() makes it; alt is its one-line text), or the plain text if LINE refuses the card or it can't
    be built (OpenF1 gave something the card doesn't expect): the news still arrives. False if LINE took neither."""
    try:
        card = {"type": "flex", "altText": alt[:400], "contents": build()}
    except Exception as e:
        print(f"FAIL f1 card ({alt[:60]}): {type(e).__name__}: {e}", file=sys.stderr)
        card = None
    return bool(card and line_send(token, card)) or line_send(token, plain)


def f1_kind(session):
    """The site's chip for a session (its weekend page): Race red, Sprint amber, Quali and SQ purple, FP1 to FP3 blue."""
    s = session.split(" · ")[0]
    practice = re.fullmatch(r"Practice (\d)", s)
    return (f"FP{practice[1]}", F1C["blue"]) if practice else {
        "Race": ("Race", F1C["red"]), "Sprint": ("Sprint", F1C["amber"]), "Sprint Qualifying": ("SQ", F1C["purple"]),
        "Qualifying": ("Quali", F1C["purple"]), "Starting grid": ("Grid", F1C["purple"])}.get(s, (s, F1C["dim"]))


def f1_chip(label, colour):
    """A small uppercase label in a colour on a light tint of it, as the site marks a session's kind."""
    return {"type": "box", "layout": "vertical", "flex": 0, "cornerRadius": "7px", "backgroundColor": f1_mix(colour, F1C["panel"], .15),
            "paddingTop": "3px", "paddingBottom": "3px", "paddingStart": "7px", "paddingEnd": "7px",
            "contents": [{"type": "text", "text": label.upper(), "size": "xxs", "weight": "bold", "color": colour}]}


def f1_head(title, sub, meeting=None, session=None):
    """The header, like the site's weekend page: a grey-to-white panel with a faint red glow at the top right, the session's
    chip and the F1 logo, the Grand Prix's flag in a rounded frame and its name, then the session and its time."""
    flag = (meeting or {}).get("country_flag") or ""
    kind = f1_kind(session) if session else None
    line = ([{"type": "span", "text": session, "weight": "bold", "color": F1C["text"]}] if session else []) + \
           ([{"type": "span", "text": (" · " if session else "") + sub}] if sub else [])
    return {"type": "box", "layout": "vertical", "paddingAll": "16px",
            "background": {"type": "linearGradient", "angle": "160deg", "startColor": F1C["panel2"], "endColor": F1C["panel"]}, "contents": [
        {"type": "box", "layout": "vertical", "position": "absolute", "offsetTop": "0px", "offsetEnd": "0px", "width": "170px", "height": "120px",
         "background": {"type": "linearGradient", "angle": "225deg", "startColor": "#E106002E", "centerColor": "#E1060000", "centerPosition": "50%",
                        "endColor": "#E1060000"}, "contents": []},  # clear by the middle, so the glow has no edges
        {"type": "box", "layout": "horizontal", "alignItems": "center", "contents": [*([f1_chip(*kind)] if kind else []), {"type": "filler"}, F1_LOGO_IMAGE]},
        {"type": "box", "layout": "horizontal", "alignItems": "center", "spacing": "md", "margin": "md", "contents": [
            *([{"type": "box", "layout": "vertical", "width": "42px", "height": "28px", "flex": 0, "cornerRadius": "5px", "borderWidth": "1px",
                "borderColor": F1C["line"], "contents": [{"type": "image", "url": flag, "size": "full", "aspectRatio": "3:2", "aspectMode": "cover"}]}]
              if flag.endswith(".png") else []),
            {"type": "text", "text": title, "size": "xl", "weight": "bold", "color": F1C["text"], "wrap": True, "flex": 1}]},
        *([{"type": "text", "wrap": True, "size": "xs", "color": F1C["dim"], "margin": "sm", "contents": line}] if line else [])]}


def f1_button(label, uri, primary=True):
    """A button as the site draws one: rounded, bold, red with white text (the main one) or grey with dark text."""
    return {"type": "box", "layout": "vertical", "flex": 1, "cornerRadius": "11px", "paddingTop": "10px", "paddingBottom": "10px",
            "backgroundColor": F1C["red"] if primary else F1C["chip"], "action": {"type": "uri", "label": label[:20], "uri": uri},
            "contents": [{"type": "text", "text": label, "size": "sm", "weight": "bold", "align": "center", "color": "#FFFFFF" if primary else F1C["text"]}]}


def f1_buttons(*buttons):
    """The card's footer: buttons side by side, the first red and the others grey: [(label, uri)]."""
    return {"type": "box", "layout": "horizontal", "spacing": "sm", "backgroundColor": F1C["panel"], "paddingAll": "12px",
            "paddingTop": "4px", "contents": [f1_button(label, uri, not i) for i, (label, uri) in enumerate(buttons)]}


def f1_full(d):
    """"Andrea Kimi ANTONELLI" -> "Andrea Kimi Antonelli"."""
    return " ".join(w.title() if w.isupper() and len(w) > 1 else w for w in (d.get("full_name") or d.get("name_acronym") or "?").split())


def f1_last(d):
    """"Andrea Kimi ANTONELLI" -> "Antonelli"."""
    words = (d.get("full_name") or d.get("name_acronym") or "?").split()
    return " ".join([w for w in words if w.isupper() and len(w) > 1] or words[-1:]).title()


def f1_tag(d, team=None, **k):
    """The site's driver tag as one text: the code, then the car number in the team's colour mixed into the text's
    (RUS 63), then the team in grey if given."""
    c, n = "#" + (d.get("team_colour") or "777777"), d.get("driver_number")
    return {"type": "text", "size": "xs", "weight": "bold", "color": F1C["text"], **k, "contents": [
        {"type": "span", "text": d.get("name_acronym") or str(n or "?")},
        *([{"type": "span", "text": f" {n}", "size": "xxs", "color": f1_mix(c, F1C["text"], .75)}] if n else []),
        *([{"type": "span", "text": f"  {team}", "size": "xxs", "weight": "regular", "color": F1C["dim"]}] if team else [])]}


def f1_face(url, px):
    """A cut-out face (no disc behind it, as on the site), round-framed; an empty frame when there's no photo."""
    return {"type": "box", "layout": "vertical", "width": px, "height": px, "flex": 0, "cornerRadius": f"{int(px[:-2]) // 2}px",
            "contents": [{"type": "image", "url": url, "size": "full", "aspectRatio": "1:1", "aspectMode": "cover"}] if url else []}


def f1_badge(n):
    """▲3 in green (places gained), ▼5 in red (places lost), on a light tint."""
    c = F1C["green"] if n > 0 else F1C["red_ink"]
    return {"type": "box", "layout": "vertical", "flex": 0, "cornerRadius": "5px", "paddingStart": "5px", "paddingEnd": "5px",
            "backgroundColor": f1_mix(c, F1C["panel"], .14), "contents": [
        {"type": "text", "text": f"{'▲' if n > 0 else '▼'}{abs(n)}", "size": "xxs", "weight": "bold", "color": c}]}


def f1_arrow(n, **k):
    """▲3 / ▼5 as coloured text, as the site's timing shows places gained (lighter than f1_badge, for 22 rows in 30 KB)."""
    return {"type": "text", "text": f"{'▲' if n > 0 else '▼'}{abs(n)}", "size": "xxs", "weight": "bold", "color": F1C["green"] if n > 0 else F1C["red_ink"], **k}


def f1_row(moved, contents):
    """One of the site's slots: rounded, on the row grey, outlined green if it moved up and red if down (only
    those carry the 1px border: a card has up to 22 rows, and LINE takes at most 30 KB a card)."""
    edge = F1C["green"] if moved > 0 else F1C["red"]
    line = ({"backgroundColor": f1_mix(edge, F1C["row"], .08), "borderWidth": "1px", "borderColor": f1_mix(edge, F1C["row"], .5)} if moved
            else {"backgroundColor": F1C["row"]})
    return {"type": "box", "layout": "horizontal", "cornerRadius": "8px", **line, "contents": contents}


def f1_stripe(colour):
    return {"type": "box", "layout": "vertical", "width": "4px", "flex": 0, "backgroundColor": colour, "contents": []}


def f1_slot(pos, d, end, moved=0, team=True, mark=None, out=False, compact=False, arrow=None):
    """A driver as the site lists a session: on the team's stripe, the position, the tag and team, the full name, and on the
    right the time (DNF, DNS and DSQ in red). mark: a red line under.
    compact: one line (position, tag, name, time), for a card that would be too big for LINE otherwise. moved: places it
    moved, outlined green or red; arrow: places for its ▲/▼ (moved if not given)."""
    arrow = moved if arrow is None else arrow
    c = "#" + (d.get("team_colour") or "777777")
    t = lambda text, **k: {"type": "text", "text": text, **k}
    if compact:
        tag = f1_tag(d, flex=0)
        return f1_row(moved, [f1_stripe(c), {"type": "box", "layout": "baseline", "spacing": "sm", "paddingAll": "6px", "paddingEnd": "10px", "contents": [
            {**tag, "contents": [{"type": "span", "text": str(pos).rjust(2, "\u2007") + "  "}] + tag["contents"]},  # the position in the tag's text: lighter
            t(f1_full(d), size="xxs", color=F1C["dim"], flex=1), *([f1_arrow(arrow, flex=0)] if arrow else []),
            *([t(end, size="xs", weight="bold", color=F1C["red_ink"] if out else F1C["text"], flex=0)] if end else [])]}])
    main = [f1_tag(d, team and d.get("team_name")), t(f1_full(d), size="xs", weight="bold", color=F1C["text"]),
            *([t(mark, size="xxs", weight="bold", color=F1C["red_ink"])] if mark else [])]
    return f1_row(moved, [f1_stripe(c), {"type": "box", "layout": "horizontal", "alignItems": "center", "spacing": "md",
                                         "paddingAll": "7px", "paddingStart": "6px", "paddingEnd": "10px", "contents": [
        {"type": "box", "layout": "vertical", "width": "22px", "flex": 0, "contents": [t(pos, size="sm", weight="bold", color=F1C["text"], align="end")]},
        {"type": "box", "layout": "vertical", "contents": main}, *([f1_arrow(arrow, flex=0)] if arrow else []),
        # the time in a fixed width, so the ▲/▼ just left of it lines up from row to row ("+2.574s", "+17.238s")
        *([{"type": "box", "layout": "vertical", "flex": 0, "width": "66px", "contents": [
            t(end, size="xs", weight="bold", color=F1C["red_ink"] if out else F1C["text"], align="end")]}] if end else [])]}])


def f1_changes(title, changes):
    """Who moved, under a red heading, each in the site's row: their stripe, tag and full name, then P13 struck through ->
    P10 ▲3 (green, or red and ▼) and the points it changed, outlined green if they gained and red if they lost.
    changes: [(driver, old position, new position, points gained)]."""
    t = lambda text, **k: {"type": "text", "text": text, **k}
    place = lambda p: f"P{p}" if isinstance(p, int) else "NC"

    def line(d, old, new, pts):
        gained = old - new if isinstance(old, int) and isinstance(new, int) else -1 if isinstance(old, int) else 1
        return f1_row(gained, [f1_stripe("#" + (d.get("team_colour") or "777777")), {
            "type": "box", "layout": "baseline", "spacing": "sm", "paddingAll": "7px", "paddingStart": "8px", "paddingEnd": "10px",
            "contents": [f1_tag(d, flex=0), t(f1_full(d), size="xs", weight="bold", color=F1C["text"], flex=1),
                         {"type": "text", "size": "xs", "weight": "bold", "color": F1C["text"], "flex": 0, "contents": [
                             {"type": "span", "text": place(old), "size": "xxs", "weight": "regular", "color": F1C["dim"], "decoration": "line-through"},
                             {"type": "span", "text": " → ", "size": "xxs", "weight": "regular", "color": F1C["dim"]}, {"type": "span", "text": place(new) + (f" {'▲' if gained > 0 else '▼'}{abs(gained)}" if isinstance(old, int) and isinstance(new, int) else ""),
                              "color": F1C["green"] if gained > 0 else F1C["red_ink"]},
                             *([{"type": "span", "text": f"  {'+' if pts > 0 else ''}{pts:g} pt{'s' if abs(pts) != 1 else ''}", "size": "xxs",
                                 "color": F1C["green"] if pts > 0 else F1C["red_ink"]}] if pts else [])]}]}])
    return {"type": "box", "layout": "vertical", "spacing": "xs", "contents": [t(title.upper(), size="xxs", weight="bold", color=F1C["red_ink"])] + [line(*c) for c in changes[:8]]}


def f1_card(meeting, session, when, rows, replay_key=None, note=None, changes=None, gains=None):
    """A session's result card, like the session on the site's weekend page: the podium (P2, P1, P3 on tiles tinted with
    their team's colour, each face cut out, with their time), then everyone else, from P4, in the site's rows. After a change after the
    flag (changes), a "Result changed" panel titled note on top and the drivers who moved outlined, green up and red down,
    each with ▲/▼ and the places; else, for a race or sprint, ▲/▼ for the places each gained or lost since the start
    (gains: {car: places}), as the site shows; buttons open the session's replay and its full result on the site (which follows the official result)."""
    t = lambda text, **k: {"type": "text", "text": text, **k}
    moved = {d.get("driver_number"): (old - new if isinstance(old, int) and isinstance(new, int) else 0) for d, old, new, _ in changes or []}
    arrows = moved if changes else gains or {}

    def podium(pos, d, val):
        # as on the standings card: P1's tile the tallest, P2 and P3 the same, all on one line; one face size and the name
        # on one line (shrunk to fit), so faces, names and times line up across the three
        c, first, move = "#" + (d.get("team_colour") or "777777"), pos == "1", arrows.get(d.get("driver_number"), 0)
        return {"type": "box", "layout": "vertical", "flex": 1, "cornerRadius": "12px", "backgroundColor": f1_mix(c, F1C["panel"], .13),
                "borderWidth": "1px", "borderColor": f1_mix(c, F1C["line"], .4), "paddingStart": "10px", "paddingEnd": "8px",
                "paddingTop": "28px" if first else "12px", "paddingBottom": "12px", "contents": [
            {"type": "box", "layout": "horizontal", "alignItems": "center", "contents": [
                t(pos, size="xl", weight="bold", color=F1C["text"]), *([f1_badge(move)] if move else [])]},
            {"type": "box", "layout": "vertical", "margin": "sm", "contents": [f1_face(f1_photo(d, 200), "56px")]},
            f1_tag(d, margin="sm"),
            t(f1_last(d), size="xs", weight="bold", color=F1C["text"], adjustMode="shrink-to-fit"),
            *([t(d["team_name"], size="xxs", color=F1C["dim"])] if d.get("team_name") else []),
            t(val, size="xxs", weight="bold", color=F1C["red_ink"] if val in ("DNF", "DNS", "DSQ") else F1C["text"], margin="sm")]}

    def build(team, compact, arrows):
        top = [rows[i] for i in (1, 0, 2) if i < len(rows)] if len(rows) >= 3 else rows[:3]   # a podium: P2, P1 in the middle, P3
        head = [f1_changes(note or "Result changed", changes)] if changes else [t(note, size="xs", weight="bold", color=F1C["red_ink"], wrap=True)] if note else []
        body = head + [
            t("PODIUM", size="xxs", weight="bold", color=F1C["dim"], margin="lg" if head else "none"),
            {"type": "box", "layout": "horizontal", "spacing": "sm", "alignItems": "flex-end", "margin": "sm", "contents": [podium(*r) for r in top]},
            {"type": "box", "layout": "vertical", "margin": "lg", "spacing": "xs", "contents": [
                f1_slot(p, d, v, moved.get(d.get("driver_number"), 0), team=team, out=v in ("DNF", "DNS", "DSQ"), compact=compact,
                        arrow=arrows.get(d.get("driver_number"), 0))
                for p, d, v in rows[3:]]}]  # the top 3 are on the podium, not listed again
        return {"type": "bubble", "size": "mega", "header": f1_head(meeting.get("meeting_name") or "Formula 1", when, meeting, session),
                "body": {"type": "box", "layout": "vertical", "backgroundColor": F1C["panel"], "paddingAll": "12px", "contents": body},
                **({"footer": f1_buttons(("Watch replay", f"{F1_SITE}?replay={replay_key}"), ("Full result", f"{F1_SITE}?result={replay_key}"))}
                   if replay_key else {})}
    # the site's look while it fits in LINE's 30 KB; a bigger card (a long "Result changed" list) gets plainer rows: without
    # the team, then on one line, then without the rows' arrows
    for team, compact, keep in ((True, False, True), (False, False, True), (False, True, True), (False, True, False)):
        card = build(team, compact, arrows if keep else {})
        if f1_size(card) <= F1_MAX:
            break
    return card


def f1_standings_card(title, sub_title, rows, plain=0):
    """A championship table like the site's standings: the top 3 on tiles (P2, P1, P3) glowing with their team's colour,
    each face cut out over a team-colour bar (or the team's logo on a tinted square), their points large; then everyone
    else in the site's rows. Each shows the points gained in the race (green) and the gap to the leader, and ▲/▼ the
    places they moved since before it (outlined green or red). plain: lighter rows from P4 down, for a table too big for
    LINE's 30 KB otherwise (many drivers, most of them moved): 1 = ▲/▼ as coloured text and no outline, 2 = also without
    the team under the name, 3 = also without the points gained and the gap under the points."""
    t = lambda text, **k: {"type": "text", "text": text, **k}
    lead = rows[0][6] if rows else 0
    gap = lambda i, points: "Leader" if not i else f"−{lead - points:g}" if lead - points else "Level"

    def standing(i, points, gained):
        return {"type": "text", "size": "xxs", "color": F1C["dim"], "contents": [
            *([{"type": "span", "text": f"+{gained:g} · ", "weight": "bold", "color": F1C["green"]}] if gained else []),
            {"type": "span", "text": gap(i, points)}]}

    def picture(photo, colour, px):
        if photo and "logo" in photo:  # a team: its logo on a square tinted with its colour, as on the site
            return {"type": "box", "layout": "vertical", "width": px, "height": px, "flex": 0, "cornerRadius": "10px", "paddingAll": "4px",
                    "backgroundColor": f1_mix(colour, F1C["panel2"], .14), "contents": [{"type": "image", "url": photo, "size": "full", "aspectMode": "fit"}]}
        return f1_face(photo, px)

    def tile(i, r):
        pos, move, colour, photo, name, team, points, gained = r
        # the three the same height (unlike a session's podium, where P1's tile is the tallest): the same face size and one
        # line for each part of the name (shrunk to fit), so the boxes, faces, names and points line up across the three
        # ("Verstappen" used to wrap to a third line and push its face up)
        px = "56px"
        names = name.rsplit(" ", 1) if team and " " in name else ["", name]
        return {"type": "box", "layout": "vertical", "flex": 1, "cornerRadius": "16px", "borderWidth": "1px", "borderColor": f1_mix(colour, F1C["line"], .3),
                "background": {"type": "linearGradient", "angle": "180deg", "startColor": f1_mix(colour, F1C["panel"], .3),
                               "centerColor": F1C["panel"], "centerPosition": "70%", "endColor": F1C["panel"]},
                "paddingStart": "10px", "paddingEnd": "8px", "paddingTop": "12px", "paddingBottom": "12px", "contents": [
            {"type": "box", "layout": "horizontal", "alignItems": "center", "contents": [
                t(str(pos), size="xl", weight="bold", color=f1_mix(colour, F1C["text"], .55)), *([f1_badge(move)] if move else [])]},
            {"type": "box", "layout": "vertical", "margin": "sm", "contents": [picture(photo, colour, px)] + (
                [{"type": "box", "layout": "vertical", "width": px, "height": "4px", "backgroundColor": colour, "contents": []}] if photo and "logo" not in photo else [])},
            # (a team's name keeps its size and wraps, in room for two lines on every tile: "Red Bull Racing" shrunk to one was tiny)
            {"type": "box", "layout": "vertical", "margin": "sm", "contents": [
                t(names[0], size="xs", color=F1C["text"], adjustMode="shrink-to-fit"),
                t(names[1], size="xs", weight="bold", color=F1C["text"], adjustMode="shrink-to-fit")]} if names[0] else
            {"type": "box", "layout": "vertical", "margin": "sm", "height": "38px", "contents": [
                t(names[1], size="xs", weight="bold", color=F1C["text"], wrap=True, maxLines=2)]},
            *([t(team, size="xxs", color=F1C["dim"])] if team else []),
            {"type": "text", "size": "lg", "weight": "bold", "color": F1C["text"], "margin": "sm", "contents": [
                {"type": "span", "text": f"{points:g}"}, {"type": "span", "text": " pts", "size": "xxs"}]},
            standing(i, points, gained)]}

    def row(i, r):
        pos, move, colour, photo, name, team, points, gained = r
        # (paddingAll and one side apart: ~40 bytes a row fewer than four sides, which keeps the team under each name in 30 KB)
        return f1_row(0 if plain else move, [f1_stripe(colour), {"type": "box", "layout": "horizontal", "alignItems": "center", "spacing": "md",
                                                  "paddingAll": "6px", "paddingEnd": "10px", "contents": [
            {"type": "box", "layout": "vertical", "width": "22px", "flex": 0, "contents": [t(str(pos), size="sm", weight="bold", color=F1C["text"], align="center")]},
            *([picture(photo, colour, "30px")] if photo else []),
            {"type": "box", "layout": "vertical", "contents": [t(name, size="xs", weight="bold", color=F1C["text"]),
                                                               *([t(team, size="xxs", color=F1C["dim"])] if team and plain < 2 else [])]},
            *([f1_arrow(move, flex=0) if plain else f1_badge(move)] if move else []),
            # a fixed width for the points, so every row's ▲/▼ (just left of it) lines up whatever "+18 · −138" takes
            {"type": "box", "layout": "vertical", "flex": 0, "width": "74px", "contents": [
                t(f"{points:g}", size="sm", weight="bold", color=F1C["text"], align="end"),
                *([{**standing(i, points, gained), "align": "end"}] if plain < 3 else [])]}]}])

    body = [{"type": "box", "layout": "horizontal", "spacing": "sm", "alignItems": "flex-end", "contents": [tile(i, rows[i]) for i in (1, 0, 2) if i < len(rows)]},
            {"type": "box", "layout": "vertical", "margin": "lg", "spacing": "xs", "contents": [row(i, r) for i, r in enumerate(rows) if i >= 3]}]
    return {"type": "bubble", "size": "mega", "header": f1_head(title, f"{sub_title} · ▲▼ places since before the race"),
            "body": {"type": "box", "layout": "vertical", "backgroundColor": F1C["panel"], "paddingAll": "12px", "contents": body}}


def f1_standings(state, token, s, meeting, again=False):
    """After a race: the drivers' and teams' championships as two swipeable cards, sent once (when OpenF1 has them), and
    again (again=True) when the race's result changes after the flag. The points are each one's points before the race plus
    their points in its result: OpenF1's own championship can stay on the result from before post-race penalties (Mexico
    2026: Hirakawa 0 points, Piastri 150, while the result had Hirakawa 10th with 1 and Piastri out of the points)."""
    sent = state.setdefault("f1_standings", [])
    key = str(s["session_key"])
    if key in sent and not again:
        return
    try:
        champ_d = json.loads(get(f"{OPENF1}/championship_drivers?session_key={key}"))
        champ_t = json.loads(get(f"{OPENF1}/championship_teams?session_key={key}"))
        if not champ_d or not champ_t:
            return  # not published yet: tried again on the next check
        results = json.loads(get(f"{OPENF1}/session_result?session_key={key}"))
        drivers = f1_drivers(s, {x["driver_number"] for x in results})
    except Exception as e:
        print(f"FAIL f1 standings: {e}", file=sys.stderr)
        return
    for n in {c["driver_number"] for c in champ_d} - set(drivers):  # scored earlier in the season, not in this race
        try:
            entries = json.loads(get(f"{OPENF1}/drivers?driver_number={n}")) or [{}]  # latest team; an older entry has the photo code
            drivers[n] = {**entries[-1], "year": s.get("year"),
                          "headshot_url": next((x["headshot_url"] for x in reversed(entries) if x.get("headshot_url")), None)}
        except Exception as e:
            print(f"FAIL f1 driver {n}: {e}", file=sys.stderr)
            drivers[n] = {"full_name": f"#{n}"}
    colour = {d.get("team_name"): "#" + (d.get("team_colour") or "999999") for d in drivers.values()}
    scored = {x["driver_number"]: x.get("points") or 0 for x in results}
    if not any("points" in x for x in results):  # a result without points: OpenF1's championship as it is
        scored = {c["driver_number"]: (c.get("points_current") or 0) - (c.get("points_start") or 0) for c in champ_d}
    team_scored = {}
    for n, p in scored.items():
        team = (drivers.get(n) or {}).get("team_name")
        team_scored[team] = team_scored.get(team, 0) + p

    def table(champ, gain):
        """[(entry, position, points)] by points after the race; level on points: OpenF1's order (it knows the countback)."""
        now = [(c, (c.get("points_start") or 0) + gain(c)) for c in champ]
        now.sort(key=lambda e: (-e[1], e[0].get("position_current") or 99))
        return [(c, i + 1, p) for i, (c, p) in enumerate(now)]
    move = lambda c, pos: (c.get("position_start") or pos) - pos
    drows = [(pos, move(c, pos), "#" + (drivers[c["driver_number"]].get("team_colour") or "999999"),
              f1_photo(drivers[c["driver_number"]], 96), f1_full(drivers[c["driver_number"]]),
              drivers[c["driver_number"]].get("team_name") or "", p, p - (c.get("points_start") or 0))
             for c, pos, p in table(champ_d, lambda c: scored.get(c["driver_number"], 0))]
    trows = [(pos, move(c, pos), colour.get(c["team_name"], "#999999"), f1_logo(c["team_name"], s.get("year") or datetime.now(THAI).year), c["team_name"], "",
              p, p - (c.get("points_start") or 0)) for c, pos, p in table(champ_t, lambda c: team_scored.get(c["team_name"], 0))]
    name = meeting.get("meeting_name") or "Formula 1"
    after = f"After the {name}" + (" · updated" if again else "")
    top = lambda rows: ", ".join(f"{r[0]} {r[4]} {r[6]:g}" for r in rows[:3])
    if not token:  # on the Mac: show what would be sent
        print(f"F1 standings {after[:1].lower()}{after[1:]} | drivers: {top(drows)} | teams: {top(trows)}")
        if key not in sent:
            sent.append(key)
        return
    def cards():
        # every driver, with as much as LINE's 30 KB allows: every face, then the podium's only, then lighter rows from P4
        # down (f1_standings_card's plain) with the podium's faces still on, and only then none (Las Vegas 2026: 25 drivers,
        # all faces 38.8 KB; the podium's with full rows 30.3 KB, so the card had gone out with no faces at all; with plain 2, 27.7 KB)
        for keep, plain in ((len(drows), 0), (3, 0), (3, 1), (3, 2), (3, 3), (0, 3)):
            dcard = f1_standings_card("Drivers' Championship", after, [r if i < keep else r[:3] + (None,) + r[4:] for i, r in enumerate(drows)], plain)
            if f1_size(dcard) <= F1_MAX:
                break
        return {"type": "carousel", "contents": [dcard, f1_standings_card("Teams' Championship", after, trows)]}
    plain = {"type": "text", "text": f"F1 standings {after[:1].lower()}{after[1:]}\n\nDrivers\n" + "\n".join(
        f"{r[0]} ({'+' if r[1] > 0 else ''}{r[1] or '–'}) {r[4]} {r[6]:g}" for r in drows) + "\n\nTeams\n" + "\n".join(
        f"{r[0]} ({'+' if r[1] > 0 else ''}{r[1] or '–'}) {r[4]} {r[6]:g}" for r in trows)}
    if f1_send(token, plain, f"F1 standings {after[:1].lower()}{after[1:]}: {top(drows)}", cards) and key not in sent:
        sent.append(key)
    del sent[:-50]


def f1_gains(state, s, sessions, results):
    """For a race or sprint: {car: places gained (+) or lost (-) since the start}, against the starting grid OpenF1 gives
    for its qualifying (penalties included), else the qualifying order as sent; {} for other sessions or no grid."""
    names = {"Race": ("Qualifying",), "Sprint": ("Sprint Qualifying", "Sprint Shootout")}.get(s["session_name"])
    q = next((x for x in sessions if names and x["meeting_key"] == s["meeting_key"] and x["session_name"] in names), None)
    if not q:
        return {}
    try:
        start = {x["driver_number"]: x["position"] for x in json.loads(get(f"{OPENF1}/starting_grid?session_key={q['session_key']}"))
                 if isinstance(x.get("position"), int)}
    except Exception:
        start = {}
    if not start:
        start = {n: p for n, p, _ in state.get("f1_final", {}).get(str(q["session_key"])) or [] if isinstance(p, int)}
    return {x["driver_number"]: start[x["driver_number"]] - x["position"] for x in results
            if isinstance(x.get("position"), int) and x["driver_number"] in start}


def f1_sig(results):
    """A race's or sprint's result in short, to notice when it changes: [[car number, position, points]]."""
    return sorted([x["driver_number"], x.get("position"), x.get("points")] for x in results)


def f1_recheck(state, token, s, meeting):
    """A session whose card is out: if its result changes after the flag (penalties, deleted laps), a "Result updated" card with
    who moved, and for a race the championship cards again. A session sent before this was followed (Mexico 2026) is
    only noted, so the first change from then on is what gets sent. A change is sent only once two checks in a row see it:
    on 3 Nov 2026 OpenF1 gave Mexico's result from before the penalties for one check, which sent a card and then a
    second one changing it back."""
    final = state.setdefault("f1_final", {})  # {session: f1_sig of the result as last sent}
    seen = state.setdefault("f1_seen", {})  # {session: f1_sig of a changed result seen once, waiting for the next check}
    key = str(s["session_key"])
    results = json.loads(get(f"{OPENF1}/session_result?session_key={key}"))
    if not results:
        return
    sig = f1_sig(results)
    if key not in final or final[key] == sig:
        final[key] = sig
        seen.pop(key, None)  # a one-check blip: nothing sent
        return
    if seen.get(key) != sig:
        seen[key] = sig  # sent if the next check (5 minutes on) gives the same result
        return
    was = {n: (p, pts) for n, p, pts in final[key]}
    drivers = f1_drivers(s, {x["driver_number"] for x in results})
    pos = lambda p: f"P{p}" if isinstance(p, int) else "NC"
    moved, changes = [], []
    for x in sorted(results, key=lambda x: x["position"] if isinstance(x.get("position"), int) else 99):
        old_pos, old_pts = was.get(x["driver_number"], (None, None))
        if (old_pos, old_pts) != (x.get("position"), x.get("points")):
            gain = (x.get("points") or 0) - (old_pts or 0)
            changes.append((drivers.get(x["driver_number"]) or {"driver_number": x["driver_number"]}, old_pos, x.get("position"), gain))
            moved.append(f"{(drivers.get(x['driver_number']) or {}).get('name_acronym') or x['driver_number']} {pos(old_pos)} → {pos(x.get('position'))}"
                         + (f" ({'+' if gain > 0 else ''}{gain:g} pt{'s' if abs(gain) != 1 else ''})" if gain else ""))
    rows = f1_rows(results, drivers)
    name, session = meeting.get("meeting_name") or s.get("country_name") or "Formula 1", s["session_name"]
    when = datetime.fromisoformat(s["date_start"]).astimezone(THAI).strftime("%a %d %b %Y · %H:%M")
    after = "the race" if session == "Race" else session  # "after Practice 2", "after Sprint Qualifying"
    note = f"Result changed after {after}: " + ", ".join(moved[:8]) + (f" and {len(moved) - 8} more" if len(moved) > 8 else "")
    if not token:  # on the Mac: show what would be sent
        print(f"F1 {session} · {name} · result updated | {note}")
    else:
        plain = {"type": "text", "text": f"F1 {session} · {name}: result updated\n{note}\n\n" + "\n".join(
            f"{p} {f1_name(d)} ({d.get('team_name') or ''}) {v}" for p, d, v in rows)}
        if not f1_send(token, plain, f"F1 {session} · {name}: result updated. {note}", lambda: f1_card(
                meeting, f"{session} · Updated", when, rows, key, f"RESULT CHANGED AFTER {after.upper()}", changes)):
            return  # tried again on the next check
    final[key] = sig
    del seen[key]
    if session == "Race":
        f1_standings(state, token, s, meeting, again=True)


def f1_no_timing_card(meeting, session, when, key):
    """A session the timing feed never recorded (OpenF1 had no result for Las Vegas 2026 FP1): the usual header, a red
    NO TIMES label and why, and the weekend on F1 Live."""
    t = lambda text, **k: {"type": "text", "text": text, **k}
    return {"type": "bubble", "size": "mega", "header": f1_head(meeting.get("meeting_name") or "Formula 1", when, meeting, session),
            "body": {"type": "box", "layout": "vertical", "backgroundColor": F1C["panel"], "paddingAll": "12px", "contents": [
                t("NO TIMES", size="xxs", weight="bold", color=F1C["red"]),
                t("F1's timing data didn't record this session, so there's no classification.", size="sm", color=F1C["text"], wrap=True, margin="sm"),
                t("If it turns up later, the result card follows.", size="xs", color=F1C["dim"], wrap=True, margin="sm")]},
            "footer": f1_buttons(("Weekend on F1 Live", f"{F1_SITE}?result={key}"))}


def f1_grid_card(meeting, race, grid, drivers, qual, key):
    """The Starting grid card, like the site's grid view of a qualifying: a red Grid penalties panel (who dropped back, P2
    -> P7), then the grid in order in the site's rows, each dropped driver outlined red with ▼5 and "Qualified P2" under, and ▲1 for each who moved up into the gaps."""
    t = lambda text, **k: {"type": "text", "text": text, **k}
    drop = lambda x: max(x["position"] - (qual.get(x["driver_number"]) or x["position"]), 0)
    back = sorted((x for x in grid if drop(x)), key=lambda x: x["position"])
    start = datetime.fromisoformat(race["date_start"]).astimezone(THAI).strftime("%a %d %b · %H:%M")

    def build(team, compact, arrows=True):
        rows = [f1_slot(str(x["position"]), drivers.get(x["driver_number"], {"driver_number": x["driver_number"]}),
                        f1_time(x["lap_duration"]) if x.get("lap_duration") else None, -drop(x), team=team, compact=compact,
                        arrow=(qual.get(x["driver_number"]) or x["position"]) - x["position"] if arrows else 0,
                        mark=f"Qualified P{qual[x['driver_number']]}" if drop(x) else None) for x in grid]
        body = ([f1_changes("Grid penalties", [(drivers.get(x["driver_number"], {}), qual[x["driver_number"]], x["position"], 0) for x in back])] if back else []) + [
            t("STARTING GRID", size="xxs", weight="bold", color=F1C["dim"], margin="lg" if back else "none"),
            {"type": "box", "layout": "vertical", "margin": "sm", "spacing": "xs", "contents": rows}]
        return {"type": "bubble", "size": "mega",
                "header": f1_head(meeting.get("meeting_name") or "Formula 1", f"{race['session_name']} · {start} · changed after qualifying", meeting, "Starting grid"),
                "body": {"type": "box", "layout": "vertical", "backgroundColor": F1C["panel"], "paddingAll": "12px", "contents": body},
                "footer": f1_buttons(("See the grid", f"{F1_SITE}?result={key}"), ("Watch qualifying", f"{F1_SITE}?replay={key}"))}
    for step in ((True, False), (False, False), (False, True), (False, True, False)):  # plainer rows only if LINE's 30 KB needs it
        card = build(*step)
        if f1_size(card) <= F1_MAX:
            break
    return card


def f1_grid(state, token, s, meeting, race):
    """A qualifying whose card is out: when the starting grid differs from its order (grid penalties: São Paulo 2026,
    Russell P2 -> P7, Leclerc P4 -> P14), a "Starting grid" card in grid order with who moved; again if the grid changes
    after that. Only until the race (or sprint) starts, and only once two checks in a row see it, as in f1_recheck."""
    key = str(s["session_key"])
    order = state.get("f1_final", {}).get(key)  # the qualifying result as sent: [[car, position, points]]
    if not order or not race or time.time() >= datetime.fromisoformat(race["date_start"]).timestamp():
        return
    try:
        grid = json.loads(get(f"{OPENF1}/starting_grid?session_key={key}"))
    except urllib.error.HTTPError as e:
        if e.code == 404:  # OpenF1's "No results found": no grid yet
            return
        raise
    if not isinstance(grid, list) or not grid:
        return
    sent = state.setdefault("f1_grid", {})  # {qualifying: [[car, grid place]] as last sent}
    seen = state.setdefault("f1_grid_seen", {})  # {qualifying: a changed grid seen once, waiting for the next check}
    sig = sorted([x["driver_number"], x["position"]] for x in grid)
    was = sent.get(key) or sorted([n, p] for n, p, _ in order)
    if sig == was:
        seen.pop(key, None)
        return
    if seen.get(key) != sig:
        seen[key] = sig  # sent if the next check (5 minutes on) gives the same grid
        return
    grid = sorted(grid, key=lambda x: x["position"])
    drivers = f1_drivers(s, {x["driver_number"] for x in grid})
    qual = {n: p for n, p, _ in order}  # each car's qualifying place: the panel and the arrows are against it
    back = [x for x in grid if (qual.get(x["driver_number"]) or x["position"]) < x["position"]]  # who dropped back: the rest moved up into the gaps
    acr = lambda n: (drivers.get(n) or {}).get("name_acronym") or str(n)
    moved = [f"{acr(x['driver_number'])} P{qual[x['driver_number']]} → P{x['position']}" for x in back]
    rows = [(str(x["position"]), drivers.get(x["driver_number"], {}), f1_time(x["lap_duration"]) if x.get("lap_duration") else "No time") for x in grid]
    name, session = meeting.get("meeting_name") or s.get("country_name") or "Formula 1", s["session_name"]
    note = f"{race['session_name']} starting grid, changed after qualifying: " + ", ".join(moved[:8]) + (f" and {len(moved) - 8} more" if len(moved) > 8 else "")
    if not token:  # on the Mac: show what would be sent
        print(f"F1 {session} · {name} · starting grid | {note}")
    else:
        plain = {"type": "text", "text": f"F1 {name}: {race['session_name'].lower()} starting grid\n{note}\n\n" + "\n".join(
            f"{p} {f1_name(d)} ({d.get('team_name') or ''}) {v}" for p, d, v in rows)}
        if not f1_send(token, plain, f"F1 {name}: starting grid. {note}", lambda: f1_grid_card(meeting, race, grid, drivers, qual, key)):
            return  # tried again on the next check
    sent[key] = sig
    del seen[key]


# the F1 Live site (its own repo, IsaraApae/f1-live): "?live" opens its Live tab, "?replay=KEY" a session's replay
F1_SITE = "https://isaraapae.github.io/f1-live/"
F1_PAGE = F1_SITE + "?live"


def f1_live_card(meeting, session, when):
    """A LINE card when a session starts, with the site's header and its LIVE badge (red, a dot in front); tap to open the
    site's Live tab."""
    badge = {"type": "box", "layout": "horizontal", "flex": 0, "cornerRadius": "6px", "backgroundColor": F1C["red"],
             "paddingStart": "7px", "paddingEnd": "7px", "paddingTop": "3px", "paddingBottom": "3px", "contents": [
        {"type": "text", "text": "● LIVE", "size": "xxs", "weight": "bold", "color": "#FFFFFF"}]}
    return {"type": "bubble", "size": "mega", "action": {"type": "uri", "label": "Open F1 Live", "uri": F1_PAGE},
            "header": f1_head(meeting.get("meeting_name") or "Formula 1", when, meeting, session),
            "body": {"type": "box", "layout": "horizontal", "alignItems": "center", "spacing": "md", "backgroundColor": F1C["panel"], "paddingAll": "12px",
                     "paddingStart": "16px", "contents": [badge, {"type": "text", "text": "Live timing, the track map and race control", "size": "xxs",
                                                                  "color": F1C["dim"], "wrap": True, "flex": 1}]},
            "footer": f1_buttons(("Open F1 Live", F1_PAGE))}


JOB_START = float(os.environ.get("JOB_START") or time.time())  # when this GitHub job began (watch.yml): the check has 8 minutes of the job's 9
CHECK_EVERY = 5 * 60  # how often cron-job.org starts a check (watch.yml)


def f1_spare():
    """Seconds this check can still wait for an F1 session to start, leaving 2.5 minutes of the job's 9 for the rest
    (the schedule, manga, saving). None on the Mac."""
    return max(0, JOB_START + 8 * 60 - 150 - time.time()) if os.environ.get("LINE_TOKEN") else 0


def f1_schedule(state, now):
    """The weekend's sessions and their meetings, from OpenF1; during a session OpenF1 refuses free requests (HTTP 401), so
    the last list it gave is kept in the state and used then."""
    since = datetime.fromtimestamp(now - 3 * 86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    keep = ("session_key", "session_name", "date_start", "date_end", "meeting_key", "year", "country_name")
    ts = lambda x: datetime.fromisoformat(x).timestamp()
    try:
        sessions = [s for s in json.loads(get(f"{OPENF1}/sessions?date_end>={since}")) if ts(s["date_start"]) < now + 10 * 86400]
        state["f1_schedule"] = [{k: s.get(k) for k in keep} for s in sessions]
    except Exception as e:
        sessions = [s for s in state.get("f1_schedule", []) if ts(s["date_end"]) >= now - 3 * 86400]
        print(f"f1: OpenF1 didn't answer ({e}); using the saved schedule ({len(sessions)} sessions)")
    meetings = state.setdefault("f1_meetings", {})
    for mk in {str(s["meeting_key"]) for s in sessions} - set(meetings):
        try:
            meetings[mk] = (json.loads(get(f"{OPENF1}/meetings?meeting_key={mk}")) or [{}])[0]
        except Exception:
            pass
    for mk in set(meetings) - {str(s["meeting_key"]) for s in sessions}:
        del meetings[mk]
    return sessions, meetings


def f1_started(state, token, sessions, meetings):
    """A LINE card when a session starts, once: at its start time if this check can wait for it (it waits up to f1_spare()),
    else on the next check, up to 30 minutes in."""
    sent = state.setdefault("f1_live", [])
    for s in sorted(sessions, key=lambda s: s["date_start"]):
        start, key = datetime.fromisoformat(s["date_start"]).timestamp(), str(s["session_key"])
        if key in sent or time.time() > start + 30 * 60:
            continue
        if start > time.time():
            if start - time.time() > f1_spare():
                continue  # the next check sends it
            time.sleep(start - time.time())
        meeting = meetings.get(str(s["meeting_key"])) or {}
        name = meeting.get("meeting_name") or s.get("country_name") or "Formula 1"
        when = datetime.fromtimestamp(start, THAI).strftime("%a %d %b · %H:%M")
        if not token:  # on the Mac: show what would be sent
            print(f"F1 live: {s['session_name']} · {name} · {when}")
        else:
            plain = {"type": "text", "text": f"F1 {s['session_name']} · {name} is live now\n{F1_PAGE}"}
            if not f1_send(token, plain, f"F1 {s['session_name']} · {name} is live: open F1 Live", lambda: f1_live_card(meeting, s["session_name"], when)):
                continue
        sent.append(key)
    del sent[:-100]


def f1(state):
    """Send every Formula 1 session's order once it is published: Practice 1-3, Sprint Qualifying, Sprint, Qualifying, Race."""
    token, now = os.environ.get("LINE_TOKEN"), time.time()
    sessions, meetings = f1_schedule(state, now)
    f1_started(state, token, sessions, meetings)
    now = time.time()
    end = lambda s: datetime.fromisoformat(s["date_end"]).timestamp()
    ended = sorted((s for s in sessions if end(s) <= now), key=end)
    if "f1_sessions" not in state:  # the first run sends only the newest session, as a sample, not the whole weekend
        state["f1_sessions"] = [str(s["session_key"]) for s in ended[:-1]]
    sent = state["f1_sessions"]

    def meeting_of(s):  # its Grand Prix: as f1_schedule saved it, else asked of OpenF1 (and kept for the rest of the run)
        mk = str(s["meeting_key"])
        if not meetings.get(mk):
            meetings[mk] = (json.loads(get(f"{OPENF1}/meetings?meeting_key={mk}")) or [{}])[0]
        return meetings[mk]
    for s in ended:
        if s["session_name"] == "Race" and str(s["session_key"]) in sent:  # race card out: then the championship tables
            try:
                f1_standings(state, token, s, meeting_of(s))
            except Exception as e:  # never stops the other sessions' cards
                print(f"FAIL f1 standings: {e}", file=sys.stderr)
                continue
        key = str(s["session_key"])
        if key in sent:
            # its card is out: follow its result for changes after the flag (every session: practice too, for deleted laps)
            try:
                f1_recheck(state, token, s, meeting_of(s))
            except Exception as e:
                print(f"FAIL f1 recheck {s['session_name']}: {e}", file=sys.stderr)
            if s["session_name"] in ("Qualifying", "Sprint Qualifying"):  # and the grid it sets, for penalties
                race = next((r for r in sessions if r["meeting_key"] == s["meeting_key"]
                             and r["session_name"] == ("Race" if s["session_name"] == "Qualifying" else "Sprint")), None)
                try:
                    f1_grid(state, token, s, meeting_of(s), race)
                except Exception as e:
                    print(f"FAIL f1 grid {s['session_name']}: {e}", file=sys.stderr)
            continue
        try:
            try:
                results = json.loads(get(f"{OPENF1}/session_result?session_key={key}"))
            except urllib.error.HTTPError as e:  # OpenF1 answers 404 "No results found" for a session it has nothing for
                if e.code != 404:
                    raise
                results = []
            if not results:  # not published yet: tried again on the next check
                if now - end(s) > 2 * 3600 and key not in state.setdefault("f1_no_timing", []):
                    # 2 hours on and still nothing: the feed didn't record it (Las Vegas 2026 FP1). One card says so; if the
                    # result turns up later in the 3 days, its own card still follows
                    meeting = meeting_of(s)
                    name, session = meeting.get("meeting_name") or s.get("country_name") or "Formula 1", s["session_name"]
                    when = datetime.fromisoformat(s["date_start"]).astimezone(THAI).strftime("%a %d %b %Y · %H:%M")
                    if not token:
                        print(f"F1 {session} · {name} · no timing recorded")
                    elif not (line_send(token, {"type": "flex", "altText": f"F1 {session} · {name}: no times recorded",
                                                 "contents": f1_no_timing_card(meeting, session, when, key)})
                              or line_send(token, {"type": "text", "text": f"F1 {session} · {name}\n{when}\nNo times: F1's timing data didn't record this session."})):
                        continue
                    state["f1_no_timing"].append(key)
                continue
            drivers = f1_drivers(s, {x["driver_number"] for x in results})
            meeting = meeting_of(s)
            rows = f1_rows(results, drivers)
            name, session = meeting.get("meeting_name") or s.get("country_name") or "Formula 1", s["session_name"]
            when = datetime.fromisoformat(s["date_start"]).astimezone(THAI).strftime("%a %d %b %Y · %H:%M")
            top = ", ".join(f"{p} {d.get('name_acronym', '?')}" for p, d, _ in rows[:3])
            if not token:  # on the Mac: show what would be sent
                print(f"F1 {session} · {name} · {when} | {top}")
                sent.append(key)
                state.setdefault("f1_final", {})[key] = f1_sig(results)
                continue
            plain = {"type": "text", "text": f"F1 {session} · {name}\n{when}\n" + "\n".join(f"{p} {f1_name(d)} ({d.get('team_name') or ''}) {v}" for p, d, v in rows)}
            if f1_send(token, plain, f"F1 {session} · {name}: {top}",
                       lambda: f1_card(meeting, session, when, rows, key, gains=f1_gains(state, s, sessions, results))):
                sent.append(key)
                state.setdefault("f1_final", {})[key] = f1_sig(results)  # the result as sent: a later change gets its own card
                if session == "Race":
                    f1_standings(state, token, s, meeting)
        except Exception as e:  # one session's trouble never stops the next one's card (it's tried again on the next check)
            print(f"FAIL f1 {s['session_name']}: {e}", file=sys.stderr)
    del sent[:-100]
    following = {str(s["session_key"]) for s in sessions}
    for k in [k for k in state.get("f1_final", {}) if k not in following]:  # out of the 3-day window: no longer followed
        del state["f1_final"][k]
    for kind in ("f1_seen", "f1_grid", "f1_grid_seen"):
        for k in [k for k in state.get(kind, {}) if k not in following]:
            del state[kind][k]
    if "f1_no_timing" in state:
        state["f1_no_timing"] = [k for k in state["f1_no_timing"] if k in following]


COVER_OVERRIDES = {  # series whose own cover LINE can't show (AVIF): a JPEG copy on the GitHub Pages site
    "https://speed-manga.net/manga/investors-who-see-the-future/": "https://isaraapae.github.io/alert-watch/covers/investors-who-see-the-future.jpg",
}


def cover(url):
    """(title, cover image) from a series page's preview tags, or (None, None)."""
    if url in COVER_OVERRIDES:
        return None, COVER_OVERRIDES[url]
    try:
        page = get(url)
        tags = dict(re.findall(r'<meta property="og:(title|image)" content="([^"]+)"', page))
        if not tags.get("image"):  # some themes (slow-manga) show the cover only in the page layout
            m = re.search(r'<div class="(?:summary_image|thumb)"[^>]*>.*?<img[^>]+?(?:data-src|src)="([^"]+)"', page, re.S)
            tags["image"] = m and m.group(1)
        return tags.get("title"), tags.get("image")
    except Exception as e:
        print(f"FAIL cover {url}: {e}", file=sys.stderr)
        return None, None


WEBTOON_APP = "https://isaraapae.github.io/alert-watch/w.html?t="  # redirect page in site/ (the website); opens linewebtoon://
WEBTOON_SERIES_PAGE = {"6227", "9274", "6957"}  # Enrolling in the Transcendent Academy, Zodiac Girls, My Virtual God: cards open the series page, not the episode
# manga-site series that are also on WEBTOON Thai (found by their Thai titles there). They're alerted when the manga site
# posts a chapter, the fastest source the watcher can read. The card and the LINE list open the series in the WEBTOON app when
# WEBTOON's app has that chapter (webtoon_newest in the state), and the manga site when the site is ahead. WEBTOON's newest
# episodes, locked behind coins or ads, exist only in the app, so the app's count is the free ones plus WEBTOON_LOCKED.
# how many more episodes the WEBTOON app has than WEBTOON's website shows free (the ones locked behind coins or ads), counted
# in the app in Oct 2026, by WEBTOON series number: added to the free count before comparing with the manga site, and when
# WEBTOON frees one more, a card gives the app's newest episode ("Ep.218": 216 free + 2).
# ponytail: fixed numbers; if WEBTOON changes how many it locks, update them from the app.
WEBTOON_LOCKED = {"6842": 2, "4395": 2, "7294": 3, "5823": 1, "5899": 1, "6718": 1, "7562": 2, "8314": 3, "6392": 3, "7637": 2,
                  "2433": 3,
                  "6227": 2, "6957": 2}  # Enrolling in the Transcendent Academy, My Virtual God (WEBTOON only): their cards and the LINE
                  # list give the app's newest episode ("Ep.140": 138 free + 2), so you know which episode to read
# series whose app count can't be worked out from the free ones (WEBTOON's website shows Reborn Rich only up to Ep.10, Bad Guy
# up to Ep.55): the app
# gets one more every week at a set time, counted from a known episode: {WEBTOON series number: (episode, when it came out)}.
# Reborn Rich Ep.208 and Bad Guy Ep.310 in the app on Wed 14 Oct 2026; one more every Wednesday at 22:00 Thai time, each with a card.
WED_14_OCT = datetime(2026, 10, 14, 22, 0, tzinfo=timezone(timedelta(hours=7))).timestamp()
WEBTOON_WEEKLY = {"4861": (208, WED_14_OCT), "2342": (310, WED_14_OCT)}
WEBTOON_TWINS = {"https://manga-lc.net/manga/the-regressed-son-of-a-duke-is-an-assassin-ลูกชายคนเล็กของดย/": "https://www.webtoons.com/th/fantasy/the-reborn-young-lord-is-an-assassin/list?title_no=6392",
                 "https://manga-lc.net/manga/life-changer-voice-phishing-คอลเซ็นเตอร์เปลี่ยน/": "https://www.webtoons.com/th/drama/life-changing-voice-phishing/list?title_no=7265",
                 "https://manga-lc.net/manga/reborn-rich/": "https://www.webtoons.com/th/drama/reborn-rich/list?title_no=4861",
                 "https://manga-lc.net/manga/the-ultimate-shut-in-โทษที-พื้นที่นี้ห้าม/": "https://www.webtoons.com/th/fantasy/ultimate-shut-in/list?title_no=7562",
                 "https://manga-lc.net/manga/99-wooden-stick-99-ท่อนไม้พร้อมบวก/": "https://www.webtoons.com/th/action/99-reinforced-wooden-stick/list?title_no=4395",
                 "https://manga-lc.net/manga/the-delusional-hunter-in-a-another-world/": "https://www.webtoons.com/th/fantasy/the-misunderstood-hunter/list?title_no=7294",
                 "https://manga-lc.net/manga/secretly-more-powerful-than-the-hero/": "https://www.webtoons.com/th/fantasy/overpowered-than-the-hero/list?title_no=5823",
                 "https://manga-lc.net/manga/juvenile-prison/": "https://www.webtoons.com/th/action/juvenile-detention-center/list?title_no=6842",
                 "https://manga-lc.net/manga/a-sense-of-amusement-สนามเด็กล่า/": "https://www.webtoons.com/th/action/the-toy/list?title_no=6718",
                 "https://manga-lc.net/manga/genius-grandson-of-the-loan-shark-king-หลานอัจฉริยะของรา/": "https://www.webtoons.com/th/action/loan-sharks-genius-grandson/list?title_no=7637",
                 "https://manga-lc.net/manga/what-a-bountiful-harvest-demon-lord-วิถีชาวนาของราชาปี/": "https://www.webtoons.com/th/fantasy/what-a-bountiful-harvest-demon-lord/list?title_no=8314",
                 "https://manga-lc.net/manga/killer-peter-นักฆ่าย้อนวัย/": "https://www.webtoons.com/th/action/killer-peter/list?title_no=5899",
                 "https://manga-lc.net/manga/the-boy-of-death/": "https://www.webtoons.com/th/fantasy/ticket-hero/list?title_no=2433",
                 "https://manga-lc.net/manga/bad-guy/": "https://www.webtoons.com/th/comedy/badguy/list?title_no=2342",
                 "https://manga-lc.net/manga/reality-quest/": "https://www.webtoons.com/th/fantasy/reality-quest/list?title_no=4271"}
BRAVE = "https://isaraapae.github.io/alert-watch/b.html?v="  # redirect page in site/ (the website); opens a YouTube video in Brave


def in_brave(youtube_link):
    """Card link that opens this YouTube video in the Brave browser (LINE cards only allow https:// links). A link with no
    video id to find (the channels' public feeds list a Short as /shorts/ID, which is read too) stays as it is, so the
    card opens YouTube itself."""
    found = re.search(r"(?:[?&]v=|/shorts/|youtu\.be/)([A-Za-z0-9_-]{11})", youtube_link)
    return BRAVE + found[1] if found else youtube_link


THAI = timezone(timedelta(hours=7))


WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def thai_times():
    """{AniList id: (where, weekday, "HH:MM", days earlier than Japan)} for shows whose Thai-sub release differs from Japanese TV."""
    auto = HERE / "thai_times_auto.json"  # learned by the watcher; thai_times.txt (yours) overrides it
    out = {int(k): tuple(v) + (0,) for k, v in (json.loads(auto.read_text(encoding="utf-8")) if auto.exists() else {}).items()}
    path = HERE / "thai_times.txt"
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else []:
        r = [x.strip() for x in line.split("|")]
        if line.startswith("#") or len(r) not in (4, 5) or not r[0].isdigit():
            continue
        early = int(r[4]) if len(r) == 5 and r[4].isdigit() else 0  # e.g. 7: released a week before Japanese TV
        if r[2] == r[3] == "-":  # platform known, release time not: keep the Japanese time, but name where to watch
            if out.get(int(r[0]), ("",))[0] != r[1]:  # (the time learned on that same platform stays)
                out[int(r[0])] = (r[1], None, None, 0)
        elif r[2][:3].title() in WEEKDAYS and re.fullmatch(r"([01]?\d|2[0-3])[:.][0-5]\d", r[3]):  # a real time: 25:00 would stop every check
            out[int(r[0])] = (r[1], r[2][:3].title(), r[3].replace(".", ":"), early)
        else:
            print(f"SKIP thai_times.txt: {line.strip()} (the day and time aren't like \"Sun | 22:00\")", file=sys.stderr)
    return out


def learn_release_times(shows, jp, videos, cards):
    """{AniList id: [where, weekday or None, "HH:MM" or None]} from Thai-sub releases seen on the official channels (videos)
    and Bilibili Thailand's schedule (cards: (title, release, episode text)), compared with each episode's Japanese
    broadcast (jp: {AniList id: {episode: broadcast}}). Released up to 2 days later: that weekday and time; at the same time
    (within 10 minutes): the platform name only. Earlier or later releases are early premieres or catch-up uploads and
    say nothing about the regular slot. With several platforms, the one releasing first wins."""
    best = {}
    releases = [(t, p, t, ch) for t, _, p, ch in videos if "ซับไทย" in t.lower() and "พากย์ไทย" not in t.lower()]
    releases += [(t, ts, ep, "Bilibili") for t, ts, ep in cards]
    for title, release, eptext, where in releases:
        n = re.search(r"(?:ตอนที่|บทที่|ep\.?|episode)\s*0*(\d+)", eptext.lower())
        if not n:
            continue
        n = int(n.group(1))
        for aid, s in shows.items():
            if not s["yt"] or not re.search(s["yt"], title.lower()):
                continue
            eps = jp.get(aid, {})
            broadcast = eps.get(n) or eps.get(n - max(s["first"][0], 1) + 1)  # channels may keep counting across seasons
            delay = broadcast and release - broadcast
            if broadcast is None or not -600 <= delay <= 2 * 86400:
                continue
            t = datetime.fromtimestamp(release, THAI)
            slot = [where, None, None] if delay <= 600 else [where, WEEKDAYS[t.weekday()], t.strftime("%H:%M")]
            if aid not in best or delay < best[aid][0]:
                best[aid] = (delay, slot)
    return {aid: slot for aid, (_, slot) in best.items()}


def moved_slots(shows, thai, jp, videos, seen, now):
    """{AniList id: "day | HH:MM[ | days early]"} for shows with a time set in thai_times.txt whose channel has moved: its newest two
    episodes in a row came out at the same new time (within 10 minutes), over 10 minutes off the one set. One late upload
    changes nothing. `seen` ({id: newest upload looked at}) makes each upload count once, so a time you set after it stays."""
    out = {}
    for i, s in shows.items():
        entry = thai.get(i)
        if not s["yt"] or not entry or not entry[1] or entry[0] not in YT_CHANNELS.values():
            continue
        mine = [v for v in videos if v[3] == entry[0] and v[2] <= now]
        ups = {}
        for ep, t in jp.get(i, {}).items():
            due = release_time(t, entry)
            link = youtube_episode(mine, s["yt"], {ep, ep + s["offset"], ep + max(s["first"][0], 1) - 1}, due) if due <= now + 7 * 86400 else None
            at = next((int(v[2]) // 60 * 60 for v in mine if v[1] == link), None)
            if at:
                ups[ep] = (at, at - due)
        if not ups:
            continue
        ep = max(ups)
        at, off = ups[ep]
        before = seen.get(str(i))
        seen[str(i)] = max(at, before or 0)
        if before is None or at <= before or ep - 1 not in ups or abs(off) <= 600 or abs(off - ups[ep - 1][1]) > 600:
            continue
        if at - jp[i][ep] >= 7 * 86400 - 3600:  # not a slot thai_slot() can place
            continue
        early, t = max(0, -int((at - jp[i][ep]) // 86400)), datetime.fromtimestamp(at, THAI)
        out[i] = f"{WEEKDAYS[t.weekday()]} | {t:%H:%M}" + (f" | {early}" if early else "")
    return out


FULL_MONTHS = "มกราคม กุมภาพันธ์ มีนาคม เมษายน พฤษภาคม มิถุนายน กรกฎาคม สิงหาคม กันยายน ตุลาคม พฤศจิกายน ธันวาคม".split()
THAI_DAYS = ["จันทร์", "อังคาร", "พุธ", "พฤหัส", "ศุกร์", "เสาร์", "อาทิตย์"]


def post_slots(text, now):
    """[(show's name, weekday, "HH:MM", premiere "YYYY-MM-DD" or None)] announced in a Muse or Ani-One community post, never a dub's:
    "อนิเมะ【วิวาห์แต้มพิษ ซีซั่น 2】 / อัปโหลดวันอังคารที่ 5 มกราคม 2027 เวลา 21:30" (Muse; a season's list has many), or
    "HISTORIE / เริ่มตอนแรก 3 มกราคม 2027 ตอนใหม่ออกอากาศทุกวันอาทิตย์ เวลา 20:00 น." (Ani-One)."""
    out, name, bracketed, dub, date = [], [], False, False, None
    for line in (x.strip() for x in text.split("\n")):
        if not line or line.startswith("#") or "://" in line:
            continue
        if (title := re.findall(r"【([^】]*)】", line)) and "ประกาศ" not in title[-1]:
            name, bracketed, dub, date = [title[-1].strip()], True, False, None
        if "พากย์ไทย" in line:
            dub = "ซับไทย" not in line
        elif "ซับไทย" in line:
            dub = False
        if re.search("เริ่ม|อัปโหลด|ออกอากาศวันที่", line) and (d := re.search(rf"(\d{{1,2}})\s*({'|'.join(FULL_MONTHS)})(?:\s*(\d{{4}}))?", line)):
            month, today = FULL_MONTHS.index(d[2]) + 1, datetime.fromtimestamp(now, THAI)
            year = int(d[3]) if d[3] else today.year + (month < today.month - 6) - (month > today.month + 6)
            try:
                date = datetime(year - 543 if year > 2400 else year, month, int(d[1]), tzinfo=THAI)
            except ValueError:
                date = None
        # the last one on the line: "เริ่มตอนแรก 6 มกราคม 2027 เวลา 21:00 ตอนใหม่ออกอากาศทุกวันพุธ เวลา 21:30 น." is Wed 21:30
        slots = re.findall(rf"วัน({'|'.join(THAI_DAYS)})(?:(?!วัน(?:{'|'.join(THAI_DAYS)})).)*?เวลา\s*(\d{{1,2}})[:.]([0-5]\d)", line)
        if slots and int(slots[-1][1]) <= 24:
            day, h, m = slots[-1]
            late = int(h) == 24  # "ทุกวันพฤหัสบดี เวลา 24:00 น." is Friday 00:00
            if name and not dub:
                when = date and date + timedelta(days=late)
                out.append((" ".join(name)[:300], WEEKDAYS[(THAI_DAYS.index(day) + late) % 7], f"{int(h) % 24:02d}:{m}", when and f"{when:%Y-%m-%d}"))
        elif not bracketed and len(line) <= 160:
            name.append(line)
    return out


def read_posts(now):
    """Every slot Muse and Ani-One announced lately, newest first, from thai_posts.json with the channels' newest posts added
    (about 10 each). A premiere's is kept 90 days, for shows added after its post; a weekly reminder's 3 days."""
    path = HERE / "thai_posts.json"
    known = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    out = known
    for cid, where in YT_CHANNELS.items():
        try:
            page = re.search(r"ytInitialData = (\{.*?\});</script>", get(f"https://www.youtube.com/channel/{cid}/posts"), re.S)
            posts = community_posts(json.loads(page[1])) if page else []
            if not posts:
                raise ValueError("no posts on the page")
        except Exception as e:
            print(f"FAIL {where} posts: {e}", file=sys.stderr)
            continue
        out = add_posts(out, where, posts, now)
    out = [r for r in out if now - r["seen"] < (90 if r["date"] else 3) * 86400]
    if out != known:
        write(path, json.dumps(out, ensure_ascii=False, indent=1))
    return out


def community_posts(o):
    """[(id, text)] of the community posts in a YouTube page's data, newest first."""
    if isinstance(o, list):
        return [p for x in o for p in community_posts(x)]
    if not isinstance(o, dict):
        return []
    if p := o.get("backstagePostRenderer"):
        return [(p["postId"], "".join(r.get("text", "") for r in p.get("contentText", {}).get("runs", [])))]
    return [p for x in o.values() for p in community_posts(x)]


def add_posts(known, where, posts, now):
    """`known` with the slots of posts not in it yet; one that says the same as an earlier post takes its place."""
    out, have = list(known), {r["post"] for r in known}
    for n, (pid, text) in enumerate(posts):
        for name, day, hhmm, date in post_slots(text, now) if pid not in have else ():
            row = {"post": pid, "where": where, "name": name, "day": day, "time": hhmm, "date": date, "seen": now - n}
            same = [r for r in out if all(r[k] == row[k] for k in ("where", "name", "day", "time", "date"))]
            if any(r["seen"] > row["seen"] for r in same):
                continue
            out = [r for r in out if r not in same] + [row]
    return sorted(out, key=lambda r: -r["seen"])


def announced_slots(shows, thai, jp, posts, done, now):
    """{AniList id: "platform | day | HH:MM[ | days early]"} for shows whose newest announcement isn't in thai_times yet. A time
    already set stays until the channel announces another: `done` ({id: "day HH:MM"}) holds the announcement last dealt with.
    A premiere's date must fit this season's; a post without one counts only once the show is on (it could be an older season's)."""
    out = {}
    for i, s in shows.items():
        entry, eps = thai.get(i), jp.get(i) or {}
        first = eps.get(1)
        for p in posts if s["yt"] and eps else ():
            if entry and entry[0] != p["where"] or not re.search(s["yt"], p["name"].lower()):
                continue
            day, hhmm, early = p["day"], p["time"], entry[3] if entry else 0
            if p["date"]:
                at = datetime.fromisoformat(f"{p['date']}T{hhmm}:00+07:00").timestamp()
                if not first or not -21 * 86400 <= at - first < 7 * 86400 - 3600:
                    continue
                early = max(0, -int((at - first) // 86400))
                if abs(release_time(first, (p["where"], day, hhmm, early)) - at) > 60:  # episode 1 out on another day than the rest
                    continue
            else:
                aired = max((t for t in eps.values() if t <= now), default=None)
                if not aired or not (entry and entry[1]) and thai_slot(aired, day, hhmm) - aired > 5 * 86400:  # likely before Japan: learned from the uploads
                    continue
            key = f"{day} {hhmm}"
            if entry and entry[1:] == (day, hhmm, early) or entry and entry[1] and str(i) not in done:
                done[str(i)] = key
            elif done.get(str(i)) != key or entry and entry[1:3] == (day, hhmm):
                out[i] = f"{p['where']} | {day} | {hhmm}" + (f" | {early}" if early else "")
            break
    return out


def release_time(broadcast, entry):
    """When an episode comes out with Thai subs, given its Japanese broadcast and the show's thai_times entry."""
    where, day, hhmm, early = entry
    return thai_slot(broadcast - early * 86400, day, hhmm) if day else broadcast


def came_out(t, rec, carded, now):
    """When an episode came out: its slot, or when it was found if its card went out before that (The Ramparts of Ice 13:
    up on 24 Dec 2026, AniList said 31 Dec, and the site went on waiting for it)."""
    return (rec.get("published") or rec.get("detected") or t) if carded and t > now else t


def thai_slot(broadcast, day, hhmm):
    """The first `day` at `hhmm` Thai time at or after the Japanese broadcast: Sat 23:30 -> "Sun 01:00" gives Sun 01:00.
    Japanese TV can run late while the Thai release keeps its time (Iceblade 12, 25 Dec 2026: TV 00:28, Ani-One 00:00 as
    always, and the site waited for the next Friday), so a slot up to an hour before the broadcast counts too."""
    h, m = map(int, hhmm.split(":"))
    t = datetime.fromtimestamp(broadcast, THAI).replace(hour=h, minute=m, second=0, microsecond=0)
    t += timedelta(days=(WEEKDAYS.index(day) - t.weekday()) % 7)
    return (t + timedelta(days=7) if t.timestamp() < broadcast - 3600 else t).timestamp()


def episode_line(ep, total, aired_at, where=None):
    when = datetime.fromtimestamp(aired_at, THAI).strftime("%d %b %Y %H:%M")
    return f"Episode {ep:02d}/{f'{total:02d}' if total else '?'}\n{f'{where} · ' if where else 'Aired '}{when}"


JST = timezone(timedelta(hours=9))


def broadcasts(xml):
    """(TV-schedule id, episode count, flags, time) of each broadcast in Syoboi Calendar's ProgLookup XML, reruns left out."""
    for item in re.findall(r"<ProgItem\b.*?</ProgItem>", xml, re.S):
        p = dict(re.findall(r"<(\w+)>([^<]*)</\1>", item))
        flag = int(p.get("Flag") or 0)
        if p.get("Deleted") == "1" or not p.get("Count", "").isdigit():
            continue
        if flag & 8:  # a rerun (Kurumi-chan's episode 1 again on 25 Dec 2026, after 12/12), not a new episode
            continue
        yield int(p["TID"]), int(p["Count"]), flag, datetime.strptime(p["StTime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST).timestamp()


def learn_starts(shows, xml):
    """Channels can count a season from different starts (MASHLE, Jan 2027: 1 and 25), which doubled every episode of a show
    added from LINE or the website: only the lowest was known. Another channel's season premiere (flag 2) within 10 days of
    a known one is the same episode 1, so its number is added to the show's first ones, here and in anime.txt."""
    premieres = [(tid, n, t) for tid, n, flag, t in broadcasts(xml) if flag & 2]
    learned = {}
    for i, s in shows.items():
        mine = [(n, t) for tid, n, t in premieres if s["tid"] and tid == s["tid"]]
        more = {n for n, t in mine if n not in s["first"] and any(k in s["first"] and abs(t - u) <= 10 * 86400 for k, u in mine)}
        if more:
            s["first"] = learned[i] = s["first"] + sorted(more)  # the line's own number stays first: the channels' uploads count from it
    if learned:
        path = HERE / "anime.txt"
        lines = path.read_text(encoding="utf-8").splitlines()
        for n, line in enumerate(lines):
            r = [x.strip() for x in line.split("|", 5)]
            if not line.startswith("#") and len(r) >= 4 and r[1].isdigit() and int(r[1]) in learned:
                r[3] = ",".join(map(str, learned[int(r[1])]))
                lines[n] = " | ".join(r)
                print(f"learned first episodes for {r[0]}: {r[3]}")
        write(path, "\n".join(lines) + "\n")
    return learned


def tv_aired(xml, first_ep, now):
    """{(TV-schedule id, season episode): earliest broadcast} from Syoboi Calendar's ProgLookup XML, for episodes already on air."""
    out = {}
    for tid, count, _, t in broadcasts(xml):
        if tid not in first_ep:
            continue
        # the TV schedule keeps counting across seasons, and some channels count from a different start (Blue Box: 1 and 26)
        start = max((f for f in first_ep[tid] if f <= count), default=None)
        if start is None:
            continue
        key = (tid, count - start + 1)
        if t <= now and (key not in out or t < out[key]):
            out[key] = t
    return out


SYOBOI = {}  # the run's one reading of the TV schedule, by TV-schedule ids: the alerts and the schedule share it


def syoboi(tids, now):
    """Syoboi Calendar's broadcasts of these shows (ProgLookup XML), from a month back (a rerun must not pass for an
    episode's first broadcast) to two months ahead. Read once a run; a failed read isn't kept, so the next caller tries again."""
    key = ",".join(map(str, tids))
    if key not in SYOBOI:
        span = f"{datetime.fromtimestamp(now - 30 * 86400, JST):%Y%m%d_%H%M%S}-{datetime.fromtimestamp(now + 60 * 86400, JST):%Y%m%d_%H%M%S}"
        SYOBOI[key] = get(f"https://cal.syoboi.jp/db.php?Command=ProgLookup&TID={key}&Range={span}")
    return SYOBOI[key]

YT_CHANNELS = {"UCn8hjQOnGYR1AZtYYMYP5jQ": "Muse Thailand", "UCw2bdNSXh4x6e0NCduVoxMQ": "Ani-One Thailand"}  # official uploads
BILIBILI_SCHEDULE = "https://api.bilibili.tv/intl/gateway/web/v2/ogv/timeline?s_locale=th_TH&platform=web"  # Bilibili Thailand's week; it only fills in for connections from Thailand, so the cloud learns nothing from it and keeps what was learned before


VIDEOS = []  # the run's one reading of the channels' uploads (main starts it first): the alerts and the schedule share it


def youtube_videos():
    """The official channels' newest uploads, read once a run (read_youtube) and shared."""
    if not VIDEOS:
        VIDEOS.append(POOL.submit(read_youtube))
    return VIDEOS[0].result()


def read_youtube(channels=None):
    """[(title, link, published timestamp, channel)] for the official channels' newest uploads (only those named in
    `channels`, if given). With a YOUTUBE_KEY, from YouTube's data service, current within seconds; otherwise (or if
    that fails) from the public feeds, which GitHub can get as a copy hours old."""
    out = []
    key = os.environ.get("YOUTUBE_KEY")
    for cid in YT_CHANNELS:
        if channels is not None and YT_CHANNELS[cid] not in channels:
            continue
        if key:
            try:
                url = f"https://www.googleapis.com/youtube/v3/playlistItems?part=snippet,contentDetails&maxResults=50&playlistId=UU{cid[2:]}&key={key}"
                rows = []
                for it in json.loads(get(url)).get("items", []):  # UU... is the channel's uploads list
                    sn, cd = it["snippet"], it.get("contentDetails", {})
                    rows.append((html.unescape(sn["title"]), cd.get("videoId") or sn["resourceId"]["videoId"], cd.get("videoPublishedAt") or sn["publishedAt"]))
                # a premiere is uploaded hours before it plays (Chitose's special: up at 17:36, plays at 23:30): use the start time
                ids = ",".join(v for _, v, _ in rows)
                live = json.loads(get(f"https://www.googleapis.com/youtube/v3/videos?part=liveStreamingDetails&id={ids}&key={key}")).get("items", []) if ids else []
                starts = {v["id"]: d.get("actualStartTime") or d.get("scheduledStartTime") for v in live for d in [v.get("liveStreamingDetails") or {}]}
                for title, vid, when in rows:
                    when = (starts.get(vid) or when).replace("Z", "+00:00")
                    out.append((title, "https://www.youtube.com/watch?v=" + vid, datetime.fromisoformat(when).timestamp(), YT_CHANNELS[cid]))
                continue
            except Exception as e:  # the message never includes the key
                print(f"FAIL youtube data service {YT_CHANNELS[cid]}: {e}; using the public feed", file=sys.stderr)
        try:
            x = get(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}")
        except Exception as e:
            print(f"FAIL youtube {cid}: {e}", file=sys.stderr)
            continue
        for e in re.findall(r"<entry>.*?</entry>", x, re.S):
            t, l, p = (re.search(r, e) for r in (r"<title>([^<]*)</title>", r'<link rel="alternate" href="([^"]+)"', r"<published>([^<]+)</published>"))
            if t and l and p:
                out.append((html.unescape(t[1]), l[1], datetime.fromisoformat(p[1]).timestamp(), YT_CHANNELS[cid]))
    return out


def youtube_back(channel, since):
    """A channel's uploads back to `since`, like read_youtube's rows but 50 at a time through its whole list: for the older
    episodes of a show added late. One unit of YouTube's 10,000 a day per 50. Nothing without a YOUTUBE_KEY."""
    key, cid, out, page = os.environ.get("YOUTUBE_KEY"), next(c for c, name in YT_CHANNELS.items() if name == channel), [], ""
    for _ in range(60 if key else 0):  # ponytail: 3,000 uploads, a season and more; raise it if a channel uploads faster
        r = json.loads(get(f"https://www.googleapis.com/youtube/v3/playlistItems?part=snippet,contentDetails&maxResults=50&playlistId=UU{cid[2:]}&key={key}&pageToken={page}"))
        for it in r.get("items", []):
            sn, cd = it["snippet"], it.get("contentDetails", {})
            when = (cd.get("videoPublishedAt") or sn["publishedAt"]).replace("Z", "+00:00")
            out.append((html.unescape(sn["title"]), "https://www.youtube.com/watch?v=" + sn["resourceId"]["videoId"], datetime.fromisoformat(when).timestamp(), channel))
        page = r.get("nextPageToken")
        if not page or out and out[-1][2] < since:
            break
    return out


def youtube_episode(videos, pattern, eps, aired):
    """Link to a [ซับไทย] upload of one of these episode numbers, posted no more than 4 days before its release
    (channels sometimes post early, as Ani-One did for HOTEL INHUMANS episode 14) and so never an older season's video."""
    for title, link, published, *_ in videos:
        t = title.lower()
        if "ซับไทย" in t and "พากย์ไทย" not in t and re.search(pattern, t) and published >= aired - 4 * 86400 \
                and any(re.search(rf"(?:ตอนที่|ep\.?|episode)\s*0*{e}(?!\d)", t) for e in eps):
            return link
    return None


def youtube_time(videos, s, ep, t):
    """When an episode due at `t` really comes out on its channel: its upload's time (a premiere's start, also one still to
    come), to the minute; `t` while there's no upload."""
    link = s["yt"] and youtube_episode(videos, s["yt"], {ep, ep + s["offset"], ep + max(s["first"][0], 1) - 1}, t)
    return next((int(v[2]) // 60 * 60 for v in videos if link and v[1] == link), t)


def thai_title(title):
    """The show's Thai name in an official upload's title: "คุรุมิจัง นักสู้ FX ตอนที่ 5  [ซับไทย]【Ani-One Thailand】" -> "คุรุมิจัง
    นักสู้ fx". The part before the episode number, without bracketed tags, the piece (of "Thai / English") with Thai
    letters in it; None if there's none."""
    head = re.split(r"ตอนที่|\bep\.?\s*\d|\bepisode\s*\d", title, maxsplit=1, flags=re.I)[0]
    head = re.sub(r"[\[【(（].*?[\]】)）]", " ", head)
    for part in re.split(r"\s+[/|｜]\s+|\s*/\s*", head):
        if re.search(r"[\u0E00-\u0E7F]", part):
            name = re.sub(r"\s+", " ", part).strip(" -:|/").lower()
            return name if len(name) >= 4 else None
    return None


literal = lambda text: re.sub(r"([.^$*+?{}\[\]\\|()])", r"\\\1", text)   # text as a keyword that matches itself (spaces kept readable)


def learn_thai_titles(shows, videos, due, thai):
    """Muse and Ani-One sometimes title an upload only in Thai (Kurumi-chan's episode 5: "คุรุมิจัง นักสู้ FX ตอนที่ 5"),
    which the English keywords miss. So every show's Thai name is learned from the channels' Thai-sub uploads and added
    to its keywords in anime.txt, where every check uses it: (1) from an upload the keywords already match (its title
    had both names), and (2) from an upload nothing matches, when it's the only tracked show on that channel with that
    episode number due within 10 minutes of the upload (Muse and Ani-One post on the dot; at 45, The
    Detective Is Already Dead, 20:30, learned the name of The World's Strongest Witch, 20:00). Returns [(show, name)]."""
    learned = []
    match = lambda t: [i for i, s in shows.items() if s["yt"] and re.search(s["yt"], t)]
    for title, link, published, channel in videos:
        t = title.lower()
        name = thai_title(title)
        if "ซับไทย" not in t or "พากย์ไทย" in t or not name:
            continue
        hit = match(t)
        if not hit:   # by timing: that channel's show with this episode number due now
            n = re.search(r"ตอนที่\s*0*(\d+)(?![\d.])", t)
            hit = n and [i for i, s in shows.items() if i in thai and thai[i][0] == channel
                         and any(int(n[1]) in {e, e + s["offset"], e + max(s["first"][0], 1) - 1} and abs(at - published) <= 10 * 60
                                 for (j, e), at in due.items() if j == i)]
        if not hit or len(hit) > 1:
            continue
        i = hit[0]
        if (shows[i]["yt"] and re.search(shows[i]["yt"], name)) or match(name):   # known already, or another show's words
            continue
        shows[i]["yt"] = "|".join(x for x in (shows[i]["yt"], literal(name)) if x)
        learned.append((i, name))
    if learned:
        path = HERE / "anime.txt"
        lines = path.read_text(encoding="utf-8").splitlines()
        for n, line in enumerate(lines):
            r = [x.strip() for x in line.split("|", 5)]
            if len(r) >= 2 and r[1].isdigit() and int(r[1]) in {i for i, _ in learned}:
                i = int(r[1])
                # a short line ("name | id") keeps the Thai name in its last field, which completing it later keeps
                lines[n] = f"{line.rstrip()}|{literal(dict(learned)[i])}" if len(r) == 6 and r[5] else \
                    " | ".join((r + [""] * 6)[:5] + [shows[i]["yt"]])
        write(path, "\n".join(lines) + "\n")
        for i, name in learned:
            print(f"learned Thai title for {shows[i]['name']}: {name}")
    return learned


def specials(videos, shows, since):
    """[(AniList id, episode number text, link, published, channel)] for Thai-sub uploads of tracked shows numbered 0 or
    with a decimal ("ตอนที่ 13.5"): specials no TV or AniList schedule lists. Only uploads posted at or after `since`."""
    out = []
    for title, link, published, channel in videos:
        t = title.lower()
        n = re.search(r"(?:ตอนที่|ep\.?|episode)\s*0*(\d+(?:\.\d+)?)(?![\d.])", t)
        if published < since or "ซับไทย" not in t or "พากย์ไทย" in t or not n or not (n[1] == "0" or "." in n[1]):
            continue
        aid = next((i for i, s in shows.items() if s["yt"] and re.search(s["yt"], t)), None)
        if aid:
            out.append((aid, n[1], link, published, channel))
    return out


GOJO = "https://animegojos.com"  # animeruka is read from its feed (FEEDS) when it lets this machine in


def gojo_latest(page, shows):
    """[(AniList id, episode, direct episode link)] from animegojo's home page (its newest episodes) for tracked shows.
    Dubbed listings (พากย์ไทย) are skipped; that the series is ซับไทย is checked on its own page by gojo_sub_episodes."""
    out = []
    for path, n, title in re.findall(r'<a href="(/list/\d+/)#ep-(\d+)" title="([^"]+)"', page):
        t = html.unescape(title).lower()
        aid = "พากย์ไทย" not in t and next((i for i, s in shows.items() if s["yt"] and re.search(s["yt"], t)), None)
        if aid:
            out.append((aid, int(n), f"{GOJO}{path}#ep-{n}"))
    return out


def gojo_sub_episodes(page):
    """The episode numbers on an animegojo series page marked (ซับไทย); none for a dubbed (พากย์ไทย) page."""
    title = re.search(r"<title>([^<]*)", page)
    if not title or "(ซับไทย)" not in title[1] or "พากย์ไทย" in title[1]:
        return set()
    return {int(x) for x in re.findall(r'href="#ep-(\d+)"', page)}


def title_key(title):
    """(name, season number) of an AniList or animegojo title, its Thai part left out of the name: "Jujutsu Kaisen 2nd Season
    มหาเวทย์ผนึกมาร ภาค2" -> ("jujutsukaisen", 2). "Part 2", a year or a subtitle stays in the name, so another entry never matches."""
    t = unicodedata.normalize("NFKC", title).lower()
    n = re.search(r"(\d+)(?:st|nd|rd|th)\s+season|season\s+(\d+)|(?:ภาค|ซีซั่น|ซีซัน)(?:ที่)?\s*(\d+)", t)
    head = re.split(r"[\u0E00-\u0E7F]", t)[0]
    roman = re.search(r"\s(ii|iii|iv)\s*$", head)
    season = int(next(x for x in n.groups() if x)) if n else {"ii": 2, "iii": 3, "iv": 4}[roman[1]] if roman else 1
    head = re.sub(r"\d+(?:st|nd|rd|th)\s+season|season\s+\d+|\s(?:ii|iii|iv)\s*$", " ", head)
    return re.sub(r"[\W_]+", "", head), season


def thai_key(title):
    """(Thai name, season number) of a title, for names only in Thai: "เรย์ไวท์ จอมเวทดาบเหมันต์ 2 [ซับไทย]" -> ("เรย์ไวท์จอมเวทดาบเหมันต์", 2)."""
    t = unicodedata.normalize("NFKC", title).lower().replace("เเ", "แ").strip()
    n = re.search(r"(?:ภาค|ซีซั่น|ซีซัน)(?:ที่)?\s*(\d+)|\s([2-6])$", t)
    return "".join(re.findall(r"[\u0E00-\u0E7F]", t[:n.start()] if n else t)), int(n[1] or n[2]) if n else 1


def is_show(title, m):
    """True when a site's or playlist's title is this AniList show, the same season: by its English or romaji name, or
    its Thai one (from 8 letters, and one may be the start of the other: AniList's are often longer)."""
    names = [title_key(x) for x in (m["title"].get("romaji"), m["title"].get("english")) if x]
    # tags and channel names off: "รวมตอน X [ซับไทย]", "📓《Death Note เดธโน้ต》｜ซับไทย｜TROPICS ENTERTAINMENT"
    inside = re.search(r"《([^》]+)》", title)
    title = inside[1] if inside else re.sub(r"\[[^\]]*\]|【[^】]*】|รวมตอน|ซับไทย|\s-\s*$", " ", title).strip(" -|")
    if title_key(title) in names and title_key(title)[0]:
        return True
    key, season = thai_key(title)
    return len(key) >= 8 and season in {n for _, n in names} and any(
        len(k) >= 8 and (k.startswith(key) or key.startswith(k)) for k in (thai_key(x)[0] for x in m.get("synonyms") or []))


FINISHED_CHANNELS = {**YT_CHANNELS, "UCC-g5hWSvCbdB8HQQIA0_pg": "Tropics Anime Asia"}  # official channels with whole seasons; the last for finished shows only
PLAYLISTS = {}  # channel -> its ซับไทย playlists ({id, title, ...}): read once a run, and only when a finished show is looked up


def youtube_pages(what, **query):
    """Every item of a YouTube list ("playlists", "playlistItems"), 50 at a time: one unit of the 10,000 a day each."""
    page, out = "", []
    for _ in range(60):  # ponytail: 3,000 items; raise it if a channel has more playlists
        r = json.loads(get(f"https://www.googleapis.com/youtube/v3/{what}?" + urlencode({"part": "snippet", "maxResults": 50, "key": os.environ["YOUTUBE_KEY"], "pageToken": page, **query})))
        out += [{**x["snippet"], "id": x.get("id")} for x in r.get("items", [])]
        page = r.get("nextPageToken")
        if not page:
            break
    return out


def finished_on_youtube(m, total):
    """{episode number: link} from the official channels' ซับไทย playlists; nothing without a YOUTUBE_KEY."""
    best = {}
    for cid in FINISHED_CHANNELS if os.environ.get("YOUTUBE_KEY") else ():
        if cid not in PLAYLISTS:
            PLAYLISTS[cid] = [p for p in youtube_pages("playlists", channelId=cid) if "ซับไทย" in p["title"] and "พากย์ไทย" not in p["title"]]
        for p in PLAYLISTS[cid]:
            if is_show(p["title"], m):
                have = {}
                for v in youtube_pages("playlistItems", playlistId=p["id"]):
                    n = re.search(r"(?:ตอนที่|\bep\.?)\s*0*(\d+)(?![\d.])", v["title"], re.I)
                    if n and "พากย์ไทย" not in v["title"]:
                        have.setdefault(int(n[1]), in_brave("https://www.youtube.com/watch?v=" + v["resourceId"]["videoId"]))
                best = max(best, own_numbers(have, total), key=len)
        if best and len(best) >= (total or 1):
            break
    return best


def own_numbers(have, total):
    """A season's episodes by its own numbers: 13-24 of a 12-episode season are its 1-12; more than the season has is left out."""
    if total and have and min(have) > 1 and max(have) - min(have) + 1 == total:
        have = {n - min(have) + 1: x for n, x in have.items()}
    return {n: x for n, x in have.items() if 1 <= n <= (total or n)}


def finished_on_sites(m, total):
    """{episode number: link} from the show's ซับไทย page on animegojo, else suba-anime. (sm-anime and animeruka answer
    searches from GitHub's servers with a refusal, so they aren't asked.)"""
    names, best = [t for t in (m["title"].get("romaji"), m["title"].get("english")) if t], {}
    for name in dict.fromkeys(" ".join(re.sub(r"[^\w\s'-]", " ", t).split()[:3]) for t in names):  # its start only: the sites punctuate the rest differently
        for url, row in ((f"{GOJO}/search?name=", r'<a class="anime-card" href="(/list/\d+/)">(.*?)</a>'),
                         ("https://suba-anime.com/search?search=&value=", r'<a class="pagelink" title="([^"]*)" href="([^"]+)"')):
            try:
                for x, y in dict.fromkeys(re.findall(row, get(url + quote(name)), re.S)):
                    if url.startswith(GOJO):
                        title, link, sub = (re.search(r"<h3>([^<]*)", y) or ["", ""])[1], GOJO + x, 'badge sub"' in y
                    else:
                        title, link, sub = x, y, "ซับไทย" in x and "พากย์ไทย" not in x
                    if not sub or not is_show(re.sub(r"\s*\[จบแล้ว\]", "", html.unescape(title)), m):
                        continue
                    have = own_numbers(site_episodes(link), total)
                    if not have and total == 1 and url.startswith(GOJO):  # a film: its page has no numbers
                        have = {1: link}
                    best = max(best, have, key=len)
            except Exception as e:
                print(f"FAIL {site_name(url)} search {name}: {e}", file=sys.stderr)
            if best and len(best) >= (total or 1):
                return best
    return best


def finished_episodes(m, total):
    """{episode number: link} for a finished AniList show with Thai subs: the official YouTube channels' first, the rest from the sites."""
    try:
        official = finished_on_youtube(m, total)
    except Exception as e:  # the message could hold the key: only its kind is shown
        print(f"FAIL youtube playlists: {type(e).__name__}", file=sys.stderr)
        official = {}
    return official if official and len(official) >= (total or 1) else {**finished_on_sites(m, total), **official}


# animegojo may carry a new cour on an older page: Yozakura Season 2 Cour 1 was its 1-12, so its 13 would be Cour 2's 1
GOJO_SHIFT = {213657: 12}

# shows also followed on another site: {AniList id: its series page}. It competes with animeruka and animegojo
# for every episode (the fastest gets the card), and is never dropped. suba-anime was the first place to watch Yozakura
# Season 2 in Thailand; its page numbers the season 1-24, so Cour 2's episode 1 is its 13 (GOJO_SHIFT).
# Read with ordinary requests only: if the site ever answers with a bot check, it's reported as a failure, not worked around.
OTHER_PAGES = {213657: "https://suba-anime.com/yozakura-san-chi-no-daisakusen-ss2/"}


# sm-anime: its home page lists every series by its newest update, "<name> ตอนที่ 1-8 ซับไทย", linking the series page,
# which links each episode (".../episode/48317/" for "ตอนที่ 7 ซับไทย"). Its RSS feed only announces new series, so it isn't
# used. Competes like suba-anime, for the shows not on Muse/Ani-One. Ordinary requests only: a bot check is reported, not
# worked around.
SM = "https://www.sm-anime.com"


def sm_latest(page, shows):
    """{AniList id: (its series page, newest episode)} from sm-anime's home page, for tracked shows; ซับไทย listings only."""
    out = {}
    for link, text in re.findall(rf'<a[^>]+href="({re.escape(SM)}/[^"/#?]+/)"[^>]*>(.*?)</a>', page, re.S):
        t = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split()).lower()
        num = re.search(r"ตอนที่\s*(\d+)(?:\s*-\s*(\d+))?\s*ซับไทย", t)
        if not num or "พากย์ไทย" in t:
            continue
        aid = next((i for i, s in shows.items() if s["yt"] and re.search(s["yt"], t[:num.start()])), None)
        if aid and aid not in out:
            out[aid] = (link, int(num[2] or num[1]))
    return out


def sm_episodes(page):
    """{episode number: its page} on a sm-anime series page; a dubbed (พากย์ไทย) page has none."""
    out = {}
    for link, text in re.findall(rf'<a[^>]+href="({re.escape(SM)}/episode/\d+/)"[^>]*>(.*?)</a>', page, re.S):
        t = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())
        num = re.search(r"ตอนที่\s*(\d+)\s*ซับไทย", t)
        if num and "พากย์ไทย" not in t:
            out[int(num[1])] = link
    return out


def suba_episodes(page):
    """{episode number: its page} on a suba-anime series page; an episode marked (ยังไม่มา), not out yet, has no link there."""
    return {int(n): link for link, n, text in re.findall(r'<a href="([^"#]+/ep-(\d+))"[^>]*>([^<]*)', page) if "ยังไม่มา" not in text}


def site_episodes(url):
    """{episode number: link} for a series page on animegojo (ซับไทย only), suba-anime or sm-anime."""
    page = get(url)
    if url.startswith(SM):
        if "<title>Just a moment" in page:
            raise RuntimeError("sm-anime answered with a bot check")
        return sm_episodes(page)
    if "suba-anime.com" in url:
        if "<title>Just a moment" in page:
            raise RuntimeError("suba-anime answered with a bot check")
        return suba_episodes(page)
    return {n: f"{url.split('#')[0]}#ep-{n}" for n in gojo_sub_episodes(page)}


site_name = lambda url: "suba-anime" if "suba-anime.com" in url else "sm-anime" if url.startswith(SM) else "animegojo"


def series_page(link):
    """The series page an episode's link belongs to, for a whole season released at once: animegojo's /list/3165/#ep-3
    and suba-anime's .../ep-13 are on it already, animeruka's /ep/<show>-ep-3/ is /anime/<show>/. Anything else
    (a YouTube video) stays the episode's own link."""
    if link.startswith(GOJO):
        return link.split("#")[0]
    if "suba-anime.com" in link:
        return re.sub(r"/ep-\d+/?$", "/", link)
    return re.sub(r"^(https://animeruka\.com)/ep/(.+)-ep-\d+/?$", r"\1/anime/\2/", link)


# animeruka: its RSS feed of new episodes, which (unlike animegojo) gives every upload's time. (anime-waku was dropped:
# its Cloudflare bot check refused GitHub's servers.)
# Read with ordinary requests only: when Cloudflare answers with its bot check (as it has for GitHub's servers), the
# run reports it and carries on with the other sites; it is never worked around.
FEEDS = {"animeruka": "https://animeruka.com/feed/?post_type=episodes"}


FEED_DIR = os.environ.get("FEED_DIR", "")  # feeds saved this run by vpn_feeds.py through a Thai VPN server
FEED_WAIT = 160  # the longest to wait for vpn_feeds.py, which runs alongside this and gives up after 150 seconds
RUN_START = time.time()


def read_feed(url):
    """A site's RSS feed; an error when the site answers with anything else (a bot check, a block page)."""
    site = next((n for n, u in FEEDS.items() if u == url), "")
    saved = HERE / FEED_DIR / f"{site}.xml" if FEED_DIR and site else None
    if saved:  # vpn_feeds.py writes "done" when it has saved the feeds or given up
        waited = time.time()
        while not (HERE / FEED_DIR / "done").exists() and time.time() < RUN_START + FEED_WAIT:
            time.sleep(0.2)
        if time.time() - waited > 1:
            print(f"waited {time.time() - waited:.0f}s for the VPN feeds")
    try:
        if saved and saved.exists():
            page, status = saved.read_text(encoding="utf-8"), "vpn"
        else:
            page, status = get(url), "urllib"
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}{' (Cloudflare bot check)' if e.code in (403, 503) else ''}") from None
    if "<rss" not in page[:1000]:
        raise RuntimeError("answered with a bot check, not its feed" if "Just a moment" in page
                           else f"HTTP {status}, not its feed: {' '.join(page[:200].split())!r}")
    return page


def feed_episodes(xml, shows):
    """[(AniList id, episode, link, upload time)] for tracked shows in a site's episode feed, ซับไทย posts only.
    Titles look like "Tensei shitara Ken deshita II ... (ภาค2) ตอนที่ 3 ซับไทย"; a post of several is "ตอนที่ 1-12"."""
    out = []
    for item in re.findall(r"<item>(.*?)</item>", xml, re.S):
        tag = lambda name: (re.search(rf"<{name}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{name}>", item, re.S) or [None, ""])[1].strip()
        title, link, pub = html.unescape(tag("title")).lower(), html.unescape(tag("link")), tag("pubDate")
        num = re.search(r"ตอนที่\s*(\d+)(?:\s*-\s*(\d+))?", title)
        if not (num and link and pub) or "ซับไทย" not in title or "พากย์ไทย" in title:
            continue
        name = title[:num.start()]
        aid = next((i for i, s in shows.items() if s["yt"] and re.search(s["yt"], name)), None)
        if aid:
            ts = int(email.utils.parsedate_to_datetime(pub).timestamp())
            out += [(aid, n, link, ts) for n in range(int(num[1]), int(num[2] or num[1]) + 1)]
    return out


def anime_list():
    """anime.txt: name | AniList id | TV-schedule id (0 = none) | first episode number(s) in the TV schedule, comma-separated when channels count differently
    | episodes before this AniList entry (added to the count) | YouTube title keywords."""
    shows = {}
    for line in (HERE / "anime.txt").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        r = [x.strip() for x in line.split("|", 5)]  # tolerant of missing spaces around |
        r += [""] * (6 - len(r))  # just "name | AniList id" works: times then come from AniList
        try:  # a mistyped line is skipped, so one bad edit can't stop every other alert
            shows[int(r[1])] = {"name": r[0], "tid": int(r[2] or 0), "first": [int(x) for x in (r[3] or "1").split(",")],
                                "offset": int(r[4] or 0), "yt": r[5] if len(r) > 5 else ""}
        except (IndexError, ValueError):
            print(f"SKIP anime.txt line (needs at least: name | AniList id): {line[:80]}", file=sys.stderr)
            continue
        try:
            re.compile(r[5])
        except re.error as e:  # a hand-typed keyword with a stray ( or +: matched as plain text, so it can't stop every check
            print(f"anime.txt keywords for {r[0]} aren't a valid pattern ({e}); matching them as plain text", file=sys.stderr)
            shows[int(r[1])]["yt"] = "|".join(literal(k) for k in r[5].split("|"))
    return shows


def episode_total(m, state):
    """AniList's episode count; while it has none, MyAnimeList's (Iceblade Season 2: 12 on MAL, nothing on AniList), read from
    the show's MAL page at most every 6 hours until MAL has a number, which is then kept. No count anywhere: None."""
    if m.get("episodes") or not m.get("idMal"):
        return m.get("episodes")
    known = state.setdefault("mal_totals", {})  # {MAL id: [episodes or None, when MAL was last asked]}
    n, asked = known.get(str(m["idMal"]), [None, 0])
    if n is None and time.time() - asked > 6 * 3600:
        try:
            found = re.search(r"Episodes:</span>\s*(\d+)", get(f"https://myanimelist.net/anime/{m['idMal']}"))
            n = found and int(found[1])
        except Exception as e:
            print(f"FAIL myanimelist {m['idMal']}: {e}", file=sys.stderr)
        known[str(m["idMal"])] = [n, int(time.time())]
    return n


def shown_total(total, i, s, ep, m, state):
    """How many episode numbers a show's panel on the site has, on the show's own numbering: the real one, else 12 (the usual season) for a series still to
    end, until an episode past 12 is out or scheduled; then none. Only for the panel: never written as "/12", and a show is never over because of it."""
    saved = state.get("anilist_media", {}).get(str(i)) or m
    eps = [ep, *(int(k.split(":")[1]) for k in state.get("tv_times", {}) if k.startswith(f"{i}:")),
           *(n["episode"] for n in (saved.get("airingSchedule") or {}).get("nodes", []))]
    if not total and max(eps) <= 12 and saved.get("status") != "FINISHED" and saved.get("format") in (None, "TV", "TV_SHORT", "ONA"):
        total = 12
    return total and total + s["offset"]


def season_label(m):
    """AniList media -> "Fall 2026, TV"."""
    parts = [f"{m['season'].title()} {m['seasonYear']}" if m.get("season") and m.get("seasonYear") else "", (m.get("format") or "").replace("_", " ")]
    return ", ".join(p for p in parts if p)


def anilist(query, variables):
    body = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request("https://graphql.anilist.co", data=body, headers={"Content-Type": "application/json", "User-Agent": UA})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())["data"]


def by_50(query, ids):
    """AniList's media for any number of ids: it answers at most 50 a page."""
    return [m for n in range(0, len(ids), 50) for m in anilist(query, {"ids": ids[n:n + 50]})["Page"]["media"]]


def saved_media(state, shows):
    """{AniList id: AniList's last answer for the show}, for when AniList is down (on 21 Oct 2026 its API was switched off
    for everyone, "temporarily disabled due to severe stability issues", and every anime alert stopped): what schedule()
    saved in anilist_media, or else the cover, season, count and online airing times schedule.json last had. Japanese TV
    times come from Syoboi, so only online-only shows need AniList's airing times."""
    saved = state.get("anilist_media", {})
    path = HERE / "schedule.json"
    site = {w["name"]: w for w in (json.loads(path.read_text(encoding="utf-8"))["shows"] if path.exists() else [])}
    thai = thai_times()
    out = {}
    for i, s in shows.items():
        if str(i) in saved:
            out[i] = saved[str(i)]
        elif s["name"] in site:
            w = site[s["name"]]
            parts = (w.get("label") or "").split(", ")  # season_label's "Fall 2026, TV", back into AniList's fields
            season = re.fullmatch(r"(\w+) (\d{4})", parts[0])
            fmt = parts[-1] if len(parts) == 2 or not season else ""
            # the site's times are AniList's own only for an online show with no Thai slot of its own; specials (0, .5) left out
            nodes = [{"episode": r["ep"] - s["offset"], "airingAt": int(r["at"])} for r in w["episodes"]
                     if not s["tid"] and not (i in thai and thai[i][1]) and r["ep"] == int(r["ep"]) and r["ep"] > s["offset"]]
            out[i] = {"id": i, "idMal": None, "episodes": w["total"] and w["total"] - s["offset"],
                      "season": season and season[1].upper(), "seasonYear": season and int(season[2]),
                      "format": fmt.replace(" ", "_") or None, "coverImage": {"large": w.get("cover")}, "airingSchedule": {"nodes": nodes}}
    return out


def saved_tv(state, shows):
    """{(AniList id, episode): Japanese broadcast} as the last good Syoboi check saved them (tv_times), for when Syoboi is
    down (on 21 Oct 2026 it was, together with AniList); else worked back from schedule.json's Thai release times."""
    if state.get("tv_times"):
        return {(int(k.split(":")[0]), int(k.split(":")[1])): t for k, t in state["tv_times"].items()}
    path = HERE / "schedule.json"
    thai = thai_times()
    by_name = {s["name"]: i for i, s in shows.items() if s["tid"]}
    out = {}
    for w in (json.loads(path.read_text(encoding="utf-8"))["shows"] if path.exists() else []):
        i = by_name.get(w["name"])
        for r in w["episodes"] if i else []:
            if r["ep"] == int(r["ep"]) and r["ep"] > shows[i]["offset"]:  # specials (0, .5) left out
                early = thai[i][3] if i in thai and thai[i][1] else 0  # release_time() of this gives the same Thai time back
                out[(i, int(r["ep"]) - shows[i]["offset"])] = r["at"] + early * 86400
    return out


def schedule(state=None):
    """Write schedule.json for the countdown page: every show's episodes from a week ago to two months ahead,
    with the same times and numbering as the alerts. Rewritten only when something changed, so it isn't committed every run."""
    shows, now = anime_list(), int(time.time())
    q = ("query($ids:[Int]){Page(perPage:50){media(id_in:$ids){id idMal status episodes season seasonYear format coverImage{large} airingSchedule(perPage:50){nodes{episode airingAt}}"
         " title{english romaji} synonyms relations{edges{relationType node{synonyms}}}}}}")
    state = {} if state is None else state
    try:
        info = {m["id"]: m for m in by_50(q, list(shows))}
        # added once they were over: they stay in My list on the site (the ones followed to their end go to Finished)
        if before := state.get("anilist_media"):
            state["added_over"] = [i for i in state.get("added_over", []) if i in shows] + [i for i, m in info.items() if str(i) not in before and m.get("status") == "FINISHED"]
        # saved for when AniList is down; TV shows' airing times come from Syoboi, so theirs aren't kept
        state["anilist_media"] = {str(i): {k: v for k, v in m.items() if k not in ("title", "synonyms", "relations")
                                           and (k != "airingSchedule" or not shows.get(i, {}).get("tid"))}
                                  for i, m in info.items()}
    except Exception as e:
        print(f"FAIL anilist: {e} (using its last saved answer)", file=sys.stderr)
        info = saved_media(state, shows)
    learn_anilist_names(shows, info)
    try:
        by_tid = {s["tid"]: i for i, s in shows.items() if s["tid"]}
        xml = syoboi(by_tid, now)
        learn_starts(shows, xml)
        tv = {(by_tid[tid], ep): t for (tid, ep), t in tv_aired(xml, {tid: shows[i]["first"] for tid, i in by_tid.items()}, now + 60 * 86400).items()}
        state["tv_times"] = {f"{i}:{ep}": t for (i, ep), t in tv.items()}  # saved for when Syoboi is down
        tv_ok = True
    except Exception as e:
        print(f"FAIL tv schedule: {e} (using the last saved times)", file=sys.stderr)
        tv, tv_ok = saved_tv(state, shows), False
    if not tv:  # keep the previous file rather than publish a half-empty one
        print("FAIL schedule: no TV times", file=sys.stderr)
        return
    videos = youtube_videos()
    thai = thai_times()
    links = state.setdefault("watch_links", {})  # Watch links found earlier: a channel's video drops out of its newest 50 within days
    kept = state.setdefault("special_rows", {})  # specials seen this week: {link: [AniList id, episode, published]}
    for a, n, link, p, ch in specials(videos, shows, now - 8 * 86400):
        kept[link] = [a, n, int(p)]
    pages = state.setdefault("gojo_pages", {})  # {AniList id: [animegojo ซับไทย series page, number shift]}, learned from alerts
    gojo = {}

    def on_gojo(i):  # (shift, {episode number: link} on its page): each page fetched at most once per run
        if i not in gojo:
            url, shift = (GOJO + pages[str(i)][0], pages[str(i)][1]) if str(i) in pages else (OTHER_PAGES[i], GOJO_SHIFT.get(i, 0))
            try:
                gojo[i] = (shift, site_episodes(url))
            except Exception as e:
                print(f"FAIL {site_name(url)} {url}: {e}", file=sys.stderr)
                gojo[i] = (shift, {})
        return gojo[i]
    back = {}  # {channel: its uploads far enough back}, read at most once a run

    def older(i, s, eps):
        """Links for the episodes before the newest one out that have none (a show added mid-season), looked for once a day."""
        newest = max((ep for ep, t in eps.items() if t <= now), default=0)
        # from the count's first episode: JoJo's EP 1 is another AniList entry (offset 1), so it's this one's episode 0
        missing = [ep for ep in range(1 - s["offset"], newest) if f"{i}:{ep}" not in links]
        tried = state.setdefault("older_tried", {})  # {AniList id: when last looked for}
        if not missing or now - tried.get(str(i), 0) < 86400:
            return
        tried[str(i)] = now
        channel = thai[i][0] if i in thai else None
        about = lambda ep: eps[newest] - (newest - ep + 1) * 7 * 86400  # a week an episode, and one to spare: never an older season's
        try:
            if channel in YT_CHANNELS.values():
                if channel not in back or back[channel][0] > about(missing[0]):
                    back[channel] = (about(missing[0]), youtube_back(channel, about(missing[0])))
                found = {ep: s["yt"] and youtube_episode(back[channel][1], s["yt"], {ep, ep + s["offset"], ep + max(s["first"][0], 1) - 1}, about(ep)) for ep in missing}
                found = {ep: in_brave(x) for ep, x in found.items() if x}
            elif str(i) in pages or i in OTHER_PAGES:
                shift, have = on_gojo(i)
                found = {ep: have[ep + s["offset"] + shift] for ep in missing if ep + s["offset"] + shift in have}
            else:
                found = {}
        except Exception as e:  # the message could hold the key: only its kind is shown
            print(f"FAIL older episodes of {s['name']}: {type(e).__name__}", file=sys.stderr)
            return
        links.update({f"{i}:{ep}": x for ep, x in found.items()})
        print(f"older episodes of {s['name']}: found {sorted(found)} of {missing}")
    for link in [k for k, (a, n, p) in kept.items() if p < now - 8 * 86400]:
        del kept[link]
    # the site's Watch button comes with the LINE card, never before it (Magic Repo Man 6, 8 Nov 2026: a premiere's link was
    # on the site at 01:00, its card at 01:55, when it played): episodes whose card is out, not still waiting for a "Watch now"
    carded = set(state.get("anime", [])) - set(state.get("watch_later", {}))
    finished = state.setdefault("finished_links", {})  # {AniList id: [when last looked for, {episode: link}]}; apart from watch_links, which keeps 600
    for k in [k for k in finished if int(k) not in shows]:
        del finished[k]
    looks = 5  # finished shows looked up per check, so adding many can't hold the alerts up
    out, ended, jp = [], [], {}
    for i, s in shows.items():
        m = info.get(i, {})
        if s["tid"]:
            eps = {ep: t for (j, ep), t in tv.items() if j == i and ep >= 1}
        else:
            eps = {n["episode"]: n["airingAt"] for n in (m.get("airingSchedule") or {}).get("nodes", [])}
        jp[i] = dict(eps)
        rows = []
        for ep, t in sorted(eps.items()):
            rec = state.get("first_source", {}).get(f"{i}:{ep}", {})  # the animegojo episode page, if that's where it was found first
            japan = t
            t = release_time(t, thai[i]) if i in thai else t
            if i in thai and thai[i][0] in YT_CHANNELS.values():  # the channel's own time, once it's known, over the usual slot
                t = rec["published"] // 60 * 60 if rec.get("published") and rec.get("first") in YT_CHANNELS.values() else youtube_time(videos, s, ep, t)
            t = came_out(t, rec, f"{i}:{ep}" in carded, now)
            if now - 8 * 86400 <= t <= now + 60 * 86400:
                yt = t <= now and s["yt"] and youtube_episode(videos, s["yt"], {ep, ep + s["offset"], ep + max(s["first"][0], 1) - 1}, t)
                watch = (in_brave(yt) if yt else None) or links.get(f"{i}:{ep}") or (rec["url"] if rec.get("first") in ("animegojo", "suba-anime", "sm-anime", *FEEDS) else None)
                if not watch and t <= now and (str(i) in pages or i in OTHER_PAGES) and not (i in thai and thai[i][0] in YT_CHANNELS.values()):
                    shift, have = on_gojo(i)  # aired, no button yet: the episode on its animegojo (or suba-anime) page, if it's up there
                    watch = have.get(ep + s["offset"] + shift)
                if watch:
                    links[f"{i}:{ep}"] = watch
                rows.append({"ep": ep + s["offset"], "at": t, **({"jp": japan} if japan != t else {}),  # jp: for the site's time editor
                             **({"watch": watch} if watch and f"{i}:{ep}" in carded else {})})  # the platform is the show's own
        for r in rows:  # a whole season out at once (Netflix) is one "EP 01-10" row on the site: its Watch opens the series
            if r.get("watch") and sum(x["at"] == r["at"] for x in rows) > 1:
                r["watch"] = series_page(r["watch"])
        rows += [{"ep": n, "at": p, **({"watch": in_brave(link)} if link in state.get("specials", []) else {})} for link, (a, n, p) in kept.items() if a == i]
        rows.sort(key=lambda r: r["at"])
        older(i, s, jp[i])
        total = episode_total(m, state)
        newest = max((int(k.split(":")[1]) for k in carded if k.startswith(f"{i}:")), default=0)
        # every episode out, by its number on the site: the panel's EP 1, EP 2... (like Watch, none before its card)
        old = {str(int(k.split(":")[1]) + s["offset"]): x for k, x in links.items() if k.startswith(f"{i}:") and (k in carded or int(k.split(":")[1]) < newest)}
        # ended, its last episode over a week ago (off Aired too): only the Shows tab still has it. Not while its last episode
        # isn't out with Thai subs yet; a show with no episode found at all (added once it was over) has nothing to wait for
        added = i in state.get("added_over", [])
        if m.get("status") == "FINISHED" and not rows and not s["offset"]:
            tried, have = finished.get(str(i), [0, {}])
            if looks and m.get("title") and now - tried > 3 * 86400 and len({**have, **old}) < (total or 1):
                looks -= 1
                try:
                    have = {**have, **{str(n): x for n, x in finished_episodes(m, total).items()}}
                    print(f"finished {s['name']}: {len(have)} of {total or '?'} episodes found")
                except Exception as e:
                    print(f"FAIL finished {s['name']}: {e}", file=sys.stderr)
                finished[str(i)] = [now, have]
            old = {**have, **old}
        waiting = not added and total and old and str(total + s["offset"]) not in old
        (ended if m.get("status") == "FINISHED" and not rows and not waiting else out).append({"id": i, "name": s["name"], "label": season_label(m), "cover": (m.get("coverImage") or {}).get("large"),
                    "total": total and total + s["offset"], **({"guess": guess} if not total and (guess := shown_total(total, i, s, max(jp[i], default=0), m, state)) else {}), "where": thai[i][0] if i in thai else None,
                    "episodes": rows, "old": dict(sorted(old.items(), key=lambda x: int(x[0]))), **({"from": s["offset"] + 1} if s["offset"] and "1" not in old else {}), **({"added": True} if added else {})})
    for k in list(links)[:-600]:
        del links[k]
    try:
        week = json.loads(get(BILIBILI_SCHEDULE))["data"]["items"]
        cards = [(c.get("title") or "", int(c["pub_time_ts"]) / 1000, c.get("index_show") or "") for d in week for c in (d.get("cards") or []) if c.get("pub_time_ts")]
    except Exception as e:
        print(f"FAIL bilibili schedule: {e}", file=sys.stderr)
        cards = []
    auto = HERE / "thai_times_auto.json"
    known = json.loads(auto.read_text(encoding="utf-8")) if auto.exists() else {}
    # only from real Syoboi times: ones worked back from schedule.json would "learn" the slots already in it
    learned = {str(k): v for k, v in learn_release_times(shows, jp, videos, cards).items()} if tv_ok else {}
    merged = {k: v for k, v in {**known, **learned}.items() if int(k) in shows}  # a slot stays known after its week scrolls off
    if merged != known:
        write(auto, json.dumps(merged, ensure_ascii=False, indent=1))
        print("learned Thai release times:", "; ".join(f"{shows[int(k)]['name']}: {' '.join(x for x in v if x)}" for k, v in merged.items() if known.get(k) != v))
    path = HERE / "thai_times.txt"
    text = path.read_text(encoding="utf-8") if tv_ok and path.exists() else ""
    by_hand = {i: s for i, s in shows.items() if re.search(rf"(?m)^\s*{i}\s*\|", text)}
    for i, slot in moved_slots(by_hand, thai, jp, videos, state.setdefault("slots_seen", {}), now).items():
        text = re.sub(rf"(?m)^\s*{i}\s*\|.*$", f"{i} | {thai[i][0]} | {slot}", text)
        write(path, text)
        print(f"{shows[i]['name']} moved on {thai[i][0]}: now {slot}")
    if tv_ok and path.exists() and now - state.get("posts_read", 0) >= 3600 - 60:  # about once an hour: each page is over 1 MB
        state["posts_read"] = now
        text = path.read_text(encoding="utf-8")
        for i, line in announced_slots(shows, thai_times(), jp, read_posts(now), state.setdefault("slots_announced", {}), now).items():
            text = re.sub(rf"(?m)^\s*{i}\s*\|.*\n?", "", text).rstrip("\n") + f"\n{i} | {line}\n"
            write(path, text)
            print(f"{shows[i]['name']}: announced on {line}")
    path = HERE / "schedule.json"
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    changed = (old.get("shows"), old.get("ended")) != (out, ended)
    if changed:
        write(path, json.dumps({"updated": now, "shows": out, "ended": ended}, ensure_ascii=False, indent=1))
    print(f"schedule: {sum(len(x['episodes']) for x in out)} episodes, {'updated' if changed else 'unchanged'}")


def base_title(t):
    """A show's name without season or cour markers, spacing or punctuation, so listings of the same show compare equal:
    "らんま1/2 (2024) 第3期" and "らんま1/2(2026)", "転生したら剣でした 第2期" and "転生したら剣でしたⅡ"."""
    t = unicodedata.normalize("NFKC", t).lower()
    t = re.sub(r"第\s*\d+\s*(期|クール|シリーズ)|\d+\s*クール|(season|シーズン)\s*\d+|\d+(st|nd|rd|th)\s*season|part\s*\d+|[(（]\d{4}[)）]|\b(ii|iii|iv)\b|[ⅡⅢⅣⅤ]", "", t)
    return re.sub(r"[\s\W_]+", "", t)


def same_show(a, b):
    """True when two titles name the same show: equal once season markers are set aside, or one is nearly all of the other.
    A franchise name alone ("ジョジョの奇妙な冒険") doesn't match a specific part of it."""
    x, y = sorted((base_title(a), base_title(b)), key=len)
    return bool(x) and x in y and len(x) >= 0.8 * len(y)


def tv_entry(native, start, days_after=21):
    """(TV-schedule id, first episode number) for a show airing between a week before `start` and `days_after` days after it,
    found by its Japanese title; (0, 0) if the TV schedule has no such broadcasts."""
    span = f"{datetime.fromtimestamp(start - 7 * 86400, JST):%Y%m%d_%H%M%S}-{datetime.fromtimestamp(start + days_after * 86400, JST):%Y%m%d_%H%M%S}"
    native = unicodedata.normalize("NFKC", native)  # full-width "２" in AniList vs "2" in the TV schedule
    short = re.split(r"[\s【（(\[]", native)[0]  # the search can miss "アオのハコ Season2" but finds "アオのハコ"
    for key in dict.fromkeys((native, native[:8], short)):  # a long title may need its start only
        found = json.loads(get("https://cal.syoboi.jp/json.php?Req=TitleSearch&Limit=10&Search=" + quote(key))).get("Titles") or {}
        for t in sorted(found.values(), key=lambda t: -int(t["TID"]))[:6]:  # newest entry first: the current season
            if not same_show(t["Title"], native):
                continue
            xml = get(f"https://cal.syoboi.jp/db.php?Command=ProgLookup&TID={t['TID']}&Range={span}")
            counts = [int(c) for c in re.findall(r"<Count>(\d+)</Count>", xml)]
            if counts:  # it really airs around this show's premiere
                return int(t["TID"]), min(counts)
    return 0, 0


def long_over(m):
    """True for an AniList show that finished over 30 days ago (or on no known date)."""
    d = m.get("endDate") or {}
    if m.get("status") != "FINISHED":
        return False
    return not (d.get("year") and d.get("month")) or datetime(d["year"], d["month"], d.get("day") or 28, tzinfo=THAI).timestamp() < time.time() - 30 * 86400


def thai_names(m):
    """The Thai names AniList has for a show, or for the season before it (MARRIAGETOXIN Season 2 has none of its own, and
    Muse titles it only "วิวาห์แต้มพิษ ซีซั่น 2"). A long name's first word only: the channels shorten and respell the rest."""
    before = [x for e in (m.get("relations") or {}).get("edges", []) if e["relationType"] in ("PREQUEL", "PARENT") for x in e["node"].get("synonyms") or []]
    names = {x.lower().replace("เเ", "แ") for x in (m.get("synonyms") or []) + before if re.search(r"[\u0E00-\u0E7F]", x)}
    return {w if len(w := x.split()[0]) >= 8 else x for x in names}


def show_names(m):
    """What the channels may call an AniList show, as keywords: its English and romaji names (before any subtitle, and without
    "Season 2", which they write in Thai) and its Thai ones."""
    season = r"[\s,]+(?:\d+(?:st|nd|rd|th)\s+season|season\s+\d+|part\s+\d+|cour\s+\d+)\b.*"
    words = {re.sub(season, "", t.split(":")[0].strip().lower()) for t in (m["title"].get("english"), m["title"].get("romaji")) if t}
    return {x for x in words if len(x) >= 5} | thai_names(m)


def learn_anilist_names(shows, info):
    """AniList gets names later, or has them only on the season before, so each check adds the ones a show still to end
    doesn't have (shows, anime.txt). A name another tracked show's keywords match is left out."""
    learned = {}
    for i, s in shows.items():
        m = info.get(i, {})
        if not s["yt"] or m.get("status") not in ("RELEASING", "NOT_YET_RELEASED") or not m.get("title"):
            continue
        new = [literal(x) for x in sorted(show_names(m)) if not any(o["yt"] and re.search(o["yt"], x) for o in shows.values())]
        if new:
            s["yt"] = learned[i] = "|".join([s["yt"], *new])
            print(f"learned names for {s['name']}: {', '.join(new)}")
    if learned:
        path = HERE / "anime.txt"
        lines = path.read_text(encoding="utf-8").splitlines()
        for n, line in enumerate(lines):
            r = [x.strip() for x in line.split("|", 5)]
            if not line.startswith("#") and len(r) == 6 and r[1].isdigit() and int(r[1]) in learned:
                lines[n] = " | ".join(r[:5] + [learned[int(r[1])]])
        write(path, "\n".join(lines) + "\n")
    return learned


def complete_anime():
    """Fill in short anime.txt lines ("name | AniList id", as the LINE command adds them, maybe with a Thai name sent by
    the LINE "thai" command in the last field) with the Japanese TV schedule details and YouTube title keywords,
    so they get TV times and Thai-sub links like the hand-made entries. A Thai name already there is kept.
    A show that ended over a month ago gets neither: a rerun, or its next season's uploads, must not alert as this one."""
    path = HERE / "anime.txt"
    lines = path.read_text(encoding="utf-8").splitlines()
    done = []
    for n, line in enumerate(lines):
        r = [x.strip() for x in line.split("|", 5)]
        pending = len(r) == 2 or (len(r) == 6 and not r[2] and not r[3])  # "name | id" or "name | id |  |  |  | Thai name"
        if line.startswith("#") or not pending or not r[1].isdigit():
            continue
        name, aid = r[0], int(r[1])
        m = anilist("query($i:Int){Media(id:$i){format status endDate{year month day} title{romaji english native} synonyms "
                    "relations{edges{relationType node{synonyms}}} airingSchedule(perPage:1){nodes{airingAt}}}}", {"i": aid})["Media"]
        if long_over(m):
            lines[n] = f"{name} | {aid} | 0 | 0 | 0 | {r[5] if len(r) == 6 else ''}".rstrip()
            done.append(f"{name}: finished")
            continue
        start = ((m.get("airingSchedule") or {}).get("nodes") or [{}])[0].get("airingAt")
        tid, first = 0, 0
        if m["format"] in ("TV", "TV_SHORT", "ONA") and m["title"].get("native"):  # online releases can air on TV too
            # no air date on AniList yet: look for broadcasts over the next two months instead
            tid, first = tv_entry(m["title"]["native"], start) if start else tv_entry(m["title"]["native"], int(time.time()), 60)
        if not start and not tid:
            continue  # nothing to go on yet: stays short and is tried again on a later check
        keywords = "|".join([literal(x) for x in sorted(show_names(m)) or [name.lower()]] + ([r[5]] if len(r) == 6 and r[5] else []))
        lines[n] = f"{name} | {aid} | {tid} | {first} | 0 | {keywords}"
        done.append(f"{name}: TV schedule {tid or 'none, AniList times'}, first episode {first or '-'}")
    if done:
        write(path, "\n".join(lines) + "\n")
        print("completed anime:", "; ".join(done))


def anime(state, meanwhile=lambda: None):
    """Notify when a show in anime.txt airs a new episode: the Japanese TV schedule (Syoboi Calendar, earliest channel)
    for TV shows, AniList's airing schedule for online-only ones. anime.txt: name | AniList id | TV-schedule id (0 = none)
    | first episode number in the TV schedule | episodes before this AniList entry (added to the count).
    The Muse/Ani-One cards go first; then `meanwhile` (the manga checks) runs, and only then the other sites, which wait
    for the Thai VPN feed. Returns (youtube_check, what's still to come from the channels) for wait_for_youtube."""
    shows = anime_list()
    now = int(time.time())
    query = ("query($ids:[Int],$web:[Int],$a:Int,$b:Int){info:Page(perPage:50){media(id_in:$ids){id idMal episodes season seasonYear format coverImage{large}}}"
             " web:Page(perPage:50){airingSchedules(mediaId_in:$web,airingAt_greater:$a,airingAt_lesser:$b){episode airingAt media{id}}}}")
    web_only = [i for i, s in shows.items() if not s["tid"]]
    try:
        data = anilist(query, {"ids": list(shows)[:50], "web": web_only or [0], "a": now - 8 * 86400, "b": now + 8 * 86400})
        data["info"]["media"] += by_50("query($ids:[Int]){Page(perPage:50){media(id_in:$ids){id idMal episodes season seasonYear format coverImage{large}}}}", list(shows)[50:])
    except Exception as e:  # AniList down: its last answer, so the TV shows (Syoboi) and YouTube links still alert
        print(f"FAIL anilist: {e} (using its last saved answer)", file=sys.stderr)
        saved = saved_media(state, shows)
        data = {"info": {"media": list(saved.values())}, "web": {"airingSchedules": [
            {"episode": n["episode"], "airingAt": n["airingAt"], "media": {"id": i}} for i in web_only if i in saved
            for n in (saved[i].get("airingSchedule") or {}).get("nodes", []) if n["airingAt"] > now - 8 * 86400]}}
    info = {m["id"]: m for m in data["info"]["media"]}
    ahead = now + 8 * 86400  # a Thai release can come before Japanese TV (Chitose: a week), so look past now
    aired = {(a["media"]["id"], a["episode"]): a["airingAt"] for a in data["web"]["airingSchedules"] if a["airingAt"] <= ahead}
    by_tid = {s["tid"]: i for i, s in shows.items() if s["tid"]}
    if by_tid:
        try:
            xml = syoboi(by_tid, now)  # tv_aired keeps what aired up to `ahead`
            learn_starts(shows, xml)
            first = {tid: shows[i]["first"] for tid, i in by_tid.items()}
            aired.update({(by_tid[tid], ep): t for (tid, ep), t in tv_aired(xml, first, ahead).items()})
        except Exception as e:  # Syoboi down: the times the last good check saved
            print(f"FAIL tv schedule: {e} (using the last saved times)", file=sys.stderr)
            aired.update({k: t for k, t in saved_tv(state, shows).items() if t <= ahead})
    seed = "anime" not in state  # first run: record the past week's episodes silently
    seen = state.setdefault("anime", [])
    thai = thai_times()  # shows released later with Thai subs: alert at that time instead of the Japanese broadcast
    gojo_only = lambda i: not (i in thai and thai[i][0] in YT_CHANNELS.values())  # not on Muse/Ani-One: wait for animegojo, no scheduled card
    aired = {k: (release_time(t, thai[k[0]]) if k[0] in thai else t) for k, t in aired.items()}
    aired = {k: t for k, t in aired.items() if t >= now - 8 * 86400}  # the past week only (older episodes were alerted then)
    due = dict(aired)  # every episode due from a week ago to a week ahead: a number outside it is not trusted
    pending = state.setdefault("watch_later", {})  # episodes alerted before their Thai-sub video showed up: {key: release}
    log = state.setdefault("first_source", {})  # per episode: where it was first seen with Thai subs, link, times, alerted
    # YouTube's list of a channel's newest uploads doesn't always include the newest video (it depends on which server answers),
    # so a video found once, by an earlier check or the schedule, counts: {key: YouTube link or None}
    found_before = lambda key: ("https://www.youtube.com/watch?v=" + l[len(BRAVE):]) if (l := state.get("watch_links", {}).get(key, "")).startswith(BRAVE) else None

    def youtube_check(videos):
        """The cards that come from Muse and Ani-One, each sent once it's due: new episodes, "Watch now" and specials.
        Returns (the episodes due by now that had no card yet, {what: (when, channel)} for what is still to come from
        the channels): an episode due whose video isn't up yet (when it was due), a premiere (when it's scheduled to
        play: its card waits until then) and an episode due later (when it's due). Run by the check, then again by
        wait_for_youtube with newer readings of the channels."""
        now = int(time.time())
        learn_thai_titles(shows, videos, due, thai)  # (new Thai names go into anime.txt and shows, before anything matches)
        later = {}
        times = {(i, ep): t if gojo_only(i) else youtube_time(videos, shows[i], ep, t) for (i, ep), t in due.items()}  # early, late or on its slot
        aired = {k: t for k, t in times.items() if t <= now}
        new = sorted((t, i, ep) for (i, ep), t in aired.items() if f"{i}:{ep}" not in seen)
        for t, i, ep in new:
            if not seed:
                s, m = shows[i], info.get(i, {})
                if gojo_only(i):
                    continue  # wait for animegojo (handled below): no card at the scheduled time, no video link exists
                total = episode_total(m, state)
                label = f" ({season_label(m)})" if season_label(m) else ""  # e.g. "Fall 2026, TV"
                # if an official channel already has this episode up with Thai subs, the card opens that video; otherwise no link
                yt = s["yt"] and (youtube_episode(videos, s["yt"], {ep, ep + s["offset"], ep + max(s["first"][0], 1) - 1}, t) or found_before(f"{i}:{ep}"))
                if not yt and i in thai and thai[i][0] in YT_CHANNELS.values() and now - t < 60 * 60:
                    later[f"{i}:{ep}"] = (t, thai[i][0])
                    continue  # its channel may post a little late: wait up to an hour so the alert is one card with the link
                v = next((v for v in videos if v[1] == yt), None)
                if v and v[2] > now:
                    later[f"{i}:{ep}"] = (v[2], v[3])
                    continue  # a premiere that hasn't started (Ani-One, 3 Nov 2026: 22:40, not 22:30): the card comes when it's scheduled to play
                # the time it came out: the video's start when that's later than the slot (a later premiere or upload)
                line = episode_line(ep + s["offset"], total and total + s["offset"], max(t, v[2]) if v else t, thai[i][0] if i in thai else None)
                if not notify(f"New episode: {s['name']}{label}", line, line + (f"\n{yt}" if yt else ""), (m.get("coverImage") or {}).get("large"), yt and in_brave(yt)):
                    continue  # LINE didn't take it: left unrecorded, so the next check sends it
                if not yt and s["yt"]:  # the video may still come later: send a "Watch now" card then
                    pending[f"{i}:{ep}"] = t
                log[f"{i}:{ep}"] = {"title": s["name"], "episode": ep + s["offset"], "version": "ซับไทย", "first": v[3] if v else (thai[i][0] if i in thai else "Japanese TV"),
                                    "url": yt or None, "detected": now, "published": v and int(v[2]), "scheduled": int(t), "notified": True,
                                    **({} if v else {"order": "uncertain"})}  # no video: the platform's time is a schedule, not a verified release
            seen.append(f"{i}:{ep}")
        for (i, ep), t in times.items():  # due later: at its time, or its premiere's if the channel has one set for later
            if t > now and not seed and not gojo_only(i) and f"{i}:{ep}" not in seen:
                s = shows[i]
                yt = s["yt"] and youtube_episode(videos, s["yt"], {ep, ep + s["offset"], ep + max(s["first"][0], 1) - 1}, t)
                later[f"{i}:{ep}"] = (max([t] + [v[2] for v in videos if yt and v[1] == yt]), thai[i][0])
        for key, t in list(pending.items()):
            i, ep = map(int, key.split(":"))
            s = shows.get(i)
            yt = s and (videos and youtube_episode(videos, s["yt"], {ep, ep + s["offset"], ep + max(s["first"][0], 1) - 1}, t) or found_before(key))
            premiere = next(((p, ch) for _, link, p, ch in videos if yt and link == yt and p > now), None)
            if premiere:
                later[key] = premiere
                continue  # a premiere that hasn't started: "Watch now" once it plays
            out = False
            if yt:
                where = next((ch for title, link, p, ch in videos if link == yt), "YouTube")
                line = f"Episode {ep + s['offset']:02d} with Thai subs is up on {where}"
                m = info.get(i, {})
                out = notify(f"Watch now: {s['name']}", line, f"{line}\n{yt}", (m.get("coverImage") or {}).get("large"), in_brave(yt))
            if out or not s or now - t > 2 * 86400:  # sent (if LINE didn't take it, the next check tries), show removed, or no video within 2 days
                del pending[key]
        sent = state.setdefault("specials", [])  # links of specials already alerted
        for i, n, link, published, ch in specials(videos, shows, now - 2 * 86400):
            if link in sent:
                continue
            if published > now:  # a premiere: alert once it plays
                later[link] = (published, ch)
                continue
            m = info.get(i, {})
            line = f"Special episode {n}\n{ch} · {datetime.fromtimestamp(published, THAI):%d %b %Y %H:%M}"
            if notify(f"New special: {shows[i]['name']}", line, f"{line}\n{link}", (m.get("coverImage") or {}).get("large"), in_brave(link)):
                sent.append(link)
        del sent[:-50]
        return new, later

    new, later = youtube_check(youtube_videos() if not seed else [])  # the run's one reading, shared with the schedule
    if not seed:  # the other sites' home pages, read in the background meanwhile: a slow one (20 seconds, 2 Jan 2027) holds up less
        prefetch([GOJO + "/"] + [SM + "/"] * any(gojo_only(i) and f"{i}:{e}" not in seen and now >= t - 86400 for (i, e), t in due.items()))
    meanwhile()  # before the other sites: they wait for the Thai VPN feed
    try:
        found = gojo_latest(get(GOJO + "/"), shows) if not seed else []
    except Exception as e:
        print(f"FAIL animegojo: {e}", file=sys.stderr)
        found = []
    # the home page only lists animegojo's newest uploads and moves fast, so also check each show's own ซับไทย page
    # (learned from alerts) from a day before an episode is due
    for k, (path, shift) in (state.get("gojo_pages", {}) if not seed else {}).items():
        i = int(k)
        if i not in shows or not gojo_only(i):
            continue
        waiting = [e for (j, e), t in due.items() if j == i and f"{i}:{e}" not in seen and now >= t - 86400]
        if not waiting:
            continue
        try:
            have = gojo_sub_episodes(get(GOJO + path))
        except Exception as e:
            print(f"FAIL animegojo {path}: {e}", file=sys.stderr)
            continue
        found += [(i, n, f"{GOJO}{path}#ep-{n}") for n in (e + shows[i]["offset"] + shift for e in waiting) if n in have]
    # a show with no known page: search animegojo for it. Pages there at the first look are older seasons (Edgerunners
    # Season 1 already lists 1-10); a page counts once it is new or gains an episode that is due, from a day before then
    search = state.setdefault("gojo_search", {})  # {AniList id: {page: its episodes at the first look}}
    for i, s in shows.items():
        if seed or not gojo_only(i) or not s["yt"] or str(i) in state.get("gojo_pages", {}):
            search.pop(str(i), None)
            continue
        due_eps = [(e, t) for (j, e), t in due.items() if j == i and f"{i}:{e}" not in seen]
        if not due_eps or (str(i) in search and not any(now >= t - 86400 for e, t in due_eps)):
            continue
        words = [k.replace("\\", "") for k in s["yt"].split("|")]
        term = next((k for k in words if k.isascii() and len(k) >= 4), words[0])
        try:
            current = {}
            for path in list(dict.fromkeys(re.findall(r'href="(/list/\d+/)"', get(f"{GOJO}/search?name={quote(term)}"))))[:8]:
                page = get(GOJO + path)
                title = re.search(r"<title>([^<]*)", page)
                if title and re.search(s["yt"], html.unescape(title[1]).lower()):
                    current[path] = sorted(gojo_sub_episodes(page))
        except Exception as e:
            print(f"FAIL animegojo search {term}: {e}", file=sys.stderr)
            continue
        first_look = search.setdefault(str(i), current)
        for path, eps in current.items():
            added = set(eps) - set(first_look.get(path, []))
            shift = next((sh for sh in dict.fromkeys((0, GOJO_SHIFT.get(i, 0))) if any(e + s["offset"] + sh in added for e, t in due_eps)), None)
            if shift is not None:
                state.setdefault("gojo_pages", {})[str(i)] = [path, shift]
                found += [(i, e + s["offset"] + shift, f"{GOJO}{path}#ep-{e + s['offset'] + shift}") for e, t in due_eps if e + s["offset"] + shift in added]
                break
    # every site that has an episode competes, and the fastest one gets the episode's one card: animeruka
    # by its feed's upload times; animegojo and suba-anime show none, so an episode first seen on them in this check is
    # taken as uploaded halfway between the last check and this one
    last = state.get("anime_checked")
    mid = (last + now) // 2 if last and 0 < now - last <= 2 * 3600 else now
    state["anime_checked"] = now
    hits = [(mid, "animegojo", i, n, link) for i, n, link in found]
    for site, url in (FEEDS.items() if not seed else []):
        try:
            hits += [(ts, site, i, n, link) for i, n, link, ts in feed_episodes(read_feed(url), shows)]
        except Exception as e:
            print(f"FAIL {site}: {e}", file=sys.stderr)
    due_eps_of = lambda i: [(e, t) for (j, e), t in due.items() if j == i and f"{i}:{e}" not in seen and now >= t - 86400]
    to_ep = lambda i, n: next((e for e in (n - shows[i]["offset"], n - shows[i]["offset"] - GOJO_SHIFT.get(i, 0)) if (i, e) in due), None)
    # suba-anime is for Yozakura only, and races the other sites for every episode
    for i, url in (OTHER_PAGES.items() if not seed else []):
        if i not in shows or not gojo_only(i):
            continue
        waiting = [e for (j, e), t in due.items() if j == i and f"{i}:{e}" not in seen and now >= t - 86400]
        if not waiting:
            continue
        try:
            have = site_episodes(url)
        except Exception as e:
            print(f"FAIL {site_name(url)} {url}: {e}", file=sys.stderr)
            continue
        # its numbers carry on through the season (Cour 2's episode 1 is its 13): only the shifted number is this cour's
        hits += [(mid, "suba-anime", i, n, have[n]) for e in waiting for n in [e + shows[i]["offset"] + GOJO_SHIFT.get(i, 0)] if n in have]
    # sm-anime: its home page (one request) says which shows have a newer episode; those shows' series pages give the links
    sm_pages = {}
    waiting_any = {i for (i, e), t in due.items() if gojo_only(i) and f"{i}:{e}" not in seen and now >= t - 86400}
    if waiting_any and not seed:
        try:
            for i, (url, newest) in sm_latest(get(SM + "/"), shows).items():
                if i not in waiting_any:
                    continue
                sm_pages[i] = url
                wanted = [n for e, t in due_eps_of(i) for n in [e + shows[i]["offset"]] if n <= newest]
                have = site_episodes(url) if wanted else {}
                # its numbers must be this season's: a page counting on through every season (Ranma 1-32) would give
                # an old episode, so its newest has to be an episode of this season due now (or within the week)
                if have and (i, max(have) - shows[i]["offset"]) in due:
                    hits += [(mid, "sm-anime", i, n, have[n]) for n in wanted if n in have]
        except Exception as e:
            print(f"FAIL sm-anime: {e}", file=sys.stderr)
    pages_read = {}
    for t, site, i, n, link in sorted(hits, key=lambda h: h[0]):  # fastest first
        s, m = shows[i], info.get(i, {})
        ep = to_ep(i, n)
        if ep is None or f"{i}:{ep}" in seen or not gojo_only(i) or not due[(i, ep)] - 8 * 86400 <= t <= now:
            continue  # shows on Muse/Ani-One are alerted from there only; an old post is an earlier season's
        # every episode of the show on this site, by this cour's numbering
        if site in FEEDS:
            on_site = {to_ep(j, k): (l, ts) for ts, w, j, k, l in sorted(hits, key=lambda h: h[0], reverse=True) if w == site and j == i}
        else:  # animegojo, suba-anime or sm-anime: read the series page (checks animegojo's is ซับไทย)
            page_url = OTHER_PAGES[i] if site == "suba-anime" else sm_pages[i] if site == "sm-anime" else link.split("#")[0]
            try:
                if page_url not in pages_read:
                    pages_read[page_url] = site_episodes(page_url)
            except Exception as e:
                print(f"FAIL {site} {link}: {e}", file=sys.stderr)
                continue
            shift = n - s["offset"] - ep
            on_site = {k - s["offset"] - shift: (l, None) for k, l in pages_read[page_url].items()}
            if site == "animegojo":
                state.setdefault("gojo_pages", {})[str(i)] = [page_url[len(GOJO):], shift]  # for the website's Watch buttons
        # every not-yet-alerted episode due at the same time as this one: a whole season released at once gets one card
        batch = [e for (j, e), d in sorted(due.items()) if j == i and d == due[(i, ep)] and f"{i}:{e}" not in seen and e in on_site]
        if not batch:
            continue
        total = episode_total(m, state)
        tot = f"{total + s['offset']:02d}" if total else "?"
        a, b = batch[0] + s["offset"], batch[-1] + s["offset"]
        link = on_site[batch[0]][0] if len(batch) == 1 else series_page(on_site[batch[0]][0])  # several at once: the series
        # when it aired on its platform (Japanese TV if none is set), not when the site posted it
        when = f"{'' if i in thai else 'Aired '}{datetime.fromtimestamp(due[(i, batch[0])], THAI):%d %b %Y %H:%M}"
        line = f"Episode {a:02d}{f'-{b:02d}' if b != a else ''}/{tot} · {site}\n{f'{thai[i][0]} · ' if i in thai else ''}{when}"
        label = f" ({season_label(m)})" if season_label(m) else ""
        if not notify(f"New episode: {s['name']}{label}", line, f"{line}\n{link}", (m.get("coverImage") or {}).get("large"), link):
            continue  # LINE didn't take it: left unrecorded, so the next check sends it
        for e in batch:
            seen.append(f"{i}:{e}")
            pending.pop(f"{i}:{e}", None)
            log[f"{i}:{e}"] = {"title": s["name"], "episode": e + s["offset"], "version": "ซับไทย", "first": site, "url": on_site[e][0],
                               "detected": now, "published": on_site[e][1], "notified": True,
                               **({} if on_site[e][1] else {"order": "estimated"})}  # no upload time: the site's place in the race is estimated
    for key in list(log)[:-300]:
        del log[key]
    # what otherwise only grows: the episodes alerted (the checks look a week back and a week ahead, and the newest 500
    # are far more than that), and what was learned for a show since taken out of anime.txt (not while the list or
    # AniList's answer is empty, which is a mistake or a failure, not the wish to drop every show)
    del seen[:-500]
    for kind, kept in (("gojo_pages", {str(i) for i in shows}), ("gojo_search", {str(i) for i in shows}),
                       ("mal_totals", {str(m.get("idMal")) for m in info.values()})):
        for k in [k for k in state.get(kind, {}) if shows and info and k not in kept]:
            del state[kind][k]
    print(f"anime: {len(shows)} watched, {len(new)} {'seeded' if seed else 'new'}, {len(pending)} waiting for a Thai-sub video")
    return (youtube_check if not seed else None), later


def wait_for_youtube(check, later, saved=lambda: None):
    """Keep the run going for what Muse and Ani-One are about to post, rather than leaving it to the next check up to 5
    minutes later: an episode due whose video isn't up yet (on 29 Oct 2026 Ani-One's 19:30 video only showed in YouTube's
    list at 19:50), a premiere (its card at the time it's scheduled to play) and an episode due before the next check
    starts. The channels concerned are read again, every 5 seconds in the first minute after something was due and every
    15 after that, and check (anime's youtube_check) sends each card as soon as it's due. Something due before the next
    check is looked for until a minute past its time; the rest until 4.5 minutes into the job, when the next check takes
    over. Never on the Mac, nor without YOUTUBE_KEY (the public feeds GitHub gets can be hours old). saved() is called
    after each look, to save the state with the cards it sent."""
    if not check or not os.environ.get("LINE_TOKEN") or not os.environ.get("YOUTUBE_KEY"):
        return
    videos, read, began, waited = youtube_videos(), 0, time.time(), set()
    until = lambda when: max(JOB_START + CHECK_EVERY - 30, when + 60)
    while True:
        now = time.time()
        look = {k: (w, ch) for k, (w, ch) in later.items() if w <= JOB_START + CHECK_EVERY and now < until(w)}
        if not look:
            break
        recent = any(now - 60 <= w <= now for w, _ in look.values())
        at = max(min(w for w, _ in look.values()), read + (5 if recent else 15))
        if at >= max(until(w) for w, _ in look.values()):
            break
        waited |= set(look)
        time.sleep(max(0, at - now) + 0.2)
        channels = {ch for w, ch in look.values() if w <= time.time()}
        fresh = read_youtube(channels)
        read = time.time()
        videos = [v for v in videos if v[3] not in channels] + fresh
        later = check(videos)[1]
        saved()
    if waited:
        done = Future()
        done.set_result(videos)
        VIDEOS[:] = [done]  # the schedule (Watch links on the website) gets the newest reading too
        left = sorted(k for k in waited if k in later)
        print(f"youtube: waited {time.time() - began:.0f}s for {', '.join(sorted(waited))}"
              + (f"; still to come: {', '.join(left)}" if left else ""))


def wait_for_webtoon(state, urls):
    """What wait_for_youtube does for anime, for WEBTOON: a series puts its week's episode out at a set time (most at 22:00,
    Ivy at 21:45), and it shows in the feed up to a few minutes later (22:00:50 to 22:02 on 19 Nov 2026: the 22:00 check had
    read the feeds at 22:00:20, so the cards waited for the 22:05 one). A series due between the last check's start and the
    next one's whose episode isn't in its feed yet is read again, every 5 seconds in the first minute after it's due and
    every 15 after that, and manga() sends its card as soon as it's there; the next check takes over 4.5 minutes into the
    job. A manga-site series also on WEBTOON is read the same way, for its WEBTOON app card. Never on the Mac."""
    if not os.environ.get("LINE_TOKEN"):
        return
    look = {}  # {url in urls.txt: (its WEBTOON feed, when its episode is due, when its newest one came out)}
    for url in urls:
        feed = url if "webtoons.com" in url else WEBTOON_TWINS.get(url)
        if not feed or re.search(r"title_no=(\d+)", feed)[1] in WEBTOON_WEEKLY:  # (those two's feeds stopped years ago)
            continue
        try:
            rss = get(webtoon_rss(feed))
        except Exception:
            continue
        due = webtoon_due(rss, JOB_START)
        if due:
            look[url] = (webtoon_rss(feed), due, webtoon_out(rss))
    until, read, began = JOB_START + CHECK_EVERY - 30, 0, time.time()
    waited = [series_slug(u) for u in look]
    while look:
        now = time.time()
        recent = any(now - 60 <= w <= now for _, w, _ in look.values())
        at = max(min(w for _, w, _ in look.values()), read + (5 if recent else 15))
        if at >= until:
            break
        time.sleep(max(0, at - now) + 0.2)
        read = time.time()
        for url, (feed, due, last) in list(look.items()):
            if due > read:
                continue
            try:
                rss = fetch(feed)
            except Exception:
                continue
            if webtoon_out(rss) > last:  # it's out: manga() reads this feed, sends the card and records it
                done = Future()
                done.set_result(rss)
                EARLY[feed] = done
                manga(state, [url])
                save(state)
                del look[url]
    if waited:
        print(f"webtoon: waited {time.time() - began:.0f}s for {', '.join(waited)}"
              + (f"; still to come: {', '.join(series_slug(u) for u in look)}" if look else ""))


def setup_richmenu():
    """Install the Alert Watch menu at the bottom of the LINE chat: two buttons, the anime website and F1 Live.
    Run once (workflow input richmenu); replaces any earlier menu this created."""
    auth = {"Authorization": f"Bearer {os.environ['LINE_TOKEN']}"}

    def call(method, url, body=None, ctype="application/json"):
        req = urllib.request.Request(url, data=body, method=method, headers={**auth, **({"Content-Type": ctype} if body else {})})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=30).read() or b"{}")
        except urllib.error.HTTPError as e:
            print(f"FAIL line {method} {url}: {e} {e.read()[:300]}", file=sys.stderr)
            raise

    site = "https://isaraapae.github.io/alert-watch/anime/"
    menu = {"size": {"width": 2500, "height": 843}, "selected": True, "name": "Alert Watch", "chatBarText": "Menu",
            "areas": [{"bounds": {"x": 1250 * n, "y": 0, "width": 1250, "height": 843}, "action": {"type": "uri", "label": label, "uri": uri}}
                      for n, (label, uri) in enumerate([("Anime", site), ("F1 Live", F1_PAGE)])]}
    old = [m["richMenuId"] for m in call("GET", "https://api.line.me/v2/bot/richmenu/list")["richmenus"] if m["name"] == "Alert Watch"]
    rid = call("POST", "https://api.line.me/v2/bot/richmenu", json.dumps(menu).encode())["richMenuId"]
    call("POST", f"https://api-data.line.me/v2/bot/richmenu/{rid}/content", (HERE / "richmenu.png").read_bytes(), "image/png")
    call("POST", f"https://api.line.me/v2/bot/user/all/richmenu/{rid}")
    for o in old:
        call("DELETE", f"https://api.line.me/v2/bot/richmenu/{o}")
    print(f"rich menu set: {rid} (replaced {len(old)})")


def series_slug(url):
    """A series' name from its address: the last part of the path; None for an address without one (a site's home page)."""
    return ([p for p in urlparse(unquote(url)).path.split("/") if p and p != "list"] or [None])[-1]


def tracked():
    """The series pages in urls.txt. A line that isn't one (a site's home page: with no path, every link on the site would
    count as a chapter) is skipped and named in the log, so one wrong line never stops the other series' alerts."""
    urls = (HERE / "urls.txt").read_text(encoding="utf-8").split()
    for url in urls:
        if not series_slug(url):
            print(f"SKIP {url}: not a series' page (urls.txt)", file=sys.stderr)
    return [url for url in urls if series_slug(url)]


# manga-lc series whose page is gone (404 since 29 Dec 2026) and that comicgo.to doesn't have yet: read here meanwhile, for the
# chapters past the last one recorded. urls.txt keeps the manga-lc address, so find_moved() goes on looking for them on
# comicgo.to every 6 hours, and once it finds one, that page takes over by itself.
STAND_INS = {"https://manga-lc.net/manga/reincarnated-as-a-new-employee/": "https://speed-manga.net/manga/reincarnated-as-a-new-employee/",
             "https://manga-lc.net/manga/from-the-grave-and-back/": "https://www.slowmanga.net/manga/from-the-grave-and-back/",
             **{u: t for u, t in WEBTOON_TWINS.items() if "/life-changer-voice-phishing-" in u or "/genius-grandson-of-the-loan-shark-king-" in u}}


def page_of(state, url):
    """Where a series in urls.txt is read: the comicgo.to page it moved to, else its stand-in, else its own address."""
    return state.get("moved", {}).get(url) or STAND_INS.get(url, url)


def find_moved(state, urls):
    """manga-lc.net is moving, series by series, to comicgo.to (since Dec 2026). It sends visitors in Thailand on to the new page but
    shows GitHub's servers the old one, which gets no new chapters, so every 6 hours each series still there (or listed from
    speed-manga.net, down since 2 Jan 2027) is looked for on
    comicgo.to: by its names in the site's catalogue for programs, else at the same address name. It's read there from then
    on (state["moved"]: {address in urls.txt: comicgo.to page}), if its chapters go on from the ones recorded. The WEBTOON series
    are looked for by name too, for find_others() (state["named"]: the same kind of list): comicgo.to renames series."""
    moved = state.setdefault("moved", {})
    for url in [u for u in moved if u not in urls]:
        del moved[url]
    left = [u for u in urls if u not in moved]
    if not left or ("named" in state and time.time() - state.get("moved_checked", 0) < 6 * 3600):
        return
    plain = lambda n: re.sub(r"[^a-z0-9\u0e00-\u0e7f]", "", n.lower())
    pages = {}  # {name: its pages}
    for entry in re.split(r"\n(?=## )", fetch("https://comicgo.to/llms-full.txt")):
        page, others = re.search(r"- URL: (https://comicgo\.to/comic/(\S+))", entry), re.search(r"ชื่ออื่น: (.*)", entry)
        for n in [entry.split("\n")[0], page[2], *(others[1].split(" / ") if others else [])] if page else []:
            pages.setdefault(plain(n), set()).add(page[1])
    state["moved_checked"] = time.time()
    named = state.setdefault("named", {})
    path = HERE / "library.json"
    titles = {m["url"]: m["title"] for m in json.loads(path.read_text(encoding="utf-8"))["manga"]} if path.exists() else {}
    for url in left:
        latin, thai = re.match(r"([\x00-\x7f]*?)-?([^\x00-\x7f].*)?$", series_slug(url)).groups()
        found = set().union(*(pages.get(plain(n), ()) for n in (latin, thai, titles.get(url)) if n and len(plain(n)) > 3))
        if "webtoons.com/" in url:
            if len(found) == 1 and named.get(url) not in found:
                named[url], = found
                state.get("others", {}).pop(url, None)  # looked at in the next checks, not in a day
            continue
        if not found and latin:
            found = {"https://comicgo.to/comic/" + latin}
        try:
            page, = found  # two series with that name: neither
            newest = max(map(chapter_number, chapters(page, get(page))))
        except Exception:  # not there (yet)
            continue
        if -2 <= newest - max(map(chapter_number, state.get(url, [])), default=newest) <= 50:
            moved[url] = page
            print(f"{series_slug(url)}: moved to {page}")


OTHER_SITES = ("https://speed-manga.net/manga/%s/", "https://www.slowmanga.net/manga/%s/", "https://comicgo.to/comic/%s")


def newest_known(state, url):
    """The newest chapter of a series you've had a card for, from any site or the WEBTOON app; None before its first check."""
    if not state.get(url):
        return None
    label = re.search(r"[\d.]+$", state.get("chapter_labels", {}).get(url, "")) if "webtoons.com" in url else None  # (WEBTOON's own ids count notices too)
    return max(float(label[0]) if label else max(map(chapter_number, state[url])),
               state.get("webtoon_app", {}).get(WEBTOON_TWINS.get(url), 0), state.get("ahead", {}).get(url, [0])[0])


def find_others(state, urls, some=2):
    """The same series on the other manga sites, by its address names there: state["others"] {url: [when looked for, [pages]]}.
    Each once a day, `some` per check, so it never holds the alerts up. A page whose chapters don't fit the ones recorded (over
    10 ahead or 50 behind) is another series, or counts differently: left out."""
    others = state.setdefault("others", {})
    for url in [u for u in others if u not in urls]:
        del others[url]
    for url in sorted((u for u in urls if newest_known(state, u) and time.time() - others.get(u, [0])[0] > 86400), key=lambda u: others.get(u, [0])[0])[:some]:
        known, top = others.get(url, [0, []])[1], newest_known(state, url)
        names = {re.match(r"[\x00-\x7f]*", series_slug(p))[0].strip("-") for p in (url, page_of(state, url), WEBTOON_TWINS.get(url)) if p}
        look = [site % n for n in sorted(names) if n for site in OTHER_SITES]
        pages, look = [], list(dict.fromkeys(look + [p for p in [state.get("named", {}).get(url)] if p]))
        prefetch(look)
        for page in look:
            try:
                if -50 <= max(map(chapter_number, chapters(page, get(page)))) - top <= 10:
                    pages.append(page)
            except Exception:  # not there; one found before stays (its site may only be down)
                pages += [page] if page in known else []
        others[url] = [time.time(), pages]
        if set(pages) != set(known):
            print(f"{series_slug(url)}: also on {', '.join(pages) or 'no other site'}")


def read_ahead(state, urls):
    """Whichever site is ahead: a chapter past the newest one you've had, on any other site a series is on, gets its card from
    there. state["ahead"] {url: [that chapter, its page]}; manga() then doesn't send it again when the usual site has it.
    Every 15 minutes, to go easy on those sites."""
    ahead = state.setdefault("ahead", {})
    for url in [u for u in ahead if u not in urls]:
        del ahead[url]
    if time.time() - state.get("others_read", 0) < 14 * 60:
        return
    state["others_read"] = time.time()
    where = {u: [p for p in state.get("others", {}).get(u, [0, []])[1] if p != page_of(state, u)] for u in urls}
    prefetch([p for pages in where.values() for p in pages])
    try:
        covers = {m["url"]: m for m in json.loads((HERE / "library.json").read_text(encoding="utf-8"))["manga"]}
    except Exception:
        covers = {}
    for url, pages in where.items():
        top, best = newest_known(state, url), None
        for page in pages if top else []:
            try:
                new = {chapter_number(c): x for c, x in chapters(page, get(page)).items() if top < chapter_number(c) <= top + 10}
            except Exception as e:
                print(f"FAIL {site_name(page)} {series_slug(page)}: {e}", file=sys.stderr)
                continue
            if new and (not best or max(new) > max(best[0])):
                best = new, page
        if not best:
            continue
        new, page = best
        links = {n: quote(new[n], safe=":/%?=&#") for n in sorted(new)}
        m = covers.get(url, {})
        if notify(f"New chapter: {m.get('name') or series_slug(url)}", chapter_runs(links)[:200], "\n".join(f"Chapter {n:g}\n{x}" for n, x in links.items()),
                  m.get("cover"), links[min(links)]):
            ahead[url] = [max(links), page]
            print(f"{series_slug(url)}: Chapter {max(links):g} first on {site_name(page)}")


def library(state, urls):
    """library.json for the LINE "list" cards: every manga with its cover, latest chapter and where its card opens.
    Covers are fetched once per series and reused; the file is rewritten only when something changed."""
    path = HERE / "library.json"
    old = {m["url"]: m for m in (json.loads(path.read_text(encoding="utf-8"))["manga"] if path.exists() else [])}
    out = []
    for url in urls:
        prev = old.get(url, {})
        if "cover" in prev and url not in COVER_OVERRIDES and (url not in WEBTOON_TWINS or prev.get("title")):  # a WEBTOON one: its title once
            title, image = prev.get("title"), prev["cover"]
        else:
            title, image = cover(WEBTOON_TWINS.get(url, url))  # a manga-site series also on WEBTOON shows WEBTOON's title and cover
            title = title if "webtoons.com" in WEBTOON_TWINS.get(url, url) else None  # other sites' page titles are full of extra words
            image = quote(image, safe=":/%?=&") if image and re.search(r"\.(jpe?g|png)$", urlparse(image).path, re.I) else None
        ids = state.get(url) or []
        latest = max(ids, key=lambda c: [int(x) for x in re.findall(r"\d+", c)] or [0]) if ids else ""
        # and opens there, unless the site is ahead of WEBTOON's newest free chapter
        twin = WEBTOON_TWINS.get(url)
        wt = twin if twin and (not ids or max(map(chapter_number, ids)) <= state.get("webtoon_newest", {}).get(twin, 0)) else page_of(state, url)
        tap = WEBTOON_APP + re.search(r"title_no=(\d+)", wt)[1] if "webtoons.com" in wt else quote(wt, safe=":/%")
        first = state.get("ahead", {}).get(url)  # another site has a newer chapter than the usual one: that one, there
        if first and first[0] >= newest_known(state, url) and first[0] > max(map(chapter_number, ids), default=0):
            out.append({"url": url, "name": title or series_slug(url), "title": title, "cover": image, "latest": f"Chapter {first[0]:g}", "open": quote(first[1], safe=":/%")})
            continue
        out.append({"url": url, "name": title or series_slug(url), "title": title, "cover": image,
                    "latest": state.get("chapter_labels", {}).get(url) or (f"Chapter {chapter_number(latest):g}" if latest else ""), "open": tap})
    if old != {m["url"]: m for m in out} or len(old) != len(out):
        write(path, json.dumps({"manga": out}, ensure_ascii=False, indent=1))


def manga(state, urls):
    """The manga and WEBTOON alerts, from the pages main started reading in the background."""
    labels = state.setdefault("chapter_labels", {})  # {WEBTOON series: "Chapter 140", its newest (in the app), for the LINE list}
    newest = state.setdefault("webtoon_newest", {})  # {WEBTOON series: its newest free chapter}, for the series in WEBTOON_TWINS
    unread = state.setdefault("unread", {})  # {series: when it could first not be read; 0 once you've been told}
    for url in [u for u in unread if u not in urls]:
        del unread[url]
    try:
        covers = {m["url"]: m["cover"] for m in json.loads((HERE / "library.json").read_text(encoding="utf-8"))["manga"]}
    except Exception:
        covers = {}
    for url in urls:
        name = series_slug(url)
        try:
            page = page_of(state, url)
            if "webtoons.com" in url:
                found = webtoon(url)
            elif "webtoons.com" in page:  # a stand-in: by chapter number, as the manga site counts
                found = {f"{n:g}": page for n in webtoon_chapters(page, state).values()}
            else:
                found = chapters(page, get(page))
        except Exception as e:
            print(f"FAIL {name}: {e}", file=sys.stderr)
            unread.setdefault(url, time.time())
            continue
        if not found:  # blocked / layout changed: keep old state, don't treat as "no chapters"
            print(f"EMPTY {name}", file=sys.stderr)
            unread.setdefault(url, time.time())
            continue
        unread.pop(url, None)
        no = "webtoons.com" in url and re.search(r"title_no=(\d+)", url)[1]
        real = {}  # a WEBTOON series' episodes as chapters, from their titles: {"EP.48": 47.0} (its own numbers count notices too)
        if no:
            try:
                real = webtoon_chapters(url, state)
                labels[url] = f"Chapter {max(real.values()) + WEBTOON_LOCKED.get(no, 0):g}"  # the app's newest, for the LINE list
            except Exception as e:  # keep the last one
                print(f"FAIL webtoon {name}: {e}", file=sys.stderr)
        twin = WEBTOON_TWINS.get(url)
        if twin:  # how far WEBTOON is, to open whichever is ahead
            try:
                tno = re.search(r"title_no=(\d+)", twin)[1]
                if tno in WEBTOON_WEEKLY:  # one more every week
                    ep, since = WEBTOON_WEEKLY[tno]
                    app = ep + max(0, int((time.time() - since) // (7 * 86400)))
                else:
                    app = max(webtoon_chapters(twin, state).values()) + WEBTOON_LOCKED.get(tno, 0)  # (an empty feed: keep the last count)
                seen_app = state.setdefault("webtoon_app", {})  # {WEBTOON series: the app's newest at the last check}
                # never down: a feed that came back short for one check would lower the count, and the next check, seeing
                # the real one again, would send the same chapter's card a second time
                app = max(app, seen_app.get(twin, 0))
                out = True
                # a new one in the app, ahead of the manga site (one the site has came with the site's card)
                if (tno in WEBTOON_LOCKED or tno in WEBTOON_WEEKLY) and twin in seen_app and app > seen_app[twin] \
                        and app > max(map(chapter_number, [*found, *state.get(url, [])])) and app > state.get("ahead", {}).get(url, [0])[0]:
                    title, image = cover(twin)
                    line = f"Chapter {app:g}"
                    out = notify(f"New chapter: {title or name}", line, f"{line}\nlinewebtoon://episodeList/webtoon?titleNo={tno}", image, WEBTOON_APP + tno)
                if out:  # (if LINE didn't take the card, the count stays, and the next check sends it)
                    seen_app[twin] = app
                    newest[twin] = app
            except Exception as e:  # keep the last count
                print(f"FAIL webtoon {name}: {e}", file=sys.stderr)
        new = sorted(set(found) - set(state[url])) if url in state else []  # first sight of a url = seed silently
        stand_in = page == STAND_INS.get(url)
        if stand_in and url in state:  # it may be behind: only chapters past the newest one recorded count, and are recorded
            last = max(map(chapter_number, state[url]), default=0)
            found = {c: x for c, x in found.items() if chapter_number(c) > last}
            new = [c for c in new if c in found]
        if new and new[0].startswith("ch-"):  # comicgo.to: only what's past the newest one recorded (under the old site's ids, or
            last = max(map(chapter_number, state[url]), default=0)  # further back than the 100 its page shows)
            new = [c for c in new if chapter_number(c) > last]
        if new and twin and re.search(r"title_no=(\d+)", twin)[1] in {*WEBTOON_LOCKED, *WEBTOON_WEEKLY}:
            # the app's own card already gave every chapter up to its count (Chapter 99 at Tuesday 22:00): the manga site
            # catching up to one of them (Chapter 96 at 00:10) is no news
            old = [c for c in new if chapter_number(c) <= newest.get(twin, 0)]
            if old:
                print(f"{name}: {', '.join(f'Chapter {chapter_number(c):g}' for c in old)} already in WEBTOON's card, not sent again")
            new = [c for c in new if c not in old]
        # already sent from another site that had it first (read_ahead)
        new = [c for c in new if (real.get(c) or chapter_number(c)) + (WEBTOON_LOCKED.get(no, 0) if no else 0) > state.get("ahead", {}).get(url, [0])[0]]
        out = True
        if new:
            number = lambda c: real.get(c) or chapter_number(c)  # "ซีซั่น-1/ตอนที่-216" -> 216, WEBTOON's "EP.48" -> 47 (its title's)
            new = sorted(new, key=number)
            shown = chapter_runs(map(number, new))[:200]
            if "webtoons.com" in url:  # a cover card that opens the series straight in the WEBTOON app
                eps = sorted(int(c[3:]) for c in new)  # WEBTOON's own numbers: the card opens the first new one, so you read in order
                if no in WEBTOON_SERIES_PAGE:
                    text, tap = f"{shown}\nlinewebtoon://episodeList/webtoon?titleNo={no}", WEBTOON_APP + no
                else:
                    text = "\n".join(f"Chapter {number(f'EP.{e}'):g}\nlinewebtoon://viewer/webtoon?titleNo={no}&episodeNo={e}" for e in eps)
                    tap = f"{WEBTOON_APP}{no}&e={eps[0]}"
                title, image = cover(url)  # LINE cards only open web addresses, so the card goes via a page that hands off to the app
                out = notify(f"New chapter: {title or name}", labels[url] if no in WEBTOON_LOCKED and url in labels else shown, text, image, tap)
            elif twin and max(map(chapter_number, new)) <= newest.get(twin, 0):  # WEBTOON has it too: the card opens it there
                no = re.search(r"title_no=(\d+)", twin)[1]
                title, image = cover(twin)
                out = notify(f"New chapter: {title or name}", shown, f"{shown}\nlinewebtoon://episodeList/webtoon?titleNo={no}",
                             image, WEBTOON_APP + no)
            else:  # cover card that opens the first new chapter; the text version lists each new chapter's link
                links = {c: quote(found[c], safe=":/%?=&#") for c in new}
                text = "\n".join(f"Chapter {number(c):g}\n{links[c]}" for c in new)
                image = covers.get(url) or cover(url)[1]  # the LINE list's (comicgo.to's own is a wide banner)
                title = twin and cover(twin)[0]  # a series also on WEBTOON: its WEBTOON title, as in the LINE list
                out = notify(f"New chapter: {title or name}", shown, text, image and quote(image, safe=":/%?=&"), links[new[0]])
        print(f"{name}: {len(found)} chapters, {len(new)} new" + ("" if out else " (LINE didn't take the card: the next check sends it)"))
        # (new chapters whose card LINE didn't take stay unrecorded, so they are new again at the next check)
        state[url] = sorted((set(found) - (set() if out else set(new))) | set(state.get(url, [])))
    # a series that couldn't be read for a day (its site moved, changed or blocks us): said once, in one message, or its
    # chapters would just stop coming without a word
    lost = [u for u, since in unread.items() if since and time.time() - since > 86400]
    if lost:
        names = "\n".join(f"- {series_slug(u)}" for u in lost)
        if notify("Can't read these series", f"{len(lost)} for a day", f"No alerts for them since yesterday. Their site may have moved or changed:\n{names}"):
            unread.update(dict.fromkeys(lost, 0))


def main():
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    # the manga and WEBTOON pages, read in the background while the anime and F1 checks start (manga() takes them)
    urls = tracked()
    twins =[WEBTOON_TWINS[u] for u in urls if u in WEBTOON_TWINS and re.search(r"title_no=(\d+)", WEBTOON_TWINS[u])[1] not in WEBTOON_WEEKLY]
    # first in the queue: the uploads both the alerts and the schedule need, and Bilibili's week (slow, seconds)
    if not VIDEOS:
        VIDEOS.append(POOL.submit(read_youtube))
    prefetch([BILIBILI_SCHEDULE])
    try:
        find_moved(state, urls)
    except Exception as e:  # tried again at the next check; until then they're read where they were
        print(f"FAIL finding moved manga: {e}", file=sys.stderr)
    prefetch([webtoon_rss(u) for u in urls if "webtoons.com" in u] + [page_of(state, u) for u in urls if "webtoons.com" not in page_of(state, u)] + [webtoon_rss(t) for t in twins])

    def run_f1():
        try:
            f1(state)
        except Exception as e:  # F1 results must never stop the other alerts
            print(f"FAIL f1: {e}", file=sys.stderr)
        save(state)  # its cards are out: saved now, while the main thread may still wait minutes for YouTube
    # F1 alongside the anime and manga checks and the wait for YouTube (it can wait minutes for a session to start, which
    # must hold up no other alert); it touches only its own f1_* keys
    f1_thread = threading.Thread(target=run_f1)
    f1_thread.start()
    try:
        complete_anime()
    except Exception as e:  # a short entry still works with AniList times, so this must never stop the alerts
        print(f"FAIL completing anime: {e}", file=sys.stderr)
    manga_done = []

    def run_manga():
        manga_done.append(True)
        manga(state, urls)
        try:
            find_others(state, urls)
            read_ahead(state, urls)
        except Exception as e:  # an extra: it must never stop the usual alerts
            print(f"FAIL other manga sites: {e}", file=sys.stderr)
    youtube, later, failed = None, [], False
    try:
        youtube, later = anime(state, run_manga)  # manga between the YouTube cards and the VPN feed's wait
    except Exception:  # the state must still be saved (the F1 cards and alerts already out), or the next check sends them again
        traceback.print_exc()
        failed = True
        if not manga_done:  # anime failed before it got to the manga checks
            try:
                run_manga()
            except Exception:
                traceback.print_exc()
    save(state)  # the cards so far are out: saved before the wait for YouTube, in case the check is stopped in it

    def run_webtoon():
        try:
            wait_for_webtoon(state, urls)
        except Exception as e:  # waiting must never cost the run its alerts' saved state
            print(f"FAIL waiting for WEBTOON: {e}", file=sys.stderr)
    webtoon_thread = threading.Thread(target=run_webtoon)  # alongside the wait for YouTube (both wait for 22:00 episodes)
    webtoon_thread.start()
    try:
        wait_for_youtube(youtube, later, lambda: save(state))
    except Exception as e:  # waiting must never cost the run its alerts' saved state
        print(f"FAIL waiting for YouTube: {e}", file=sys.stderr)
    webtoon_thread.join()
    f1_thread.join()
    # a series no longer in urls.txt: its chapter list goes (added back, its first check records its chapters silently
    # again, as for any new series). Not when urls.txt is empty, which is more likely a mistake than the wish to drop all.
    for key in [k for k in state if k.startswith(("http://", "https://")) and k not in urls] if urls else []:
        del state[key]
    # and what was kept for its WEBTOON side: its label for the LINE list, the app's count, its seasons' starts
    on_webtoon = {WEBTOON_TWINS[u] for u in urls if u in WEBTOON_TWINS}
    numbers = {no[1] for u in [*urls, *on_webtoon] if (no := re.search(r"title_no=(\d+)", u))}
    for kind, kept in (("chapter_labels", set(urls)), ("webtoon_app", on_webtoon), ("webtoon_newest", on_webtoon), ("webtoon_seasons", numbers)):
        for key in [k for k in state.get(kind, {}) if urls and k not in kept]:
            del state[kind][key]
    try:
        schedule(state)
    except Exception as e:  # the countdown page must never stop the alerts
        print(f"FAIL schedule: {e}", file=sys.stderr)
    save(state)
    try:
        library(state, urls)
    except Exception as e:  # the LINE list cards must never stop the alerts
        print(f"FAIL library: {e}", file=sys.stderr)
    if failed:
        sys.exit(1)  # the run still shows as failed; the workflow commits the state saved above


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):  # Thai titles in the log, whatever the console's own encoding (Windows: cp1252)
        stream.reconfigure(encoding="utf-8")
    if sys.argv[1:] == ["test"]:
        from unittest import mock
        h = ('<a href="https://x.net/manga/a/%e0%b8%95-2/">2</a><a href="https://x.net/other/">o</a>'
             '<a href="https://x.net/manga/a/%e0%b8%95-3/"> ตอนที่ 3 - อัพเดท </a><a href="https://x.net/manga/a/%e0%b8%95-3/">last</a>'
             '<li data-num="{{number}}"><a href="#/chapter-{{number}}"></a><li data-num="7"> <div>\n<a href="https://x.net/a-7/">7</a>')
        want = {"ต-2": "https://x.net/manga/a/%e0%b8%95-2/", "7": "https://x.net/a-7/"}
        assert chapters("https://x.net/manga/a/", h) == want, chapters("https://x.net/manga/a/", h)
        assert chapter_runs([343, 340, 341, 342, 344, 345]) == "Chapter 340-345"
        assert chapter_runs([340, 341, 343, 9.1]) == "Chapter 9.1, 340-341, 343"
        assert chapter_runs([216]) == "Chapter 216"
        assert "NO TIMES" in json.dumps(f1_no_timing_card({"meeting_name": "Las Vegas Grand Prix"}, "Practice 1", "Fri 20 Nov 2026 · 07:30", "11413"))
        sm_home = ('<a href="https://www.sm-anime.com/kusuriya-no-hitorigoto-3rd-season/" title="x">Kusuriya no Hitorigoto 3rd Season '
                   'สืบคดีปริศนา ภาค 3 ตอนที่ 1-8 ซับไทย</a><a href="https://www.sm-anime.com/ranma-2024-thai-dub/">Ranma ½ ตอนที่ 1-32 พากย์ไทย</a>')
        assert sm_latest(sm_home, {1: {"yt": "kusuriya"}, 2: {"yt": "ranma"}}) == {1: ("https://www.sm-anime.com/kusuriya-no-hitorigoto-3rd-season/", 8)}
        assert sm_episodes('<a class="episode-btn" href="https://www.sm-anime.com/episode/48317/"><span>Kusuriya ตอนที่ 7 ซับไทย</span></a>'
                           '<a href="https://www.sm-anime.com/episode/9/">Ranma ตอนที่ 7 พากย์ไทย</a>') == {7: "https://www.sm-anime.com/episode/48317/"}
        # the starting grid: same as qualifying -> nothing; changed -> sent on the second check that sees it
        st = {"f1_final": {"9": [[63, 2, None], [1, 1, None], [16, 3, None]]}}
        q = {"session_key": 9, "session_name": "Qualifying", "date_start": "2026-11-07T18:00:00+00:00", "meeting_key": 1}
        race = {"session_name": "Race", "date_start": "2099-01-01T00:00:00+00:00"}
        g = lambda order: json.dumps([{"position": p, "driver_number": n, "lap_duration": 87.5} for p, n in enumerate(order, 1)])
        with mock.patch(__name__ + ".f1_drivers", return_value={}), mock.patch(__name__ + ".line_send", return_value=True) as send:
            with mock.patch(__name__ + ".get", return_value=g([1, 63, 16])):
                f1_grid(st, "t", q, {}, race)
            with mock.patch(__name__ + ".get", return_value=g([1, 16, 63])):
                f1_grid(st, "t", q, {}, race)
                assert not send.called and st["f1_grid_seen"]["9"]
                f1_grid(st, "t", q, {}, race)
            assert send.call_count == 1 and "63 P2 → P3" in send.call_args[0][1]["altText"], send.call_args
            assert st["f1_grid"]["9"] == [[1, 1], [16, 2], [63, 3]] and "9" not in st["f1_grid_seen"]
        # a card that can't be built (OpenF1 gave something it doesn't expect) goes out as plain text; so does one LINE refuses
        for build, takes in ((lambda: {}["x"], [True]), (lambda: {"type": "bubble"}, [False, True])):
            with mock.patch(__name__ + ".line_send", side_effect=takes) as send, mock.patch("builtins.print"):
                assert f1_send("t", {"type": "text", "text": "p"}, "alt", build) and send.call_args[0][1]["type"] == "text"
        with mock.patch(__name__ + ".line_send", return_value=False), mock.patch("builtins.print"):
            assert not f1_send("t", {"type": "text", "text": "p"}, "alt", dict)
        # the drivers' standings with 28 drivers who all moved: too big for LINE as the site draws them, within 30 KB at the plainest
        big = [(i + 1, (-1) ** i * (1 + i % 3), "#27F4D2", None, f"Firstname Lastname{i:02d}", "Red Bull Racing", 400 - 12.5 * i, max(25 - i, 0)) for i in range(28)]
        table = lambda plain: f1_size(f1_standings_card("Drivers' Championship", "After the São Paulo Grand Prix · updated", big, plain))
        assert table(3) <= F1_MAX < table(2) < table(1) < table(0), [table(n) for n in range(4)]
        rss = "<item><link>https://www.webtoons.com/th/x/ep7-a/viewer?title_no=1&amp;episode_no=7</link></item>"
        with mock.patch(__name__ + ".get", lambda u: rss if "/rss?title_no=1" in u and "://www." in u else ""):
            assert webtoon("https://m.webtoons.com/th/x/y/list?title_no=1") == {"EP.7": "https://www.webtoons.com/th/x/ep7-a/viewer?title_no=1&episode_no=7"}
        item = lambda n, day, flag: f"<ProgItem><TID>7</TID><StTime>2026-{day} 00:00:00</StTime><Count>{n}</Count><Flag>{flag}</Flag><Deleted>0</Deleted></ProgItem>"
        assert list(tv_aired(item(12, "12-17", 4) + item(1, "12-25", 9), {7: [1]}, 2e9)) == [(7, 12)]  # a rerun is no new episode
        assert episode_line(5, 12, 1790866800) == "Episode 05/12\nAired 01 Oct 2026 22:00", episode_line(5, 12, 1790866800)
        assert episode_line(3, None, 1790866800).startswith("Episode 03/?")
        sat2330 = datetime(2026, 10, 3, 23, 30, tzinfo=THAI).timestamp()  # Magic Repo Man on Japanese TV
        assert datetime.fromtimestamp(thai_slot(sat2330, "Sun", "01:00"), THAI) == datetime(2026, 10, 4, 1, 0, tzinfo=THAI)
        sun2145 = datetime(2026, 10, 4, 21, 45, tzinfo=THAI).timestamp()
        assert datetime.fromtimestamp(thai_slot(sun2145, "Sun", "22:00"), THAI) == datetime(2026, 10, 4, 22, 0, tzinfo=THAI)
        assert datetime.fromtimestamp(thai_slot(sun2145, "Sun", "20:00"), THAI) == datetime(2026, 10, 11, 20, 0, tzinfo=THAI)  # long before the broadcast: the next one
        late = datetime(2026, 12, 25, 0, 28, tzinfo=THAI).timestamp()  # Iceblade 12: Japanese TV an hour late, Ani-One on time
        assert datetime.fromtimestamp(thai_slot(late, "Fri", "00:00"), THAI) == datetime(2026, 12, 25, 0, 0, tzinfo=THAI)
        assert episode_line(2, 12, sun2145, "Ani-One Thailand").endswith("\nAni-One Thailand · 04 Oct 2026 21:45")
        tue2100 = datetime(2026, 10, 13, 21, 0, tzinfo=THAI).timestamp()  # Chitose on Japanese TV; Bilibili a week earlier
        assert datetime.fromtimestamp(release_time(tue2100, ("Bilibili", "Tue", "23:30", 7)), THAI) == datetime(2026, 10, 6, 23, 30, tzinfo=THAI)
        assert release_time(tue2100, ("Netflix", None, None, 0)) == tue2100
        assert came_out(500, {"published": 200, "detected": 210}, True, 300) == 200 and came_out(500, {"detected": 210}, True, 300) == 210  # out before its slot
        assert came_out(500, {"published": 200}, False, 300) == 500 and came_out(250, {"published": 280}, True, 300) == 250 and came_out(500, {}, True, 300) == 500
        v = [("[พากย์ไทย] ซวยเหลือหลายเกิดใหม่กลายเป็นดาบ ซีซั่น 2 ตอนที่ 1", "dub", 1790782200.0),
             ("ซวยเหลือหลายเกิดใหม่กลายเป็นดาบ ตอนที่ 1 [ซับไทย]", "season1", 1700000000.0),
             ("ซวยเหลือหลายเกิดใหม่กลายเป็นดาบ ซีซั่น 2 ตอนที่ 1 [ซับไทย]", "sub", 1790782200.0)]
        assert youtube_episode(v, "กลายเป็นดาบ", {1}, 1790782200) == "sub"  # Thai-sub, this season, right episode
        assert youtube_episode(v, "กลายเป็นดาบ", {2}, 1790782200) is None
        ys = {"yt": "กลายเป็นดาบ", "offset": 0, "first": [1]}
        assert youtube_time(v, ys, 1, 1790782200 - 3600) == 1790782200 and youtube_time(v, ys, 2, 500) == 500  # an hour late; not up: its slot
        assert long_over({"status": "FINISHED", "endDate": {"year": 2007, "month": 6, "day": 27}}) and long_over({"status": "FINISHED"})
        assert not long_over({"status": "RELEASING"}) and not long_over({"status": "FINISHED", "endDate": {"year": 2999, "month": 1, "day": None}})
        assert thai_names({"synonyms": ["x", "นักสืบตายเเล้ว ภาค 2"], "relations": {"edges": [{"relationType": "PREQUEL", "node": {"synonyms": ["วิวาห์แต้มพิษ"]}},
                          {"relationType": "OTHER", "node": {"synonyms": ["เรื่องอื่น"]}}]}}) == {"นักสืบตายแล้ว", "วิวาห์แต้มพิษ"}
        assert title_key("Jujutsu Kaisen 2nd Season มหาเวทย์ผนึกมาร ภาค2") == title_key("JUJUTSU KAISEN Season 2") == ("jujutsukaisen", 2)
        assert title_key("The Iceblade Sorcerer Shall Rule the World II เรย์ไวท์")[1] == 2 and title_key("Spy x Family Code: White") != title_key("Spy x Family สปาย")
        cards = "".join(f'<a class="anime-card" href="/list/{n}/"><span class="badge {b}"></span><h3>{t}</h3></a>' for n, b, t in
                        ((1, "dub", "Show ไทย"), (2, "sub", "Show Season 2 ไทย ภาค2"), (3, "sub", "Show ไทย")))
        with mock.patch(__name__ + ".get", lambda u: cards if "/search" in u else '<title>Show (ซับไทย)</title><a href="#ep-1"><a href="#ep-2"><a href="#ep-3">'):
            assert finished_on_sites({"title": {"romaji": "Show"}}, 2) == {1: GOJO + "/list/3/#ep-1", 2: GOJO + "/list/3/#ep-2"}  # not the dub, not Season 2
        dn, ice = {"title": {"romaji": "DEATH NOTE"}}, {"title": {"english": "The Iceblade Sorcerer Shall Rule the World II"}, "synonyms": ["เรย์ไวท์ จอมเวทดาบเหมันต์ เด็กหนุ่มจอมเวท ภาคที่ 2"]}
        assert is_show("📓《Death Note เดธโน้ต》｜ซับไทย｜TROPICS ENTERTAINMENT", dn) and not is_show("📓《Death Note RELIGHT》｜ซับไทย", dn)
        assert is_show("เรย์ไวท์ จอมเวทดาบเหมันต์ 2 [ซับไทย]", ice) and not is_show("เรย์ไวท์ จอมเวทดาบเหมันต์ [ซับไทย]", ice) and not is_show("[ซับไทย]", dn)
        assert own_numbers({13: "a", 14: "b"}, 2) == {1: "a", 2: "b"} and own_numbers({1: "a", 2: "b", 3: "c"}, 2) == {1: "a", 2: "b"}
        yt = lambda u: json.dumps({"items": [{"id": "PL1", "snippet": {"title": "《Death Note เดธโน้ต》｜ซับไทย｜TROPICS"}}, {"id": "PL2", "snippet": {"title": "《Death Note เดธโน้ต》｜พากย์ไทย｜TROPICS"}}]} if "/playlists?" in u else
                                  {"items": [{"snippet": {"title": f"【ซับไทย】《Death Note เดธโน้ต》｜ตอนที่ 0{n}｜TROPICS", "resourceId": {"videoId": f"abcdefghij{n}"}}} for n in (1, 2)]} if "playlistId=PL1" in u else {})
        with mock.patch(__name__ + ".get", yt), mock.patch.dict(os.environ, {"YOUTUBE_KEY": "k"}), mock.patch.dict(PLAYLISTS, clear=True):
            assert finished_episodes(dn, 2) == {1: BRAVE + "abcdefghij1", 2: BRAVE + "abcdefghij2"}
        # Thai names learned from the channels' uploads (into a scratch anime.txt)
        assert thai_title("คุรุมิจัง นักสู้ FX ตอนที่ 5  [ซับไทย]【Ani-One Thailand】") == "คุรุมิจัง นักสู้ fx"
        assert thai_title("FX Fighter Kurumi-chan ตอนที่ 2 [ซับไทย]") is None
        assert thai_title("เกิดใหม่เป็นขุนนาง ภาค 3 / Tensei Kizoku 3 ตอนที่ 4 [ซับไทย]") == "เกิดใหม่เป็นขุนนาง ภาค 3"
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, mock.patch(__name__ + ".HERE", Path(tmp)):
            Path(tmp, "anime.txt").write_text("Kurumi | 1 | 0 | 1 | 0 | kurumi-chan\nSword | 2 | 0 | 1 | 0 | tensei shitara ken\nNew | 3\n", encoding="utf-8")
            sh = {1: {"name": "Kurumi", "yt": "kurumi-chan", "offset": 0, "first": [1]}, 2: {"name": "Sword", "yt": "tensei shitara ken", "offset": 0, "first": [1]},
                  3: {"name": "New", "yt": "", "offset": 0, "first": [1]}}
            th = {1: ("Ani-One Thailand",), 2: ("Ani-One Thailand",), 3: ("Muse Thailand",)}
            vids = [("คุรุมิจัง นักสู้ FX ตอนที่ 5 [ซับไทย]", "a", 1000, "Ani-One Thailand"),          # nothing matches: by timing (ep 5 due at 1000)
                    ("กลายเป็นดาบ / Tensei shitara Ken ตอนที่ 3 [ซับไทย]", "b", 5000, "Ani-One Thailand"),  # matched by English: its Thai name too
                    ("อนิเมะใหม่ ตอนที่ 1 [ซับไทย]", "c", 900000, "Muse Thailand"),                     # nothing due then: not learned
                    ("อีกเรื่อง ตอนที่ 5 [ซับไทย]", "d", 1000, "Muse Thailand")]                        # due on Ani-One, posted on Muse: no
            got = learn_thai_titles(sh, vids, {(1, 5): 1100, (3, 1): 100}, th)
            assert got == [(1, "คุรุมิจัง นักสู้ fx"), (2, "กลายเป็นดาบ")], got
            assert Path(tmp, "anime.txt").read_text(encoding="utf-8") == ("Kurumi | 1 | 0 | 1 | 0 | kurumi-chan|คุรุมิจัง นักสู้ fx\n"
                                                          "Sword | 2 | 0 | 1 | 0 | tensei shitara ken|กลายเป็นดาบ\nNew | 3\n")
            nm = {"status": "NOT_YET_RELEASED", "title": {"english": "Sword Season 2", "romaji": "New Show 2nd Season"}, "synonyms": ["ดาบใหม่เอี่ยม"]}
            nw = {2: {"name": "Sword", "yt": "x sword"}, 3: {"name": "Old", "yt": "new show"}}
            assert show_names(nm) == {"sword", "new show", "ดาบใหม่เอี่ยม"}
            assert learn_anilist_names(nw, {2: nm}) == {2: "x sword|sword|ดาบใหม่เอี่ยม"} and learn_anilist_names(nw, {2: nm}) == {}  # "new show" is another's
            assert "Sword | 2 | 0 | 1 | 0 | x sword|sword|ดาบใหม่เอี่ยม" in Path(tmp, "anime.txt").read_text(encoding="utf-8")
            Path(tmp, "anime.txt").write_text("Kurumi | 1 | 0 | 1 | 0 | kurumi-chan|คุรุมิจัง นักสู้ fx\nSword | 2 | 0 | 1 | 0 | tensei\nNew | 3\n", encoding="utf-8")
            Path(tmp, "thai_times_auto.json").write_text('{"1": ["Muse Thailand", "Sun", "01:00"], "2": ["Muse Thailand", "Sun", "01:00"]}', encoding="utf-8")
            Path(tmp, "thai_times.txt").write_text("1 | Muse Thailand | - | -\n2 | Netflix | - | -\n", encoding="utf-8")  # as the website's platform picker writes them
            assert thai_times() == {1: ("Muse Thailand", "Sun", "01:00", 0), 2: ("Netflix", None, None, 0)}, thai_times()
            two = {2: {"name": "Sword", "tid": 7, "first": [1]}}
            on_air = item(1, "01-10", 2) + item(25, "01-10", 2) + item(13, "04-10", 2) + item(26, "01-17", 0)  # 13: a second half, not episode 1
            assert learn_starts(two, on_air) == {2: [1, 25]} and learn_starts(two, on_air) == {} and set(tv_aired(on_air, {7: two[2]["first"]}, 2e9)) == {(7, 1), (7, 2), (7, 13)}
            assert "Sword | 2 | 0 | 1,25 | 0 | tensei" in Path(tmp, "anime.txt").read_text(encoding="utf-8")
            assert re.search(sh[1]["yt"], "คุรุมิจัง นักสู้ fx ตอนที่ 6 [ซับไทย]") and learn_thai_titles(sh, vids, {(1, 5): 1100}, th) == []
        assert f1_time(92.274) == "1:32.274" and f1_time(6120.785) == "1:42:00.785" and f1_time(61.05) == "1:01.050"
        hadjar = {"full_name": "Isack HADJAR", "team_name": "Red Bull Racing", "year": 2026,
                  "headshot_url": "https://media.formula1.com/d_driver_fallback_image.png/content/dam/fom-website/drivers/I/ISAHAD01_Isack_Hadjar/isahad01.png.transform/1col/image.png"}
        assert f1_photo(hadjar, 96).endswith("/common/f1/2026/redbullracing/isahad01/2026redbullracingisahad01right.png")
        assert "/2026/audi/nichul01/" in f1_photo({"full_name": "Nico HÜLKENBERG", "team_name": "Audi", "year": 2026}, 96)  # no link: from the name
        assert f1_name({"full_name": "Andrea Kimi ANTONELLI"}) == "A. Antonelli" and f1_name({"full_name": "Nico HÜLKENBERG"}) == "N. Hülkenberg" and f1_name({"name_acronym": "LAW"}) == "Law" and f1_name({}) == "?"
        assert f1_rows([{"position": 21, "driver_number": 5, "duration": None, "gap_to_leader": None}], {})[0][2] == "No time"  # practice, no lap set
        drv = {3: {"full_name": "Max VERSTAPPEN"}, 16: {"full_name": "Charles LECLERC"}, 10: {"full_name": "Pierre GASLY"}, 18: {"full_name": "Lance STROLL"}}
        race = [{"position": None, "driver_number": 18, "dnf": True, "duration": None, "gap_to_leader": None},
                {"position": 1, "driver_number": 3, "duration": 6120.785, "gap_to_leader": 0},
                {"position": 11, "driver_number": 10, "duration": None, "gap_to_leader": "+1 LAP"},
                {"position": 2, "driver_number": 16, "duration": 6128.12, "gap_to_leader": 7.335}]
        assert [(p, v) for p, d, v in f1_rows(race, drv)] == [("1", "1:42:00:785"), ("2", "+7.335s"), ("11", "+1 Lap"), ("NC", "DNF")]
        quali = [{"position": 1, "driver_number": 3, "duration": [93.241, 91.639, 91.373], "gap_to_leader": [0.8, 0.1, 0]},
                 {"position": 16, "driver_number": 10, "duration": [95.984, None, None], "gap_to_leader": [3.5, None, None]}]
        assert [(p, v) for p, d, v in f1_rows(quali, drv)] == [("1", "1:31.373"), ("16", "1:35.984")]
        sp = {1: {"yt": "จิโตเสะ"}}
        vids = [("ชีวิตรสโซดาของจิโตเสะคุง ตอนที่ 13.5 [ซับไทย]", "a", 100, "Ani-One Thailand"),
                ("ชีวิตรสโซดาของจิโตเสะคุง ตอนที่ 0 [ซับไทย]", "b", 100, "Ani-One Thailand"),
                ("ชีวิตรสโซดาของจิโตเสะคุง ตอนที่ 14 [ซับไทย]", "c", 100, "Ani-One Thailand"),  # regular episode
                ("ชีวิตรสโซดาของจิโตเสะคุง ตอนที่ 0.5 [พากย์ไทย]", "d", 100, "Ani-One Thailand"),  # dubbed
                ("ชีวิตรสโซดาของจิโตเสะคุง ตอนที่ 10.5 [ซับไทย]", "e", 10, "Ani-One Thailand")]  # too old
        home = ('<a href="/list/3145/#ep-2" title="Tensei Kizoku, Kantei Skill de Nariagaru 3rd Season ภาค3 ตอนที่ 02">'
                '<a href="/list/3162/#ep-2" title="Tensei Kizoku 3rd Season (พากย์ไทย) ตอนที่ 02">'
                '<a href="/list/2754/#ep-1" title="Black Clover 2nd Season ตอนที่ 01">')
        assert gojo_latest(home, {7: {"yt": "tensei kizoku"}}) == [(7, 2, GOJO + "/list/3145/#ep-2")]  # dub and other shows skipped
        series = '<title>Tensei Kizoku 3rd Season (ซับไทย) ตอนที่ 1-2</title><a href="#ep-1">1</a><a href="#ep-2">2</a>'
        assert gojo_sub_episodes(series) == {1, 2}
        assert gojo_sub_episodes(series.replace("ซับไทย", "พากย์ไทย")) == set()  # dubbed page
        feed = ('<rss version="2.0"><channel><item><title>Tensei shitara Ken deshita II Season 2 ซวยเหลือหลายเกิดใหม่กลายเป็นดาบ (ภาค2) ตอนที่ 3 ซับไทย</title>'
                '<link>https://animeruka.com/ep/113639/</link><pubDate>Wed, 14 Oct 2026 15:51:01 +0000</pubDate></item>'
                '<item><title>Tensei shitara Ken deshita II ตอนที่ 3 พากย์ไทย</title><link>https://animeruka.com/ep/1/</link><pubDate>Wed, 14 Oct 2026 16:00:00 +0000</pubDate></item>'
                '<item><title>Edgerunners 2 ตอนที่ 1-3 ซับไทย</title><link>https://animeruka.com/ep/e/</link><pubDate>Thu, 15 Oct 2026 04:30:27 +0000</pubDate></item>'
                '<item><title>Black Clover ตอนที่ 2 ซับไทย</title><link>https://animeruka.com/ep/2/</link><pubDate>Thu, 15 Oct 2026 04:00:00 +0000</pubDate></item></channel></rss>')
        fs = {7: {"yt": "กลายเป็นดาบ|tensei shitara ken"}, 8: {"yt": "edgerunners"}}
        wed = int(datetime(2026, 10, 14, 15, 51, 1, tzinfo=timezone.utc).timestamp())
        thu = int(datetime(2026, 10, 15, 4, 30, 27, tzinfo=timezone.utc).timestamp())
        assert feed_episodes(feed, fs) == [(7, 3, "https://animeruka.com/ep/113639/", wed)] + [(8, n, "https://animeruka.com/ep/e/", thu) for n in (1, 2, 3)]
        assert specials(vids, sp, 50) == [(1, "13.5", "a", 100, "Ani-One Thailand"), (1, "0", "b", 100, "Ani-One Thailand")]
        assert [series_page(u) for u in ("https://animeruka.com/ep/cyberpunk-edgerunners-season-2-ep-10/", GOJO + "/list/3165/#ep-3",
                                         "https://suba-anime.com/yozakura-san-chi-no-daisakusen-ss2/ep-13", "https://animeruka.com/ep/113639/")] == [
            "https://animeruka.com/anime/cyberpunk-edgerunners-season-2/", GOJO + "/list/3165/",
            "https://suba-anime.com/yozakura-san-chi-no-daisakusen-ss2/", "https://animeruka.com/ep/113639/"]  # not a series' episode: stays as it is
        assert in_brave("https://www.youtube.com/watch?v=j7zFyWX6t8M") == BRAVE + "j7zFyWX6t8M"
        assert in_brave("https://www.youtube.com/shorts/j7zFyWX6t8M") == BRAVE + "j7zFyWX6t8M" and in_brave("https://www.youtube.com/@x") == "https://www.youtube.com/@x"
        T = datetime(2026, 10, 4, 21, 30, tzinfo=THAI).timestamp()
        sh = {1: {"yt": "abc", "first": [1]}, 2: {"yt": "xyz", "first": [14]}}
        got = learn_release_times(sh, {1: {1: T}, 2: {1: T}}, [("abc ตอนที่ 1 [ซับไทย]", "l", T + 1800, "Ani-One Thailand"),
                                                              ("abc ตอนที่ 1 [ซับไทย]", "l", T - 2 * 86400, "Muse Thailand")],  # an early premiere: ignored
                                  [("xyz", T, "บทที่14 อัปเดตแล้ว"), ("abc", T + 3600, "บทที่1")])
        assert got == {1: ["Ani-One Thailand", "Sun", "22:00"], 2: ["Bilibili", None, None]}, got  # the earlier of two releases wins
        W, slot = 7 * 86400, {1: ("Muse Thailand", "Sun", "22:00", 0)}  # due 30 minutes after Japan
        up = lambda n, off: (f"abc ตอนที่ {n} [ซับไทย]", f"l{n}", T + (n - 1) * W + off, "Muse Thailand")
        moved = lambda ups, seen, now=T + 3 * W: moved_slots({1: {"yt": "abc", "first": [1], "offset": 0}}, slot, {1: {n: T + (n - 1) * W for n in range(1, 5)}}, ups, seen, now)
        seen = {"1": T}
        assert moved([up(2, 5400), up(1, 5400)], seen) == {1: "Sun | 23:00"} and moved([up(2, 5400), up(1, 5400)], seen) == {}  # moved; each upload counts once
        assert moved([up(2, 5400), up(1, 5400)], {}) == {}  # a show just added: only from its next upload on
        assert moved([up(2, 5400), up(1, 1800)], {"1": T}) == {} and moved([up(2, 1800), up(1, 1800)], {"1": T}) == {}  # one late upload; on time
        assert moved([up(2, -7200), up(1, -7200)], {"1": T - 86400}) == {1: "Sun | 19:30 | 1"}  # before Japan
        assert moved([up(2, 5400), up(1, 5400)], {"1": T}, T + W) == {}  # a premiere still to come
        # the channels' announcement posts: Muse's list, a dub's time, Ani-One's premiere, 24:00, a first episode at another time
        D31 = datetime(2026, 12, 31, 12, tzinfo=THAI).timestamp()
        assert post_slots("อนิเมะ【วิวาห์ ซีซั่น 2】\n🕒 เรื่องนี้จะอัปโหลดวันอังคารที่ 5 มกราคม 2027 เวลา 21:30\n.\nอนิเมะ【สุดเห่ย】\n🕒 เรื่องนี้จะอัปโหลดวันพฤหัสที่ 7 มกราคม เวลา 23:00", D31) == [
            ("วิวาห์ ซีซั่น 2", "Tue", "21:30", "2027-01-05"), ("สุดเห่ย", "Thu", "23:00", "2027-01-07")]
        assert post_slots("อนิเมะ【 เกราะหนัก 】\n- ซับไทย -\n🕒 ทุกวันพฤหัส  เวลา 22:00\n- พากย์ไทย -\n🕒 ทุกวันศุกร์  เวลา 20:00", D31) == [("เกราะหนัก", "Thu", "22:00", None)]
        assert post_slots("🎉พากย์ไทย\nMage\n📅 พากย์ไทยตอนใหม่ ออกอากาศทุกวันศุกร์ เวลา 19:00 น.", D31) == []
        assert post_slots("Iceblade\n📅 ตอนใหม่ออกอากาศทุกวันพฤหัสบดี เวลา 24:00 น.", D31) == [("Iceblade", "Fri", "00:00", None)]
        assert post_slots("Mind\n📅 เริ่มตอนแรก 6 มกราคม 2027 เวลา 21:00 ตอนใหม่ออกอากาศทุกวันพุธ เวลา 21:30 น.", D31) == [("Mind", "Wed", "21:30", "2027-01-06")]
        fool = add_posts([], "Ani-One Thailand", [("p", "Fool\n📅 เริ่มตอนแรก 3 มกราคม 2027 ตอนใหม่ออกอากาศทุกวันอาทิตย์ เวลา 20:00 น.")], D31)
        assert add_posts(fool, "Ani-One Thailand", [("p", "Fool\n📅 ทุกวันพุธ เวลา 20:00 น.")], D31 + 9) == fool  # a post counts once
        J = datetime(2027, 1, 9, 20, 0, tzinfo=THAI).timestamp()
        told = lambda entry, done, first=J, posts=fool: announced_slots({1: {"yt": "fool"}}, {1: entry} if entry else {}, {1: {1: first, 2: first + W}}, posts, done, D31)
        want = {1: "Ani-One Thailand | Sun | 20:00 | 6"}
        assert told(None, {}) == want and told(("Ani-One Thailand", None, None, 0), {}) == want  # nothing set, or the platform only
        done = {}
        assert told(("Ani-One Thailand", "Sun", "20:00", 6), done) == {} and done == {"1": "Sun 20:00"}  # in place
        assert told(("Ani-One Thailand", "Mon", "21:00", 0), done) == {} and told(("Ani-One Thailand", "Mon", "21:00", 0), {}) == {}  # a time set by hand stays
        assert told(("Ani-One Thailand", "Mon", "21:00", 0), {"1": "Mon 21:00"}) == want  # until another one is announced
        assert told(("Netflix", None, None, 0), {}) == {} and told(None, {}, J + 90 * 86400) == {}  # another platform; another season
        weekly = [{**fool[0], "date": None}]
        assert told(None, {}, posts=weekly) == {} and told(None, {}, D31 - 4 * 86400, weekly) == {1: "Ani-One Thailand | Sun | 20:00"}  # no date: only once it's on
        assert season_label({"season": "FALL", "seasonYear": 2026, "format": "TV_SHORT"}) == "Fall 2026, TV SHORT" and season_label({}) == ""
        x = ('<ProgItem><TID>8</TID><Count>15</Count><StTime>2026-10-02 00:26:00</StTime><Deleted>0</Deleted></ProgItem>'
             '<ProgItem><TID>8</TID><Count>15</Count><StTime>2026-10-02 02:00:00</StTime><Deleted>0</Deleted></ProgItem>'
             '<ProgItem><TID>8</TID><Count>16</Count><StTime>2026-10-08 23:56:00</StTime><Deleted>0</Deleted></ProgItem>')
        assert episode_total({"episodes": None, "idMal": 1}, {"mal_totals": {"1": [12, time.time()]}}) == 12  # AniList has none: MAL's
        assert episode_total({"episodes": 13, "idMal": 1}, {"mal_totals": {"1": [12, time.time()]}}) == 13  # AniList's wins
        assert episode_total({"episodes": None, "idMal": 1}, {"mal_totals": {"1": [None, time.time()]}}) is None  # neither: blank
        guess = lambda ep, m={}, tv={}, total=None, off=0: shown_total(total, 1, {"offset": off}, ep, {"format": "TV", **m}, {"tv_times": tv})
        assert guess(1) == 12 and guess(1, off=12) == 24 and guess(1, total=24) == 24 and guess(12, tv={"1:12": 0, "11:13": 0}) == 12  # no count: 12
        assert guess(13) is None and guess(8, tv={"1:13": 0}) is None and guess(1, {"format": "MOVIE"}) is None and guess(1, {"status": "FINISHED"}) is None  # not when it can't be
        assert [webtoon_ep(t) for t in ("S2 Ep.12", "[Season 2] Ep.163", "Season 2 Ep.130 สไลด์เดอร์ (3)", "SS2 Ep.10 มังกร", "Ep.215", "Ep.90 ตัวตน (จบซีซัน 1)", "ประกาศ")] == [(2, 12), (2, 163), (2, 130), (2, 10), (1, 215), (1, 90), None]
        assert [chapter_number(c) for c in ("ซีซั่น-1/ตอนที่-226", "ซีซั่น-1/ตอนที่-9_1", "112 (จบซีซั่น 1)", "EP.45")] == [226, 9.1, 112, 45]
        assert "/2025/alpine/jacdoo01/" in f1_photo({"full_name": "Jack DOOHAN", "team_name": "Alpine", "year": 2024}, 96)  # no 2024 photo
        assert tv_aired(x, {8: [15]}, 1790868600) == {(8, 1): 1790868360}, tv_aired(x, {8: [15]}, 1790868600)  # earliest channel, season numbering, nothing future
        x2 = ('<ProgItem><TID>9</TID><Count>1</Count><StTime>2026-10-04 16:30:00</StTime></ProgItem>'
              '<ProgItem><TID>9</TID><Count>26</Count><StTime>2026-10-06 20:00:00</StTime></ProgItem>')
        assert set(tv_aired(x2, {9: [1, 26]}, 1791298800)) == {(9, 1)}  # the other channel's 26 is the same episode 1 (checked 7 Oct 00:00 JST)
        assert same_show("らんま1/2 (2024) 第3期", "らんま1/2(2026)") and same_show("転生したら剣でした 第2期", "転生したら剣でしたⅡ")
        assert same_show("千歳くんはラムネ瓶のなか 2クール", "千歳くんはラムネ瓶のなか(第2クール)") and same_show("アオのハコ Season２", "アオのハコ Season2")
        assert same_show("佐々木とピーちゃん シーズン２", "佐々木とピーちゃん Season2")
        assert not same_show("ジョジョの奇妙な冒険 スティール・ボール・ラン", "ジョジョの奇妙な冒険")  # a franchise name alone isn't the show
        # wait_for_webtoon, on a fake clock: a series due at 22:00 Thai whose episode shows in its feed 53 s later
        W = datetime(2026, 11, 19, 15, 0, tzinfo=timezone.utc).timestamp()
        item = lambda day, t: (f"<item><title>Ep.{day}</title><link>https://www.webtoons.com/th/a/b/viewer?title_no=1&amp;episode_no={day}</link>"
                               f"<pubDate>พฤ., {day} พ.ย. 2026 {t} GMT</pubDate></item>")
        old_feed, new_feed = item(12, "15:01:11"), item(19, "15:00:53") + item(12, "15:01:11")
        assert webtoon_out(new_feed) == W + 53 and webtoon_due(old_feed, W + 5) == W and webtoon_due(new_feed, W + 5) is None
        assert webtoon_due(item(5, "15:01:11"), W + 5) == W and webtoon_due(item(25, "15:01:11").replace("25 พ.ย.", "25 ก.พ."), W + 5) is None  # a week off; stopped
        wclock, feed, sent_at = [0.0], "https://www.webtoons.com/th/a/b/rss?title_no=1", []
        wclock[0] = W + 20
        with mock.patch(__name__ + ".JOB_START", W + 5), mock.patch.dict(EARLY, {}), mock.patch(__name__ + ".get", lambda u: old_feed), \
                mock.patch(__name__ + ".fetch", lambda u: new_feed if wclock[0] >= W + 53 else old_feed), \
                mock.patch(__name__ + ".manga", lambda st, us: sent_at.append((wclock[0] - W, us, EARLY[feed].result()))), \
                mock.patch(__name__ + ".save", lambda st: None), mock.patch.dict(os.environ, {"LINE_TOKEN": "x"}), mock.patch("builtins.print"), \
                mock.patch("time.time", lambda: wclock[0]), mock.patch("time.sleep", lambda x: wclock.__setitem__(0, wclock[0] + x)):
            wait_for_webtoon({}, [feed.replace("/rss?", "/list?")])
        assert len(sent_at) == 1 and 53 <= sent_at[0][0] <= 60 and sent_at[0][2] == new_feed, sent_at
        # wait_for_youtube, on a fake clock with a fake channel: an Ani-One show's episode 5 due at T
        T, clock, cards, line_up = 1793900000, [0.0], [], [True]  # line_up: whether LINE takes the cards
        media = {"info": {"media": [{"id": 1, "episodes": 12, "coverImage": {"large": "https://x/c.jpg"}}]},
                 "web": {"airingSchedules": [{"episode": 5, "airingAt": T, "media": {"id": 1}}]}}
        vid = lambda start: ("Kurumi-chan ตอนที่ 5 [ซับไทย]", "https://www.youtube.com/watch?v=k5k5k5k5k5k", float(start), "Ani-One Thailand")

        def sleep(s):
            clock[0] += s

        def check_at(start, listed, state):  # one check starting at `start`; listed(t): the channel's uploads at time t
            clock[0] = start
            first = Future()
            first.set_result(listed(start))
            with tempfile.TemporaryDirectory() as tmp, mock.patch(__name__ + ".HERE", Path(tmp)), mock.patch(__name__ + ".VIDEOS", [first]), \
                    mock.patch(__name__ + ".JOB_START", start - 3), mock.patch(__name__ + ".anilist", lambda q, v: media), \
                    mock.patch(__name__ + ".get", mock.Mock(side_effect=OSError)), mock.patch(__name__ + ".read_feed", mock.Mock(side_effect=OSError)), \
                    mock.patch(__name__ + ".read_youtube", lambda channels=None: listed(clock[0])), \
                    mock.patch(__name__ + ".notify", lambda title, msg, links, *a: cards.append((clock[0] - T, links)) or line_up[0]), \
                    mock.patch.dict(os.environ, {"LINE_TOKEN": "x", "YOUTUBE_KEY": "y"}), mock.patch("builtins.print"), mock.patch(__name__ + ".prefetch"), \
                    mock.patch("time.time", lambda: clock[0]), mock.patch("time.sleep", sleep):
                Path(tmp, "anime.txt").write_text("Kurumi | 1 | 0 | 1 | 0 | kurumi-chan\n", encoding="utf-8")
                Path(tmp, "thai_times.txt").write_text("1 | Ani-One Thailand | - | -\n", encoding="utf-8")
                wait_for_youtube(*anime(state, lambda: None))
        st = {"anime": []}
        check_at(T - 250, lambda t: [vid(T + 8)] if t >= T + 12 else [], st)  # the check before T; the video listed 12 s after T
        assert len(cards) == 1 and 12 <= cards[0][0] <= 18 and cards[0][1].endswith("k5k5k5k5k5k"), cards
        check_at(T + 50, lambda t: [vid(T + 8)], st)  # the next check: not sent again
        assert len(cards) == 1, cards
        cards.clear()
        check_at(T - 200, lambda t: [vid(T + 60)], {"anime": []})  # a premiere at T+60: its card at that time, not before
        assert len(cards) == 1 and 60 <= cards[0][0] < 61, cards
        cards.clear()
        check_at(T - 250, lambda t: [vid(T + 100)], {"anime": []})  # a premiere after the next check starts: that check's
        assert cards == [], cards
        # LINE down: the card it didn't take isn't recorded, so the next check sends it, and only once
        st, line_up[0] = {"anime": []}, False
        check_at(T + 50, lambda t: [vid(T + 8)], st)
        assert len(cards) == 1 and "1:5" not in st["anime"] and "1:5" not in st["first_source"], (cards, st)
        line_up[0] = True
        check_at(T + 350, lambda t: [vid(T + 8)], st)
        check_at(T + 650, lambda t: [vid(T + 8)], st)
        assert len(cards) == 2 and "1:5" in st["anime"], (cards, st)
        # the state doesn't grow for ever: the newest 500 alerted episodes stay, and a show no longer in anime.txt (9) loses its page
        st = {"anime": [f"9:{n}" for n in range(600)] + ["1:5"], "gojo_pages": {"9": ["/list/9/", 0], "1": ["/list/1/", 0]}}
        check_at(T + 950, lambda t: [vid(T + 8)], st)
        assert len(st["anime"]) == 500 and st["anime"][-1] == "1:5" and list(st["gojo_pages"]) == ["1"] and len(cards) == 2, (cards, st)
        # the same for a manga chapter
        page = '<a href="https://x.net/manga/a/c-1/">1</a><a href="https://x.net/manga/a/c-2/">2</a>'
        st, sent = {"https://x.net/manga/a/": ["c-1"]}, []
        for up, want in ((False, ["c-1"]), (True, ["c-1", "c-2"]), (True, ["c-1", "c-2"])):
            with mock.patch(__name__ + ".get", lambda u: page), mock.patch(__name__ + ".cover", lambda u: (None, None)), \
                    mock.patch(__name__ + ".notify", lambda title, msg, links, *a: sent.append(msg) or up), mock.patch("builtins.print"):
                manga(st, ["https://x.net/manga/a/"])
            assert st["https://x.net/manga/a/"] == want, st
        assert sent == ["Chapter 2", "Chapter 2"], sent
        # a series that moved to comicgo.to: its chapters past the last one recorded under the old ids, once, from its
        # chapter rows only (not the "coming soon" links); 94.5 counts too
        row = lambda n: f'<li data-ch-id="x" data-ch-num="{n}" hidden><a class="r" href="/read/a-ch-{n}">{n}</a></li>'
        moved = '<link rel="canonical" href="https://comicgo.to/comic/a"><a href="/read/a-ch-96">96</a>'
        assert chapters("https://x.net/manga/a/", moved + row(94)) == {"ch-94": "https://comicgo.to/read/a-ch-94"}
        st, sent, pages = {"https://x.net/manga/a/": ["ซีซั่น-1/ตอนที่-92", "ซีซั่น-1/ตอนที่-9"]}, [], [moved + "".join(map(row, r)) for r in
              (["94.5", 94, 93, 92, 91], ["94.5", 94, 93, 92, 91, 90], [95, "94.5"])]
        with mock.patch(__name__ + ".get", lambda u: pages[0]), mock.patch(__name__ + ".cover", lambda u: (None, None)), \
                mock.patch(__name__ + ".notify", lambda title, msg, links, *a: sent.append(msg) or True), mock.patch("builtins.print"):
            while pages:
                manga(st, ["https://x.net/manga/a/"])
                pages.pop(0)
        assert sent == ["Chapter 93-94, 94.5", "Chapter 95"], sent
        # a manga-lc series is found on comicgo.to by another name or by its address, every 6 hours, if its chapters go on from the recorded ones
        lc, go = "https://manga-lc.net/manga/", "https://comicgo.to/comic/"
        site = {"https://comicgo.to/llms-full.txt": f"# x\n\n## Jail\n\n- URL: {go}jail\n- ชื่ออื่น: Prison Life / คุก\n\n## Seer\n\n- URL: {go}seer\n- ชื่ออื่น: Who Sees\n\n## Other\n\n- URL: {go}other\n- ชื่ออื่น: Same\n",
                go + "jail": moved + row(95), go + "toy": moved + row(12), go + "other": moved + row(300), go + "seer": moved + row(119)}
        down = "https://speed-manga.net/manga/who-sees/"  # a series listed from speed-manga (down since 2 Jan 2027) too
        st, asked = {down: ["119"], lc + "prison-life/": ["ซีซั่น-1/ตอนที่-94"], lc + "toy-ของเล่น/": ["ตอนที่-12"], lc + "same/": ["ตอนที่-5"], lc + "gone/": ["ตอนที่-5"]}, []
        with mock.patch(__name__ + ".fetch", lambda u: asked.append(u) or site[u]), mock.patch(__name__ + ".get", lambda u: site[u]), mock.patch("builtins.print"):
            urls = list(st)
            find_moved(st, urls)
            find_moved(st, urls)
        assert st["moved"] == {down: go + "seer", lc + "prison-life/": go + "jail", lc + "toy-ของเล่น/": go + "toy"} and len(asked) == 1, (st, asked)
        # a WEBTOON series comicgo.to has under another name: still read on WEBTOON, but a chapter comicgo.to has first sends its card, once
        wt = "https://www.webtoons.com/th/x/strict-rule/list?title_no=1"
        st, sent = {wt: ["EP.18"], "chapter_labels": {wt: "Chapter 18"}}, []
        reads = {"https://comicgo.to/llms-full.txt": f"# x\n\n## Golden\n\n- URL: {go}golden\n- ชื่ออื่น: Strict Rule\n", go + "golden": moved + row(18) + row(19)}
        with mock.patch(__name__ + ".fetch", lambda u: reads[u]), mock.patch(__name__ + ".get", lambda u: reads[u]), mock.patch(__name__ + ".prefetch"), \
                mock.patch(__name__ + ".notify", lambda *a: sent.append(a[1]) or True), mock.patch("builtins.print"):
            for _ in range(2):
                find_moved(st, [wt])
                find_others(st, [wt])
                st["others_read"] = 0
                read_ahead(st, [wt])
        assert sent == ["Chapter 19"] and st["ahead"][wt] == [19, go + "golden"] and not st["moved"], (sent, st)
        # a stand-in page: only chapters past the last one recorded, though it has older ones under other ids; comicgo.to takes over once it's found there
        gone, there = lc + "from-the-grave-and-back/", "https://www.slowmanga.net/manga/from-the-grave-and-back/"
        nums = lambda *r: "".join(f'<li data-num="{n}"><a href="https://s.net/{n}">x</a></li>' for n in r)
        st, sent, reads = {gone: ["ซีซั่น-1/ตอนที่-136"]}, [], {there: nums(127, 128)}
        with mock.patch(__name__ + ".get", lambda u: reads[u]), mock.patch(__name__ + ".cover", lambda u: (None, None)), \
                mock.patch(__name__ + ".notify", lambda title, msg, links, *a: sent.append(msg) or True), mock.patch("builtins.print"):
            manga(st, [gone])
            assert not sent and st[gone] == ["ซีซั่น-1/ตอนที่-136"], (sent, st)
            reads[there] = nums(136, 137)
            manga(st, [gone])
            manga(st, [gone])
            assert sent == ["Chapter 137"] and page_of(st, gone) == there, (sent, st)
            reads = {"https://comicgo.to/llms-full.txt": f"# x\n\n## From the Grave and Back\n\n- URL: {go}grave\n", go + "grave": moved + row(137) + row(138)}
            with mock.patch(__name__ + ".fetch", lambda u: reads[u]):
                find_moved(st, [gone])
            manga(st, [gone])
            assert sent == ["Chapter 137", "Chapter 138"] and page_of(st, gone) == go + "grave", (sent, st)
        # the site that's ahead: found by its address, its new chapter's card once, not again from the usual site or the next one; a series that doesn't fit is left out
        a, sp, sl = "https://manga-lc.net/manga/some-hero-ไทย/", "https://speed-manga.net/manga/some-hero/", "https://www.slowmanga.net/manga/some-hero/"
        st, sent, reads = {a: ["10"]}, [], {a: nums(10), sp: nums(9, 10), sl: nums(400), "https://comicgo.to/comic/some-hero": ""}
        def round_():
            st["others_read"] = 0
            manga(st, [a])
            find_others(st, [a])
            read_ahead(st, [a])
        with mock.patch(__name__ + ".get", lambda u: reads[u]), mock.patch(__name__ + ".cover", lambda u: (None, None)), mock.patch(__name__ + ".prefetch", lambda u: None), \
                mock.patch(__name__ + ".notify", lambda title, msg, links, *x: sent.append((msg, x[-1])) or True), mock.patch("builtins.print"):
            round_()
            assert st["others"][a][1] == [sp] and not sent, (st, sent)
            reads[sp] = nums(9, 10, 11)
            round_()
            round_()
            assert sent == [("Chapter 11", "https://s.net/11")] and st["ahead"][a] == [11, sp], (sent, st)
            reads[a] = nums(10, 11)
            round_()
            assert len(sent) == 1 and "11" in st[a], (sent, st)
            reads[a] = nums(10, 11, 12)
            reads[sp] = nums(11, 12, 500)
            round_()
            assert [m for m, _ in sent] == ["Chapter 11", "Chapter 12"], sent
        # a site that stopped answering halfway: its unread pages are given up at once, the ones already read still count
        done = Future()
        done.set_result("page")
        with mock.patch.dict(EARLY, {"https://slow.net/a": Future(), "https://slow.net/b": done}), mock.patch(__name__ + ".SLOW", {"slow.net"}):
            assert get("https://slow.net/b") == "page"
            try:
                get("https://slow.net/a")
                assert False
            except TimeoutError:
                pass
        # a series that can't be read: said once, after a day, and again only if it came back in between
        sent, clock, page_now = [], [1e9], ["", "", "", page, "", ""]
        with mock.patch(__name__ + ".get", lambda u: page_now[0]), mock.patch(__name__ + ".cover", lambda u: (None, None)), mock.patch("builtins.print"), \
                mock.patch("time.time", lambda: clock[0]), mock.patch(__name__ + ".notify", lambda title, *a: sent.append(title) or True):
            st, told = {"https://x.net/manga/a/": ["c-1", "c-2"]}, []
            while page_now:
                manga(st, ["https://x.net/manga/a/"])
                told.append(len(sent)); clock[0] += 90000; page_now.pop(0)
        assert told == [0, 1, 1, 1, 1, 2] and st["https://x.net/manga/a/"] == ["c-1", "c-2"], told
        # WEBTOON's count never goes down: its feed coming back short (4) or empty for one check doesn't get Chapter 5's card sent again
        twin, feeds = "https://www.webtoons.com/th/x/y/list?title_no=1", [{"EP.5": 5.0}, {"EP.4": 4.0}, {"EP.5": 5.0}, {}, {"EP.6": 6.0}]
        st, sent = {"https://x.net/manga/a/": ["c-1", "c-2"], "webtoon_app": {twin: 5}}, []
        with mock.patch.dict(WEBTOON_TWINS, {"https://x.net/manga/a/": twin}), mock.patch.dict(WEBTOON_LOCKED, {"1": 0}), \
                mock.patch(__name__ + ".webtoon_chapters", lambda u, s: feeds.pop(0)), mock.patch(__name__ + ".get", lambda u: page), \
                mock.patch(__name__ + ".cover", lambda u: (None, None)), mock.patch(__name__ + ".notify", lambda title, msg, links, *a: sent.append(msg) or True), \
                mock.patch("builtins.print"):
            for _ in range(5):
                manga(st, ["https://x.net/manga/a/"])
        assert sent == ["Chapter 6"] and st["webtoon_app"][twin] == 6, (sent, st)
        # the state is saved whole, through a copy that doesn't stay
        with tempfile.TemporaryDirectory() as tmp, mock.patch(__name__ + ".STATE", Path(tmp, "s.json")):
            save({"anime": ["1:5"], "ชื่อ": {"a": 1}})
            save({"anime": ["1:5", "1:6"], "ชื่อ": {"a": 1}})
            assert json.loads(Path(tmp, "s.json").read_text(encoding="utf-8"))["anime"] == ["1:5", "1:6"] and os.listdir(tmp) == ["s.json"], os.listdir(tmp)
        # a line that would stop every check is skipped: a site's home page in urls.txt, an impossible time in thai_times.txt
        with tempfile.TemporaryDirectory() as tmp, mock.patch(__name__ + ".HERE", Path(tmp)), mock.patch("builtins.print"):
            Path(tmp, "urls.txt").write_text("https://x.net\nhttps://x.net/\nhttps://x.net/manga/a/\nhttps://www.webtoons.com/th/x/y/list?title_no=1\n", encoding="utf-8")
            assert tracked() == ["https://x.net/manga/a/", "https://www.webtoons.com/th/x/y/list?title_no=1"], tracked()
            Path(tmp, "thai_times.txt").write_text("1 | Muse Thailand | Sun | 25:00\n2 | Muse Thailand | Sun | 23.30\n3 | Netflix | - | -\n", encoding="utf-8")
            assert thai_times() == {2: ("Muse Thailand", "Sun", "23:30", 0), 3: ("Netflix", None, None, 0)}, thai_times()
        print("ok")
    elif sys.argv[1:] == ["ping"]:
        # test: one Webtoon card of each kind, built the same way as real alerts
        for url, no in (("https://m.webtoons.com/th/fantasy/zodiac-girls/list?title_no=9274", "9274"),
                        ("https://www.webtoons.com/th/action/dead-mansion/list?title_no=6865", "6865")):
            ep = max(int(c[3:]) for c in webtoon(url))
            title, image = cover(url)
            if no in WEBTOON_SERIES_PAGE:
                kind, text, tap = "series page", f"EP.{ep}\nlinewebtoon://episodeList/webtoon?titleNo={no}", WEBTOON_APP + no
            else:
                kind, text, tap = f"opens EP.{ep}", f"EP.{ep}\nlinewebtoon://viewer/webtoon?titleNo={no}&episodeNo={ep}", f"{WEBTOON_APP}{no}&e={ep}"
            print(f"{title}: card opens {tap}")
            notify(f"New chapter: {title} (test: {kind})", f"EP.{ep}", text, image, tap)
    elif sys.argv[1:] == ["richmenu"]:
        setup_richmenu()
    elif sys.argv[1:] == ["sites"]:
        # can this machine read each anime source? (ordinary requests; a bot check counts as unreadable)
        for name, url in (("animegojo", GOJO + "/"), ("suba-anime", OTHER_PAGES[213657]), ("sm-anime", SM + "/"), ("animeruka", "https://animeruka.com/"),
                          ("animeruka feed", "https://animeruka.com/feed/?post_type=episodes")):
            try:
                page = get(url)
                title = (re.search(r"<title>([^<]*)", page) or [None, "?"])[1].strip()
                check = "Just a moment" in page or "cf-browser-verification" in page
                print(f"sites {name}: {'BOT CHECK' if check else 'readable'} ({len(page)} bytes) {title[:60]}")
            except Exception as e:
                print(f"sites {name}: FAILED {e}")
        for name, url in FEEDS.items():
            try:
                page = read_feed(url)
                print(f"sites {name} via read_feed: readable feed ({len(page)} bytes)")
            except Exception as e:
                print(f"sites {name} via read_feed: FAILED {type(e).__name__}: {e}")
    elif sys.argv[1:] == ["f1check"]:
        # LINE checks the F1 cards (the latest race's results, standings and a live card) without sending anything
        token = os.environ["LINE_TOKEN"]
        try:  # and how many of this month's messages are left (LINE's free plan: 300 a month)
            line_get = lambda path: json.loads(urllib.request.urlopen(urllib.request.Request(
                f"https://api.line.me/v2/bot/{path}", headers={"Authorization": f"Bearer {token}"}), timeout=20).read())
            limit, used = line_get("message/quota"), line_get("message/quota/consumption")["totalUsage"]
            print(f"LINE messages this month: {used} used" + (f" of {limit['value']}, {limit['value'] - used} left" if limit.get("type") == "limited" else " (no limit)"))
            # last month's, from LINE's daily counts (Japan time days): the kinds that count toward the limit (replies don't)
            day = datetime.now(timezone(timedelta(hours=9))).replace(day=1) - timedelta(days=1)
            days = [day.replace(day=d) for d in range(1, day.day + 1)]
            counts = [line_get(f"insight/message/delivery?date={d:%Y%m%d}") for d in days]
            paid = ("broadcast", "targeting", "apiBroadcast", "apiPush", "apiMulticast", "apiNarrowcast")
            print(f"LINE messages in {day:%B %Y}: {sum(c.get(k) or 0 for c in counts for k in paid)}"
                  + ("" if all(c.get("status") == "ready" for c in counts) else " (some days not counted by LINE)"))
        except Exception as e:
            print(f"FAIL LINE quota: {e}", file=sys.stderr)
        s = [x for x in json.loads(get(f"{OPENF1}/sessions?session_name=Race&year={datetime.now(THAI).year}"))
             if datetime.fromisoformat(x["date_end"]) < datetime.now(THAI)][-1]
        key = s["session_key"]
        drivers = {d["driver_number"]: {**d, "year": s.get("year")} for d in json.loads(get(f"{OPENF1}/drivers?session_key={key}"))}
        meeting = json.loads(get(f"{OPENF1}/meetings?meeting_key={s['meeting_key']}"))[0]
        when = datetime.fromisoformat(s["date_start"]).astimezone(THAI).strftime("%a %d %b %Y · %H:%M")
        rows = f1_rows(json.loads(get(f"{OPENF1}/session_result?session_key={key}")), drivers)
        sample = "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx21-ELSYx3yMPcKM.jpg"
        cards = {"anime card": {"type": "flex", "altText": "check", "contents": card("New episode: One Piece (Fall 2026, TV)",
                                                                                   "Episode 01/?\nNetflix · 15 Oct 2026 22:30", sample, "https://www.youtube.com/")},
                 "manga card": {"type": "flex", "altText": "check", "contents": card("New chapter: Reality Quest", "ตอนที่ 225", sample, "https://example.com/")},
                 "results": {"type": "flex", "altText": "check", "contents": f1_card(meeting, "Race", when, rows, key,
                             gains={d.get("driver_number"): (-1) ** i * (i % 4) for i, (_, d, _) in enumerate(rows)})},
                 "updated results": {"type": "flex", "altText": "check", "contents": f1_card(meeting, "Race · Updated", when, rows, key,
                                     "RESULT CHANGED AFTER THE RACE", [(rows[2][1], 3, 1, 7), (rows[0][1], 1, 3, -10), (rows[12][1], 13, 10, 1)])},
                 "starting grid": {"type": "flex", "altText": "check", "contents": f1_grid_card(
                     meeting, s, [{"driver_number": d.get("driver_number"), "position": i + 1} for i, (_, d, _) in enumerate(rows[:2] + rows[3:6] + rows[2:3] + rows[6:])],
                     drivers, {d.get("driver_number"): i + 1 for i, (_, d, _) in enumerate(rows)}, key)},
                 "live": {"type": "flex", "altText": "check", "contents": f1_live_card(meeting, "Race", when)},
                 "no times": {"type": "flex", "altText": "check", "contents": f1_no_timing_card(meeting, "Practice 1", when, key)}}
        captured, line_send = [], lambda token, message: captured.append(message) or True   # module level: f1_standings now captures instead of sending
        f1_standings({}, token, s, meeting)
        cards["standings"] = captured[0]
        F1_MAX = 0  # as if nothing fitted: the drivers' table at its plainest (f1_standings_card's plain=3), for LINE to check too
        f1_standings({}, token, s, meeting)
        cards["standings, plainest rows"] = captured[1]
        for name, message in cards.items():
            req = urllib.request.Request("https://api.line.me/v2/bot/message/validate/broadcast",
                                         data=json.dumps({"messages": [message]}, separators=(",", ":")).encode(),
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=30)
                print(f"f1check {name}: LINE accepts it ({len(json.dumps(message, separators=(',', ':')))} bytes)")
            except urllib.error.HTTPError as e:
                print(f"f1check {name}: LINE refused it: {e.read()[:600]}")
    else:
        main()
