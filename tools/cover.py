#!/usr/bin/env python3
"""Morning Memo artwork: a soft sunrise gradient with a lowercase title.

  python tools/cover.py show cover.jpg            # the show cover (fixed look)
  python tools/cover.py 2026-12-18 out.jpg        # that day's episode cover

Each day's cover is the same design with small, repeatable changes drawn from
the date: the sky and glow colours drift a little, the horizon tilts and rolls
differently, and the light comes up from a different spot. The date sits small
in the bottom-left corner.

Needs Pillow and numpy. memo.py treats a failure here as "no episode art today",
never as a failed episode.

If you change the show cover, give the file a new name and update the
itunes:image line in memo.py: podcast apps may not refresh art that keeps its URL.
"""
import colorsys
import datetime as dt
import random
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

FONT = Path(__file__).resolve().parent / "fonts" / "InterDisplay-SemiBold.otf"
G = 600        # the gradient is smooth, so it is computed small and scaled up
GRAIN = 1.0    # just enough noise to stop banding; more balloons the file size

# The base look (also the show cover).
STOPS = [(0.00, "#2f55d8"), (0.22, "#5f72f0"), (0.40, "#a884ee"),
         (0.55, "#f58fb8"), (0.72, "#ffa56a"), (0.88, "#ffcf5e"), (1.00, "#fff2b0")]
BASE = dict(
    stops=STOPS, tilt=-0.10, wave=0.045, phase=(0.6, 2.1),
    # (centre x, centre y, radius x, radius y, colour, strength)
    blooms=[(0.40, 1.00, 0.70, 0.30, "#fff6c4", 0.50),
            (0.95, 0.55, 0.40, 0.26, "#ff7aa8", 0.20),
            (0.05, 0.12, 0.45, 0.30, "#3aa0ff", 0.25)],
    date_colour="#27308f",
)


def _rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))


def _hex(rgb):
    return "#%02x%02x%02x" % tuple(int(round(max(0.0, min(1.0, c)) * 255)) for c in rgb)


def _shift(colour, hue_deg=0.0, sat=1.0, light=0.0):
    """Nudge a colour's hue (degrees), saturation (multiplier) and lightness (offset)."""
    h, l, s = colorsys.rgb_to_hls(*_rgb(colour))
    return _hex(colorsys.hls_to_rgb((h + hue_deg / 360.0) % 1.0,
                                    max(0.0, min(1.0, l + light)),
                                    max(0.0, min(1.0, s * sat))))


def look_for(day: dt.date) -> dict:
    """The base look with small changes that are always the same for a given date."""
    r = random.Random(day.isoformat())
    # Each zone of the sky drifts on its own, inside limits that keep it a sunrise:
    # the warm end may lean orange but never green, the top stays blue to violet.
    sky = dict(hue_deg=r.uniform(-16, 14), sat=r.uniform(0.92, 1.05), light=r.uniform(-0.03, 0.03))
    rose = dict(hue_deg=r.uniform(-12, 12), sat=r.uniform(0.92, 1.05), light=r.uniform(-0.02, 0.02))
    warm = dict(hue_deg=r.uniform(-10, 4), sat=r.uniform(0.94, 1.04), light=r.uniform(-0.02, 0.02))
    zones = [sky, sky, sky, rose, warm, warm, warm]
    stops = []
    for i, ((pos, colour), zone) in enumerate(zip(STOPS, zones)):
        if 0 < i < len(STOPS) - 1:
            pos += r.uniform(-0.035, 0.035)
        stops.append((pos, _shift(colour, **zone)))

    side = r.choice((0, 1))  # which side the rose accent sits on; the blue one takes the other
    blooms = [
        (r.uniform(0.12, 0.88), r.uniform(0.96, 1.04), r.uniform(0.55, 0.75), r.uniform(0.26, 0.32),
         _shift("#fff6c4", warm["hue_deg"]), r.uniform(0.42, 0.55)),
        (0.95 if side else 0.05, r.uniform(0.45, 0.65), 0.40, 0.26,
         _shift("#ff7aa8", rose["hue_deg"]), r.uniform(0.14, 0.24)),
        (0.05 if side else 0.95, r.uniform(0.05, 0.20), 0.45, 0.30,
         _shift("#3aa0ff", sky["hue_deg"]), r.uniform(0.18, 0.28)),
    ]
    return dict(
        stops=stops, tilt=r.uniform(-0.45, 0.45), wave=r.uniform(0.030, 0.060),
        phase=(r.uniform(0, 6.283), r.uniform(0, 6.283)), blooms=blooms,
        date_colour=_shift(BASE["date_colour"], sky["hue_deg"]),
    )


