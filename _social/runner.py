"""Pixel Punk Studio social publisher: publishes the scheduled Pinterest pins, Instagram posts and TikTok carousels
that are due (TikTok: sent to the account's inbox as a draft; the user adds a sound and the AI label, then posts).

Runs on GitHub every 15 minutes (.github/workflows/social.yml) so the PC can be off; the PC's scripts/social.py
plans, renders and schedules, and imports this file for the shared rules. Everything it needs is in this
repository: content.yaml (texts), state.json (status, planned and published times, links), the images under
media/. Missed slots are re-planned first (catch_up), never published in a burst.

Secrets (GitHub repository secrets; on the PC, the Windows variables in LOCAL_NAMES): PINTEREST_APP_ID,
PINTEREST_APP_SECRET, PINTEREST_REFRESH_TOKEN, PINTEREST_SANDBOX_TOKEN, META_PAGE_TOKEN, IG_USER_ID,
TIKTOK_CLIENT_KEY, TIKTOK_CLIENT_SECRET, TIKTOK_REFRESH_TOKEN.

    python _social/runner.py            publish what is due (and re-plan what was missed)
    python _social/runner.py --check    connections only, nothing published
    python _social/runner.py --boards   save up to 2 published pins to topic boards they miss (--dry: list only);
                                        new pins are no longer saved there automatically (TOPIC_SAVES)
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

HERE = Path(__file__).resolve().parent
SITE = HERE.parent  # the website repository
CONTENT, STATE, LOG = HERE / "content.yaml", HERE / "state.json", HERE / "log.txt"
SITE_URL = "https://pixelpunkstudio.shop/"
TZ = ZoneInfo("America/New_York")
# A daily cap, hours apart, a book not twice in a row (same ideas as the Big Bang Pixels scheduler). New York hours,
# picked to fall in the afternoon and evening in Switzerland.
RULES = {
    # Pinterest stopped showing our pins 20 Nov to 6 Dec 2026 after days of 4 to 5 pins plus instant extra-board saves
    # through the API. Since 2026-12-08 (user): fewer, more useful pins: 1 a day at most, regular pins on Mon, Wed, Fri
    # and Sun only (4 a week); a new book's own pins (cover, inside, free page; first pin under LAUNCH_DAYS days ago)
    # may also take Tue, Thu and Sat, so every new book gets pinned when it goes live.
    "pinterest": {"times": ["14", "8", "20", "11", "17"], "per_day": 1, "gap_hours": 5, "same_book_days": 4,
                  "days": [0, 2, 4, 6], "launch_days": [1, 3, 5]},
    "instagram": {"times": ["12", "9", "13"], "per_day": 1, "gap_hours": 4, "same_book_days": 6, "every_days": 1},
    # inbox drafts: they land in the Swiss afternoon (11:00 NY = 17:00 CH) so the user can post them that evening
    "tiktok": {"times": ["11", "10", "12"], "per_day": 1, "gap_hours": 4, "same_book_days": 2, "every_days": 1},
}
# Saving each new pin to 2 more topic boards within seconds (API) is the suspected trigger of the Nov-Dec 2026 hold,
# so it is off (user, 2026-12-08); `--boards` still does it by hand, a few at a time. The bot no longer creates boards.
TOPIC_SAVES = False
LAUNCH_KINDS = ("book cover", "peek inside", "free printable", "mini challenge", "book photo")  # last two: social/launches.yaml
LAUNCH_DAYS = 30


def launch_pin(k: str, day: dt.date, st: dict, its: dict) -> bool:
    """A new book's own pin: a cover, inside or free-page pin of a book (one with a cover pin, so not a holiday
    printable) whose first pin went out, or is planned, less than LAUNCH_DAYS days before `day` (or not at all yet)."""
    it = its[k]
    if it.get("kind") not in LAUNCH_KINDS or f"pin-{it['book']}-cover" not in its:
        return False
    firsts = [when_of(s).date() for j, s in st.items() if j != k and its.get(j, {}).get("book") == it["book"]
              and its[j].get("platform") == "pinterest" and s.get("status") in ("scheduled", "published") and when_of(s)]
    return not firsts or (day - min(firsts)).days < LAUNCH_DAYS
GRACE = dt.timedelta(hours=8)  # a slot found this late is still published, late; later = missed (GitHub runs can be ~7 h apart)
LATE_SECOND = dt.timedelta(hours=1)  # a second due item this late goes out in the same run (catch-up after slow runs)
LOCAL_NAMES = {"PINTEREST_APP_ID": "PINTEREST_PPS_APP_ID", "PINTEREST_APP_SECRET": "PINTEREST_PPS_APP_SECRET",
               "PINTEREST_SANDBOX_TOKEN": "PINTEREST_PPS_SANDBOX_TOKEN", "META_PAGE_TOKEN": "META_PAGE_TOKEN_PIXELPUNK",
               "IG_USER_ID": "IG_USER_ID_PIXELPUNK", "TIKTOK_CLIENT_KEY": "TIKTOK_CLIENT_KEY_PIXELPUNK",
               "TIKTOK_CLIENT_SECRET": "TIKTOK_CLIENT_SECRET_PIXELPUNK",
               "TIKTOK_REFRESH_TOKEN": "TIKTOK_REFRESH_TOKEN_PIXELPUNK"}


def secret(name: str) -> str:
    v = os.environ.get(name, "")
    if not v and sys.platform == "win32":  # on the PC
        if name == "PINTEREST_REFRESH_TOKEN":
            p = Path.home() / ".pixelpunk" / "pinterest.json"
            v = json.loads(p.read_text(encoding="utf-8")).get("refresh_token", "") if p.exists() else ""
        else:
            import winreg
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as h:
                    v = winreg.QueryValueEx(h, LOCAL_NAMES.get(name, name))[0]
            except OSError:
                pass
    return v.strip()


def log(msg: str):
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{dt.datetime.now(TZ):%Y-%m-%d %H:%M} NY  {msg}\n")


def items() -> dict:
    return {i["key"]: i for i in yaml.safe_load(CONTENT.read_text(encoding="utf-8"))["items"]}


def load_state() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}


def save_state(st: dict):
    STATE.write_text(json.dumps(st, indent=2, ensure_ascii=False), encoding="utf-8")


def images_of(it: dict) -> list[Path]:
    if it["platform"] == "instagram" and not it.get("images"):  # its own list: mystery and quiz posts (3 to 10 slides)
        return [SITE / "media" / "social" / "instagram" / f"{it['key']}-{n}.jpg" for n in (1, 2, 3)]
    if it["platform"] in ("tiktok", "instagram"):
        return [SITE / f for f in it["images"]]
    return [SITE / it["image"]] if it.get("image") else [SITE / "media" / "social" / "pins" / f"{it['key']}.jpg"]


def when_of(s: dict) -> dt.datetime | None:
    """The moment an item went out (published) or is planned (scheduled), in New York time."""
    v = s.get("published_at") or s.get("when")
    try:
        return dt.datetime.fromisoformat(v).astimezone(TZ) if v else None
    except ValueError:
        return None


# ---------------------------------------------------------------- slots

def assign(platform: str, keys: list[str], st: dict, its: dict, earliest: dt.datetime | None = None,
           salt: dict | None = None) -> dict:
    """Date and time for each key: earliest day that keeps the daily cap, the gap and the book spacing, within
    the item's season, at one of the platform's hours with a minute that looks human (stable per item).
    Published and scheduled items both count, so a catch-up never crowds a day. `earliest`: first allowed moment
    (default: tomorrow); `salt` ({key: text}) changes an item's minute when it is moved after a missed day."""
    r = RULES[platform]
    taken, books = {}, {}  # day -> [datetimes], day -> {book}
    for k, s in st.items():
        if k in keys or its.get(k, {}).get("platform") != platform:
            continue
        if s.get("status") in ("scheduled", "published") and when_of(s):
            t = when_of(s)
            taken.setdefault(t.date(), []).append(t)
            books.setdefault(t.date(), set()).add(its[k]["book"])
    out = {}
    now = dt.datetime.now(TZ)
    earliest = earliest or dt.datetime.combine(now.date() + dt.timedelta(days=1), dt.time(0), tzinfo=TZ)
    for k in sorted(keys, key=lambda k: (its[k].get("priority", 9), k)):
        it = its[k]
        d = max(earliest.date(), dt.date.fromisoformat(str(it["start"])) if it.get("start") else earliest.date())
        until = dt.date.fromisoformat(str(it["until"])) if it.get("until") else None
        minute = hashlib.sha256((k + (salt or {}).get(k, "")).encode()).digest()[0] % 60
        while True:
            if until and d > until:
                out[k] = None
                break
            near = [d + dt.timedelta(days=x) for x in range(-r["same_book_days"] + 1, r["same_book_days"])]
            spaced = all(it["book"] not in books.get(x, set()) for x in near)
            if platform in ("instagram", "tiktok") and taken:
                spaced = spaced and all(abs((d - x).days) >= r.get("every_days", 1) for x in taken)
            if r.get("days") and d.weekday() not in r["days"]:  # a rest day: only a new book's own pins
                spaced = spaced and d.weekday() in r.get("launch_days", []) and launch_pin(k, d, st, its)
            if len(taken.get(d, [])) < r["per_day"] and spaced:
                slot = next((t0 for t0 in (dt.datetime(d.year, d.month, d.day, int(h), minute, tzinfo=TZ) for h in r["times"])
                             if t0 >= earliest and all(abs(t0 - t) >= dt.timedelta(hours=r["gap_hours"])
                                                       for t in taken.get(d, []))), None)
                if slot:
                    taken.setdefault(d, []).append(slot)
                    books.setdefault(d, set()).add(it["book"])
                    out[k] = slot
                    break
            d += dt.timedelta(days=1)
    return out


