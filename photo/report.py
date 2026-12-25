"""One self-contained page per calibration print: the verdict, the photo with its marks, the numbers."""

from __future__ import annotations

import base64
import html
import io
import time
import uuid

import numpy as np
from PIL import Image, ImageDraw, ImageFont

import public_url
from photo import texture

MINUS = "\u2212"
PAGE_W, PHOTO_H, BAR_PX = 1000, 760, 110
PICK, INK = "#338ced", "#0b0b0b"

CSS = """
.viz-root{color-scheme:light;--plane:#f9f9f9;--surface:#fff;--ink:#191919;--ink2:#666;--rule:#e7e7e7;--base:#c2c2c2;--pick:#257de0;--rest:#c2c2c2}
@media (prefers-color-scheme:dark){.viz-root{color-scheme:dark;--plane:#0b0b0b;--surface:#191919;--ink:#efefef;--ink2:#9c9c9c;--rule:#303030;--base:#474747;--pick:#338ced;--rest:#5c5c5c}}
*{box-sizing:border-box}body{margin:0;background:var(--plane);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1040px;margin:0 auto;padding:32px 20px 48px}h1{font-size:30px;line-height:1.2;margin:0 0 6px;overflow-wrap:anywhere}h2{font-size:18px;margin:0 0 12px}
p{margin:0 0 8px}.sub{color:var(--ink2)}section{background:var(--surface);border:1px solid var(--rule);border-radius:10px;padding:20px;margin-top:20px}
.facts{display:flex;flex-wrap:wrap;gap:12px 40px;margin-top:16px}.facts div span{display:block;color:var(--ink2);font-size:13px}.facts div b{font-size:22px;font-weight:600}
.photo{max-width:100%;max-height:760px;border-radius:6px;display:block;margin:0 auto}
.strip{display:grid;grid-template-columns:repeat(auto-fit,minmax(92px,1fr));gap:16px 8px}
.tile{text-align:center;border-radius:6px;padding:4px}.tile:hover,.tile:focus{outline:2px solid var(--base)}.tile img{width:100%;aspect-ratio:2;border-radius:4px;display:block}
.plot{display:flex;flex-direction:column;justify-content:flex-end;align-items:center;border-bottom:1px solid var(--base);margin-top:8px;height:140px;font-variant-numeric:tabular-nums;font-size:13px}
.bar{width:24px;border-radius:4px 4px 0 0;background:var(--rest);margin-top:4px}.pick .bar{background:var(--pick)}
.lab{font-weight:600;font-size:16px;margin-top:6px}.tag{color:var(--ink2);font-size:12px;min-height:18px}
ul{margin:12px 0 0;padding-left:20px}.wide{overflow-x:auto}table{border-collapse:collapse;margin-top:10px;font-variant-numeric:tabular-nums}td,th{text-align:right;padding:4px 14px 4px 0;border-bottom:1px solid var(--rule);font-weight:400}th{color:var(--ink2)}td:first-child,th:first-child{text-align:left}
.ladder{position:relative;height:22px;border-radius:4px;overflow:hidden;background:var(--rule);margin-top:14px}.ladder div{position:absolute;top:0;bottom:0}
.ladder .ok{left:0;background:var(--rest)}.ladder .edge{background:var(--pick)}.ladder .bad{background:repeating-linear-gradient(135deg,var(--ink2) 0 4px,var(--rule) 4px 8px)}
.ladder .mark{width:3px;background:var(--ink);margin-left:-1px}.ends{display:flex;justify-content:space-between;font-size:13px;color:var(--ink2)}
#tip{position:fixed;pointer-events:none;background:var(--ink);color:var(--surface);padding:8px 10px;border-radius:6px;font-size:13px;white-space:pre-line;display:none;z-index:9}
"""
JS = """
const tip=document.getElementById('tip');
function show(e){const t=e.currentTarget,r=t.getBoundingClientRect();tip.textContent=t.dataset.tip;tip.style.display='block';
tip.style.left=Math.max(8,Math.min(innerWidth-tip.offsetWidth-8,r.left+r.width/2-tip.offsetWidth/2))+'px';tip.style.top=Math.max(8,r.top-tip.offsetHeight-6)+'px'}
function hide(){tip.style.display='none'}
document.querySelectorAll('.tile').forEach(t=>{t.addEventListener('pointerenter',show);t.addEventListener('focus',show);t.addEventListener('pointerleave',hide);t.addEventListener('blur',hide)});
addEventListener('scroll',hide,true);
"""
esc = html.escape


