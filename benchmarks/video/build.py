"""build.py FILM: comparison.mp4 and poster.png in the current folder, from the select.json of analyze.py (the runs the rule picked) and the film.

Needs PyAV, Pillow, ffmpeg, and the font Helvetica Neue of macOS.

The first part runs in real time: at the time t after the jump every panel shows the picture that its program's player showed last at t,
by the log of that run. The pictures come from the same film file; the checksums in the log say that they are the ones the player decoded."""
import json, subprocess, sys
from pathlib import Path
import av
from PIL import Image, ImageDraw, ImageFont

base, FILM = Path(), sys.argv[1]
sel = json.loads((base / 'select.json').read_text())
FPS, W, H = 60, 1920, 1080
SHOW = 'spectre-lt', 'Stremio', 'TorrServer'
SHOW = sorted(SHOW, key=lambda k: sel[k]['run']['seconds'])
BLUE, GREY, INK, INK2, LINE = '#1f6fe0', '#8b93a0', '#16181d', '#5b606b', '#d5d9e0'
BEFORE, AFTER, RESULT, END = 2.0, 8.0, 9.5, 10.5  # seconds of video for each part
PW, PH, GAP, LEFT, TOP = 584, 249, 24, 60, 276
CREDIT = 'Clips, muted: Sintel, © copyright Blender Foundation | durian.blender.org, CC BY 3.0'
face = lambda size, bold=False: ImageFont.truetype('/System/Library/Fonts/HelveticaNeue.ttc', size, index=1 if bold else 0)
F = {(s, b): face(s, b) for s in (42, 44, 46, 48, 50, 54, 56, 58, 60, 62, 64, 72, 80, 84, 130) for b in (False, True)}


def text(d, xy, s, size, bold=False, fill=INK, anchor='ls'):
    f = F[size, bold]
    if anchor[0] == 'l' and xy[0] + d.textlength(s, f) > W - 40:
        raise SystemExit(f'too wide: {s}')
    d.text(xy, s, font=f, fill=fill, anchor=anchor)


def pictures():
    need = {p[0] for k in SHOW for p in sel[k]['run']['before'] + sel[k]['run']['after']}
    out = {}
    with av.open(FILM) as c:
        v = c.streams.video[0]; v.codec_context.thread_count = 4
        for first, last in ((int((8 - BEFORE - 1) * 1000), 8000), (322208, 331300)):
            c.seek(first, stream=v)
            for f in c.decode(v):
                ms = round(float(f.pts * v.time_base) * 1000)
                if ms > last + 200: break
                if ms in need and ms >= first:
                    out[ms] = f.to_image(width=PW * 2, height=PH * 2, interpolation='LANCZOS', src_colorspace='ITU709', src_color_range='MPEG', dst_color_range='JPEG').resize((PW, PH), Image.LANCZOS)
    return out


ORDER = {k: i for i, k in enumerate(SHOW)}
colour = lambda k: BLUE if k.startswith('spectre') else GREY
MAXIMUM = 4.0