def catch_up(st: dict, its: dict, now: dt.datetime) -> list[str]:
    """Items whose time passed while nothing ran: each missed item moves to the next free slot (same rules: daily cap,
    gap, book spacing, season), around the items already planned. Upcoming items keep their dates (until 2026-11-09
    they were re-planned together with the missed ones, which moved calendar dates without a trace). Past its
    season: expired."""
    moved = []
    for platform in RULES:
        sched = [k for k, s in st.items() if s.get("status") == "scheduled" and its.get(k, {}).get("platform") == platform
                 and when_of(s)]
        missed = [k for k in sched if when_of(st[k]) < now - GRACE]
        if not missed:
            continue
        stamp = now.strftime("%Y%m%d%H")
        slots = assign(platform, missed, st, its, earliest=now + dt.timedelta(minutes=20),
                       salt={k: stamp for k in missed})
        for k in missed:
            s, old = st[k], st[k]["when"]
            s.setdefault("first_planned", old)
            s.setdefault("history", []).append({"missed": old, "noticed": now.isoformat(timespec="minutes"),
                                                "moved_to": slots[k].isoformat() if slots.get(k) else None})
            if slots.get(k):
                s["when"] = slots[k].isoformat()
                s["moves"] = s.get("moves", 0) + 1
                log(f"missed {k} ({old[:16]}) -> moved to {slots[k]:%Y-%m-%d %H:%M}")
            else:
                s.update(status="expired", note="missed and its season is over")
                log(f"missed {k} ({old[:16]}) -> expired (season over)")
            moved.append(k)
    return moved


