#!/usr/bin/env python3
"""Morning Memo builder.

  python tools/memo.py all        # samples (only missing ones) + episodes
  python tools/memo.py episodes   # render any scripts/*.md without an MP3, rebuild feed
  python tools/memo.py samples    # render the voice sampler into site/samples
  python tools/memo.py feed       # rebuild feed + index only

Needs OPENROUTER_API_KEY in the environment, plus ffmpeg/ffprobe on PATH.
Episode covers (tools/cover.py) also need Pillow and numpy; without them episodes
still render and simply use the show cover.
The published site lives in ./site and is deployed to GitHub Pages by the workflow.
"""
import datetime as dt
import email.utils
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config.json").read_text())
SCRIPTS = ROOT / "scripts"
SITE = ROOT / "site"
PUB = SITE / CFG["feed_path"]          # unguessable folder holding feed + audio
EPISODES = PUB / "episodes"
SAMPLES = PUB / "samples"
API = "https://openrouter.ai/api/v1/audio/speech"


def annotate(msg: str):
    """Surface a message as a GitHub Actions annotation (readable without raw logs)."""
    print(f"::warning::{msg}" if os.environ.get("GITHUB_ACTIONS") else msg, flush=True)


# ---------- text ----------

def speakable(md: str) -> str:
    """Strip markdown so the voice doesn't read symbols aloud."""
    md = re.sub(r"<!--.*?-->", "", md, flags=re.S)   # debug notes never get spoken
    out = []
    for line in md.splitlines():
        if re.match(r"^\s*#", line):                   # headings are for the file, not the ear
            continue
        line = re.sub(r"^\s*[-*]\s+", "", line)        # bullets
        line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)  # links
        line = re.sub(r"[*_`]", "", line)
        line = line.replace("—", ", ").replace("–", "-")
        out.append(line.strip())
    text = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def speakable_sections(md: str) -> list:
    """Speakable text split at each # heading, so topics get a longer pause between them."""
    md = re.sub(r"<!--.*?-->", "", md, flags=re.S)
    parts = re.split(r"(?m)^\s*#.*$", md)
    return [t for t in (speakable(p) for p in parts) if t]


def chunks(text: str, limit: int):
    """Split on paragraphs, then sentences, never mid-sentence."""
    parts, cur = [], ""
    for para in text.split("\n\n"):
        pieces = [para] if len(para) <= limit else re.split(r"(?<=[.!?])\s+", para)
        for p in pieces:
            if len(cur) + len(p) + 2 > limit and cur:
                parts.append(cur.strip())
                cur = ""
            cur += p + "\n\n"
    if cur.strip():
        parts.append(cur.strip())
    return parts


# ---------- audio ----------

PCM_ONLY = ("google/",)   # these providers reject mp3 and return raw 24kHz 16-bit mono PCM


def tts(text: str, model: str, voice: str, params=None):
    """Returns (audio_bytes, fmt) where fmt is 'mp3' or 'pcm'."""
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        sys.exit("OPENROUTER_API_KEY is not set")
    fmt = "pcm" if model.startswith(PCM_ONLY) else "mp3"
    def payload(fmt):
        d = {"model": model, "input": text, "response_format": fmt}
        if voice:                     # empty voice = the model's default voice
            d["voice"] = voice
        d.update(params or {})        # e.g. speed, or provider.options.elevenlabs.voice_settings
        return json.dumps(d).encode()
    body = payload(fmt)
    for attempt in range(4):
        req = urllib.request.Request(API, data=body, headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "HTTP-Referer": CFG["site_url"],
            "X-Title": CFG["title"],
        })
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                data = r.read()
            if len(data) < 1000:
                raise RuntimeError(f"suspiciously small audio ({len(data)} bytes)")
            return data, fmt
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:400]
            if e.code == 400 and fmt == "mp3" and '"pcm"' in msg:
                fmt = "pcm"
                body = payload(fmt)
                continue
            if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(5 * 2 ** attempt)
                continue
            raise RuntimeError(f"TTS {model} failed: HTTP {e.code} {msg}")
        except (urllib.error.URLError, TimeoutError, RuntimeError):
            if attempt < 3:
                time.sleep(5 * 2 ** attempt)
                continue
            raise


