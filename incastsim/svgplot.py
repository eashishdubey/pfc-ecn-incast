"""Tiny dependency-free SVG line charts (light/dark aware) for the README figures."""
from __future__ import annotations

import math
from html import escape

LIGHT = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300"]
DARK = ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#0ca30c"]

W, H = 760, 380
ML, MR, MT, MB = 72, 24, 64, 52


def _nice_ticks(lo: float, hi: float, n: int = 5):
    if hi <= lo:
        hi = lo + 1
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = min((m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw), default=raw)
    start = math.floor(lo / step) * step
    ticks, t = [], start
    while t <= hi + step * 1e-9 or ticks[-1] < hi:
        ticks.append(round(t, 10))
        t += step
    return ticks


def _fmt(v: float) -> str:
    if v == 0:
        return "0"
    if abs(v) >= 1000:
        return f"{v / 1000:g}k"
    return f"{v:g}"


def line_chart(path: str, series, title: str, xlabel: str, ylabel: str,
               logx: bool = False, markers: bool = False, ymin: float | None = 0.0,
               ymax: float | None = None, step: bool = False, subtitle: str = ""):
    """series: list of (label, xs, ys)."""
    xs_all = [x for _, xs, _ in series for x in xs]
    ys_all = [y for _, _, ys in series for y in ys]
    fx = (lambda v: math.log10(v)) if logx else (lambda v: v)
    x0, x1 = fx(min(xs_all)), fx(max(xs_all))
    if x1 == x0:
        x1 = x0 + 1
    yt = _nice_ticks(ymin if ymin is not None else min(ys_all),
                     ymax if ymax is not None else max(ys_all) * 1.05 or 1)
    y0, y1 = yt[0], yt[-1]
    pw, ph = W - ML - MR, H - MT - MB

    def sx(v):
        return ML + (fx(v) - x0) / (x1 - x0) * pw

    def sy(v):
        return MT + ph - (v - y0) / (y1 - y0) * ph

    css = ["svg{font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif}",
           ".bg{fill:#fcfcfb}.t1{fill:#0b0b0b}.t2{fill:#52514e}.grid{stroke:#e4e3df}.axis{stroke:#9b9a95}"]
    css += [f".s{i}{{stroke:{c}}}.f{i}{{fill:{c}}}" for i, c in enumerate(LIGHT)]
    dark = [".bg{fill:#1a1a19}.t1{fill:#f0efec}.t2{fill:#c3c2b7}.grid{stroke:#33332f}.axis{stroke:#6b6a64}"]
    dark += [f".s{i}{{stroke:{c}}}.f{i}{{fill:{c}}}" for i, c in enumerate(DARK)]
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img">',
           f"<title>{escape(title)}</title>",
           "<style>" + "".join(css) + "@media (prefers-color-scheme: dark){" + "".join(dark) + "}</style>",
           f'<rect class="bg" width="{W}" height="{H}" rx="8"/>',
           f'<text class="t1" x="{ML}" y="24" font-size="15" font-weight="600">{escape(title)}</text>']
    if subtitle:
        out.append(f'<text class="t2" x="{ML}" y="42" font-size="12">{escape(subtitle)}</text>')
    # legend (always for >=2 series)
    if len(series) > 1:
        lx = W - MR
        items = []
        for i, (label, _, _) in reversed(list(enumerate(series))):
            wlab = 7 * len(label) + 26
            lx -= wlab
            items.append(f'<rect class="f{i}" x="{lx}" y="{MT - 16}" width="14" height="4" rx="2"/>'
                         f'<text class="t2" x="{lx + 19}" y="{MT - 11}" font-size="12">{escape(label)}</text>')
        out += items
    # grid + y ticks
    for t in yt:
        y = sy(t)
        out.append(f'<line class="grid" x1="{ML}" x2="{W - MR}" y1="{y:.1f}" y2="{y:.1f}" stroke-width="1"/>')
        out.append(f'<text class="t2" x="{ML - 8}" y="{y + 4:.1f}" font-size="11" text-anchor="end">{_fmt(t)}</text>')
    # x ticks
    if logx:
        xt = sorted(set(xs_all))
    else:
        xt = [t for t in _nice_ticks(min(xs_all), max(xs_all), 6) if min(xs_all) <= t <= max(xs_all)]
    for t in xt:
        x = sx(t)
        out.append(f'<line class="axis" x1="{x:.1f}" x2="{x:.1f}" y1="{MT + ph}" y2="{MT + ph + 4}"/>')
        out.append(f'<text class="t2" x="{x:.1f}" y="{MT + ph + 18}" font-size="11" text-anchor="middle">{_fmt(t)}</text>')
    out.append(f'<line class="axis" x1="{ML}" x2="{W - MR}" y1="{MT + ph}" y2="{MT + ph}"/>')
    out.append(f'<text class="t2" x="{ML + pw / 2}" y="{H - 10}" font-size="12" text-anchor="middle">{escape(xlabel)}</text>')
    out.append(f'<text class="t2" transform="translate(16,{MT + ph / 2}) rotate(-90)" font-size="12" '
               f'text-anchor="middle">{escape(ylabel)}</text>')
    # series
    for i, (label, xs, ys) in enumerate(series):
        pts = []
        prev = None
        for x, y in zip(xs, ys):
            y = min(max(y, y0), y1)
            if step and prev is not None:
                pts.append(f"{sx(x):.1f},{sy(prev):.1f}")
            pts.append(f"{sx(x):.1f},{sy(y):.1f}")
            prev = y
        out.append(f'<polyline class="s{i}" fill="none" stroke-width="2" stroke-linejoin="round" '
                   f'stroke-linecap="round" points="{" ".join(pts)}"/>')
        if markers:
            for x, y in zip(xs, ys):
                out.append(f'<circle class="f{i} bgstroke" cx="{sx(x):.1f}" cy="{sy(min(max(y, y0), y1)):.1f}" r="4"/>')
    out.append("</svg>")
    with open(path, "w") as fh:
        fh.write("\n".join(out))
