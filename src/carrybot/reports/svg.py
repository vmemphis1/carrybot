"""Tiny dependency-free SVG charts for the self-contained HTML reports.

Specs follow the bundled data-viz method: 2px round lines, >=8px end dots with a
2px surface ring, hairline solid gridlines, <=24px columns with 4px rounded
data-ends square at the baseline, 2px gaps, legends for >=2 series, selective
direct labels with leader lines, a crosshair tooltip for lines and per-mark
tooltips for bars/dots (keyboard focusable), and a table-view twin per chart.
Colors are CSS custom properties (roles) defined by the report stylesheet, so
light/dark themes swap in one place. Labels are inserted with textContent.
"""

from __future__ import annotations

import html
import json
import math
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

W = 880
PAD_L, PAD_R, PAD_T, PAD_B = 64, 170, 14, 34
CHAR_PX = 6.6  # approx. width of one 12px label character, for fit checks
LABEL_GAP_PX = 14  # min vertical spacing between direct end labels
MAX_POINTS = 600  # downsample long series for the chart (table view keeps detail)
BAR_MAX_PX = 24
BAR_GAP_PX = 2
CORNER_PX = 4
REF_LABEL_BAND_PX = 16  # top margin reserved for a reference-line label


def esc(s: Any) -> str:
    return html.escape(str(s), quote=True)


def nice_ticks(lo: float, hi: float, n: int = 5) -> list[float]:
    if not (math.isfinite(lo) and math.isfinite(hi)):
        return [0.0, 1.0]
    if lo == hi:
        lo, hi = lo - 1.0, hi + 1.0
    span = hi - lo
    raw = span / n
    mag = 10 ** math.floor(math.log10(raw))
    step = mag
    for m in (1, 2, 2.5, 5, 10):
        step = m * mag
        if span / step <= n:
            break
    start = math.floor(lo / step) * step
    end = math.ceil(hi / step) * step
    count = int(round((end - start) / step))
    return [start + i * step for i in range(count + 1)]


def fmt_num(v: float, decimals: int | None = None) -> str:
    if v == 0 or (decimals is not None and abs(v) < 0.5 * 10 ** (-decimals)):
        v = 0.0  # never print "-0.00"
    a = abs(v)
    if decimals is not None:
        return f"{v:,.{decimals}f}"
    if a >= 1_000_000:
        return f"{v / 1e6:.1f}M".replace(".0M", "M")
    if a >= 10_000:
        return f"{v / 1e3:.1f}K".replace(".0K", "K")
    if a >= 100 or a == 0:
        return f"{v:,.0f}"
    if a >= 1:
        return f"{v:,.2f}".rstrip("0").rstrip(".")
    return f"{v:.3g}"


def _date(ms: float, span_ms: float) -> str:
    dt = datetime.fromtimestamp(ms / 1000, UTC)
    return dt.strftime("%Y-%m-%d") if span_ms > 3 * 86_400_000 else dt.strftime("%m-%d %H:%M")


def downsample(points: Sequence[tuple[float, float]], max_points: int = MAX_POINTS) -> list[tuple[float, float]]:
    if len(points) <= max_points:
        return list(points)
    stride = len(points) / max_points
    out = [points[int(i * stride)] for i in range(max_points)]
    if out[-1] != points[-1]:
        out.append(points[-1])
    return out


def legend(items: list[tuple[str, str, str]]) -> str:
    """items: (name, color, key) where key in {'line','dot','rect'}."""
    parts = []
    for name, color, key in items:
        if key == "line":
            sw = f'<svg width="18" height="10" aria-hidden="true"><line x1="1" y1="5" x2="17" y2="5" stroke="{color}" stroke-width="2" stroke-linecap="round"/></svg>'
        elif key == "dot":
            sw = f'<svg width="12" height="12" aria-hidden="true"><circle cx="6" cy="6" r="4" fill="{color}"/></svg>'
        else:
            sw = f'<svg width="12" height="12" aria-hidden="true"><rect x="1" y="1" width="10" height="10" rx="2" fill="{color}"/></svg>'
        parts.append(f'<span class="lg-item">{sw}<span>{esc(name)}</span></span>')
    return f'<div class="legend">{"".join(parts)}</div>'


