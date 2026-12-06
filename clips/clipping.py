"""clipping.net posting (docs/CLIPPING_PLAN.md): ready Kick clips -> clip_posts on TikTok / YouTube accounts.

plan: today's slots (US time window) per clipping account, best ready clip of its campaign that no channel posted
(owner 06.12: one clip goes to one channel only, every channel gets its own clips). build: the kick template. publish: shorts.py through AdsPower. After publish
the operator gets the links to submit on clipping.net within the campaign's post window. stats: views via yt-dlp.
"""
import json
import logging
import os
import random
import re
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from clips import db, kick, planner, telegram, video

log = logging.getLogger(__name__)


def accounts(cfg) -> list[dict]:
    return [a for a in cfg["clipping"]["accounts"] if a.get("adspower_id")]


def account(cfg, nick) -> dict:
    for a in cfg["clipping"]["accounts"]:
        if a["nick"] == nick:
            return a
    raise SystemExit(f"clipping account {nick!r} not in config")


def camps_of(acc) -> list[str]:
    """An account posts for one campaign or several (a list: e.g. two bounties of one clipping.net campaign)."""
    c = acc["campaign"]
    return c if isinstance(c, list) else [c]


def campaign_order(con, acc) -> list[str]:
    """The account's campaigns, the one it posted for longest ago (or never) first: several campaigns take turns."""
    last = dict(con.execute("SELECT campaign, MAX(scheduled_at) FROM clip_posts WHERE account = ? AND state != 'failed' "
                            "GROUP BY campaign", (acc["nick"],)).fetchall())
    return sorted(camps_of(acc), key=lambda c: last.get(c) or "")


def clip_style(cfg, nick) -> dict | None:
    """The channel's own look (owner 06.12: no two channels alike): the account's `style` = a video.CLIP_STYLES
    index, else its place in the config. None (clipping.edit.enabled = false): the plain template."""
    if not cfg["clipping"].get("edit", {}).get("enabled", True):
        return None
    accs = cfg["clipping"]["accounts"]
    i = next((n for n, a in enumerate(accs) if a["nick"] == nick), 0)
    return video.CLIP_STYLES[accs[i].get("style", i) % len(video.CLIP_STYLES)]


def caption(camp: dict, hook: str, streamer: str) -> str:
    text = camp.get("caption", "{hook}").format(hook=hook, streamer=streamer).strip()
    tags = [t for t in camp.get("caption_tags", []) if t.lower() not in text.lower()]
    return " ".join([text, *tags]).strip()


def next_clip(con, camp: str, nick: str, skip=()):
    """Best ready clip of the campaign no channel posted: one clip, one channel (the same clip on several channels
    is reused content to YouTube). A failed post frees the clip for the other channels; skip = taken this run."""
    return con.execute(
        "SELECT k.* FROM kick_clips k WHERE k.state = 'ready' AND k.campaign = ? AND COALESCE(k.hook, '') != '' "
        "AND k.file_path IS NOT NULL "  # maintenance deletes a clip once a channel posted it
        "AND NOT EXISTS (SELECT 1 FROM clip_posts p WHERE p.clip_id = k.id AND (p.state != 'failed' OR p.account = ?)) "
        f"AND k.id NOT IN ({','.join('?' * len(skip))}) ORDER BY k.score DESC LIMIT 1", (camp, nick, *skip)).fetchone()


