"""ffprobe/ffmpeg helpers, reel composition (spec module 7) and validation (module 8)."""
import io
import json
import logging
import os
import random
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps, ImageStat

log = logging.getLogger(__name__)
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp")


class NoBannerSet(ValueError):
    """No Playerok banner set is valid today: building stops until a new set is in the config."""


def run(cmd: list[str]) -> str:
    log.debug("run: %s", " ".join(map(str, cmd)))
    p = subprocess.run(list(map(str, cmd)), capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed ({p.returncode}): {' '.join(map(str, cmd))}\n{p.stderr[-2000:]}")
    return p.stdout + p.stderr


def probe(path) -> dict:
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"ffprobe failed ({p.returncode}): {path}\n{p.stderr[-2000:]}")
    j = json.loads(p.stdout)  # stdout only: Playerok's .mov print "Referenced QT chapter track not found" to stderr
    first = lambda kind: next((s for s in j["streams"] if s["codec_type"] == kind), None)  # noqa: E731
    return {"duration": float(j["format"]["duration"]), "size": int(j["format"]["size"]),
            "video": first("video"), "audio": first("audio")}


def stream_duration(path) -> float:
    p = probe(path)
    return float(p["video"].get("duration") or p["duration"])


def grab_frame(path, t) -> Image.Image:
    p = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1",
                        "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError(f"cannot grab frame at {t}s from {path}: {p.stderr[-500:]!r}")
    return Image.open(io.BytesIO(p.stdout)).convert("RGB")


def region_diff(a, b, box=None, mask=None) -> float:
    """Mean absolute RGB difference (0-255), optionally inside box and only where mask is 255."""
    if box:
        a, b = a.crop(box), b.crop(box)
    return sum(ImageStat.Stat(ImageChops.difference(a, b), mask=mask).mean) / 3


# ---------- layout ----------

def video_box(cfg, template) -> tuple[int, int, int]:
    """(size, x, y) of the square area the source video is cropped into, for both templates."""
    c = cfg["compose"]
    if template == "square":
        return c["square_size"], (c["width"] - c["square_size"]) // 2, c["square_top_y"]
    d = c["circle_diameter"]
    return d, (c["width"] - d) // 2, c["circle_center_y"] - d // 2


def background_image(path, cfg, seed=None) -> Image.Image:
    """The background at frame size. With a seed (compose.background_variation) every reel gets its own
    slightly different version of the image: mirror, zoom up to 15% with a shifted crop, brightness and
    saturation within a few percent. Same seed, same picture, so the cover matches the reel."""
    W, H = cfg["compose"]["width"], cfg["compose"]["height"]
    img = Image.open(path).convert("RGB")
    if seed is None or not cfg["compose"].get("background_variation"):
        return ImageOps.fit(img, (W, H))
    r = random.Random(seed)
    if r.random() < 0.5:
        img = ImageOps.mirror(img)
    z = r.uniform(1.0, 1.15)
    img = ImageOps.fit(img, (round(W * z), round(H * z)))
    x, y = r.randint(0, img.width - W), r.randint(0, img.height - H)
    img = ImageEnhance.Brightness(img.crop((x, y, x + W, y + H))).enhance(r.uniform(0.93, 1.07))
    return ImageEnhance.Color(img).enhance(r.uniform(0.9, 1.12))