def line_chart(
    chart_id: str,
    title: str,
    subtitle: str,
    series: list[dict[str, Any]],
    *,
    y_unit: str,
    height: int = 260,
    y_decimals: int | None = None,
    include_zero: bool = True,
) -> str:
    """series: [{"name", "color" (css var), "points": [(x_ms, y)], "label": bool}]"""
    series = [dict(s, points=downsample(s["points"])) for s in series if s["points"]]
    if not series:
        return f'<section class="card"><h3>{esc(title)}</h3><p class="muted">No data yet.</p></section>'
    xs = [p[0] for s in series for p in s["points"]]
    ys = [p[1] for s in series for p in s["points"]]
    x0, x1 = min(xs), max(xs)
    if x0 == x1:
        x1 = x0 + 1
    lo, hi = min(ys), max(ys)
    if include_zero:
        lo, hi = min(lo, 0.0), max(hi, 0.0)
    ticks = nice_ticks(lo, hi)
    y0, y1 = ticks[0], ticks[-1]
    pw, ph = W - PAD_L - PAD_R, height - PAD_T - PAD_B

    def sx(x: float) -> float:
        return PAD_L + (x - x0) / (x1 - x0) * pw

    def sy(y: float) -> float:
        return PAD_T + (1 - (y - y0) / (y1 - y0)) * ph

    g = []
    for t in ticks:
        y = sy(t)
        stroke = "var(--axis)" if abs(t) < 1e-12 else "var(--grid)"
        g.append(f'<line x1="{PAD_L}" y1="{y:.1f}" x2="{PAD_L + pw}" y2="{y:.1f}" stroke="{stroke}" stroke-width="1"/>')
        g.append(f'<text x="{PAD_L - 8}" y="{y + 4:.1f}" text-anchor="end" class="tick">{esc(fmt_num(t, y_decimals))}</text>')
    span = x1 - x0
    for i in range(6):
        xv = x0 + span * i / 5
        g.append(f'<text x="{sx(xv):.1f}" y="{height - 10}" text-anchor="middle" class="tick">{esc(_date(xv, span))}</text>')
    paths, ends = [], []
    for s in series:
        d = " ".join(("M" if i == 0 else "L") + f"{sx(x):.1f},{sy(y):.1f}" for i, (x, y) in enumerate(s["points"]))
        paths.append(f'<path d="{d}" fill="none" stroke="{s["color"]}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>')
        ex, ey = s["points"][-1]
        text = f'{s.get("short", s["name"])} {fmt_num(ey, y_decimals)}'
        if len(text) * CHAR_PX > PAD_R - 16:
            text = fmt_num(ey, y_decimals)  # too long for the margin: value only (legend names it)
        ends.append({"x": sx(ex), "y": sy(ey), "color": s["color"], "text": text, "label": s.get("label", True)})
    # direct end labels: spread apart, connected to their dot by a leader line when moved
    labelled = sorted([e for e in ends if e["label"]], key=lambda e: e["y"])
    prev = -1e9
    for e in labelled:
        e["ly"] = max(e["y"], prev + LABEL_GAP_PX)
        prev = e["ly"]
    marks = []
    for e in ends:
        marks.append(f'<circle cx="{e["x"]:.1f}" cy="{e["y"]:.1f}" r="4" fill="{e["color"]}" stroke="var(--surface-1)" stroke-width="2"/>')
        if e["label"]:
            lx = e["x"] + 10
            if abs(e["ly"] - e["y"]) > 1:
                marks.append(f'<line x1="{e["x"] + 5:.1f}" y1="{e["y"]:.1f}" x2="{lx - 2:.1f}" y2="{e["ly"]:.1f}" stroke="var(--axis)" stroke-width="1"/>')
            marks.append(f'<text x="{lx:.1f}" y="{e["ly"] + 4:.1f}" class="dlabel">{esc(e["text"])}</text>')
    data = {
        "kind": "line",
        "x0": x0, "x1": x1, "px0": PAD_L, "px1": PAD_L + pw, "py0": PAD_T, "py1": PAD_T + ph,
        "y0": y0, "y1": y1, "unit": y_unit, "decimals": y_decimals,
        "series": [{"name": s["name"], "color": s["color"], "x": [p[0] for p in s["points"]], "y": [p[1] for p in s["points"]]} for s in series],
    }
    svg = (
        f'<svg viewBox="0 0 {W} {height}" class="chart" role="img" aria-label="{esc(title)}" data-chart="{chart_id}">'
        + "".join(g) + "".join(paths) + "".join(marks)
        + f'<line class="xhair" x1="0" x2="0" y1="{PAD_T}" y2="{PAD_T + ph}" stroke="var(--text-secondary)" stroke-width="1" visibility="hidden"/>'
        + f'<rect class="hit" x="{PAD_L}" y="{PAD_T}" width="{pw}" height="{ph}" fill="transparent" tabindex="0" aria-label="{esc(title)}: use arrow keys to read values"/>'
        + "</svg>"
    )
    leg = legend([(s["name"], s["color"], "line") for s in series]) if len(series) > 1 else ""
    return _card(chart_id, title, subtitle, leg + svg, data)