# ---------------------------------------------------------------- Pinterest

PIN_API = {False: "https://api.pinterest.com/v5", True: "https://api-sandbox.pinterest.com/v5"}
_pin_token = {}


def pin_tokens() -> list[tuple[str, bool]]:
    """Tokens to try, in order: the sign-in token (renewed from the refresh token), then the app's Sandbox token,
    which publishes real pins while the app is on trial access."""
    out = []
    if "oauth" not in _pin_token and secret("PINTEREST_REFRESH_TOKEN"):
        basic = base64.b64encode(f"{secret('PINTEREST_APP_ID')}:{secret('PINTEREST_APP_SECRET')}".encode()).decode()
        r = requests.post(PIN_API[False] + "/oauth/token", timeout=30,
                          headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
                          data={"grant_type": "refresh_token", "refresh_token": secret("PINTEREST_REFRESH_TOKEN")})
        _pin_token["oauth"] = r.json().get("access_token", "") if r.ok else ""
    if _pin_token.get("oauth"):
        out.append((_pin_token["oauth"], False))
    if secret("PINTEREST_SANDBOX_TOKEN"):
        out.append((secret("PINTEREST_SANDBOX_TOKEN"), True))
    return out


def pin_call(method: str, path: str, **kw) -> dict:
    errors = []
    for token, sandbox in pin_tokens():
        r = requests.request(method, PIN_API[sandbox] + path, timeout=60, headers={"Authorization": f"Bearer {token}"}, **kw)
        if r.ok:
            return r.json() if r.text else {}
        errors.append(f"{'sandbox' if sandbox else 'sign-in'} {r.status_code}: {r.text[:200]}")
    raise RuntimeError(f"{method} {path}: " + " | ".join(errors or ["no Pinterest token"]))