def make_frame_png(background, cfg, out_path, template="circle", seed=None):
    """Frame drawn over the video: a transparent hole where the video shows through.

    circle: account background with a round hole and a thin ring (spec module 7).
    square: plain black with a square hole (addendum 7b, for horizontal film/series cuts).
    """
    c = cfg["compose"]
    W, H = c["width"], c["height"]
    if template == "square":
        size, x, y = video_box(cfg, "square")
        frame = Image.new("RGBA", (W, H), (0, 0, 0, 255))
        ImageDraw.Draw(frame).rectangle([x, y, x + size - 1, y + size - 1], fill=(0, 0, 0, 0))
        frame.save(out_path)
        return
    D, cy = c["circle_diameter"], c["circle_center_y"]
    bg = background_image(background, cfg, seed).filter(ImageFilter.GaussianBlur(c.get("background_blur", 0)))
    bg = bg.convert("RGBA")  # blur: video only, the cover stays sharp (owner)
    s = 4  # supersampling for smooth edges
    box = [(W - D) // 2 * s, (cy - D // 2) * s, (W + D) // 2 * s, (cy + D // 2) * s]
    mask = Image.new("L", (W * s, H * s), 255)
    ImageDraw.Draw(mask).ellipse(box, fill=0)
    bg.putalpha(mask.resize((W, H), Image.LANCZOS))
    if c["circle_border_px"]:
        ring = Image.new("RGBA", (W * s, H * s), (0, 0, 0, 0))
        ImageDraw.Draw(ring).ellipse(box, outline=c["circle_border_color"], width=c["circle_border_px"] * s)
        bg = Image.alpha_composite(bg, ring.resize((W, H), Image.LANCZOS))
    bg.save(out_path)


def is_image(path) -> bool:
    return Path(path).suffix.lower() in IMAGE_EXT


def pick_background(path, n: int, every: int) -> str:
    """A background file, or a folder of images used in series: `every` reels per image (sorted by name),
    then the next one, round and round. n = how many reels of this account came before."""
    p = Path(path)
    if not p.is_dir():
        return str(p)
    files = sorted(f for f in p.iterdir() if is_image(f))
    if not files:
        raise ValueError(f"no images in background folder {p}")
    return str(files[n // every % len(files)])


def dec(path) -> list[str]:
    """Decoder option: VP9 WebM keeps its transparency only with libvpx (ffmpeg's own decoder drops it)."""
    return ["-c:v", "libvpx-vp9"] if Path(path).suffix.lower() == ".webm" else []


def banner_size(cfg) -> tuple[int, int]:
    """Banner size in the reel (width even). top_fit "height": scaled to top_height_px, raises if too wide;
    "width": scaled to the frame width (Playerok's full-width canvases, addendum 3)."""
    b = cfg["banners"]
    if is_image(b["top"]):
        w, h = Image.open(b["top"]).size
    else:
        v = probe(b["top"])["video"]
        w, h = v["width"], v["height"]
    if b.get("top_fit", "height") == "width":
        W = cfg["compose"]["width"]
        return W, round(h * W / w / 2) * 2
    bh = b["top_height_px"]
    bw = round(w * bh / h / 2) * 2
    if bw > cfg["compose"]["width"]:
        raise ValueError(f"banner too wide at top_height_px={bh}: {bw}px; lower top_height_px "
                         f"(not below top_min_height_px)")
    return bw, bh


def banner_x(cfg, bw) -> int:
    return (cfg["compose"]["width"] - bw) // 2


def keyed(cfg, path) -> str:
    """Filter prefix that turns the plain background of a banner without transparency into transparency
    (the file's chroma color and tolerance from the banner set; '' for .mov / .webm / .png with alpha)."""
    f = cfg["banners"].get("files", {}).get(str(path))
    if not f or not f["chroma"]:
        return ""
    return f"chromakey=0x{f['chroma'][-6:]}:{f['similarity']}:{f['blend']},"


def banner_duration(cfg) -> float:
    """One loop of an animated top banner, 0 for a still image or when no banner set is active."""
    top = cfg["banners"]["top"]
    return 0.0 if not top or is_image(top) else stream_duration(top)


def banner_frame(cfg, t=0.0) -> Image.Image:
    """The top banner as drawn in the reel (RGBA, scaled), at time t of its loop."""
    top = cfg["banners"]["top"]
    if is_image(top):
        img = Image.open(top).convert("RGBA")
    else:
        v = probe(top)["video"]
        n, d = map(int, v["r_frame_rate"].split("/"))
        t = min(t, max(0.0, banner_duration(cfg) - 1.5 * d / n))  # seeking past the last frame returns nothing
        p = subprocess.run(["ffmpeg", "-v", "error", *dec(top), "-ss", f"{t:.3f}", "-i", str(top), "-frames:v", "1",
                            "-vf", f"{keyed(cfg, top)}format=rgba", "-f", "image2pipe", "-vcodec", "png", "-"],
                           capture_output=True)
        if p.returncode != 0 or not p.stdout:
            raise RuntimeError(f"cannot grab banner frame at {t}s: {p.stderr[-300:]!r}")
        img = Image.open(io.BytesIO(p.stdout)).convert("RGBA")
    return img.resize(banner_size(cfg), Image.LANCZOS)


def banner_bbox(cfg) -> tuple[int, int, int, int]:
    """Visible (mostly opaque) part of the banner in reel pixels, over its whole loop."""
    loop, bw = banner_duration(cfg), banner_size(cfg)[0]
    boxes = [banner_frame(cfg, loop * k / 4).getchannel("A").point(lambda a: 255 if a > 128 else 0).getbbox()
             for k in (range(4) if loop else [0])]
    boxes = [b for b in boxes if b]
    if not boxes:
        raise ValueError("the banner is fully transparent: wrong file or wrong chroma color")
    x, y = banner_x(cfg, bw), cfg["banners"]["top_y"]
    return (x + min(b[0] for b in boxes), y + min(b[1] for b in boxes),
            x + max(b[2] for b in boxes), y + max(b[3] for b in boxes))


def check_banner_place(cfg) -> None:
    """The visible banner must be at least top_min_height_px tall (1/6 of the frame) and stay clear of
    Instagram's UI (addendum 3). Raises ValueError."""
    c, b = cfg["compose"], cfg["banners"]
    x0, y0, x1, y1 = banner_bbox(cfg)
    if y1 - y0 < b["top_min_height_px"]:
        raise ValueError(f"visible banner is {y1 - y0}px tall, needs >= {b['top_min_height_px']} (1/6 of the frame)")
    z = c.get("safe_zone")
    if z and (y0 < z["top"] or y1 > c["height"] - z["bottom"] or x0 < z["left"] or x1 > c["width"] - z["right"]):
        raise ValueError(f"visible banner {x0},{y0}-{x1},{y1} leaves the safe zone (top {z['top']}, "
                         f"bottom {z['bottom']}, left {z['left']}, right {z['right']}); move or resize it")


def compose_base(src, frame_png, cfg, out, crf, preset, text=None, workdir=None, template="circle"):
    """Frame + video in a circle or square + top banner sticker (+ optional text plate). One ffmpeg call."""
    c, b = cfg["compose"], cfg["banners"]
    W, H, fps = c["width"], c["height"], c["fps"]
    D, X, Y = video_box(cfg, template)
    info = probe(src)
    dur = info["duration"]
    bw, bh = banner_size(cfg)
    args = ["ffmpeg", "-v", "error", "-y", "-i", src, "-loop", "1", "-framerate", fps, "-i", frame_png]
    args += (["-loop", "1", "-framerate", fps] if is_image(b["top"]) else ["-stream_loop", "-1", *dec(b["top"])])
    args += ["-i", b["top"]]
    audio = "[0:a]"
    if info["audio"] is None:
        args += ["-f", "lavfi", "-t", dur, "-i", "anullsrc=r=48000:cl=stereo"]
        audio = "[3:a]"
    drawtext = ""
    if text:
        txt = Path(workdir or Path(out).parent) / "overlay.txt"
        txt.write_text(text, encoding="utf-8")  # textfile= avoids escaping user text inside the filter
        drawtext = (f",drawtext=fontfile={c['font_file']}:textfile={txt}:fontsize={c['text_size']}:"
                    f"fontcolor=white:box=1:boxcolor=black@0.5:boxborderw=20:x=(w-text_w)/2:y={c['square_text_y'] if template == 'square' else c['text_y']}")
    graph = (
        f"[0:v]fps={fps},scale={D}:{D}:force_original_aspect_ratio=increase,crop={D}:{D},setsar=1,"
        f"pad={W}:{H}:{X}:{Y}:black[c];"
        f"[c][1:v]overlay=0:0:shortest=1[f];"
        f"[2:v]{keyed(cfg, b['top'])}fps={fps},scale={bw}:{bh}[b];"
        f"[f][b]overlay={banner_x(cfg, bw)}:{b['top_y']}:shortest=1{drawtext},format=yuv420p[v];"
        f"{audio}aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,apad[a]")
    run(args + ["-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-t", dur,
                *_encode_args(cfg, crf, preset), out])
    return dur


def _encode_args(cfg, crf, preset):
    c = cfg["compose"]
    return ["-c:v", "libx264", "-preset", preset, "-crf", crf, "-r", c["fps"],
            "-c:a", "aac", "-b:a", c["audio_bitrate"], "-movflags", "+faststart"]


# ---------- voiced midroll ----------

def midroll_at(duration: float, b: dict) -> float | None:
    """Insert time in seconds (source timeline), or None if no midroll.

    Short sources (< midroll_short_until_sec): any time except the last 3 s.
    Long sources: inside midroll_long_window_sec. The default short insert (10 s)
    also satisfies the 10-20 s rule in case Playerok measures the final length.
    """
    if not b.get("midroll") or duration < b["midroll_min_source_sec"]:
        return None
    if duration < b["midroll_short_until_sec"]:
        return float(max(1, min(b["midroll_short_insert_sec"], int(duration - 3))))
    lo, hi = b["midroll_long_window_sec"]
    return float(min(max(b["midroll_long_insert_sec"], lo), hi, int(duration - 3)))


def insert_midroll(base, t, cfg, out, midroll) -> float:
    """Freeze the frame at t, play the whole voiced banner with its own sound, then continue. Returns M."""
    b, c = cfg["banners"], cfg["compose"]
    fps, box = c["fps"], b["midroll_box"]
    m = stream_duration(midroll)
    graph = (
        "[0:v]split=2[v0][v1];[0:a]asplit=2[a0][a1];"
        f"[v0]trim=end={t},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={m}[pre];"
        f"[1:v]{keyed(cfg, midroll)}fps={fps},scale={box['w']}:-2,setpts=PTS-STARTPTS+{t}/TB[mid];"
        f"[pre][mid]overlay={box['x']}:{box['y']}:eof_action=pass[va];"
        f"[v1]trim=start={t},setpts=PTS-STARTPTS[vb];"
        "[va][vb]concat=n=2:v=1:a=0,format=yuv420p[v];"
        f"[a0]atrim=end={t},asetpts=PTS-STARTPTS[ap];"
        f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=end={m},"
        "asetpts=PTS-STARTPTS[am];"
        f"[a1]atrim=start={t},asetpts=PTS-STARTPTS[aq];"
        "[ap][am][aq]concat=n=3:v=0:a=1[a]")
    run(["ffmpeg", "-v", "error", "-y", "-i", base, *dec(midroll), "-i", midroll, "-filter_complex", graph,
         "-map", "[v]", "-map", "[a]", *_encode_args(cfg, c["crf"], c["preset"]), out])
    return m


# ---------- validation (module 8) ----------

def check_file(path, cfg, expected_duration) -> list[str]:
    """Format checks every published video passes: size, codecs, 1080x1920, fps, audio, duration."""
    c = cfg["compose"]
    if not Path(path).is_file():
        return [f"file not found: {path}"]
    p = probe(path)
    errors = []
    if p["size"] > c["max_file_mb"] * 1024 * 1024:
        errors.append(f"file too big: {p['size'] / 1048576:.1f} MB > {c['max_file_mb']} MB")
    v, a = p["video"], p["audio"]
    if not v:
        return errors + ["no video stream"]
    if v["codec_name"] != "h264":
        errors.append(f"video codec {v['codec_name']}, expected h264")
    if v.get("pix_fmt") != "yuv420p":
        errors.append(f"pix_fmt {v.get('pix_fmt')}, expected yuv420p")
    if (v["width"], v["height"]) != (c["width"], c["height"]):
        errors.append(f"resolution {v['width']}x{v['height']}, expected {c['width']}x{c['height']}")
    if v.get("sample_aspect_ratio", "1:1") not in ("1:1", "0:1"):  # anything else plays stretched (06.12)
        errors.append(f"pixel aspect {v['sample_aspect_ratio']}, expected 1:1")
    if v.get("r_frame_rate") != f"{c['fps']}/1":
        errors.append(f"frame rate {v.get('r_frame_rate')}, expected {c['fps']}/1")
    if not a:
        errors.append("no audio stream")
    elif a["codec_name"] != "aac":
        errors.append(f"audio codec {a['codec_name']}, expected aac")
    if abs(p["duration"] - expected_duration) > 0.25:
        errors.append(f"duration {p['duration']:.2f}s, expected {expected_duration:.2f}s")
    return errors


def validate(path, cfg, expected_duration, midroll_window=None) -> list[str]:
    """Human-readable problems; empty list means the reel may be published (H4)."""
    c, b = cfg["compose"], cfg["banners"]
    errors = check_file(path, cfg, expected_duration)
    if errors:
        return errors
    p = probe(path)
    bw, bh = banner_size(cfg)
    x0 = banner_x(cfg, bw)
    band = (x0, b["top_y"], x0 + bw, b["top_y"] + bh)
    loop = banner_duration(cfg)
    times = [0.5, p["duration"] / 2, p["duration"] - 0.5]
    if midroll_window:  # during the midroll the Playerok midroll creative may cover the banner
        times = [t if not midroll_window[0] - 0.2 <= t <= midroll_window[1] + 0.2 else midroll_window[1] + 0.5
                 for t in times]
    for t in times:
        base = t  # time in the reel before the midroll was inserted (the frame, banner included, freezes)
        if midroll_window and t >= midroll_window[0]:
            base = midroll_window[0] if t < midroll_window[1] else t - (midroll_window[1] - midroll_window[0])
        # an animated banner: compare with its frame at that point of the loop, +-1 frame for rounding
        frames = [banner_frame(cfg)] if not loop else \
            [banner_frame(cfg, (base + k / c["fps"]) % loop) for k in (-1, 0, 1)]
        reel = grab_frame(path, t).crop(band)
        d = min(region_diff(reel, f.convert("RGB"), mask=f.getchannel("A").point(lambda x: 255 if x == 255 else 0))
                for f in frames)  # opaque banner pixels only
        if d > c["banner_check_max_diff"]:
            errors.append(f"banner mismatch at t={t:.1f}s: diff={d:.1f}")
    return errors


# ---------- build ----------

def save_previews(cfg, reel, name, midroll_window) -> list[str]:
    """Frames for a visual check of the banner edges (chroma key artifacts), kept with the debug files."""
    d = cfg["data"] / "screenshots"
    out = [d / f"preview_{name}_banner.png"]
    grab_frame(reel, 1.0).save(out[0])
    if midroll_window:
        out.append(d / f"preview_{name}_midroll.png")
        grab_frame(reel, sum(midroll_window) / 2).save(out[1])
    return [str(p) for p in out]


def build(src, account: dict, cfg, out, text=None, use_midroll=True, midroll_index=0, n_before=0) -> dict:
    """Build one reel for one account, validate it, return metadata. Raises ValueError if invalid.
    Circle template: also writes the cover (the background alone, 1080x1920) next to the reel as .jpg."""
    c, b = cfg["compose"], cfg["banners"]
    template = account.get("template", "square")
    background = pick_background(account["background"], n_before, c.get("background_every", 20)) \
        if template == "circle" else None
    seed = f"{account.get('nick', '')}:{n_before}"  # one background variant per reel of the account
    if not b["top"]:
        raise NoBannerSet("no Playerok banner set is valid today: add a new set to banners.sets")
    check_banner_place(cfg)
    info = probe(src)
    if not info["video"]:
        raise ValueError(f"no video stream in {src}")
    if info["duration"] < banner_duration(cfg):  # addendum 3: the banner plays in full at least once
        raise ValueError(f"source {info['duration']:.1f}s is shorter than the banner loop {banner_duration(cfg):.1f}s")
    mids = b.get("midrolls") or ([b["midroll"]] if b.get("midroll") else [])
    midroll = mids[midroll_index % len(mids)] if mids and use_midroll else None  # variants 1-3 take turns
    t = midroll_at(info["duration"], b) if midroll else None
    out = Path(out)
    part = out.with_name(out.name + ".part.mp4")
    with tempfile.TemporaryDirectory(dir=cfg["data"] / "tmp") as tmp:
        frame = Path(tmp) / "frame.png"
        make_frame_png(background, cfg, frame, template, seed)
        m = 0.0
        if t is None:
            dur = compose_base(src, frame, cfg, part, c["crf"], c["preset"], text, tmp, template)
        else:
            base = Path(tmp) / "base.mp4"  # high-quality intermediate, re-encoded once more below
            dur = compose_base(src, frame, cfg, base, 12, "veryfast", text, tmp, template)
            m = insert_midroll(base, t, cfg, part, midroll)
    final = dur + m
    problems = validate(part, cfg, final, (t, t + m) if t is not None else None)
    if problems:  # a previous good file at `out` stays untouched
        part.unlink(missing_ok=True)
        raise ValueError("; ".join(problems))
    os.replace(part, out)
    if background:  # the grid shows the background alone, as on the reference accounts
        background_image(background, cfg, seed).save(out.with_suffix(".jpg"), quality=92)
    previews = save_previews(cfg, out, out.stem, (t, t + m) if t is not None else None)
    return {"duration": round(final, 3), "midroll_at": t, "midroll_dur": round(m, 3),
            "banner_type": "voiced" if t is not None else "static", "previews": previews,
            "banner_file": Path(b["top"]).name, "midroll_file": Path(midroll).name if t is not None else None,
            "template": template,
            "background": Path(background).name if background else "black"}


# ---------- perceptual hash for dedup (module 5) ----------

def dhash(img) -> int:
    """64-bit difference hash: robust to re-encoding and resizing."""
    g = img.convert("L").resize((9, 8), Image.LANCZOS)
    px = g.tobytes()  # one byte per pixel in mode "L"
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
    return bits


def video_hashes(path, n) -> list[int]:
    d = probe(path)["duration"]
    return [dhash(grab_frame(path, d * (i + 1) / (n + 1))) for i in range(n)]


def hash_distance(a: list[int], b: list[int]) -> float:
    return sum((x ^ y).bit_count() for x, y in zip(a, b)) / max(len(a), 1)


# ---------- clipping.net template: hook, video, brand bar (docs/CLIPPING_PLAN.md) ----------

KICK_GREEN = "#53FC18"


def font(path, size) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(path, size)
    except OSError:  # font missing (e.g. a Windows dev box): Pillow's own scalable font
        return ImageFont.load_default(size)


def wrap(draw, text, f, width) -> list[str]:
    """Greedy wrap, then narrowed while the line count stays the same: balanced lines, no lone last word."""
    def greedy(wd):
        lines = [""]
        for w in text.split():
            t = f"{lines[-1]} {w}".strip()
            if not lines[-1] or draw.textlength(t, font=f) <= wd:
                lines[-1] = t
            else:
                lines.append(w)
        return [x for x in lines if x]
    best = greedy(width)
    while width > 100 and len(narrower := greedy(width - 20)) == len(best):
        best, width = narrower, width - 20
    return best


def clip_overlay_png(cfg, hook, streamer, out, camp=None, style=None) -> None:
    """Transparent 1080x1920 layer: the hook on plates above the video (the channel style's font and colors, else
    black on white), the brand bar right under it (bar = "none": no bar; briefs that ban extra logos)."""
    L, c, bar, st = clip_layout(cfg, camp), cfg["compose"], (camp or {}).get("bar", "kick"), style or {}
    W, H = c["width"], c["height"]
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if hook:
        ff = st["hook_font"] if Path(st.get("hook_font", "")).is_file() else L["font_file"]
        f, lh = font(ff, L["hook_size"]), round(L["hook_size"] * 1.25)
        lines = wrap(d, hook, f, W - 160)[: L["hook_max_lines"]]
        y0 = L["video_y"] - 30 - lh * len(lines)  # the block ends just above the video
        for i, line in enumerate(lines):
            tw, y = d.textlength(line, font=f), y0 + i * lh
            d.rounded_rectangle([(W - tw) / 2 - 26, y - 6, (W + tw) / 2 + 26, y + lh + 6], radius=20,
                                fill=st.get("plate", "white"))
        for i, line in enumerate(lines):
            d.text((W / 2, y0 + i * lh + lh / 2), line, font=f, fill=st.get("ink", "black"), anchor="mm")
    if (camp or {}).get("watermark"):  # the brief's watermark: centered, inside the video, never at the screen edge
        wm = Image.open(camp["watermark"]).convert("RGBA")
        ww = L.get("watermark_w", 300)
        wm = wm.resize((ww, round(wm.height * ww / wm.width)), Image.LANCZOS)
        wy = L["video_y"] + round(L["video_h"] * L.get("watermark_y", 0.8)) - wm.height // 2
        img.alpha_composite(wm, ((W - ww) // 2, wy))
    if bar == "none":
        img.save(out)
        return
    by, bh = L["video_y"] + L["video_h"], L["bar_h"]
    d.rectangle([0, by, W, by + bh], fill="black")
    if Path(L["bar_logo"]).is_file():
        logo = Image.open(L["bar_logo"]).convert("RGBA")
        logo = logo.resize((round(logo.width * bh * 0.72 / logo.height), round(bh * 0.72)), Image.LANCZOS)
        img.alpha_composite(logo, (34, by + round(bh * 0.14)))
    else:
        d.text((34, by + bh / 2), "KICK", font=font(L["font_file"], round(bh * 0.72)), fill=KICK_GREEN, anchor="lm")
    d.text((W - 34, by + bh / 2), f"KICK.COM/{streamer.upper()}", font=font(L["font_file"], round(bh * 0.36)),
           fill="white", anchor="rm")
    img.save(out)


def clip_layout(cfg, camp=None) -> dict:
    """clipping.layout with the campaign's own `layout` table on top (e.g. the whole 16:9 frame for IRL videos,
    where a square crop can cut the person the brief wants in focus)."""
    return {**cfg["clipping"]["layout"], **((camp or {}).get("layout") or {})}


# ---------- clip editing (owner 06.12): word subtitles, pauses cut, punch-in shots, a look per channel ----------

M, SP = "/usr/share/fonts/opentype/montserrat/Montserrat-", "/usr/share/fonts/opentype/league-spartan/LeagueSpartan-"
CLIP_STYLES = [  # one per channel (account `style`, else its place in the config): no two channels look alike
    {"font": "Montserrat Black", "size": 80, "color": "#FFFFFF", "active": "#FFE600", "edge": "#000000", "box": False,
     "upper": True, "words": 3, "gap": 120, "hook_font": M + "Black.otf", "plate": "#FFFFFF", "ink": "#000000",
     "bg": "blur", "dim": -0.12, "close": 1.22},
    {"font": "League Spartan Black", "size": 84, "color": "#FFFFFF", "active": "#00E5FF", "edge": "#000000",
     "box": True, "upper": True, "words": 2, "gap": 170, "hook_font": SP + "Black.otf", "plate": "#111111",
     "ink": "#FFFFFF", "bg": "blur", "dim": -0.32, "close": 1.26},
    {"font": "Bebas Neue Bold", "size": 110, "color": "#FFFFFF", "active": "#FF3B3B", "edge": "#000000", "box": False,
     "upper": True, "words": 3, "gap": 110, "hook_font": "/usr/share/fonts/opentype/bebas-neue/BebasNeue-Bold.otf",
     "plate": "#FFE600", "ink": "#000000", "bg": "#111111", "close": 1.2},
    {"font": "Lato Black", "size": 74, "color": "#FFFFFF", "active": "#7CFF4F", "edge": "#000000", "box": False,
     "upper": False, "words": 4, "gap": 210, "hook_font": "/usr/share/fonts/truetype/lato/Lato-Black.ttf",
     "plate": "#FFFFFF", "ink": "#111111", "bg": "blur", "dim": -0.2, "close": 1.18},
    {"font": "Roboto Black", "size": 82, "color": "#FFD400", "active": "#FFFFFF", "edge": "#000000", "box": False,
     "upper": True, "words": 2, "gap": 140,
     "hook_font": "/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Black.ttf", "plate": "#FF2D55",
     "ink": "#FFFFFF", "bg": "blur", "dim": -0.25, "close": 1.28},
    {"font": "Open Sans Extrabold", "size": 74, "color": "#FFFFFF", "active": "#FF9F1C", "edge": "#0B1E3F",
     "box": True, "upper": False, "words": 3, "gap": 130,
     "hook_font": "/usr/share/fonts/truetype/open-sans/OpenSans-ExtraBold.ttf", "plate": "#FFFFFF",
     "ink": "#0B1E3F", "bg": "#0B1E3F", "close": 1.2},
    {"font": "Montserrat ExtraBold", "size": 76, "color": "#FFFFFF", "active": "#B388FF", "edge": "#000000",
     "box": False, "upper": True, "words": 3, "gap": 190, "hook_font": M + "ExtraBold.otf", "plate": "#B388FF",
     "ink": "#000000", "bg": "blur", "dim": -0.12, "close": 1.24},
    {"font": "League Spartan ExtraBold", "size": 80, "color": "#000000", "active": "#E10600", "edge": "#FFFFFF",
     "box": True, "upper": True, "words": 3, "gap": 150, "hook_font": SP + "ExtraBold.otf", "plate": "#FFFFFF",
     "ink": "#E10600", "bg": "blur", "dim": -0.28, "close": 1.22},
    {"font": "Lato Heavy", "size": 78, "color": "#FFFFFF", "active": "#00FF85", "edge": "#000000", "box": False,
     "upper": False, "words": 3, "gap": 125, "hook_font": "/usr/share/fonts/truetype/lato/Lato-Heavy.ttf",
     "plate": "#00FF85", "ink": "#000000", "bg": "#1A1A1A", "close": 1.25},
]


def words_of(src, cfg, language="en") -> list[tuple[float, float, str]]:
    """Every spoken word with its time (faster-whisper, clipping.edit.model; small: better words than the base
    model of the speech check)."""
    import numpy as np
    from clips import trends  # trends imports this module
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le",
                          "-"], capture_output=True, check=True).stdout
    segs, _ = trends._whisper(cfg["clipping"].get("edit", {}).get("model", "small")).transcribe(
        np.frombuffer(raw, np.float32), language=language, beam_size=5, vad_filter=True, word_timestamps=True)
    return [(w.start, w.end, w.word.strip()) for s in segs for w in s.words if w.word.strip()]


def shots(words, dur, max_pause, shot_sec, rng) -> list[tuple[float, float, list]]:
    """The cut: every silence longer than max_pause shortened to it, then the pieces split at word ends into shots
    of shot_sec (each cut is a punch-in or back, which hides the jump). Shot = (start, end, its words)."""
    if not words:
        return [(0.0, dur, [])]
    pad, pieces = max_pause / 2, [[words[0]]]
    for w in words[1:]:
        if w[0] - pieces[-1][-1][1] > max_pause:
            pieces.append([w])
        else:
            pieces[-1].append(w)
    out = []
    for i, p in enumerate(pieces):
        s = max(0.0, p[0][0] - (0.15 if i == 0 else pad))
        e = min(dur, p[-1][1] + (0.6 if i == len(pieces) - 1 else pad))  # the payoff gets its moment
        cur, start, target = [], s, rng.uniform(*shot_sec)
        for j, w in enumerate(p):
            cur.append(w)
            if j + 1 < len(p) and w[1] - start >= target and e - w[1] > 1.0:
                cut = (w[1] + p[j + 1][0]) / 2
                out.append((start, cut, cur))
                cur, start, target = [], cut, rng.uniform(*shot_sec)
        out.append((start, e, cur))
    return out


def _ass_color(hex_rgb, alpha=0) -> str:
    h = hex_rgb.lstrip("#")
    return f"&H{alpha:02X}{h[4:6]}{h[2:4]}{h[0:2]}".upper()


def _ass_time(t) -> str:
    cs = round(max(t, 0) * 100)
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def ass_subs(cut, st, W, H, y) -> str:
    """Word-by-word subtitles in the output timeline: a few words at a time, the spoken one in the active color."""
    words, off = [], 0.0
    for s, e, ws in cut:
        words += [(off + a - s, off + min(b, e) - s, t) for a, b, t in ws]
        off += e - s
    chunks = [[]]
    for i, w in enumerate(words):
        chunks[-1].append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        if nxt and (len(chunks[-1]) >= st["words"] or w[2][-1] in ".,?!" or nxt[0] - w[1] > 0.3):
            chunks.append([])
    edge = _ass_color(st["edge"], 0x30 if st["box"] else 0)
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: {W}\nPlayResY: {H}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: S,{font},{size},{c},{c},{edge},{edge},-1,0,0,0,100,100,0,0,{bs},{ol},0,5,60,60,0,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n").format(
        W=W, H=H, font=st["font"], size=st["size"], c=_ass_color(st["color"]), edge=edge,
        bs=3 if st["box"] else 1, ol=14 if st["box"] else 6)
    clean = lambda t: (t.upper() if st["upper"] else t).strip(".,").replace("{", "").replace("}", "")  # noqa: E731
    lines = []
    for n, ch in enumerate(chunks):
        nxt_start = next((c[0][0] for c in chunks[n + 1:] if c), off)
        for j, w in enumerate(ch):
            t0 = ch[0][0] if j == 0 else w[0]
            t1 = ch[j + 1][0] if j + 1 < len(ch) else min(w[1] + 0.3, nxt_start)
            text = " ".join(f"{{\\c{_ass_color(st['active'])}}}{clean(x[2])}{{\\c}}" if k == j else clean(x[2])
                            for k, x in enumerate(ch))
            if t1 > t0:
                lines.append(f"Dialogue: 0,{_ass_time(t0)},{_ass_time(t1)},S,,0,0,0,,{{\\pos({W // 2},{y})}}{text}")
    return head + "\n".join(lines) + "\n"


def build_clip(src, hook, streamer, cfg, out, seed="", camp=None, style=None) -> dict:
    """One clipping.net video: background, the stream cropped into the video box with a small per-post variation
    (zoom, position, color), the overlay on top. With a channel style (clipping.edit) also edited: pauses cut,
    a punch-in on every other shot, word subtitles under the video in the channel's look.
    Validated; a bad file never replaces `out`."""
    L, c, st = clip_layout(cfg, camp), cfg["compose"], style or {}
    W, H, fps = c["width"], c["height"], c["fps"]
    VW, VH, VY = L["video_w"], L["video_h"], L["video_y"]
    info = probe(src)
    if not info["video"]:
        raise ValueError(f"no video stream in {src}")
    dur = info["duration"]
    r = random.Random(seed)
    z, fx, fy = r.uniform(1.0, 1.08), r.uniform(0.42, 0.58), r.uniform(0.42, 0.58)
    sat, con = r.uniform(0.96, 1.08), r.uniform(0.98, 1.05)
    ed = cfg["clipping"].get("edit", {})
    words = words_of(src, cfg, (camp or {}).get("language", "en")) if style and info["audio"] else []
    cut = shots(words, dur, (camp or {}).get("max_pause", ed.get("max_pause", 0.35)), ed.get("shot_sec", (2.5, 4.5)),
                r) if words else [(0.0, dur, [])]
    total = round(sum(e - s for s, e, _ in cut), 3)
    out = Path(out)
    part = out.with_name(out.name + ".part.mp4")
    with tempfile.TemporaryDirectory(dir=cfg["data"] / "tmp") as tmp:
        overlay = Path(tmp) / "overlay.png"
        clip_overlay_png(cfg, hook, streamer, overlay, camp, style)
        args = ["ffmpeg", "-v", "error", "-y", "-i", src, "-loop", "1", "-framerate", fps, "-i", overlay]
        audio = "[0:a]"
        if info["audio"] is None:
            args += ["-f", "lavfi", "-t", dur, "-i", "anullsrc=r=48000:cl=stereo"]
            audio = "[2:a]"
        n = len(cut)
        graph = (f"[0:v]fps={fps},setsar=1,split={n}{''.join(f'[s{i}]' for i in range(n))};"
                 f"{audio}aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                 f"asplit={n}{''.join(f'[t{i}]' for i in range(n))};")
        for i, (s, e, _) in enumerate(cut):
            zi, fyi = (z * st.get("close", 1.2), min(fy, 0.42)) if i % 2 else (z, fy)  # close-ups lean to the faces
            fade = f",afade=t=in:d=0.02,afade=t=out:st={max(e - s - 0.02, 0):.3f}:d=0.02" if n > 1 else ""
            graph += (f"[s{i}]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS,"
                      f"scale={round(VW * zi)}:{round(VH * zi)}:force_original_aspect_ratio=increase,"
                      f"crop={VW}:{VH}:(iw-{VW})*{fx:.3f}:(ih-{VH})*{fyi:.3f},"
                      f"eq=saturation={sat:.3f}:contrast={con:.3f},setsar=1[f{i}];"
                      f"[t{i}]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS{fade}[u{i}];")
        graph += f"{''.join(f'[f{i}][u{i}]' for i in range(n))}concat=n={n}:v=1:a=1[fg0][a0];[fg0]split[fg][bs];"
        bg = st.get("bg", "blur" if L["background"] == "blur" else "#000000")
        # setsar=1: scale keeps the picture's shape by stretching the pixels, and players then stretch the video
        graph += (f"[bs]scale={W}:{H},setsar=1,drawbox=c=0x{bg[1:]}:t=fill[bg];" if bg.startswith("#") else
                  f"[bs]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,gblur=sigma=28,"
                  f"eq=brightness={st.get('dim', -0.12)}[bg];")
        subs = ""
        if words:
            ass = Path(tmp) / "subs.ass"
            ass.write_text(ass_subs(cut, st, W, H, min(VY + VH + st["gap"], H - 260)), encoding="utf-8")
            subs = f",ass={ass.as_posix()}:fontsdir=/usr/share/fonts"
        graph += (f"[bg][fg]overlay={(W - VW) // 2}:{VY}[m];[m][1:v]overlay=0:0:shortest=1{subs},setsar=1,format=yuv420p[v];"
                  "[a0]apad[o]")
        run(args + ["-filter_complex", graph, "-map", "[v]", "-map", "[o]", "-t", total,
                    *_encode_args(cfg, c["crf"], c["preset"]), part])
    problems = check_file(part, cfg, total)
    if problems:
        part.unlink(missing_ok=True)
        raise ValueError("; ".join(problems))
    os.replace(part, out)
    return {"duration": total, "hook": hook, "streamer": streamer, "shots": n, "words": len(words)}
