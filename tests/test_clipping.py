import random
import shutil
from datetime import datetime, timedelta, timezone

from clips import clipping, kick, telegram, video

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)


def kclip(cid, views=50_000, duration=30, days_ago=2, title="He can't believe what chat just did", **kw):
    return {"id": cid, "title": title, "views": views, "duration": duration, "is_mature": False,
            "created_at": (NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z"),
            "video_url": f"https://clips.kick.com/{cid}/playlist.m3u8", "category": {"slug": "just-chatting"}, **kw}


def setup_campaign(cfg, streamers=("larry",)):
    cfg["clipping"]["campaigns"] = [{"name": "kick", "streamers": list(streamers), "language": "en",
                                     "caption": "{hook}", "caption_tags": ["#kick"], "post_window_hours": 72}]
    cfg["clipping"]["speech_check"] = False


def test_hook_and_decide(cfg):
    assert kick.hook_of("etaztjgzyhrfxsj") == "" and kick.hook_of("clip1") == ""
    assert kick.hook_of("Omg he so strong 😳 lol") == "Omg he so strong  lol"
    d = lambda **kw: kick.decide(kclip("c", **kw), cfg, NOW)  # noqa: E731
    assert d() == ("selected", None)
    assert d(category={"slug": "slots"}) == ("rejected", "category:slots")
    assert d(title="biggest casino win ever")[1].startswith("blocked_keyword")
    assert d(duration=90) == ("rejected", "duration") and d(days_ago=30) == ("rejected", "too_old")
    assert d(views=10) == ("rejected", "low_views") and d(is_mature=True) == ("rejected", "mature")


def test_fetch_rechecks_low_views(cfg, con, monkeypatch):
    setup_campaign(cfg)
    clips = [kclip("A"), kclip("B", views=10)]
    monkeypatch.setattr(kick, "streamer_clips", lambda c, slug: clips)
    kick.fetch(cfg, con, False, NOW)
    clips[1]["views"] = 90_000  # B went viral after the first look
    kick.fetch(cfg, con, False, NOW)
    st = dict(con.execute("SELECT id, state FROM kick_clips"))
    assert st == {"A": "selected", "B": "selected"}


def test_download_ready_and_dedup(cfg, con, media, monkeypatch):
    setup_campaign(cfg)
    monkeypatch.setattr(kick, "streamer_clips", lambda c, slug: [kclip("A"), kclip("B", views=40_000)])
    kick.fetch(cfg, con, False, NOW)

    def fake(c, clip):  # both Kick clips are the same moment
        p = c["data"] / "sources" / f"{clip['id']}.mp4"
        shutil.copy(media["src25"], p)
        return p

    monkeypatch.setattr(kick, "download_one", fake)
    assert kick.download(cfg, con, False) == {"ready": 1, "duplicate": 1}
    assert con.execute("SELECT state FROM kick_clips WHERE id = 'A'").fetchone()[0] == "ready"  # higher views first


def test_build_clip_format(cfg, media, tmp_path):
    out = tmp_path / "c.mp4"
    meta = video.build_clip(media["src15_noaudio"], "When chat thought he was joking", "larrywheels", cfg, out, "s")
    assert video.check_file(out, cfg, meta["duration"]) == []  # 1080x1920, h264, aac (silent track added)
    frame = video.grab_frame(out, 1.0)
    L = cfg["clipping"]["layout"]
    bar = frame.crop((0, L["video_y"] + L["video_h"] + 5, 1080, L["video_y"] + L["video_h"] + L["bar_h"] - 5))
    assert max(bar.convert("L").getextrema()) > 200  # white bar text on black
    assert video.build_clip(media["src15_noaudio"], "", "x", cfg, tmp_path / "d.mp4", "s")["duration"] > 0  # no hook


def test_overlay_watermark_centered_in_video(cfg, tmp_path):
    from PIL import Image
    wm = tmp_path / "wm.png"
    Image.new("RGBA", (200, 100), (255, 0, 0, 255)).save(wm)
    out = tmp_path / "o.png"
    video.clip_overlay_png(cfg, "", "x", out, {"bar": "none", "watermark": str(wm)})
    L, img = cfg["clipping"]["layout"], Image.open(out)
    assert img.getpixel((540, L["video_y"] + round(L["video_h"] * 0.8)))[:3] == (255, 0, 0)  # centered, low in video
    assert img.getpixel((20, L["video_y"] + round(L["video_h"] * 0.8)))[3] == 0  # not at the edge


def test_plan_build_notify(cfg, con, media, monkeypatch):
    setup_campaign(cfg)
    cfg["clipping"]["accounts"] = [
        {"nick": "tt1", "platform": "tiktok", "adspower_id": "a1", "campaign": "kick", "daily_limit": 1},
        {"nick": "yt1", "platform": "youtube", "adspower_id": "a2", "campaign": "kick", "daily_limit": 1}]
    for cid, score in (("A", 9), ("B", 5), ("NOHOOK", 99)):
        con.execute("INSERT INTO kick_clips (id, campaign, streamer, video_url, fetched_at, state, score, hook,"
                    " file_path) VALUES (?, 'kick', 'larry', 'u', 'x', 'ready', ?, ?, ?)",
                    (cid, score, "" if cid == "NOHOOK" else f"hook {cid}", str(media["src8"])))
    con.commit()
    now = datetime(2026, 11, 26, 14, 0, tzinfo=timezone.utc)  # 09:00 New York, before the window
    got = clipping.plan(cfg, con, False, now, random.Random(1))
    assert sorted(i["clip"] for i in got) == ["A", "B"]  # every account a different clip, no hook-less clip
    assert {r[0] for r in con.execute("SELECT state FROM clip_posts")} == {"built"}
    assert con.execute("SELECT caption FROM clip_posts WHERE clip_id = 'A'").fetchone()[0] == "hook A #kick"
    assert clipping.plan(cfg, con, False, now, random.Random(1)) == []  # daily limit reached
    con.execute("UPDATE clip_posts SET state = 'published', published_at = '2026-11-26T15:00:00Z', "
                "post_url = 'https://www.tiktok.com/@tt1/video/' || id")
    con.commit()
    sent = []
    monkeypatch.setattr(telegram, "send", lambda text, **kw: sent.append(text) or True)
    assert clipping.notify(cfg, con, False, now + timedelta(hours=2)) == 2
    assert "2 ссылок" in sent[0] and "/video/" in sent[0] and "~71 ч" in sent[0]
    assert clipping.notify(cfg, con, False, now) == 0  # sent once


def test_stats_alerts_on_gone_posts(cfg, con, monkeypatch):
    con.execute("INSERT INTO kick_clips (id, campaign, streamer, video_url, fetched_at) VALUES ('A','kick','l','u','x')")
    for i, url in enumerate(("https://t/ok", "https://t/gone", "https://youtube.com/shorts/blocked")):
        con.execute("INSERT INTO clip_posts (clip_id, account, platform, campaign, state, scheduled_at, post_url,"
                    " published_at, created_at) VALUES ('A', ?, 'tiktok', 'kick', 'published', 'x', ?, ?, 'x')",
                    (f"acc{i}", url, datetime.now(timezone.utc).isoformat()))
    con.commit()
    monkeypatch.setattr(clipping, "views_of", lambda url: 1234 if url.endswith("ok") else None)
    monkeypatch.setattr(clipping, "alive", lambda url: "youtube" in url)  # yt-dlp blocked, oEmbed says public
    sent = []
    monkeypatch.setattr(telegram, "send", lambda text, **kw: sent.append(text) or True)
    assert clipping.stats(cfg, con, False) == {"ok": 2, "gone": 1}
    assert "https://t/gone" in sent[0] and "blocked" not in sent[0]
    assert con.execute("SELECT last_views FROM clip_posts WHERE post_url = 'https://t/ok'").fetchone()[0] == 1234


def test_youtube_views_via_api(monkeypatch):
    import io, json as js
    calls = []
    def fake(url, timeout):
        calls.append(url)
        items = {"pub1234567a": [{"statistics": {"viewCount": "3260"}, "status": {"privacyStatus": "public"}}],
                 "priv234567a": [{"statistics": {}, "status": {"privacyStatus": "private"}}]}
        vid = url.split("id=")[1].split("&")[0]
        return io.BytesIO(js.dumps({"items": items.get(vid, [])}).encode())
    monkeypatch.setattr(clipping.urllib.request, "urlopen", fake)
    monkeypatch.setenv("YOUTUBE_API_KEY", "k")
    assert clipping.views_of("https://youtube.com/shorts/pub1234567a") == 3260
    assert clipping.views_of("https://youtube.com/shorts/priv234567a") is None
    assert clipping.views_of("https://youtube.com/shorts/gone234567a") is None
    assert len(calls) == 3


def ready_clips(con, media, n, campaign="kick"):
    for i in range(n):
        con.execute("INSERT INTO kick_clips (id, campaign, streamer, video_url, fetched_at, state, score, hook,"
                    " file_path) VALUES (?, ?, 'larry', 'u', 'x', 'ready', ?, ?, ?)",
                    (f"C{i}", campaign, 10 - i, f"hook {i}", str(media["src8"])))
    con.commit()


def test_hot_plan_posts_now_on_campaign_accounts_only(cfg, con, media):
    setup_campaign(cfg)
    cfg["clipping"]["campaigns"].append({**cfg["clipping"]["campaigns"][0], "name": "other"})
    cfg["clipping"]["accounts"] = [
        {"nick": "tt1", "platform": "tiktok", "adspower_id": "a1", "campaign": "kick", "daily_limit": 1},
        {"nick": "x1", "platform": "x", "adspower_id": "a1", "campaign": "kick", "daily_limit": 1},
        {"nick": "yt9", "platform": "youtube", "adspower_id": "a9", "campaign": "other", "daily_limit": 1}]
    ready_clips(con, media, 6)
    now = datetime(2026, 11, 26, 6, 0, tzinfo=timezone.utc)  # night in New York: outside the window
    got = clipping.plan(cfg, con, False, now, random.Random(1), hot="kick")
    assert sorted(i["account"] for i in got) == ["tt1", "x1"]  # 1 each (12 h gap), yt9 is another campaign
    times = sorted({r[0] for r in con.execute("SELECT scheduled_at FROM clip_posts")})
    assert times == ["2026-11-26T06:00:00Z"]                                 # right now
    assert clipping.plan(cfg, con, False, now + timedelta(hours=11), random.Random(1), hot="kick") == []
    con.execute("UPDATE clip_posts SET published_at = '2026-11-26T08:00:00Z' WHERE account = 'tt1'")  # went out late
    got = clipping.plan(cfg, con, False, now + timedelta(hours=12), random.Random(1), hot="kick")
    assert [i["account"] for i in got] == ["x1"]  # the gap counts from the real publish time


def test_parallel_publish_one_session_per_profile(cfg, con, monkeypatch):
    from contextlib import contextmanager, nullcontext
    from clips import instagram, shorts
    cfg["clipping"]["publish_workers"] = 2
    cfg["clipping"]["accounts"] = [
        {"nick": n, "platform": p, "adspower_id": a, "campaign": "kick", "daily_limit": 1}
        for n, p, a in (("tt1", "tiktok", "A"), ("x1", "x", "A"), ("tt2", "tiktok", "B"), ("x2", "x", "B"))]
    con.execute("INSERT INTO kick_clips (id, campaign, streamer, video_url, fetched_at, hook) VALUES ('k','kick','l','u','t','h')")
    for nick, plat in (("tt1", "tiktok"), ("x1", "x"), ("tt2", "tiktok"), ("x2", "x")):
        con.execute("INSERT INTO clip_posts (clip_id, account, platform, campaign, state, scheduled_at, file_path,"
                    " caption, created_at) VALUES ('k', ?, ?, 'kick', 'built', '2000-01-01T00:00:00Z', 'f', 'c', 't')",
                    (nick, plat))
    con.commit()
    opened = []

    @contextmanager
    def session(c, acc):
        opened.append(acc["adspower_id"])
        yield f"page-{acc['adspower_id']}"

    monkeypatch.setattr(instagram, "session", session)
    monkeypatch.setattr(instagram, "browser_lock", lambda c: nullcontext())
    monkeypatch.setattr(instagram, "pause", lambda c: None)
    monkeypatch.setattr(shorts, "upload_tiktok", lambda page, c, nick, f, t: f"https://tiktok.com/@{nick}/video/1")
    monkeypatch.setattr(shorts, "upload_x", lambda page, c, nick, f, t: (_ for _ in ()).throw(RuntimeError("x down"))
                        if nick == "x2" else f"https://x.com/{nick}/status/1")
    monkeypatch.setattr(telegram, "send", lambda text, **kw: True)
    out = shorts.run_publish(cfg, con, False)
    assert sorted(opened) == ["A", "B"]                     # one browser session per profile, both profiles ran
    assert sorted(out) == ["failed", "published", "published", "published"]
    st = dict(con.execute("SELECT account, state FROM clip_posts"))
    assert st == {"tt1": "published", "x1": "published", "tt2": "published", "x2": "failed"}  # x2 did not stop tt2


def test_campaign_go_runs_everything_now(cfg, con, media, monkeypatch):
    from clips import shorts, vod
    setup_campaign(cfg)
    cfg["clipping"]["campaigns"][0].update(source="video", subject="S", videos=[])
    cfg["clipping"]["accounts"] = [{"nick": "tt1", "platform": "tiktok", "adspower_id": "a1", "campaign": "kick",
                                    "daily_limit": 1}]
    seen = {}

    def fake_process(c, con_, dry, only=None):
        seen["videos"], seen["only"] = list(kick.campaign(c, "kick")["videos"]), only
        con_.execute("INSERT INTO kick_clips (id, campaign, streamer, title, video_url, fetched_at, state, score, hook,"
                     " file_path) VALUES ('v1', 'kick', 's', 'AI hook', 'u', 't', 'ready', 9, '', ?)", (str(media["src8"]),))
        con_.commit()

    monkeypatch.setattr(vod, "process", fake_process)
    monkeypatch.setattr(kick, "download", lambda *a: {})
    monkeypatch.setattr(shorts, "run_publish", lambda c, con_, dry: ["published"])
    sent = []
    monkeypatch.setattr(telegram, "send", lambda text, **kw: sent.append(text) or True)
    got = clipping.go(cfg, con, "kick", ["new_trailer.mp4"], approve=True)
    assert seen == {"videos": ["new_trailer.mp4"], "only": "kick"}
    assert got == {"approved": 1, "planned": 1, "published": 1, "failed": 0}
    assert con.execute("SELECT hook FROM kick_clips").fetchone()[0] == "AI hook"
    assert "campaign-go kick" in sent[-1]


def test_youtube_upload_goes_to_the_brand_channel(cfg):
    from clips import shorts

    class Page:
        def goto(self, url, **kw):
            self.url = url
            raise StopIteration  # only the address matters here
    p = Page()
    for cid, want in (("UCabc", "https://studio.youtube.com/channel/UCabc/videos/upload?d=ud"),
                      ("", shorts.YOUTUBE_UPLOAD)):
        try:
            shorts.upload_youtube(p, cfg, "x.mp4", "t", "d", cid)
        except StopIteration:
            pass
        assert p.url == want


def test_account_with_two_campaigns_takes_turns(cfg, con):
    cfg["clipping"]["campaigns"] = [{"name": n, "language": "en", "caption": "{hook}", "post_window_hours": 72}
                                    for n in ("a", "b")]
    acc = {"nick": "yt1", "platform": "youtube", "adspower_id": "p", "campaign": ["a", "b"], "daily_limit": 1}
    cfg["clipping"]["accounts"] = [acc]
    for cid, camp in (("A0", "a"), ("A1", "a"), ("B1", "b")):
        con.execute("INSERT INTO kick_clips (id, campaign, streamer, video_url, fetched_at, state, score, hook, file_path) "
                    "VALUES (?, ?, 's', 'u', 'x', 'ready', 1, 'h', 'f')", (cid, camp))
    con.execute("INSERT INTO clip_posts (clip_id, account, platform, campaign, state, scheduled_at, created_at) "
                "VALUES ('A0', 'yt1', 'youtube', 'a', 'published', '2026-11-25T15:00:00Z', 'x')")  # posted for a
    con.commit()
    assert clipping.campaign_order(con, acc) == ["b", "a"]  # b never had a post
    got = clipping.plan(cfg, con, True, datetime(2026, 11, 26, 14, 0, tzinfo=timezone.utc), random.Random(1))
    assert [i["clip"] for i in got] == ["B1"]
    assert clipping.plan(cfg, con, True, NOW, random.Random(1), hot="b")[0]["clip"] == "B1"  # campaign-go finds it


def test_two_posts_a_day_one_per_campaign(cfg, con):
    cfg["clipping"]["campaigns"] = [{"name": n, "language": "en", "caption": "{hook}", "post_window_hours": 72}
                                    for n in ("a", "b")]
    cfg["clipping"]["accounts"] = [{"nick": "yt1", "platform": "youtube", "adspower_id": "p", "campaign": ["a", "b"],
                                    "daily_limit": 2, "min_post_gap_hours": 4}]
    for cid, camp in (("A0", "a"), ("A1", "a"), ("B1", "b")):
        con.execute("INSERT INTO kick_clips (id, campaign, streamer, video_url, fetched_at, state, score, hook, file_path) "
                    "VALUES (?, ?, 's', 'u', 'x', 'ready', 1, 'h', 'f')", (cid, camp))
    con.execute("INSERT INTO clip_posts (clip_id, account, platform, campaign, state, scheduled_at, created_at) "
                "VALUES ('A0', 'yt1', 'youtube', 'a', 'published', '2026-11-26T03:30:00Z', 'x')")  # yesterday 22:30 NY
    con.commit()
    for seed in range(20):  # random slots: always both bounties, never closer than 4 h
        got = clipping.plan(cfg, con, True, datetime(2026, 11, 26, 14, 0, tzinfo=timezone.utc), random.Random(seed))
        assert sorted(i["clip"] for i in got) == ["A1", "B1"], seed
        t = sorted(datetime.strptime(i["local_time"], "%H:%M") for i in got)
        assert t[1] - t[0] >= timedelta(hours=4), (seed, t)


def test_notify_skips_submitted(cfg, con, monkeypatch):
    cfg["clipping"]["campaigns"] = [{"name": "k", "post_window_hours": 72}]
    con.execute("INSERT INTO kick_clips (id, campaign, streamer, video_url, fetched_at) VALUES ('C', 'k', 's', 'u', 'x')")
    for i, sub in enumerate([None, "2026-12-02T20:00:00Z"]):  # the second one the operator (or Claude) already submitted
        con.execute("INSERT INTO clip_posts (clip_id, account, platform, campaign, state, scheduled_at, post_url,"
                    " published_at, submitted_at, created_at) VALUES ('C', ?, 'youtube', 'k', 'published', 'x', ?,"
                    " '2026-12-02T19:00:00Z', ?, 'x')", (f"a{i}", f"https://youtube.com/shorts/{i}", sub))
    con.commit()
    sent = []
    monkeypatch.setattr(clipping.telegram, "send", lambda text, dry=False: sent.append(text) or True)
    con.execute("INSERT INTO clip_posts (clip_id, account, platform, campaign, state, scheduled_at, created_at)"
                " VALUES ('C', 'a2', 'youtube', 'k', 'built', 'x', 'x')")  # the day's last post is still waiting
    assert clipping.notify(cfg, con, False, datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)) == 0 and not sent
    con.execute("UPDATE clip_posts SET state = 'failed' WHERE account = 'a2'")  # a failure alerts on its own
    assert clipping.notify(cfg, con, False, datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)) == 1
    assert len(sent) == 1 and "shorts/0" in sent[0] and "shorts/1" not in sent[0]