# Each pin goes to its main board (content.yaml `board`), then is saved to up to two topic boards (`also` in
# content.yaml, else topic_boards()). Missing boards are created with these descriptions; empty ones are filled in.
BOARD_INFO = {
    "Art Lover Activities & Gift Ideas": "Art word searches, free printables and gift ideas for art lovers and museum goers: "
                                         "famous paintings, great painters and art history fun facts in large print.",
    "Vintage Recipes & Baking Gift Ideas": "Old-fashioned recipes, vintage baking and gift ideas for bakers and "
                                           "seniors: large print recipe word searches with 1910 recipes in cups "
                                           "and grams, free printables and kitchen fun facts.",
    "Book Lover Activities & Gift Ideas": "Gift ideas and activities for book lovers and readers: large print word "
                                          "searches about great authors and classic novels, famous quotes and "
                                          "literary fun facts, free printables.",
    "Opera & Classical Music Gift Ideas": "Gift ideas and activities for opera and classical music lovers: large "
                                          "print word searches about great composers, famous arias and music "
                                          "history fun facts, free printables.",
    "Word Search Puzzle Books": "Large print word search puzzle books for adults, seniors and teens: cozy, seasonal and "
                                "holiday themes, one puzzle per page, solutions included. Gift ideas for puzzle lovers.",
    "Cozy Activities for Adults": "Cozy, relaxing activities for adults and seniors: word search tips, bold and easy "
                                  "coloring, sudoku and slow-living ideas for calm evenings at home.",
    "Free Printable Puzzles": "Free printable word search puzzles and activity pages to download and print at home on "
                              "letter paper: large print, holiday and seasonal themes, answer keys included.",
    "Kids Coloring & Activity Books": "Coloring books and word searches for kids: cute animals and bugs with fun facts, "
                                      "bold easy lines, free printable pages. Screen-free fun for preschool and school ages.",
    "Christmas Activities & Gift Ideas": "Christmas word searches, holiday coloring pages and free printables, plus cozy "
                                         "stocking stuffer ideas for puzzle lovers, adults and seniors.",
    "Thanksgiving Activities": "Thanksgiving word searches and free printable activities for the whole family: games "
                               "for the kids' table, seniors and a cozy holiday afternoon.",
    "Fall Activities": "Autumn word searches, fall printables and cozy activities for crisp evenings: apple picking, "
                       "harvest and pumpkin season puzzles.",
    "Winter Activities & Hygge": "Cozy winter activities and hygge ideas: snowy day word searches, candlelit puzzle "
                                 "evenings and calm indoor fun for adults and seniors.",
    "Spring Activities": "Spring word searches and printable activities: gardens, blossoms and picnics.",
    "Summer Activities": "Summer word searches and printable activities for long sunny days, road trips and the beach.",
    "Valentine's Day Gift Ideas": "Valentine's Day gift ideas for puzzle lovers: romantic sudoku and cozy activities to share.",
    "Retirement Gift Ideas": "Retirement gift ideas and activities for a happy, active retirement: large print puzzles, "
                             "hobbies and travel.",
    "Bug & Insect Activities for Kids": "Bug and insect coloring pages, word searches and fun facts for kids: ladybugs, "
                                        "bees and butterflies. Screen-free activities for preschool and homeschool.",
    "Farm Animal Activities for Kids": "Farm animal coloring pages, word searches and fun facts for kids: cows, pigs, "
                                       "chicks and life on the farm. Screen-free activities for preschool and homeschool.",
    "Large Print Activities for Seniors": "Large print word searches, bold and easy coloring and brain games for "
                                          "seniors and anyone who wants easy-to-read puzzles. Tips for low vision readers.",
}
TOPICS = [  # (words in the pin's key or book, topic board), first matches first
    (("christmas",), "Christmas Activities & Gift Ideas"), (("thanksgiving",), "Thanksgiving Activities"),
    (("fall-",), "Fall Activities"), (("winter", "hygge", "snowy"), "Winter Activities & Hygge"),
    (("spring",), "Spring Activities"), (("summer",), "Summer Activities"),
    (("sudoku-of-love", "valentine"), "Valentine's Day Gift Ideas"), (("retirement",), "Retirement Gift Ideas"),
    (("bug",), "Bug & Insect Activities for Kids"), (("farm",), "Farm Animal Activities for Kids"),
    (("art-lovers",), "Art Lover Activities & Gift Ideas"),
    (("vintage-recipe", "gingerbread"), "Vintage Recipes & Baking Gift Ideas"),
    (("literature-lovers",), "Book Lover Activities & Gift Ideas"),
    (("opera-lovers",), "Opera & Classical Music Gift Ideas"),
]
SENIORS = "Large Print Activities for Seniors"
_boards = {}