def column_chart(chart_id: str, title: str, subtitle: str, bars: list[dict[str, Any]], *, color: str, x_title: str, y_title: str,
                 height: int = 220, ref_fraction: float | None = None, ref_label: str = "") -> str:
    """bars: [{"label": str, "value": float, "tip": str}] (histograms: label is the bin).
    ref_fraction: optional vertical reference line at this fraction of the x extent (e.g. zero error)."""
    if not bars:
        return f'<section class="card"><h3>{esc(title)}</h3><p class="muted">No data yet.</p></section>'
    top = PAD_T + (REF_LABEL_BAND_PX if ref_fraction is not None else 0)
    height += top - PAD_T
    pw, ph = W - PAD_L - 24, height - top - PAD_B - 10
    ticks = nice_ticks(0.0, max(b["value"] for b in bars) or 1.0, 4)
    vmax = ticks[-1]
    band = pw / len(bars)
    bw = max(1.0, min(BAR_MAX_PX, band - BAR_GAP_PX))
    g = []
    for t in ticks:
        y = top + (1 - t / vmax) * ph
        g.append(f'<line x1="{PAD_L}" y1="{y:.1f}" x2="{PAD_L + pw}" y2="{y:.1f}" stroke="{"var(--axis)" if t == 0 else "var(--grid)"}" stroke-width="1"/>')
        g.append(f'<text x="{PAD_L - 8}" y="{y + 4:.1f}" text-anchor="end" class="tick">{esc(fmt_num(t, 0))}</text>')
    every = max(1, math.ceil(len(bars) / 8))
    cols = []
    base = top + ph
    for i, b in enumerate(bars):
        cx = PAD_L + band * (i + 0.5)
        h = b["value"] / vmax * ph
        x = cx - bw / 2
        if h > 0:
            r = min(CORNER_PX, h, bw / 2)
            bt = base - h  # bar top (data end): rounded; the baseline end stays square
            d = (f"M{x:.1f},{base:.1f} L{x:.1f},{bt + r:.1f} Q{x:.1f},{bt:.1f} {x + r:.1f},{bt:.1f} "
                 f"L{x + bw - r:.1f},{bt:.1f} Q{x + bw:.1f},{bt:.1f} {x + bw:.1f},{bt + r:.1f} L{x + bw:.1f},{base:.1f} Z")
            cols.append(f'<path d="{d}" fill="{color}" class="bar"/>')
        cols.append(f'<rect class="hit-bar" x="{cx - band / 2:.1f}" y="{top}" width="{band:.1f}" height="{ph}" fill="transparent" tabindex="0" data-tip="{esc(b["tip"])}"/>')
        if i % every == 0:
            cols.append(f'<text x="{cx:.1f}" y="{base + 16:.1f}" text-anchor="middle" class="tick">{esc(b["label"])}</text>')
    if ref_fraction is not None and 0.0 <= ref_fraction <= 1.0:
        rx = PAD_L + ref_fraction * pw
        cols.append(f'<line x1="{rx:.1f}" y1="{top - 4}" x2="{rx:.1f}" y2="{base:.1f}" stroke="var(--text-primary)" stroke-width="1"/>')
        cols.append(f'<text x="{rx:.1f}" y="{top - 8}" text-anchor="middle" class="tick">{esc(ref_label)}</text>')
    axis_t = f'<text x="{PAD_L + pw / 2:.1f}" y="{height - 4}" text-anchor="middle" class="tick">{esc(x_title)}</text>'
    y_t = f'<text x="14" y="{top + ph / 2:.1f}" text-anchor="middle" class="tick" transform="rotate(-90 14 {top + ph / 2:.1f})">{esc(y_title)}</text>'
    svg = f'<svg viewBox="0 0 {W} {height}" class="chart" role="img" aria-label="{esc(title)}" data-chart="{chart_id}">' + "".join(g) + "".join(cols) + axis_t + y_t + "</svg>"
    return _card(chart_id, title, subtitle, svg, {"kind": "bars"})