def signed(label):
    v = float(label)
    return "0" if v == 0 else f"{'+' if v > 0 else MINUS}{abs(v):g}"


def names(labels):
    done = [signed(x) for x in sorted(labels, key=float)]
    return done[0] if len(done) == 1 else ", ".join(done[:-1]) + " and " + done[-1]


def _uri(img):
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _shown(img):
    """A copy sized for the page, its scale, and one page pixel in image pixels."""
    scale = min(1, 1600 / max(img.size))
    small = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    return small, scale, 1 / min(1, PAGE_W / small.width, PHOTO_H / small.height)


def _outlined(img, quads, say):
    """The photo sized for the page with every tile outlined and named."""
    small, scale, px = _shown(img)
    draw, font = ImageDraw.Draw(small), ImageFont.load_default(size=22 * px)
    for k, q in quads.items():
        pts = [(x * scale, y * scale) for x, y in q]
        draw.line([*pts, pts[0]], fill="#ffffff", width=round(2 * px))
        at = tuple(sum(axis) / 4 for axis in zip(*pts))
        draw.text(at, say(k), font=font, fill="#ffffff", anchor="mm", stroke_width=round(3 * px), stroke_fill=INK)
    return small


def _page(title, line, facts, body, limits):
    fact_html = "".join(f"<div><span>{esc(a)}</span><b>{esc(b)}</b></div>" for a, b in facts)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)}</title><style>{CSS}</style></head><body class="viz-root"><main><h1>{esc(title)}</h1><p class="sub">{esc(line)}</p>'
            f'<div class="facts">{fact_html}</div>{body}<section><h2>What this cannot show</h2><p>{esc(limits)}</p></section></main>'
            f'<div id="tip"></div><script>{JS}</script></body></html>')


def save(kind, page):
    """Write the page where /api/generated serves it. Returns its path."""
    path = public_url.GENERATED_DIR / f"flow_report_{kind}_{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:6]}.html"
    path.write_text(page, encoding="utf-8")
    return path


def _headline(result, touch):
    tied, lead = result["cannot_separate"], result["leads"]
    untested = f" The photo could not score {names(result['left_out'])}." if result["left_out"] else ""
    if touch is not None:
        head = f"Tile {signed(touch)} wins"
        if touch in result["left_out"] or touch not in result["tiles"]:
            return head, "The fingertip decided. The photo could not score that tile."
        if result["grade"] == "refused":
            return head, "The fingertip decided. The photo was refused."
        if touch in tied:
            return head, "The fingertip decided, and the photo does not disagree."
        return head, f"The fingertip and the photo disagree: the photo has {names(tied)} more closed. The fingertip decides."
    if result["grade"] == "refused":
        return "This photo proves nothing", "Take another one. The checks below say what to change."
    if result.get("none_closed"):
        way = result.get("test_next")
        where = f"The tiles close as flow goes {'up' if way == 'higher' else 'down'}, so test {way}." if way else "Test past the more filled end, found by eye."
        return "No tile is closed", "Even the best tile shows open seams, so the right flow is outside this range. " + where + untested
    if lead is None:
        head = f"It is between {names(tied)}" if len(tied) > 1 else f"The photo leans to {signed(tied[0])}"
        return head, "This photo only narrows the choice. A fingertip has to pick." + untested
    return f"Tile {signed(lead)} leads on the photo", "Provisional until a fingertip confirms it." + untested