def test_one_clip_one_channel(cfg, con):
    cfg["clipping"]["campaigns"] = [{"name": "a", "language": "en", "caption": "{hook}", "post_window_hours": 72}]
    cfg["clipping"]["accounts"] = [{"nick": n, "platform": "youtube", "adspower_id": n, "campaign": "a",
                                    "daily_limit": 1} for n in ("y1", "y2", "y3")]
    for cid, score in (("A", 9), ("B", 5), ("C", 1)):
        con.execute("INSERT INTO kick_clips (id, campaign, streamer, video_url, fetched_at, state, score, hook, file_path) "
                    "VALUES (?, 'a', 's', 'u', 'x', 'ready', ?, 'h', 'f')", (cid, score))
    for cid, acc, st in (("A", "y1", "published"), ("B", "y1", "failed")):
        con.execute("INSERT INTO clip_posts (clip_id, account, platform, campaign, state, scheduled_at, created_at) "
                    "VALUES (?, ?, 'youtube', 'a', ?, '2026-11-25T15:00:00Z', 'x')", (cid, acc, st))
    con.commit()
    for seed in range(10):
        got = clipping.plan(cfg, con, True, datetime(2026, 11, 26, 14, 0, tzinfo=timezone.utc), random.Random(seed))
        clips = {i["account"]: i["clip"] for i in got}
        assert sorted(clips.values()) == ["B", "C"], seed  # A is posted, nobody gets it again; never one clip twice
        assert clips.get("y1") != "B", seed  # its failed clip goes to another channel