def race(t, pic):
    im = Image.new('RGB', (W, H), 'white'); d = ImageDraw.Draw(im)
    text(d, (LEFT - 4, 94), 'Jump to a new scene', 84, True)
    text(d, (LEFT, 158), 'The film is still downloading. How long until the picture appears?', 54, fill=INK2)
    for k in SHOW:
        i, run = ORDER[k], sel[k]['run']
        x, first = LEFT + i * (PW + GAP), run['after'][0][2]
        text(d, (x, TOP - 24), k, 54, True, BLUE if k == 'spectre-lt' else INK)
        if k == 'spectre-lt': text(d, (x + d.textlength(k, F[54, True]) + 18, TOP - 24), 'fast mode', 50, fill=INK2)
        rows = [p for p in run['before'] + run['after'] if p[2] <= t]
        waiting = 0 <= t < first
        img = pic[(rows or run['before'])[-1 if rows else 0][0]]
        if waiting:
            img = Image.blend(img, Image.new('RGB', img.size, '#0b0c0f'), .86)
        im.paste(img, (x, TOP))
        if waiting:
            a = (t * 300) % 360
            d.arc((x + PW // 2 - 36, TOP + PH // 2 - 36, x + PW // 2 + 36, TOP + PH // 2 + 36), a, a + 270, fill='white', width=8)
        # The place in the film, as in a player.
        y, at = TOP + PH + 24, 322.208 if t >= 0 else 8 + t
        if t >= first: at = rows[-1][0] / 1000
        d.rounded_rectangle((x, y - 4, x + PW, y + 4), 4, fill=LINE)
        kx = x + 8 + (PW - 16) * at / 888
        d.rounded_rectangle((x, y - 4, kx, y + 4), 4, fill=GREY)
        d.ellipse((kx - 11, y - 11, kx + 11, y + 11), fill=INK)
        # The clock.
        clock, done = max(0, min(t, first)), t >= first
        c = (BLUE if k == 'spectre-lt' else INK) if done else INK2
        text(d, (x - 6, TOP + PH + 168), f'{clock:.2f}', 130, True, c)
        w = d.textlength(f'{clock:.2f}', F[130, True])
        text(d, (x + w + 8, TOP + PH + 168), 's', 60, True, c)
        by = TOP + PH + 196
        if clock:
            d.rectangle((x, by, x + PW * clock / MAXIMUM, by + 26), fill=colour(k))
        if t >= 0: d.line((x, by - 6, x, by + 32), fill=LINE, width=3)
        text(d, (x, by + 76), 'Playing' if t < 0 else 'Waiting' if not done else 'Picture is here', 42, done, INK2 if not done else c)
    y = 836
    d.line((LEFT, y, W - LEFT, y), fill=LINE, width=2)
    text(d, (LEFT, y + 56), 'Rebuilt from player logs in real time. No waits cut.', 48, True)
    text(d, (LEFT, y + 112), f'Large pieces (16 MiB), simulated 40 Mbit/s line. Our default mode takes {sel["spectre-lt default"]["median"]:.2f} s here.', 48, fill=INK2)
    text(d, (LEFT, y + 166), CREDIT, 44, fill=INK2)
    return im


def result():
    im = Image.new('RGB', (W, H), 'white'); d = ImageDraw.Draw(im)
    n = {sel[k]['n'] for k in sel}
    assert len(n) == 1
    text(d, (LEFT - 4, 110), 'Time to the first picture', 84, True)
    text(d, (LEFT, 184), f'Median of {n.pop()} jumps each, large pieces (16 MiB)', 54, fill=INK2)
    x0, scale, y = 700, 950 / max(sel[k]['median'] for k in sel), 268
    text(d, (LEFT, y), 'These three show data before checking it:', 50, fill=INK2)
    y += 26
    for k in [*SHOW, None, 'spectre-lt default']:
        if k is None:
            y += 66
            text(d, (LEFT, y), 'The default mode checks first:', 50, fill=INK2)
            y += 26
            continue
        name = {'spectre-lt': 'spectre-lt, fast mode', 'spectre-lt default': 'spectre-lt, default'}.get(k, k)
        v = sel[k]['median']
        text(d, (LEFT, y + 66), name, 58, True, BLUE if k.startswith('spectre') else INK)
        d.rectangle((x0, y + 8, x0 + scale * v, y + 88), fill=BLUE if k == 'spectre-lt' else '#a9c9f7' if k.startswith('spectre') else '#b4bac4')
        text(d, (x0 + scale * v + 20, y + 71), f'{v:.2f} s', 64, True, BLUE if k == 'spectre-lt' else INK)
        y += 108
    text(d, (LEFT, 934), 'You saw the median run of each program, not the best one.', 54, True)
    text(d, (LEFT, 1000), 'The fast mode was also first in four other scenes.', 54)
    return im


def end():
    im = Image.new('RGB', (W, H), 'white'); d = ImageDraw.Draw(im)
    text(d, (LEFT - 4, 110), 'Another test, with real peers', 84, True)
    text(d, (LEFT, 184), 'Small pieces (256 KiB). Time to receive 1 MiB after a jump:', 54, fill=INK2)
    for i, (k, v, c) in enumerate((('spectre-lt, fast mode', '0.53 s', BLUE), ('spectre-lt, default', '0.59 s', BLUE), ('TorrServer', '0.85 s', INK), ('Stremio, checks first here', '1.33 s', INK))):
        text(d, (LEFT, 290 + i * 84), k, 62, True, c)
        text(d, (900, 290 + i * 84), v, 62, True, c)
    d.line((LEFT, 600, W - LEFT, 600), fill=LINE, width=2)
    text(d, (LEFT, 676), 'All tables, versions, losses and raw data:', 54, fill=INK2)
    text(d, (LEFT - 2, 760), 'github.com/KamyarTaher/spectre-lt', 80, True, BLUE)
    text(d, (LEFT, 852), 'Measured on 24 December 2026.', 50, fill=INK2)
    text(d, (LEFT, 938), CREDIT, 44, fill=INK2)
    text(d, (LEFT, 994), 'creativecommons.org/licenses/by/3.0', 44, fill=INK2)
    return im


LABEL = {'TorrServer': 'TorrServer MatriX.152', 'Stremio': 'Stremio server 4.24.0'}
if 'streaming' in sel['TorrServer']['tool']: LABEL['TorrServer'] += ' with its streaming settings'
if 'ultra' in sel['Stremio']['tool']: LABEL['Stremio'] += ' with its "ultra fast" settings'

if __name__ == '__main__':
    pic = pictures()
    parts = [('race', round((BEFORE + AFTER) * FPS)), ('result', round(RESULT * FPS)), ('end', round(END * FPS))]
    if len(sys.argv) > 2:  # Stills only: build.py FILM T...
        for t in sys.argv[2:]:
            {'result': result, 'end': end}.get(t, lambda: race(float(t), pic))().save(base / f'still-{t}.png')
        raise SystemExit
    enc = subprocess.Popen(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{W}x{H}', '-r', str(FPS), '-i', '-', '-vf', 'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p',
                            '-c:v', 'libx264', '-profile:v', 'high', '-preset', 'slow', '-crf', '15', '-threads', '6', '-g', '120', '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-color_range', 'tv', '-movflags', '+faststart', base / 'comparison.mp4'], stdin=subprocess.PIPE)
    for i in range(parts[0][1]):
        enc.stdin.write(race(i / FPS - BEFORE, pic).tobytes())
    last = race((parts[0][1] - 1) / FPS - BEFORE, pic)
    for card, n in ((result(), parts[1][1]), (end(), parts[2][1])):
        white, fade = Image.new('RGB', (W, H), 'white'), 9  # Out to white and in again, so that no two texts lie over each other.
        for i in range(n):
            enc.stdin.write((Image.blend(last, white, (i + 1) / fade) if i < fade else Image.blend(white, card, (i + 1 - fade) / fade) if i < 2 * fade else card).tobytes())
        last = card
    enc.stdin.close(); assert enc.wait() == 0
    race(1.4, pic).save(base / 'poster.png')