def tiles_page(img, result, seen, quads, touch=None, facts=()):
    head, line = _headline(result, touch)
    chosen = touch if touch is not None else result["leads"]
    small, scale, px = _shown(img)
    draw, font = ImageDraw.Draw(small), ImageFont.load_default(size=22 * px)
    for k, q in quads.items():
        on = k == chosen
        pts = [(x * scale, y * scale) for x, y in q]
        draw.line([*pts, pts[0]], fill=PICK if on else "#ffffff", width=round((4 if on else 2) * px))
        at, text = tuple(sum(axis) / 4 for axis in zip(*pts)), signed(k).replace(MINUS, "-") + (" out" if k in result["left_out"] else "")
        spot = draw.textbbox(at, text, font=font, anchor="mm")
        draw.rectangle((spot[0] - 5 * px, spot[1] - 5 * px, spot[2] + 5 * px, spot[3] + 5 * px), fill="#1b64be" if on else INK)
        draw.text(at, text, font=font, fill="#ffffff", anchor="mm")

    # One brightness gain for every close-up: a stretch per tile makes closed tiles look seamed.
    top = max(float(np.percentile(np.concatenate([m["patch"].ravel() for m in seen.values()]), 99.5)), 1e-6)
    most = max((t.get("score", 0) for t in result["tiles"].values()), default=0) or 1
    cells, rows = [], []
    for k, m in seen.items():
        t = result["tiles"][k]
        close = _uri(Image.fromarray((np.clip(m["patch"] / top, 0, 1) ** (1 / 2.2) * 255).astype("uint8")).resize((400, 200), Image.LANCZOS))
        tag = ("left out" if k in result["left_out"] else "pick" if k == chosen else
               "close call" if k in result["cannot_separate"] and len(result["cannot_separate"]) > 1 else
               "less smooth" if k in result["more_open"] else "")
        value = f"{t['score'] * 100:.1f}%" if "score" in t else ""
        tip = f"tile {signed(k)}\n" + (f"{result['measure']} {value}\n" if value else "") + f"brightness {t['brightness']}, blown out {t['clipped'] * 100:.0f}%"
        bar = f'<span>{value}</span><div class="bar" style="height:{max(1, round(BAR_PX * t["score"] / most))}px"></div>' if value else ""
        cells.append(f'<div class="tile{" pick" if k == chosen else ""}" tabindex="0" data-tip="{esc(tip)}"><img src="{close}" alt="Centre of tile {signed(k)}">'
                     f'<div class="plot">{bar}</div><div class="lab">{signed(k)}</div><div class="tag">{tag}</div></div>')
        rows.append(f"<tr><td>{signed(k)}</td><td>{value}</td><td>{t['brightness']}</td><td>{t['clipped'] * 100:.0f}%</td>"
                    f"<td>{t['line_px']}</td><td>{esc(result['left_out'].get(k, ''))}</td></tr>")
    checks = "".join(f"<tr><td>{esc(c['check'])}</td><td>{'ok' if c['ok'] else 'weak' if i < 3 else 'caution'}</td><td>{esc(c['detail'])}</td></tr>" for i, c in enumerate(result["checks"]))
    what = {"dark share": "Share of each tile sitting in dark seams.", "roughness": "How much each tile's surface varies in brightness."}.get(result["measure"], "")
    warns = "".join(f"<li>{esc(w[0].upper() + w[1:])}.</li>" for w in result["warnings"])
    body = (f'<section><h2>The photo</h2><img class="photo" src="{_uri(small)}" alt="Photo with each tile outlined and labelled"></section>'
            f'<section><h2>How smooth each tile looks</h2><p class="sub">{what} Lower is smoother. Open seams and the shadows of ridges both raise it.</p><div class="strip" style="margin-top:16px">{"".join(cells)}</div>'
            + (f"<ul>{warns}</ul>" if warns else "")
            + f'<details><summary>Numbers</summary><div class="wide"><table><tr><th>Tile</th><th>Score</th><th>Brightness</th><th>Blown out</th><th>Pixels per line</th><th>Left out</th></tr>{"".join(rows)}</table></div></details></section>'
            f'<section><h2>Photo grade: {result["grade"]}</h2><p class="sub">The first three checks set the grade. The rest are cautions.</p><div class="wide"><table><tr><th>Check</th><th>Result</th><th>Measured</th></tr>{checks}</table></div></section>')
    return _page(head, line, [*facts, ("Photo grade", result["grade"].capitalize())], body,
                 "The score does not see too much flow. A tile with too much can look just as closed. Ridges under a fingertip mean too much flow.")