def test_edit_cuts_pauses_and_subtitles():
    words = [(1.0, 1.4, "Why"), (1.5, 1.9, "would"), (2.0, 2.3, "you."), (4.0, 4.4, "Because"), (4.5, 5.0, "bacon!"),
             (5.1, 5.5, "Every"), (5.6, 6.0, "single"), (6.1, 6.5, "time")]
    cut = video.shots(words, 9.0, 0.4, (1.0, 1.0), random.Random(1))
    assert cut[0][0] == 0.85 and cut[-1][1] == 7.1  # lead-in and tail trimmed, the payoff keeps 0.6 s
    assert abs(sum(e - s for s, e, _ in cut) - 4.95) < 1e-9  # the 1.7 s silence is cut to 0.4 s
    assert [w for *_, ws in cut for w in ws] == words and len(cut) > 2  # every word kept, several shots
    st = {**video.CLIP_STYLES[0], "words": 2}
    ass = video.ass_subs(cut, st, 1080, 1920, 1400)
    lines = [x for x in ass.splitlines() if x.startswith("Dialogue")]
    assert len(lines) == len(words) and "BACON!" in ass and "YOU." not in ass  # one event per spoken word
    assert lines[0].startswith("Dialogue: 0,0:00:00.15,") and r"{\pos(540,1400)}" in lines[0]