def render(sections, model: str, voice: str, out: Path, limit: int, direction: str = "",
           params=None):
    """TTS each chunk, normalise to one format, join with pauses, encode MP3.

    sections is a list of texts (one per topic) or a single string. Chunks inside a
    section get a short gap; sections get a longer one (tts.section_pause seconds).
    direction is an Eleven v4 style audio tag like "[relaxed, warm]". It goes at the
    start of every chunk, because a tag only carries forward within one request.
    """
    if isinstance(sections, str):
        sections = [sections]
    pause = float(CFG["tts"].get("section_pause", 1.5))
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        wavs = []   # (section index, wav)
        pieces = [(si, c) for si, sec in enumerate(sections) for c in chunks(sec, limit)]
        for i, (si, piece) in enumerate(pieces):
            raw = tmp / f"raw{i}"
            data, fmt = tts(f"{direction} {piece}" if direction else piece, model, voice, params)
            raw.write_bytes(data)
            wav = tmp / f"c{i}.wav"
            src = ["-f", "s16le", "-ar", "24000", "-ac", "1"] if fmt == "pcm" else []
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *src, "-i", raw,
                            "-ar", "44100", "-ac", "1", wav], check=True)
            wavs.append((si, wav))
        gaps = {}
        for name, secs in (("gap", 0.6), ("pause", pause)):
            gaps[name] = tmp / f"{name}.wav"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            "anullsrc=r=44100:cl=mono", "-t", str(secs), gaps[name]], check=True)
        lst = tmp / "list.txt"
        seq = []
        for i, (si, w) in enumerate(wavs):
            if i:
                seq.append(gaps["pause"] if si != wavs[i - 1][0] else gaps["gap"])
            seq.append(w)
        lst.write_text("".join(f"file '{p}'\n" for p in seq))
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                        "-i", lst, "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                        "-codec:a", "libmp3lame", "-b:a", "96k", "-ar", "44100", out],
                       check=True)


def duration(p: Path) -> int:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", p], capture_output=True, text=True)
    try:
        return int(float(r.stdout.strip()))
    except ValueError:
        return 0


# ---------- transcripts ----------

def _ts(t: float) -> str:
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def readable(md: str) -> str:
    """Speakable text minus audio tags like [relaxed], for transcripts and summaries."""
    return re.sub(r"[ \t]*\[[^\]\n]{1,40}\][ \t]*", " ", speakable(md)).replace("\n ", "\n").strip()


def write_transcripts(script: Path, secs: float):
    """Write a WebVTT caption file and a plain-text transcript beside the episode.

    The TTS gives no word timings, so each sentence gets a slice of the episode's
    length in proportion to its characters. Close enough to follow along.
    """
    text = readable(script.read_text())
    sentences = [x.strip() for para in text.split("\n\n")
                 for x in re.split(r"(?<=[.!?])\s+", para) if x.strip()]
    total = sum(len(x) for x in sentences) or 1
    cues, t = [], 0.0
    for x in sentences:
        end = t + secs * len(x) / total
        cues.append(f"{_ts(t)} --> {_ts(end)}\n{x}")
        t = end
    (EPISODES / f"{script.stem}.vtt").write_text("WEBVTT\n\n" + "\n\n".join(cues) + "\n")
    (EPISODES / f"{script.stem}.txt").write_text(text + "\n")


# ---------- feed ----------

def episode_title(day: dt.date) -> str:
    return f"{CFG['title']} - {day.strftime('%a %b')} {day.day}"


def episode_art(day: dt.date):
    """Make that day's cover (tools/cover.py) if it isn't there yet and return its path.

    Never fatal: if the art can't be made, the episode just uses the show cover.
    """
    out = EPISODES / f"{day.isoformat()}.jpg"
    if not out.exists():
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import cover
            cover.episode(day, out)
            print(f"  cover -> {out.name}")
        except Exception as e:
            out.unlink(missing_ok=True)
            annotate(f"no episode cover for {day}: {type(e).__name__}: {e}")
            return None
    return out


def build_feed():
    PUB.mkdir(parents=True, exist_ok=True)
    base = f"{CFG['site_url'].rstrip('/')}/{CFG['feed_path']}"
    eps = sorted(EPISODES.glob("*.mp3"), reverse=True) if EPISODES.exists() else []
    items = []
    for mp3 in eps:
        day = dt.date.fromisoformat(mp3.stem)
        script = SCRIPTS / f"{mp3.stem}.md"
        summary = ""
        secs = duration(mp3)
        transcript = ""
        if script.exists():
            first = next((l for l in readable(script.read_text()).splitlines() if l), "")
            summary = first[:240]
            if secs:
                write_transcripts(script, secs)
                transcript = (
                    f'\n      <podcast:transcript url="{base}/episodes/{mp3.stem}.vtt" type="text/vtt" language="en"/>'
                    f'\n      <podcast:transcript url="{base}/episodes/{mp3.stem}.txt" type="text/plain" language="en"/>')
        art = episode_art(day)
        image = f'\n      <itunes:image href="{base}/episodes/{art.name}"/>' if art else ""
        pub = dt.datetime.combine(day, dt.time(6, 0), tzinfo=dt.timezone(dt.timedelta(hours=-4)))
        items.append(f"""    <item>
      <title>{html.escape(episode_title(day))}</title>
      <description>{html.escape(summary)}</description>
      <enclosure url="{base}/episodes/{mp3.name}" length="{mp3.stat().st_size}" type="audio/mpeg"/>
      <guid isPermaLink="false">memo-{mp3.stem}</guid>
      <pubDate>{email.utils.format_datetime(pub)}</pubDate>
      <itunes:duration>{secs // 60}:{secs % 60:02d}</itunes:duration>
      <itunes:explicit>false</itunes:explicit>{image}{transcript}
    </item>""")
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:podcast="https://podcastindex.org/namespace/1.0">
  <channel>
    <title>{html.escape(CFG['title'])}</title>
    <link>{base}/</link>
    <description>{html.escape(CFG['description'])}</description>
    <language>en-us</language>
    <itunes:author>{html.escape(CFG['author'])}</itunes:author>
    <itunes:image href="{base}/cover-dawn.jpg"/>
    <itunes:explicit>false</itunes:explicit>
    <itunes:block>Yes</itunes:block>
    <itunes:category text="News"/>
{chr(10).join(items)}
  </channel>