def dumbbell_chart(chart_id: str, title: str, subtitle: str, rows: list[dict[str, Any]], *, a_name: str, b_name: str, a_color: str, b_color: str, unit: str) -> str:
    """rows: [{"label", "a", "b", "tip"}]; a = predicted (lighter), b = realised (stronger)."""
    rows = [r for r in rows if r.get("a") is not None and r.get("b") is not None]
    if not rows:
        return f'<section class="card"><h3>{esc(title)}</h3><p class="muted">No realised buckets yet.</p></section>'
    row_h = 30
    height = PAD_T + row_h * len(rows) + PAD_B
    left = 170
    pw = W - left - 40
    vals = [r["a"] for r in rows] + [r["b"] for r in rows] + [0.0]
    ticks = nice_ticks(min(vals), max(vals))
    v0, v1 = ticks[0], ticks[-1]

    def sx(v: float) -> float:
        return left + (v - v0) / (v1 - v0) * pw

    g = []
    for t in ticks:
        x = sx(t)
        g.append(f'<line x1="{x:.1f}" y1="{PAD_T}" x2="{x:.1f}" y2="{height - PAD_B}" stroke="{"var(--axis)" if abs(t) < 1e-12 else "var(--grid)"}" stroke-width="1"/>')
        g.append(f'<text x="{x:.1f}" y="{height - PAD_B + 16}" text-anchor="middle" class="tick">{esc(fmt_num(t))}</text>')
    marks = []
    for i, r in enumerate(rows):
        y = PAD_T + row_h * (i + 0.5)
        marks.append(f'<text x="{left - 10}" y="{y + 4:.1f}" text-anchor="end" class="tick">{esc(r["label"])}</text>')
        marks.append(f'<line x1="{sx(r["a"]):.1f}" y1="{y:.1f}" x2="{sx(r["b"]):.1f}" y2="{y:.1f}" stroke="var(--axis)" stroke-width="2" stroke-linecap="round"/>')
        marks.append(f'<circle cx="{sx(r["a"]):.1f}" cy="{y:.1f}" r="5" fill="{a_color}" stroke="var(--surface-1)" stroke-width="2"/>')
        marks.append(f'<circle cx="{sx(r["b"]):.1f}" cy="{y:.1f}" r="5" fill="{b_color}" stroke="var(--surface-1)" stroke-width="2"/>')
        marks.append(f'<rect class="hit-bar" x="{left}" y="{y - row_h / 2:.1f}" width="{pw}" height="{row_h}" fill="transparent" tabindex="0" data-tip="{esc(r["tip"])}"/>')
    unit_t = f'<text x="{left + pw / 2:.1f}" y="{height - 4}" text-anchor="middle" class="tick">{esc(unit)}</text>'
    svg = f'<svg viewBox="0 0 {W} {height}" class="chart" role="img" aria-label="{esc(title)}" data-chart="{chart_id}">' + "".join(g) + "".join(marks) + unit_t + "</svg>"
    leg = legend([(a_name, a_color, "dot"), (b_name, b_color, "dot")])
    return _card(chart_id, title, subtitle, leg + svg, {"kind": "dots"})


def table(headers: list[str], rows: list[list[Any]], numeric_from: int = 1) -> str:
    th = "".join(f'<th class="{"num" if i >= numeric_from else ""}">{esc(h)}</th>' for i, h in enumerate(headers))
    body = []
    for r in rows:
        tds = "".join(f'<td class="{"num" if i >= numeric_from else ""}">{esc(v)}</td>' for i, v in enumerate(r))
        body.append(f"<tr>{tds}</tr>")
    return f'<table class="data"><thead><tr>{th}</tr></thead><tbody>{"".join(body)}</tbody></table>'


def table_view(headers: list[str], rows: list[list[Any]], numeric_from: int = 1) -> str:
    return f'<details class="tv"><summary>Table view</summary>{table(headers, rows, numeric_from)}</details>'


def _card(chart_id: str, title: str, subtitle: str, body: str, data: dict[str, Any]) -> str:
    # JSON embedded in HTML: escape <, > and & so no markup can ever appear in the blob
    blob = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return (
        f'<section class="card" id="{chart_id}"><h3>{esc(title)}</h3><p class="sub">{esc(subtitle)}</p>{body}'
        f'<script type="application/json" class="chart-data" data-for="{chart_id}">{blob}</script></section>'
    )