def topic_boards(it: dict) -> list[str]:
    """Up to two topic boards for a pin besides its main board: the season or holiday, then seniors for large print
    content outside the kids board."""
    if "also" in it:
        return [b for b in it["also"] if b != it["board"]][:2]
    words = f"{it['key']} {it.get('book', '')}"
    out = [b for keys, b in TOPICS if any(w in words for w in keys)][:1]
    text = f"{it['title']} {it.get('description', '')}".lower()
    if it["board"] != "Kids Coloring & Activity Books" and ("senior" in text or "large print" in text):
        out.append(SENIORS)
    return [b for b in out if b != it["board"]][:2]


def board_id(name: str) -> str:
    """The board's id; an empty description is filled. A missing board is an error: boards are made by hand in
    Pinterest since 2026-12-08 (the bot creating boards was part of the burst before the Nov-Dec 2026 hold)."""
    if not _boards:
        for b in pin_call("GET", "/boards", params={"page_size": 100}).get("items", []):
            _boards[b["name"]] = b
    b = _boards.get(name)
    desc = BOARD_INFO.get(name, "")
    if not b:
        raise RuntimeError(f"board '{name}' does not exist on Pinterest: create it by hand first")
    elif desc and not b.get("description"):
        b["description"] = desc
        pin_call("PATCH", f"/boards/{b['id']}", json={"description": desc})
        log(f"board description added: {name}")
    return b["id"]


def save_to_topics(it: dict, s: dict):
    """Saves a published pin to its topic boards not done yet; the boards it reached go to state (`boards`)."""
    pin = s["url"].rstrip("/").rsplit("/", 1)[-1]
    done = s.setdefault("boards", [it["board"]])
    for name in topic_boards(it):
        if name in done:
            continue
        try:
            pin_call("POST", f"/pins/{pin}/save", json={"board_id": board_id(name)})
            done.append(name)
            log(f"saved {it['key']} to {name}")
        except Exception as e:
            s["board_error"] = str(e)[:300]
            log(f"FAILED saving {it['key']} to {name}: {str(e)[:200]}")


def publish_pin(it: dict) -> str:
    data = base64.b64encode(images_of(it)[0].read_bytes()).decode()
    made = pin_call("POST", "/pins", json={
        "board_id": board_id(it["board"]), "title": it["title"][:100], "description": it["description"][:500],
        "link": it["link"], "alt_text": it.get("alt", "")[:500],
        "media_source": {"source_type": "image_base64", "content_type": "image/jpeg", "data": data}})
    return f"https://www.pinterest.com/pin/{made['id']}/"