def plan(cfg, con, dry, now=None, rng=None, hot=None) -> list[dict]:
    """Today's slots in the posting window. hot = a campaign name (campaign-go): its accounts get
    hot_posts_per_account posts right now, hot_gap_minutes apart, outside the window and the daily limit."""
    now, rng = now or datetime.now(timezone.utc), rng or random.Random()
    k = cfg["clipping"]
    tz, out = ZoneInfo(k["timezone"]), []
    lo, hi = planner.day_bounds(now, tz)
    accs = [a for a in accounts(cfg) if not hot or hot in camps_of(a)]
    rng.shuffle(accs)
    taken = []  # a dry run inserts nothing: without this every channel would pick the same clip
    for a in accs:
        # owner: posts at random times (10:00 today, 15:00 tomorrow...); min_post_gap_hours (12, or the account's own:
        # sports channels post twice a day, 4 h apart) keeps the day's posts apart and stops hot mode from posting
        # right after a regular post
        gap = timedelta(hours=a.get("min_post_gap_hours", k.get("min_post_gap_hours", 12)))
        slot_rules = {**k, "min_gap_minutes": max(k["min_gap_minutes"], gap.total_seconds() // 60)}
        last = con.execute("SELECT MAX(MAX(scheduled_at), COALESCE(MAX(published_at), '')) FROM clip_posts"
                           " WHERE account = ? AND state != 'failed'" + ("" if hot else " AND scheduled_at < ?"),
                           (a["nick"], *(() if hot else (lo,)))).fetchone()[0]  # today's posts: pick_slot keeps the gap
        last = last and db.parse_iso(last)
        existing = [] if hot else [db.parse_iso(r[0]) for r in con.execute(
            "SELECT scheduled_at FROM clip_posts WHERE account = ? AND state != 'failed' AND scheduled_at >= ? "
            "AND scheduled_at < ?", (a["nick"], lo, hi))]
        picked = []  # a dry run inserts nothing, so the order alone would pick the same campaign twice
        for n in range(k["hot_posts_per_account"] if hot else a["daily_limit"] - len(existing)):
            clip, order = None, [hot] if hot else campaign_order(con, a)
            for name in [c for c in order if c not in picked] + [c for c in order if c in picked]:
                if clip := next_clip(con, name, a["nick"], taken):
                    break
            slot = clip and (now + timedelta(minutes=n * k["hot_gap_minutes"]) if hot else
                             planner.pick_slot(now, now.astimezone(tz).date(), existing, slot_rules, tz, rng))
            if not slot or (last and slot < last + gap):
                break
            picked.append(name)
            taken.append(clip["id"])
            camp = kick.campaign(cfg, name)
            item = {"account": a["nick"], "platform": a["platform"], "clip": clip["id"],
                    "local_time": slot.astimezone(tz).strftime("%H:%M"), "hook": clip["hook"]}
            if not dry:
                try:
                    with con:
                        item["post_id"] = con.execute(
                            "INSERT INTO clip_posts (clip_id, account, platform, campaign, scheduled_at, caption,"
                            " created_at) VALUES (?,?,?,?,?,?,?)",
                            (clip["id"], a["nick"], a["platform"], name, db.iso(slot),
                             caption(camp, clip["hook"], clip["streamer"]), db.now_iso())).lastrowid
                except sqlite3.IntegrityError:  # this account already had the clip (a failed post keeps its row)
                    continue
            existing.append(slot)
            if hot:
                last = slot
            out.append(item)
    for it in out:
        print(f"{it['account']:20} {it['platform']:8} {it['local_time']}  {it['clip']}  {it['hook']}")
    if not dry:
        build_planned(cfg, con)
    return out


def build_planned(cfg, con) -> dict:
    counts = {}
    for p in con.execute("SELECT p.*, k.file_path AS src, k.hook, k.streamer FROM clip_posts p "
                         "JOIN kick_clips k ON k.id = p.clip_id WHERE p.state = 'planned'").fetchall():
        out = cfg["data"] / "build" / f"clip_{p['id']}_{p['account']}.mp4"
        try:
            video.build_clip(p["src"], p["hook"], p["streamer"], cfg, out, seed=f"{p['account']}:{p['clip_id']}",
                             camp=kick.campaign(cfg, p["campaign"]), style=clip_style(cfg, p["account"]))
            state, fields = "built", {"file_path": str(out)}
        except Exception as e:  # noqa: BLE001
            log.warning("clip post %s build failed: %s", p["id"], e)
            state, fields = "failed", {"error": str(e)[:300]}
        counts[state] = counts.get(state, 0) + 1
        with con:
            con.execute(f"UPDATE clip_posts SET state = ?, {', '.join(f'{c} = ?' for c in fields)} WHERE id = ?",
                        (state, *fields.values(), p["id"]))
    log.info("clip build: %s", counts)
    return counts


def go(cfg, con, name, sources=(), approve=False, dry=False) -> dict:
    """campaign-go: a campaign just launched -> clips, hooks, posts on all its accounts right now.
    The budget of a good campaign is gone in a day or two, so nothing here waits for a timer."""
    from clips import shorts, vod
    camp = kick.campaign(cfg, name)
    camp["videos"] = [*camp.get("videos", []), *sources]  # this run only; config.toml is not touched
    if camp.get("source", "kick") == "video":
        vod.process(cfg, con, dry, only=name)
    else:
        kick.fetch(cfg, con, dry)
    kick.download(cfg, con, dry)
    approved = 0
    if approve and not dry:
        approved = vod.approve(con, [r[0] for r in con.execute(
            "SELECT id FROM kick_clips WHERE campaign = ? AND state = 'ready' AND COALESCE(hook, '') = '' "
            "AND COALESCE(title, '') != ''", (name,))])
    planned = plan(cfg, con, dry, hot=name)
    results = shorts.run_publish(cfg, con, dry)
    summary = {"approved": approved, "planned": len(planned), "published": results.count("published"),
               "failed": results.count("failed")}
    telegram.send(f"campaign-go {name}: одобрено {approved}, запланировано {summary['planned']}, "
                  f"вышло {summary['published']}, ошибок {summary['failed']}", dry=dry)
    return summary


def set_hook(con, clip_id, hook) -> None:
    """Operator's own hook for a clip (Kick titles are often junk); rebuilds nothing already built."""
    with con:
        if not con.execute("UPDATE kick_clips SET hook = ? WHERE id = ?", (hook.strip(), clip_id)).rowcount:
            raise SystemExit(f"clip {clip_id!r} not found")


def notify(cfg, con, dry, now=None) -> int:
    """Links the operator still has to submit on clipping.net: one message once the day's posts are all out
    (owner: not a message per post), grouped by campaign, with the window deadline. Failures alert on their own."""
    now = now or datetime.now(timezone.utc)
    if con.execute("SELECT 1 FROM clip_posts WHERE state IN ('planned', 'built')").fetchone():
        return 0  # the day's posts are still going out
    rows = con.execute("SELECT * FROM clip_posts WHERE state = 'published' AND notified_at IS NULL "
                       "AND submitted_at IS NULL ORDER BY campaign, published_at").fetchall()
    if not rows:
        return 0
    by_camp = {}
    for r in rows:
        by_camp.setdefault(r["campaign"], []).append(r)
    parts = []
    for camp, posts in by_camp.items():  # ponytail: >25 links of a campaign go in one list, split by hand then
        deadline = min(db.parse_iso(p["published_at"]) for p in posts) + timedelta(
            hours=kick.campaign(cfg, camp)["post_window_hours"])
        left = max(0, int((deadline - now).total_seconds() // 3600))
        parts.append(f"кампания {camp}: {len(posts)} ссылок (осталось ~{left} ч)\n"
                     + "\n".join(p["post_url"] for p in posts))
    if telegram.send("clipping.net, все посты дня вышли, сабмитни:\n\n" + "\n\n".join(parts), dry=dry) and not dry:
        with con:
            con.executemany("UPDATE clip_posts SET notified_at = ? WHERE id = ?",
                            [(db.now_iso(), r["id"]) for r in rows])
    return len(rows)


def youtube_views(url: str, key: str) -> int | None:
    """YouTube Data API (a server's yt-dlp gets "sign in, not a bot"). None: gone, not public or the API failed."""
    m = re.search(r"(?:shorts/|youtu\.be/|v=)([\w-]{11})", url)
    q = urllib.parse.urlencode({"part": "statistics,status", "id": m and m[1], "key": key})
    try:
        with urllib.request.urlopen(f"https://www.googleapis.com/youtube/v3/videos?{q}", timeout=30) as r:
            items = json.load(r).get("items") or []
    except (OSError, ValueError) as e:
        log.info("views of %s: youtube api: %s", url, e)
        return None
    if not items or items[0]["status"]["privacyStatus"] != "public":
        return None
    return int(items[0]["statistics"].get("viewCount", 0))


def views_of(url: str) -> int | None:
    """Public view count: YouTube Data API when YOUTUBE_API_KEY is set, else yt-dlp (no login).
    None: the post is gone, private or unreadable."""
    key = os.environ.get("YOUTUBE_API_KEY")
    if key and ("youtube.com/" in url or "youtu.be/" in url):
        return youtube_views(url, key)
    r = subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--skip-download", "--dump-json", url],
                       capture_output=True, text=True, timeout=120)
    if r.returncode:
        log.info("views of %s: %s", url, (r.stderr or "").strip()[-200:])
        return None
    return json.loads(r.stdout).get("view_count")


def alive(url: str) -> bool:
    """YouTube asks a server's yt-dlp to sign in ("not a bot"): oEmbed still tells a public video (200) from a gone or
    private one (401/403/404). Other platforms: no fallback."""
    if "youtube.com/" not in url and "youtu.be/" not in url:
        return False
    q = urllib.parse.urlencode({"url": url, "format": "json"})
    try:
        with urllib.request.urlopen(f"https://www.youtube.com/oembed?{q}", timeout=30) as r:
            return r.status == 200
    except urllib.error.HTTPError:
        return False
    except OSError:  # network trouble: not proof the post is gone
        return True


def stats(cfg, con, dry, days=30) -> dict:
    """Views of our posts; an alert when one disappears (clipping.net does not pay for deleted or private posts)."""
    since = db.iso(datetime.now(timezone.utc) - timedelta(days=days))
    counts, gone = {"ok": 0, "gone": 0}, []
    for p in con.execute("SELECT * FROM clip_posts WHERE state = 'published' AND published_at >= ?", (since,)):
        v = views_of(p["post_url"])
        if v is None and alive(p["post_url"]):
            counts["ok"] += 1  # public, views unknown (YouTube blocks the server's yt-dlp)
            continue
        if v is None:
            counts["gone"] += 1
            gone.append(p["post_url"])
            continue
        counts["ok"] += 1
        if not dry:
            with con:
                con.execute("UPDATE clip_posts SET last_views = ?, views_at = ? WHERE id = ?", (v, db.now_iso(), p["id"]))
    if gone:
        telegram.send("Не читаются (удалены, приватные или сбой), clipping.net их не оплатит:\n" + "\n".join(gone),
                      dry=dry)
    log.info("clip stats: %s", counts)
    return counts