def _ramp(t, stops):
    out = np.zeros(t.shape + (3,), np.float32)
    for (a, ca), (b, cb) in zip(stops, stops[1:]):
        m = (t >= a) & (t <= b)
        u = (t[m] - a) / (b - a)
        u = (u * u * (3 - 2 * u))[:, None]          # smoothstep between stops
        out[m] = np.float32(_rgb(ca)) * (1 - u) + np.float32(_rgb(cb)) * u
    return out


def _gradient(look):
    ys, xs = np.mgrid[0:G, 0:G].astype(np.float32) / (G - 1)
    # the "horizon" is not a ruler-straight band: it tilts and rolls gently
    t = ys + look["tilt"] * (xs - 0.5) * 0.5
    t += look["wave"] * np.sin(xs * 2 * np.pi * 0.85 + look["phase"][0])
    t += look["wave"] * 0.5 * np.sin(xs * 2 * np.pi * 1.9 + look["phase"][1] + ys * 2.0)
    t = (t - t.min()) / (t.max() - t.min())
    img = _ramp(t, look["stops"])
    for cx, cy, rx, ry, colour, strength in look["blooms"]:
        glow = np.exp(-(((xs - cx) / rx) ** 2 + ((ys - cy) / ry) ** 2)) * strength
        # screen blend: brightens toward the colour with no hard edge (so, no sun disc)
        img = 1 - (1 - img) * (1 - np.float32(_rgb(colour)) * glow[..., None])
    return np.clip(img, 0, 1)


def render(look, out, size=3000, date_text=None, seed=7):
    small = _gradient(look)
    chans = [np.asarray(Image.fromarray(small[..., c] * 255.0, "F").resize((size, size), Image.BICUBIC))
             for c in range(3)]
    big = np.stack(chans, axis=-1)
    grain = np.random.default_rng(seed).normal(0, GRAIN, (size, size, 1)).astype(np.float32)
    im = Image.fromarray(np.clip(big + grain, 0, 255).astype(np.uint8), "RGB")

    d = ImageDraw.Draw(im)
    margin = int(size * 0.095)
    px = int(size * 470 / 3000)
    font = ImageFont.truetype(str(FONT), px)
    y = margin - d.textbbox((0, 0), "m", font=font)[1] + int(size * 0.012)
    for line in ("morning", "memo"):
        # line each word up on its ink, not on the font's side bearing
        d.text((margin - d.textbbox((0, 0), line, font=font)[0], y), line, font=font, fill="#ffffff")
        y += px
    if date_text:
        small_font = ImageFont.truetype(str(FONT), int(size * 0.058))
        box = d.textbbox((0, 0), date_text, font=small_font)
        d.text((margin - box[0], size - margin - box[3]), date_text, font=small_font,
               fill=look["date_colour"])

    out = Path(out)
    if out.suffix.lower() in (".jpg", ".jpeg"):
        im.save(out, quality=87, subsampling=0, optimize=True)
    else:
        im.save(out)


def show(out, size=3000):
    render(BASE, out, size)


def episode(day: dt.date, out, size=2000):
    label = day.strftime("%a %b ").lower() + str(day.day)      # e.g. "fri dec 18"
    render(look_for(day), out, size, date_text=label, seed=day.toordinal())


if __name__ == "__main__":
    what, dest = sys.argv[1], sys.argv[2]
    show(dest) if what == "show" else episode(dt.date.fromisoformat(what), dest)