def texture_page(names_, imgs, result, shots, quads, facts=()):
    """The calls, then each photo with its outlines, close-ups and numbers."""
    flat = result["flat"]
    head = f"Flat in every photo: {names(flat)}" if flat else "These photos make no pick"
    rows = "".join(f"<tr><td>{signed(k)}</td><td>{esc(c['call'])}</td><td>{', '.join(map(str, c['times_flattest']))}</td>"
                   f"<td>{'' if c['skew'] is None else format(c['skew'], '+.2f')}</td><td>{esc(c['why'])}</td></tr>" for k, c in result["calls"].items())
    body = ('<section><h2>The calls</h2><p class="sub">A call needs a tile usable in two photos, and both must agree.</p><div class="wide"><table><tr><th>Tile</th><th>Call</th>'
            f'<th>Times the flattest</th><th>Skew</th><th>Why not</th></tr>{rows}</table></div>'
            f'<ul>{"".join(f"<li>{esc(w[0].upper() + w[1:])}.</li>" for w in result["warnings"])}</ul></section>')
    for name, img, seen, quad in zip(names_, imgs, shots, quads):
        small = _outlined(img, quad, lambda k: signed(k).replace(MINUS, "-"))
        cells = "".join(f'<div class="tile"><img src="{_uri(texture.close_up(m))}" alt="Centre of tile {signed(k)}"><div class="lab">{signed(k)}</div>'
                        f'<div class="tag">{esc(m["fault"])}</div></div>' for k, m in seen.items())
        nums = "".join(f"<tr><td>{signed(k)}</td><td>{m['lines']:.1f}</td><td>{m['rest']:.1f}</td><td>{m['total']:.1f}</td><td>{m['skew']:+.2f}</td>"
                       f"<td>{m['pitch_mm']:.2f}</td><td>{m['px_mm']:.0f}</td><td>{m['clipped'] * 100:.1f}%</td><td>{esc(m['fault'] or 'yes')}</td></tr>" for k, m in seen.items())
        body += (f'<section><h2>{esc(name)}</h2><img class="photo" src="{_uri(small)}" alt="Photo with each tile outlined and labelled">'
                 f'<div class="strip" style="margin-top:16px">{cells}</div><div class="wide"><table><tr><th>Tile</th><th>Lines</th><th>Rest</th><th>Total</th><th>Skew</th>'
                 f'<th>Pitch mm</th><th>Pixels per mm</th><th>Blown out</th><th>Usable</th></tr>{nums}</table></div></section>')
    return _page(head, "Print line texture, in percent of brightness. Lower is flatter. Compare only inside one photo.", facts, body,
                 "It reads light, not height, and it cannot rank the flat tiles. A fingertip does that.")


def texture_sheet(names_, result, shots):
    """One picture to send: every tile's close-up under one stretch, with its numbers below."""
    wide, high = texture.close_up(next(iter(shots[0].values()))).size
    gap, top, foot = 16, 44, 60
    sheet = Image.new("RGB", (gap + max(map(len, shots)) * (wide + gap), gap + len(shots) * (top + high + foot)), "white")
    draw, big, font = ImageDraw.Draw(sheet), ImageFont.load_default(size=26), ImageFont.load_default(size=20)
    for i, (name, seen) in enumerate(zip(names_, shots)):
        y = gap + i * (top + high + foot)
        draw.text((gap, y), name, font=big, fill=INK)
        for j, (k, m) in enumerate(seen.items()):
            x = gap + j * (wide + gap)
            sheet.paste(texture.close_up(m), (x, y + top))
            lines = (f"{signed(k).replace(MINUS, '-')}   lines {m['lines']:.1f}  rest {m['rest']:.1f}  total {m['total']:.1f}  skew {m['skew']:+.2f}",
                     m["fault"] or result["calls"][k]["call"])
            for n, text in enumerate(lines):
                draw.text((x, y + top + high + 4 + 24 * n), text, font=font, fill=INK)
    path = public_url.GENERATED_DIR / f"flow_sheet_{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:6]}.png"
    sheet.save(path)
    return path