# ---------------------------------------------------------------- Instagram (Graph API, page token)

def graph(method: str, path: str, **params) -> dict:
    params["access_token"] = secret("META_PAGE_TOKEN")
    r = requests.request(method, "https://graph.facebook.com/v21.0" + path, data=params if method == "POST" else None,
                         params=params if method == "GET" else None, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")
    return r.json()


def ig_urls(it: dict) -> list[str]:
    return [SITE_URL + f.relative_to(SITE).as_posix() for f in images_of(it)]


def publish_ig(it: dict) -> str:
    ig = secret("IG_USER_ID")
    urls = ig_urls(it)
    for u in urls:  # the slides must be online (they are published with the website)
        requests.head(u, timeout=30).raise_for_status()
    children = [graph("POST", f"/{ig}/media", image_url=u, is_carousel_item="true")["id"] for u in urls]
    box = graph("POST", f"/{ig}/media", media_type="CAROUSEL", children=",".join(children), caption=it["caption"])["id"]
    for _ in range(30):
        if graph("GET", f"/{box}", fields="status_code").get("status_code") == "FINISHED":
            break
        time.sleep(4)
    media = graph("POST", f"/{ig}/media_publish", creation_id=box)["id"]
    return graph("GET", f"/{media}", fields="permalink").get("permalink", media)


# ---------------------------------------------------------------- TikTok (Content Posting API, inbox drafts)
# The app has video.upload only: carousels go to the creator's inbox (post_mode MEDIA_UPLOAD); TikTok then lets the
# user add a sound, the "AI-generated content" label and post. Photos are pulled from pixelpunkstudio.shop (a URL
# property verified in the TikTok developer portal). Access tokens last a day: one is made from the refresh token
# (valid a year, to 2027-10) on every run.

TT_API = "https://open.tiktokapis.com/v2"


def tt_token() -> str:
    r = requests.post(f"{TT_API}/oauth/token/", timeout=30, data={
        "client_key": secret("TIKTOK_CLIENT_KEY"), "client_secret": secret("TIKTOK_CLIENT_SECRET"),
        "grant_type": "refresh_token", "refresh_token": secret("TIKTOK_REFRESH_TOKEN")})
    j = r.json()
    if "access_token" not in j:
        raise RuntimeError(f"TikTok token refresh failed: {str(j)[:200]}")
    if j.get("refresh_token") and j["refresh_token"] != secret("TIKTOK_REFRESH_TOKEN"):
        log("TikTok issued a NEW refresh token: store it again (Windows variable + GitHub secret)")
    return j["access_token"]


def tt_call(token: str, path: str, body: dict) -> dict:
    r = requests.post(f"{TT_API}{path}", json=body, timeout=60,
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"})
    j = r.json()
    if r.status_code >= 400 or j.get("error", {}).get("code", "ok") != "ok":
        raise RuntimeError(f"{path} -> {r.status_code}: {str(j.get('error', j))[:300]}")
    return j.get("data", {})


def publish_tt(it: dict) -> str:
    urls = [SITE_URL + f.relative_to(SITE).as_posix() for f in images_of(it)]
    for u in urls:  # the slides must be online (they are published with the website)
        requests.head(u, timeout=30).raise_for_status()
    token = tt_token()
    pid = tt_call(token, "/post/publish/content/init/", {
        "post_info": {"title": it["title"][:90], "description": it["caption"][:4000]},
        "source_info": {"source": "PULL_FROM_URL", "photo_cover_index": 0, "photo_images": urls},
        "post_mode": "MEDIA_UPLOAD", "media_type": "PHOTO"})["publish_id"]
    status = ""
    for _ in range(20):  # TikTok fetches the photos, then sends the draft to the inbox
        status = tt_call(token, "/post/publish/status/fetch/", {"publish_id": pid}).get("status", "")
        if status in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE") or status == "FAILED":
            break
        time.sleep(6)
    if status == "FAILED":
        raise RuntimeError(f"TikTok could not take the carousel (publish_id {pid})")
    return f"tiktok inbox draft {pid} ({status or 'processing'})"


# ---------------------------------------------------------------- run

def page_live(url: str) -> bool:
    try:
        return requests.head(url, timeout=20, allow_redirects=True).status_code == 200
    except requests.RequestException:
        return False


def run() -> bool:
    st, its = load_state(), items()
    now = dt.datetime.now(TZ)
    changed = bool(catch_up(st, its, now))
    for platform, publish in (("pinterest", publish_pin), ("instagram", publish_ig), ("tiktok", publish_tt)):
        due = sorted((when_of(s), k) for k, s in st.items() if s.get("status") == "scheduled"
                     and its.get(k, {}).get("platform") == platform and when_of(s) and now - GRACE <= when_of(s) <= now)
        if not due:
            continue
        # One item per platform per run, so nothing goes out in a burst. Exception (2026-11-09): when GitHub's runs come
        # hours apart, a second item already over an hour late goes out too, so one slow run doesn't push it to the 8 h
        # limit and another day. A third waits for the next run.
        picks = [due[0][1]] + [k for t, k in due[1:2] if t <= now - LATE_SECOND]
        for k in picks:
            s = st[k]
            if its[k].get("kind") in ("article", "article carousel") and not page_live(its[k]["link"]):
                log(f"waiting for {its[k]['link']} to be online before {k}")  # article written ahead, site not yet published
                continue
            try:
                url = publish(its[k])
                s.update(status="published", url=url, published_at=now.isoformat(timespec="minutes"))
                log(f"published {k} -> {url}" + (" (late, caught up)" if k != picks[0] else ""))
            except Exception as e:
                s.update(status="failed", error=str(e)[:300])
                log(f"FAILED {k}: {str(e)[:200]}")
            if platform == "pinterest" and s["status"] == "published" and TOPIC_SAVES:
                save_to_topics(its[k], s)
            changed = True
    if changed:
        save_state(st)
    return changed


def check():
    """Connections only: nothing is created or published."""
    for token, sandbox in pin_tokens():
        r = requests.get(PIN_API[sandbox] + "/user_account", headers={"Authorization": f"Bearer {token}"}, timeout=30)
        print(f"Pinterest {'sandbox' if sandbox else 'sign-in'} token:", r.status_code, r.json().get("username") if r.ok else r.text[:120])
    me = graph("GET", f"/{secret('IG_USER_ID')}", fields="username")
    print("Instagram:", me.get("username"))
    try:
        r = requests.get(f"{TT_API}/user/info/?fields=display_name", timeout=30,
                         headers={"Authorization": f"Bearer {tt_token()}"})
        print("TikTok:", r.json().get("data", {}).get("user", {}).get("display_name") or r.text[:120])
    except Exception as e:
        print("TikTok:", str(e)[:160])
    st = load_state()
    print("scheduled:", sum(1 for s in st.values() if s.get("status") == "scheduled"))


def fill_boards(dry: bool, limit: int = 2) -> bool:
    """Published pins that are not on all their topic boards yet: saves them there (dry: only lists them). By hand
    only, and at most `limit` pins a run (default 2), so it never becomes a burst again."""
    st, its = load_state(), items()
    changed, done_pins = False, 0
    for k, s in st.items():
        it = its.get(k, {})
        if it.get("platform") != "pinterest" or s.get("status") != "published" or not s.get("url"):
            continue
        todo = [b for b in topic_boards(it) if b not in s.get("boards", [it["board"]])]
        if todo:
            print(k, "->", ", ".join(todo))
            if not dry and done_pins < limit:
                done_pins += 1
                save_to_topics(it, s)
                changed = True
    if changed:
        save_state(st)
    return changed


if __name__ == "__main__":
    if "--check" in sys.argv:
        check()
    elif "--boards" in sys.argv:
        fill_boards(dry="--dry" in sys.argv)
    else:
        print("changed" if run() else "nothing due")
