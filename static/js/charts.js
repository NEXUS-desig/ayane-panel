// Minimal canvas chart helpers for Ayane Panel (no dependencies).
//
//   sparkline(canvas, points, { color, fill, min, max, height })
//   ring(canvas, percent, { color, track, size })
//
// Both size the canvas backing store to its CSS box × devicePixelRatio and
// tolerate empty/NaN/flat data.

function isNum(value) {
  return typeof value === 'number' && Number.isFinite(value);
}

function toRgba(color, alpha) {
  const a = isNum(alpha) ? alpha : 1;
  const c = typeof color === 'string' ? color.trim() : '';
  const hex = c.match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/i);
  if (hex) {
    let h = hex[1];
    if (h.length === 3) {
      h = h
        .split('')
        .map((ch) => ch + ch)
        .join('');
    }
    const num = parseInt(h, 16);
    const r = (num >> 16) & 255;
    const g = (num >> 8) & 255;
    const b = num & 255;
    return `rgba(${r}, ${g}, ${b}, ${a})`;
  }
  const rgb = c.match(/^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)/i);
  if (rgb) return `rgba(${rgb[1]}, ${rgb[2]}, ${rgb[3]}, ${a})`;
  return `rgba(255, 107, 69, ${a})`;
}

/**
 * Draw a filled line sparkline of `points` (numbers, possibly with NaN gaps)
 * onto `canvas`. The canvas is resized to its CSS box (clientWidth ×
 * clientHeight, or `height` option / existing attributes as fallback) times
 * devicePixelRatio.
 *
 * @param {HTMLCanvasElement} canvas
 * @param {number[]} points
 * @param {{ color?: string, fill?: boolean, min?: number, max?: number, height?: number|string }} [options]
 */
export function sparkline(canvas, points, options = {}) {
  if (!canvas || typeof canvas.getContext !== 'function') return;
  const { color = '#ff6b45', fill = true, min, max, height } = options || {};

  if (height !== undefined && height !== null) {
    canvas.style.height = typeof height === 'number' ? `${height}px` : String(height);
  }

  const dpr = (typeof window !== 'undefined' && window.devicePixelRatio) || 1;
  // Fall back to the existing backing-store size / dpr when the canvas is not
  // laid out yet (hidden tab or detached), so repeated calls stay stable.
  const cssW = Math.max(
    1,
    Math.round(canvas.clientWidth || (canvas.width ? canvas.width / dpr : 300))
  );
  let cssH = Math.round(canvas.clientHeight || 0);
  if (!cssH) cssH = Math.round(canvas.height ? canvas.height / dpr : 60);
  cssH = Math.max(1, cssH);

  const pixelW = Math.max(1, Math.round(cssW * dpr));
  const pixelH = Math.max(1, Math.round(cssH * dpr));
  if (canvas.width !== pixelW) canvas.width = pixelW;
  if (canvas.height !== pixelH) canvas.height = pixelH;

  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssW, cssH);

  // Keep only finite values (NaN/null/undefined become gaps and are skipped).
  const values = (Array.isArray(points) ? points : [])
    .map((v) => Number(v))
    .filter((v) => Number.isFinite(v));
  if (values.length === 0) return;
  if (values.length === 1) values.push(values[0]); // single sample → flat line

  let lo = isNum(min) ? min : Math.min(...values);
  let hi = isNum(max) ? max : Math.max(...values);
  if (!Number.isFinite(lo)) lo = 0;
  if (!Number.isFinite(hi)) hi = 1;
  if (hi <= lo) {
    const pad = Math.max(Math.abs(lo) * 0.1, 1);
    lo -= pad;
    hi += pad;
  }

  const padY = 2;
  const padX = 1;
  const plotW = Math.max(1, cssW - padX * 2);
  const plotH = Math.max(1, cssH - padY * 2);
  const n = values.length;
  const coords = values.map((v, i) => [
    padX + (n === 1 ? 0 : (i / (n - 1)) * plotW),
    padY + (1 - (v - lo) / (hi - lo)) * plotH,
  ]);

  if (fill) {
    const gradient = ctx.createLinearGradient(0, padY, 0, cssH);
    gradient.addColorStop(0, toRgba(color, 0.28));
    gradient.addColorStop(1, toRgba(color, 0));
    ctx.beginPath();
    ctx.moveTo(coords[0][0], cssH);
    for (const [x, y] of coords) ctx.lineTo(x, y);
    ctx.lineTo(coords[coords.length - 1][0], cssH);
    ctx.closePath();
    ctx.fillStyle = gradient;
    ctx.fill();
  }

  ctx.beginPath();
  coords.forEach(([x, y], i) => {
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.lineWidth = 1.75;
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';
  ctx.strokeStyle = color;
  ctx.stroke();
}

/**
 * Draw a circular progress ring for `percent` (clamped 0–100).
 * The canvas is rendered at `size` CSS pixels square × devicePixelRatio.
 *
 * @param {HTMLCanvasElement} canvas
 * @param {number} percent
 * @param {{ color?: string, track?: string, size?: number }} [options]
 */
export function ring(canvas, percent, options = {}) {
  if (!canvas || typeof canvas.getContext !== 'function') return;
  const {
    color = '#ff6b45',
    track = 'rgba(128,128,128,.18)',
    size = 120,
  } = options || {};

  const cssSize = Math.max(8, Number(size) || 120);
  const dpr = (typeof window !== 'undefined' && window.devicePixelRatio) || 1;
  canvas.style.width = `${cssSize}px`;
  canvas.style.height = `${cssSize}px`;
  const pixelSize = Math.max(1, Math.round(cssSize * dpr));
  if (canvas.width !== pixelSize) canvas.width = pixelSize;
  if (canvas.height !== pixelSize) canvas.height = pixelSize;

  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssSize, cssSize);

  const raw = Number(percent);
  const pct = Number.isFinite(raw) ? Math.max(0, Math.min(100, raw)) : 0;
  const lineWidth = Math.max(6, Math.round(cssSize * 0.085));
  const radius = Math.max(1, (cssSize - lineWidth) / 2 - 1);
  const cx = cssSize / 2;
  const cy = cssSize / 2;

  ctx.lineWidth = lineWidth;
  ctx.lineCap = 'butt';
  ctx.beginPath();
  ctx.arc(cx, cy, radius, 0, Math.PI * 2);
  ctx.strokeStyle = track;
  ctx.stroke();

  if (pct > 0) {
    const start = -Math.PI / 2;
    const end = start + (Math.PI * 2 * pct) / 100;
    ctx.beginPath();
    ctx.arc(cx, cy, radius, start, end);
    ctx.lineWidth = lineWidth;
    ctx.lineCap = 'round';
    ctx.strokeStyle = color;
    ctx.stroke();
  }
}

export default { sparkline, ring };