def ranked_page(result, shots, raw, history=(), facts=()):
    """The scores with the light taken out, how the tests led here, and every photo with its outlines.

    shots: (caption, img, outlines) per photo. raw: the first photo's own numbers per tile, from standard.measure.
    """
    speed = result["unit"] == "mm3/s"
    say = str if speed else signed
    unit = " mm\u00b3/s" if speed else ""
    pick, scores = result["pick"], result["scores"]
    listed = ", ".join(say(k) for k in result["tied"])
    if pick is None:
        head, line = ("No speed stands out", "The photos show no first rough speed.") if speed else (f"It is between {listed}", "A fingertip has to pick.")
    elif not result["provisional"]:
        head, line = f"{say(pick)}{unit} wins", "Your own pick decided it."
    elif speed:
        head, line = (f"The photos point to {say(pick)}{unit}",
                      f"Provisional. The top turns rough at {say(result['rough_from'])}, and this is the fastest speed under it. Under the limit faster is better, "
                      "so the smoothest tile is not the pick. A fingertip has to confirm it. It goes in the filament preset as Max volumetric speed.")
    else:
        head, line = f"The photos point to {say(pick)}", "Provisional until a fingertip confirms it."
    most = max(s["score"] for s in scores.values())
    top = max(float(np.percentile(np.concatenate([m["patch"].ravel() for m in raw.values()]), 99.5)), 1e-6) if raw else 1
    cells, rows = [], []
    for k, s in scores.items():
        tag = "pick" if k == pick else "roughest" if s["score"] == most else "smoothest" if k == result["smoothest"] else ""
        close = _uri(Image.fromarray((np.clip(raw[k]["patch"] / top, 0, 1) ** (1 / 2.2) * 255).astype("uint8")).resize((400, 200), Image.LANCZOS)) if k in raw else ""
        cells.append(f'<div class="tile{" pick" if k == pick else ""}" tabindex="0" data-tip="{esc(say(k) + unit)}\nscore {s["score"]:.2f}">'
                     + (f'<img src="{close}" alt="Centre of tile {esc(say(k))}">' if close else "")
                     + f'<div class="plot"><span>{s["score"]:.2f}</span><div class="bar" style="height:{max(1, round(BAR_PX * s["score"] / most))}px"></div></div>'
                     f'<div class="lab">{esc(say(k))}</div><div class="tag">{tag}</div></div>')
        rows.append(f"<tr><td>{esc(say(k))}</td><td>{s['score']:.2f}</td><td>{s['low']:.2f} to {s['high']:.2f}</td><td>{s['photos']}</td>"
                    f"<td>{format(raw[k]['rough'] * 100, '.1f') + '%' if k in raw else ''}</td></tr>")
    rows += [f"<tr><td>{esc(say(k))}</td><td></td><td></td><td></td><td></td><td>{esc(why)}</td></tr>" for k, why in result["left_out"].items()]
    warns = "".join(f"<li>{esc(w[0].upper() + w[1:])}.</li>" for w in result["warnings"])
    body = (f'<section><h2>Final scores, lamp light taken out</h2><p class="sub">1 is the average tile and lower is smoother. Built from {len(shots)} photos. '
            f'Two scores under {result["gap"]:.1f} times apart are a tie.</p><div class="strip" style="margin-top:16px">{"".join(cells)}</div><ul>{warns}</ul>'
            f'<div class="wide"><table><tr><th>{"Speed, mm\u00b3/s" if speed else "Tile"}</th><th>Final score</th><th>Range over the checks</th><th>Photos</th>'
            f'<th>Raw, first photo</th>{"<th>Left out</th>" if result["left_out"] else ""}</tr>{"".join(rows)}</table></div>'
            '<p class="sub" style="margin-top:10px">The range is how far a score moves when the sum is done another way and, from 3 photos on, when one is left out. A photo counts only when glare left enough of the tile. The raw number and the close-ups follow where a tile sits under the lamps, so do not pick from them.</p></section>')
    if history:
        cell = '<td style="text-align:left">'
        body += ('<section><h2>How the tests led here</h2><div class="wide"><table><tr><th>Test</th><th style="text-align:left">Result</th><th style="text-align:left">Decided by</th></tr>'
                 + "".join(f"<tr><td>{esc(h['test'])}</td>{cell}{esc(h['result'])}</td>{cell}{esc(h['decided_by'])}</td></tr>" for h in history) + "</table></div></section>")
    pics = [(caption, _outlined(img, quads, lambda k: say(k).replace(MINUS, "-"))) for caption, img, quads in shots]
    small = "".join(f'<div><img class="photo" src="{_uri(p.resize((520, round(p.height * 520 / p.width)), Image.LANCZOS))}" alt="{esc(c)}"><p class="sub">{esc(c)}</p></div>' for c, p in pics[1:])
    body += (f'<section><h2>The photos</h2><p class="sub">Each outline must sit on its tile. One that does not means a wrong bed height, and then the scores are wrong too.</p>'
             f'<img class="photo" src="{_uri(pics[0][1])}" alt="{esc(pics[0][0])}"><p class="sub">{esc(pics[0][0])}</p>'
             f'<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px">{small}</div></section>')
    return _page(head, line, facts, body, "These scores read light, not touch. How many times rougher a tile scores is not how much rougher it feels. A camera can call a tile smooth that a fingertip finds rough, and it does not see too much flow.")