</rss>
"""
    (PUB / "feed.xml").write_text(feed)
    (SITE / "index.html").write_text("<!doctype html><meta charset=utf-8><title>.</title>")
    (SITE / ".nojekyll").write_text("")
    print(f"feed: {len(items)} episodes -> {base}/feed.xml")


def prune():
    keep = CFG.get("keep_episodes", 30)
    eps = sorted(EPISODES.glob("*.mp3"), reverse=True) if EPISODES.exists() else []
    for old in eps[keep:]:
        old.unlink()
        for side in (old.with_suffix(".vtt"), old.with_suffix(".txt"), old.with_suffix(".jpg")):
            side.unlink(missing_ok=True)
        print(f"pruned {old.name}")


# ---------- commands ----------

def cmd_episodes():
    tts_cfg = CFG["tts"]
    made = 0
    for script in sorted(SCRIPTS.glob("????-??-??.md"))[-CFG.get("keep_episodes", 30):]:
        try:
            dt.date.fromisoformat(script.stem)
        except ValueError:
            continue
        out = EPISODES / f"{script.stem}.mp3"
        if out.exists():
            continue
        secs = speakable_sections(script.read_text())
        print(f"rendering {script.name}: {sum(map(len, secs))} chars in {len(secs)} sections "
              f"with {tts_cfg['model']}")
        render(secs, tts_cfg["model"], tts_cfg["voice"], out, tts_cfg["max_chunk_chars"],
               tts_cfg.get("direction", ""), tts_cfg.get("params"))
        print(f"  -> {out.name} ({duration(out)}s)")
        made += 1
    prune()
    build_feed()
    print(f"done, {made} new episode(s)")


def cmd_samples():
    rows = []
    for i, s in enumerate(CFG["samples"]):
        name = f"{i + 1:02d}-" + re.sub(r"[^a-z0-9]+", "-", s["label"].lower()).strip("-") + ".mp3"
        out = SAMPLES / name
        try:
            if not out.exists():
                print(f"sampling {s['label']}")
                text = speakable_sections((SCRIPTS / s.get("script", "sample.md")).read_text())
                render(text, s["model"], s["voice"], out, CFG["tts"]["max_chunk_chars"],
                       s.get("direction", ""), s.get("params"))
            rows.append((s, name, None))
        except Exception as e:  # keep going so one bad model doesn't sink the page
            annotate(f"sample {s['label']} failed: {str(e)[:300]}")
            rows.append((s, None, str(e)[:200]))
    cards = []
    for s, name, err in rows:
        body = (f'<audio controls preload="none" src="{name}"></audio>' if name
                else f'<p class="err">Failed: {html.escape(err)}</p>')
        cards.append(f"""<section><h2>{html.escape(s['label'])}</h2>
<p class="m">{html.escape(s['model'])} &middot; {html.escape(s['voice'] or 'default voice')}{(' &middot; ' + html.escape(s['direction'])) if s.get('direction') else ''}{(' &middot; ' + html.escape(json.dumps(s['params']))) if s.get('params') else ''}</p>{body}</section>""")
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Voice Sampler</title><style>
:root{{--bg:#f7f5f0;--fg:#1d1b18;--mute:#6b665d;--card:#fff;--line:#e4dfd5;--err:#a33}}
@media (prefers-color-scheme:dark){{:root{{--bg:#151412;--fg:#ece8e0;--mute:#9a948a;--card:#1f1d1a;--line:#2e2b27;--err:#e88}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:16px/1.45 -apple-system,system-ui,sans-serif;padding:24px 16px 48px}}
main{{max-width:560px;margin:auto}}h1{{font-size:26px;margin:0 0 4px}}.lede{{color:var(--mute);margin:0 0 20px}}
section{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px;margin:0 0 12px}}
h2{{font-size:17px;margin:0}}.m{{color:var(--mute);font-size:13px;margin:2px 0 10px}}audio{{width:100%}}.err{{color:var(--err);font-size:14px}}
</style></head><body><main><h1>Voice Sampler</h1>
<p class="lede">Same script, every candidate. Pick the one you'd want in your ears at 6:30am.</p>
{''.join(cards)}</main></body></html>"""
    SAMPLES.mkdir(parents=True, exist_ok=True)
    (SAMPLES / "index.html").write_text(page)
    build_feed()


def cmd_all():
    """Samples are cached per file, so this only spends money on new ones."""
    cmd_samples()
    cmd_episodes()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    {"all": cmd_all, "episodes": cmd_episodes, "samples": cmd_samples, "feed": build_feed}[cmd]()