TOOLTIP_JS = r"""
(function(){
  const tip = document.createElement('div'); tip.className = 'tooltip'; tip.hidden = true; document.body.appendChild(tip);
  function fmt(v, d){ if (v === null || v === undefined || isNaN(v)) return '-';
    return (d === null || d === undefined) ? Number(v).toLocaleString(undefined,{maximumFractionDigits:4}) : Number(v).toLocaleString(undefined,{minimumFractionDigits:d,maximumFractionDigits:d}); }
  function place(ev){ const r = tip.getBoundingClientRect(); let x = ev.clientX + 14, y = ev.clientY + 14;
    if (x + r.width > window.innerWidth - 8) x = ev.clientX - r.width - 14; if (y + r.height > window.innerHeight - 8) y = ev.clientY - r.height - 14;
    tip.style.left = x + 'px'; tip.style.top = y + 'px'; }
  function show(rows, head, ev){ tip.replaceChildren();
    if (head){ const h = document.createElement('div'); h.className = 'tt-head'; h.textContent = head; tip.appendChild(h); }
    rows.forEach(r => { const row = document.createElement('div'); row.className = 'tt-row';
      if (r.color){ const k = document.createElement('span'); k.className = 'tt-key'; k.style.background = r.color; row.appendChild(k); }
      const v = document.createElement('strong'); v.textContent = r.value; row.appendChild(v);
      const n = document.createElement('span'); n.className = 'tt-name'; n.textContent = r.name; row.appendChild(n); tip.appendChild(row); });
    tip.hidden = false; place(ev); }
  document.querySelectorAll('script.chart-data').forEach(node => {
    const d = JSON.parse(node.textContent); const card = document.getElementById(node.dataset.for); if (!card) return;
    const svg = card.querySelector('svg.chart'); if (!svg) return;
    if (d.kind === 'line'){
      const hit = svg.querySelector('rect.hit'), xh = svg.querySelector('line.xhair'); const base = d.series[0]; let idx = base.x.length - 1;
      const toPx = x => d.px0 + (x - d.x0) / (d.x1 - d.x0) * (d.px1 - d.px0);
      function nearest(px){ let best = 0, bd = Infinity; base.x.forEach((x,i) => { const dd = Math.abs(toPx(x) - px); if (dd < bd){ bd = dd; best = i; } }); return best; }
      function render(i, ev){ idx = i; const x = base.x[i]; const px = toPx(x); xh.setAttribute('x1', px); xh.setAttribute('x2', px); xh.setAttribute('visibility','visible');
        const rows = d.series.map(s => { let j = 0, bd = Infinity; s.x.forEach((sx,k) => { const dd = Math.abs(sx - x); if (dd < bd){ bd = dd; j = k; } });
          return {color: s.color, value: fmt(s.y[j], d.decimals) + (d.unit ? ' ' + d.unit : ''), name: s.name}; });
        show(rows, new Date(x).toISOString().replace('T',' ').slice(0,16) + ' UTC', ev); }
      hit.addEventListener('pointermove', ev => { const pt = svg.createSVGPoint(); pt.x = ev.clientX; pt.y = ev.clientY;
        const loc = pt.matrixTransform(svg.getScreenCTM().inverse()); render(nearest(loc.x), ev); });
      hit.addEventListener('pointerleave', () => { tip.hidden = true; xh.setAttribute('visibility','hidden'); });
      hit.addEventListener('keydown', ev => { if (ev.key === 'ArrowLeft' || ev.key === 'ArrowRight'){ ev.preventDefault();
        const i = Math.max(0, Math.min(base.x.length - 1, idx + (ev.key === 'ArrowRight' ? 1 : -1))); const b = hit.getBoundingClientRect();
        render(i, {clientX: b.left + (toPx(base.x[i]) - d.px0) / (d.px1 - d.px0) * b.width, clientY: b.top + 20}); } });
      hit.addEventListener('focus', () => { const b = hit.getBoundingClientRect(); render(idx, {clientX: b.right - 40, clientY: b.top + 20}); });
      hit.addEventListener('blur', () => { tip.hidden = true; xh.setAttribute('visibility','hidden'); });
    } else {
      svg.querySelectorAll('rect.hit-bar').forEach(h => {
        const go = ev => show([{value: h.dataset.tip, name: ''}], null, ev);
        h.addEventListener('pointermove', go); h.addEventListener('pointerleave', () => { tip.hidden = true; });
        h.addEventListener('focus', () => { const b = h.getBoundingClientRect(); go({clientX: b.left + b.width / 2, clientY: b.top + 10}); });
        h.addEventListener('blur', () => { tip.hidden = true; }); });
    }
  });
})();
"""