def tower_page(result, table, margin, source, img=None, read=None, check=None, facts=()):
    lo, hi = result["range_tested"]
    span = (hi - lo) or 1

    def pct(v):
        return max(0, min(100, (v - lo) / span * 100))

    if result["limit"] is None:
        head, line = "The tower never broke", f"Clean up to {hi:.0f} mm\u00b3/s. The limit is above this range, so run a higher one."
        ladder = f'<div class="ladder"><div class="ok" style="width:100%"></div></div><div class="ends"><span>{lo:.0f}</span><span>{hi:.0f} mm\u00b3/s</span></div>'
    else:
        used = [f["flow"] for f in result["breaks"] if f["confidence"] != "low"] or [f["flow"] for f in result["breaks"]]
        a, b = min(used), max(used)
        head = f"Set max volumetric speed to {result['limit']} mm\u00b3/s"
        line = (f"The wall first breaks at {a:.1f} mm\u00b3/s." if round(a) == round(b) else f"The wall first breaks between {a:.1f} and {b:.1f} mm\u00b3/s.")
        line += " Every read was low confidence, so treat this as provisional." if result["provisional"] else ""
        mark = f'<div class="mark" style="left:{pct(result["limit"]):.1f}%"></div>' if result["limit"] > lo else ""
        where = f"The line is the limit, {margin:g}% under the lowest break, rounded down." if mark else f"The limit is {margin:g}% under the lowest break, rounded down. That is at the bottom of the range or under it, so it has no line."
        ladder = (f'<div class="ladder"><div class="ok" style="width:{pct(a):.1f}%"></div><div class="edge" style="left:{pct(a):.1f}%;width:{max(pct(b) - pct(a), 0.8):.1f}%"></div>'
                  f'<div class="bad" style="left:{pct(b):.1f}%;width:{100 - pct(b):.1f}%"></div>{mark}</div>'
                  f'<div class="ends"><span>{lo:.0f}</span><span>{hi:.0f} mm\u00b3/s</span></div>'
                  f'<p class="sub">Grey is clean wall. Blue is where the faces first break. Striped is broken wall. {where}</p>')
    rows = "".join(f"<tr><td>{esc(f['face'])}</td><td>{f['layer']}</td><td>{f['height_mm']}</td><td>{f['flow']:.1f}</td><td>{f['confidence']}</td></tr>" for f in result["breaks"])
    body = (f"<section><h2>Where the wall breaks</h2>{ladder}"
            + (f'<div class="wide"><table><tr><th>Face</th><th>Layer</th><th>Height mm</th><th>Flow</th><th>Confidence</th></tr>{rows}</table></div>' if rows else "")
            + f'<p class="sub" style="margin-top:10px">Flow per layer: {esc(source)}.</p>'
            + "".join(f"<p>{esc(w)}</p>" for w in result.get("warnings", [])) + "</section>")
    if img is not None:
        body += f'<section><h2>The photo</h2><img class="photo" src="{_uri(_ruled(img, read or {}, table, result))}" alt="Tower wall with its first broken layers marked">'
        if check:
            body += (f'<p class="sub" style="margin-top:8px">{check["marks"]} of the model\'s own marks were read, off by {check["worst_layers"]} layers at worst. '
                     + ("The layer count checks out." if check["ok"] else "The two rulers disagree, so check the base and rim rows.") + "</p>")
        body += "</section>"
    return _page(head, line, [*facts, ("Range tested", f"{lo:.0f} to {hi:.0f} mm\u00b3/s")], body,
                 "The limit holds for this filament, nozzle and temperature. A photo shows layers that part, gap or curl. It does not show a wall that is slightly thin. Calipers do.")


def _ruled(img, read, table, result):
    small, scale, px = _shown(img)
    if "base_y" not in read or "rim_y" not in read:
        return small
    top = table[-1][1]
    draw, font = ImageDraw.Draw(small), ImageFont.load_default(size=16 * px)
    ink = {"stroke_width": max(1, round(2 * px)), "stroke_fill": INK, "font": font}

    def row(z):
        return (read["base_y"] + (read["rim_y"] - read["base_y"]) * z / top) * scale

    left, right = small.width * 0.04, small.width * 0.96
    pitch = abs(row(top) - row(0)) / top  # image pixels per mm
    skip = max(1, round(22 * px / (2 * pitch) + 0.49))  # label only marks far enough apart to read
    for i, z in enumerate(np.arange(2.0, top + 0.01, 2.0), 1):  # the model's own marks
        draw.line((left, row(z), left + 30 * px, row(z)), fill="#f5a623", width=round(2 * px))
        if i % skip == 0:
            draw.text((left + 34 * px, row(z) - 9 * px), f"{z:g} mm", fill="#f5a623", **ink)
    skip = max(1, round(22 * px / (5 * top / table[-1][0] * pitch) + 0.49))
    for i, (n, z, _) in enumerate(table[4::5], 1):
        draw.line((right - 30 * px, row(z), right, row(z)), fill="#ffffff", width=round(2 * px))
        if i % skip == 0:
            draw.text((right - 34 * px, row(z)), f"layer {n}", fill="#ffffff", anchor="rm", **ink)
    a, b = left + 100 * px, right - 110 * px  # full width: the page knows the layer, not where on the wall it was read
    for f in result["breaks"]:
        draw.line((a, row(f["height_mm"]), b, row(f["height_mm"])), fill=PICK, width=round(3 * px))
    for i, f in enumerate(result["breaks"]):
        x = a + (b - a) * i / len(result["breaks"])
        at, text = (x, row(f["height_mm"])), f"layer {f['layer']}" + (f" ({f['face']})" if f["face"] else "")
        spot = draw.textbbox(at, text, font=font, anchor="lm")
        draw.rectangle((spot[0] - 4 * px, spot[1] - 3 * px, spot[2] + 4 * px, spot[3] + 3 * px), fill="#1b64be")
        draw.text(at, text, font=font, fill="#ffffff", anchor="lm")
    return small
