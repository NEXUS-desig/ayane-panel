// Ayane Panel — built-in lightweight VT100 / xterm-compatible emulator.
//
// Pure ES module:
//   - VTScreen            cell grid + scrollback + modes (DOM-free)
//   - VTParser            streaming escape-sequence parser (DOM-free)
//   - TerminalRenderer    DOM grid renderer for a VTScreen (browser only)
//
// VTScreen and VTParser never touch `document`/`window` at import time or at
// run time, so they can be unit-tested under Node (`tests/test_terminal_vt.mjs`).
//
// Supported sequences
// -------------------
//   C0: CR, LF/VT/FF (index + scroll), BS, TAB (8-col stops), BEL (ignored)
//   ESC: 7 (DECSC), 8 (DECRC), c (RIS), D (IND), E (NEL), M (RI), Z (DECID),
//        ( ) * + charset designations (ignored), # intermediates (ignored),
//        ] OSC (title captured for 0/2), P/X/^/_ string sequences (ignored)
//   CSI: A B C D E F G H f d (cursor movement / position), J (ED 0/1/2/3),
//        K (EL 0/1/2), L (IL), M (DL), @ (ICH), P (DCH), X (ECH),
//        r (DECSTBM), S (SU), T (SD), s/u (SCOSC/SCORC), m (SGR),
//        n (DSR 5/6, ?6), h/l (SM/RM: ?1 ?7 ?25 ?47 ?1047 ?1048 ?1049),
//        c (DA), ! p (DECSTR), I/Z (tab forward/back)
//   SGR: 0 1 2 3 4 7 21 22 23 24 27 30-37 39 40-47 49 90-97 100-107,
//        38;5;n / 48;5;n (256-color), 38;2;r;g;b / 48;2;r;g;b (truecolor),
//        plus colon forms (38:5:n, 38:2:r:g:b, 38:2::r:g:b)
//
// Cell shape: { ch, fg, bg, bold, dim, underline, reverse, wide }
//   fg/bg: null (default) | number 0..255 | '#rrggbb'
//   wide:  0 narrow, 1 wide lead (CJK), 2 continuation of a wide lead

export const SCROLLBACK_LIMIT = 1000;

export const TERM_DEFAULT_FG = '#e6e1d6';
export const TERM_DEFAULT_BG = '#0d0e11';

export const ANSI_16 = [
  '#000000', '#cd3131', '#0dbc79', '#e5e510', '#2472c8', '#bc3fbc', '#11a8cd', '#e5e5e5',
  '#666666', '#f14c4c', '#23d18b', '#f5f543', '#3b8eea', '#d670d6', '#29b8db', '#ffffff',
];

const CUBE_LEVELS = [0, 95, 135, 175, 215, 255];

/** Approximate terminal column width of a Unicode code point (0, 1 or 2). */
export function charWidth(cp) {
  if (!Number.isFinite(cp) || cp <= 0) return 1;
  if (cp < 0x20 || (cp >= 0x7f && cp < 0xa0)) return 1;
  // Combining marks / zero-width characters.
  if (
    (cp >= 0x0300 && cp <= 0x036f) ||
    (cp >= 0x1ab0 && cp <= 0x1aff) ||
    (cp >= 0x1dc0 && cp <= 0x1dff) ||
    (cp >= 0x200b && cp <= 0x200f) ||
    (cp >= 0x20d0 && cp <= 0x20ff) ||
    (cp >= 0xfe20 && cp <= 0xfe2f) ||
    cp === 0xfeff
  ) {
    return 0;
  }
  if (
    cp >= 0x1100 &&
    (cp <= 0x115f ||
      cp === 0x2329 ||
      cp === 0x232a ||
      (cp >= 0x2e80 && cp <= 0xa4cf && cp !== 0x303f) ||
      (cp >= 0xac00 && cp <= 0xd7a3) ||
      (cp >= 0xf900 && cp <= 0xfaff) ||
      (cp >= 0xfe10 && cp <= 0xfe19) ||
      (cp >= 0xfe30 && cp <= 0xfe6f) ||
      (cp >= 0xff00 && cp <= 0xff60) ||
      (cp >= 0xffe0 && cp <= 0xffe6) ||
      (cp >= 0x1f300 && cp <= 0x1f64f) ||
      (cp >= 0x1f900 && cp <= 0x1f9ff) ||
      (cp >= 0x20000 && cp <= 0x3fffd))
  ) {
    return 2;
  }
  return 1;
}

// ---------------------------------------------------------------------------
// Cell helpers
// ---------------------------------------------------------------------------

function defaultAttrs() {
  return { fg: null, bg: null, bold: false, dim: false, underline: false, reverse: false };
}

function resetAttrs(attrs) {
  attrs.fg = null;
  attrs.bg = null;
  attrs.bold = false;
  attrs.dim = false;
  attrs.underline = false;
  attrs.reverse = false;
}

function makeCell(ch, attrs, wide) {
  return {
    ch,
    fg: attrs ? attrs.fg : null,
    bg: attrs ? attrs.bg : null,
    bold: attrs ? attrs.bold : false,
    dim: attrs ? attrs.dim : false,
    underline: attrs ? attrs.underline : false,
    reverse: attrs ? attrs.reverse : false,
    wide: wide || 0,
  };
}

function blankCell() {
  return { ch: ' ', fg: null, bg: null, bold: false, dim: false, underline: false, reverse: false, wide: 0 };
}

function isDefaultCell(c) {
  return (
    c.ch === ' ' &&
    c.fg === null &&
    c.bg === null &&
    !c.bold &&
    !c.dim &&
    !c.underline &&
    !c.reverse &&
    !c.wide
  );
}

function rowToText(row) {
  if (!row) return '';
  let out = '';
  for (let x = 0; x < row.length; x++) {
    const c = row[x];
    if (!c || c.wide === 2 || c.ch === '') continue;
    out += c.ch;
  }
  return out.replace(/[ \t]+$/, '');
}

function clampInt(value, lo, hi) {
  const v = Number(value);
  if (!Number.isFinite(v)) return lo;
  return Math.max(lo, Math.min(hi, Math.trunc(v)));
}

// ---------------------------------------------------------------------------
// VTScreen
// ---------------------------------------------------------------------------

export class VTScreen {
  /**
   * @param {number} cols
   * @param {number} rows
   * @param {{ scrollbackLimit?: number }} [options]
   */
  constructor(cols = 80, rows = 24, options = {}) {
    this.cols = Math.max(2, Math.min(500, Math.floor(Number(cols)) || 80));
    this.rows = Math.max(2, Math.min(500, Math.floor(Number(rows)) || 24));
    const limit = options && options.scrollbackLimit !== undefined ? options.scrollbackLimit : SCROLLBACK_LIMIT;
    this.scrollbackLimit = Math.max(0, Math.floor(Number(limit)) || 0);

    this.scrollback = [];
    // Cumulative number of lines dropped from the front of the scrollback
    // (cap eviction / ED 3). Lets the renderer anchor a scrolled-back view on
    // an absolute line number while new output arrives.
    this.scrollbackDropped = 0;
    this.lines = [];
    this.cursor = { x: 0, y: 0 };
    this.attrs = defaultAttrs();
    this.pendingWrap = false;
    this.scrollTop = 0;
    this.scrollBottom = this.rows - 1;
    this.alternate = false;
    this.cursorVisible = true;
    this.applicationCursor = false;
    this.autowrap = true;
    this.title = '';
    this.savedCursor = { x: 0, y: 0, attrs: defaultAttrs() };
    this._main = null;

    this._fillLines();
  }

  // -- construction helpers -------------------------------------------------

  _blankRow() {
    const row = new Array(this.cols);
    for (let x = 0; x < this.cols; x++) row[x] = blankCell();
    return row;
  }

  _fillLines() {
    this.lines = [];
    for (let y = 0; y < this.rows; y++) this.lines.push(this._blankRow());
  }

  /** Ensure every cell has a valid wide partner (lead at x, continuation at x+1). */
  _normalizeRow(row) {
    const len = row.length;
    for (let x = 0; x < len; x++) {
      const c = row[x];
      if (c.wide === 1) {
        if (x + 1 < len && row[x + 1].wide === 2) {
          x += 1;
          continue;
        }
        row[x] = blankCell();
      } else if (c.wide === 2) {
        row[x] = blankCell();
      }
    }
  }

  _pushScrollback(row) {
    if (!row || this.scrollbackLimit <= 0) return;
    this.scrollback.push(row);
    while (this.scrollback.length > this.scrollbackLimit) {
      this.scrollback.shift();
      this.scrollbackDropped += 1;
    }
  }

  // -- scrolling ------------------------------------------------------------

  _scrollUp(n = 1, top = this.scrollTop, bottom = this.scrollBottom, collect = true) {
    const regionHeight = bottom - top + 1;
    if (regionHeight <= 0) return;
    n = Math.max(1, Math.min(Math.floor(n) || 1, regionHeight));
    const fullScreen = top === 0 && bottom === this.rows - 1;
    for (let i = 0; i < n; i++) {
      const removed = this.lines.splice(top, 1)[0];
      if (collect && fullScreen && !this.alternate && removed) this._pushScrollback(removed);
      this.lines.splice(bottom, 0, this._blankRow());
    }
  }

  _scrollDown(n = 1, top = this.scrollTop, bottom = this.scrollBottom) {
    const regionHeight = bottom - top + 1;
    if (regionHeight <= 0) return;
    n = Math.max(1, Math.min(Math.floor(n) || 1, regionHeight));
    for (let i = 0; i < n; i++) {
      this.lines.splice(bottom, 1);
      this.lines.splice(top, 0, this._blankRow());
    }
  }

  /** Line feed: move cursor down one line; scroll region when at its bottom. */
  _index() {
    if (this.cursor.y === this.scrollBottom) {
      this._scrollUp(1);
    } else if (this.cursor.y < this.rows - 1) {
      this.cursor.y += 1;
    }
  }

  /** Reverse index: move cursor up one line; scroll region down when at its top. */
  _reverseIndex() {
    if (this.cursor.y === this.scrollTop) {
      this._scrollDown(1);
    } else if (this.cursor.y > 0) {
      this.cursor.y -= 1;
    }
  }

  // -- character output -----------------------------------------------------

  /** Clear any wide-character partner that would be orphaned by overwriting [x, x+span). */
  _clobber(y, x, span = 1) {
    const row = this.lines[y];
    if (!row) return;
    for (let cx = x; cx < x + span && cx < this.cols; cx++) {
      const old = row[cx];
      if (!old) continue;
      if (old.wide === 2 && cx - 1 >= 0 && cx - 1 < x) row[cx - 1] = blankCell();
      if (old.wide === 1 && cx + 1 < this.cols && cx + 1 >= x + span) row[cx + 1] = blankCell();
    }
  }

  _putChar(ch, width) {
    if (!ch) return;
    if (width <= 0) {
      // Combining mark: attach to the previously written cell.
      const row = this.lines[this.cursor.y];
      if (!row) return;
      if (this.pendingWrap) {
        const cell = row[this.cursor.x];
        if (cell) cell.ch += ch;
        return;
      }
      let x = this.cursor.x - 1;
      if (x < 0) return;
      if (row[x].wide === 2 && x > 0) x -= 1;
      row[x].ch += ch;
      return;
    }

    if (this.pendingWrap) {
      this.pendingWrap = false;
      this.cursor.x = 0;
      this._index();
    }

    if (width === 2 && this.cursor.x >= this.cols - 1) {
      // No room for a wide glyph at the last column: blank the column and wrap.
      this._clobber(this.cursor.y, this.cursor.x, 1);
      this.lines[this.cursor.y][this.cursor.x] = blankCell();
      this.cursor.x = 0;
      this._index();
    }

    const y = this.cursor.y;
    const x = this.cursor.x;
    const row = this.lines[y];
    if (!row) return;
    this._clobber(y, x, width);
    row[x] = makeCell(ch, this.attrs, width === 2 ? 1 : 0);
    if (width === 2) row[x + 1] = makeCell('', this.attrs, 2);
    const nx = x + width;
    if (nx >= this.cols) {
      this.cursor.x = this.cols - 1;
      this.pendingWrap = this.autowrap;
    } else {
      this.cursor.x = nx;
    }
  }

  // -- erasing / editing ----------------------------------------------------

  _eraseCells(y, from, to) {
    const row = this.lines[y];
    if (!row) return;
    const a = Math.max(0, Math.floor(from));
    const b = Math.min(this.cols, Math.floor(to));
    if (b <= a) return;
    for (let x = a; x < b; x++) row[x] = blankCell();
    this._normalizeRow(row);
  }

  eraseInLine(mode = 0) {
    const y = this.cursor.y;
    if (mode === 0) this._eraseCells(y, this.cursor.x, this.cols);
    else if (mode === 1) this._eraseCells(y, 0, this.cursor.x + 1);
    else if (mode === 2 || mode === 3) this.lines[y] = this._blankRow();
    this.pendingWrap = false;
  }

  eraseInDisplay(mode = 0) {
    const y = this.cursor.y;
    const x = this.cursor.x;
    if (mode === 0) {
      this._eraseCells(y, x, this.cols);
      for (let yy = y + 1; yy < this.rows; yy++) this.lines[yy] = this._blankRow();
    } else if (mode === 1) {
      for (let yy = 0; yy < y; yy++) this.lines[yy] = this._blankRow();
      this._eraseCells(y, 0, x + 1);
    } else if (mode === 2) {
      // ED 2: erase the visible screen, keep scrollback.
      for (let yy = 0; yy < this.rows; yy++) this.lines[yy] = this._blankRow();
    } else if (mode === 3) {
      // ED 3: erase the saved lines (scrollback) only; the screen is untouched.
      this.scrollback.length = 0;
      this.scrollbackDropped = 0;
    }
    this.pendingWrap = false;
  }

  insertLines(n = 1) {
    n = Math.max(1, Math.floor(n) || 1);
    const top = this.scrollTop;
    const bottom = this.scrollBottom;
    if (this.cursor.y < top || this.cursor.y > bottom) return;
    const y = this.cursor.y;
    n = Math.min(n, bottom - y + 1);
    for (let i = 0; i < n; i++) {
      this.lines.splice(bottom, 1);
      this.lines.splice(y, 0, this._blankRow());
    }
    this.pendingWrap = false;
  }

  deleteLines(n = 1) {
    n = Math.max(1, Math.floor(n) || 1);
    const top = this.scrollTop;
    const bottom = this.scrollBottom;
    if (this.cursor.y < top || this.cursor.y > bottom) return;
    const y = this.cursor.y;
    n = Math.min(n, bottom - y + 1);
    for (let i = 0; i < n; i++) {
      this.lines.splice(y, 1);
      this.lines.splice(bottom, 0, this._blankRow());
    }
    this.pendingWrap = false;
  }

  insertChars(n = 1) {
    n = Math.max(1, Math.floor(n) || 1);
    const y = this.cursor.y;
    const x = this.cursor.x;
    const row = this.lines[y];
    if (!row) return;
    // Splitting a wide pair at the insertion point: drop the orphaned lead.
    if (row[x] && row[x].wide === 2 && x > 0) row[x - 1] = blankCell();
    n = Math.min(n, this.cols - x);
    for (let i = 0; i < n; i++) row.splice(x, 0, blankCell());
    row.length = this.cols;
    this._normalizeRow(row);
    this.pendingWrap = false;
  }

  deleteChars(n = 1) {
    n = Math.max(1, Math.floor(n) || 1);
    const y = this.cursor.y;
    const x = this.cursor.x;
    const row = this.lines[y];
    if (!row) return;
    if (row[x] && row[x].wide === 2 && x > 0) row[x - 1] = blankCell();
    n = Math.min(n, this.cols - x);
    row.splice(x, n);
    while (row.length < this.cols) row.push(blankCell());
    this._normalizeRow(row);
    this.pendingWrap = false;
  }

  // -- cursor / modes -------------------------------------------------------

  saveCursor() {
    this.savedCursor = {
      x: this.cursor.x,
      y: this.cursor.y,
      attrs: { ...this.attrs },
    };
  }

  restoreCursor() {
    const saved = this.savedCursor || { x: 0, y: 0, attrs: defaultAttrs() };
    this.cursor.x = clampInt(saved.x, 0, this.cols - 1);
    this.cursor.y = clampInt(saved.y, 0, this.rows - 1);
    this.attrs = { ...(saved.attrs || defaultAttrs()) };
    this.pendingWrap = false;
  }

  enterAltScreen(saveCursor = true) {
    if (this.alternate) return;
    this._main = {
      lines: this.lines,
      cursor: { ...this.cursor },
      attrs: { ...this.attrs },
      pendingWrap: this.pendingWrap,
      scrollTop: this.scrollTop,
      scrollBottom: this.scrollBottom,
    };
    if (saveCursor) this.saveCursor();
    this.alternate = true;
    this._fillLines();
    this.cursor = { x: 0, y: 0 };
    this.attrs = defaultAttrs();
    this.pendingWrap = false;
    this.scrollTop = 0;
    this.scrollBottom = this.rows - 1;
  }

  leaveAltScreen(restoreCursor = true) {
    if (!this.alternate) return;
    const main = this._main;
    this.alternate = false;
    this._main = null;
    if (!main) return;
    this.lines = main.lines;
    this.cursor = restoreCursor ? { ...main.cursor } : { ...this.cursor };
    this.attrs = { ...main.attrs };
    this.pendingWrap = main.pendingWrap;
    this.scrollTop = main.scrollTop;
    this.scrollBottom = main.scrollBottom;
    // Clamp in case the screen was resized while on the alternate buffer.
    this.cursor.x = clampInt(this.cursor.x, 0, this.cols - 1);
    this.cursor.y = clampInt(this.cursor.y, 0, this.rows - 1);
    if (this.scrollBottom > this.rows - 1) this.scrollBottom = this.rows - 1;
    if (this.scrollTop > this.scrollBottom) this.scrollTop = 0;
  }

  /** Clear the active screen, scrollback, cursor and scroll region. */
  clear() {
    this._fillLines();
    this.cursor.x = 0;
    this.cursor.y = 0;
    this.pendingWrap = false;
    this.scrollTop = 0;
    this.scrollBottom = this.rows - 1;
    this.scrollback.length = 0;
    this.scrollbackDropped = 0;
  }

  /** RIS (ESC c): full reset of modes, attributes and screen content. */
  reset() {
    this.attrs = defaultAttrs();
    this.alternate = false;
    this._main = null;
    this.cursorVisible = true;
    this.applicationCursor = false;
    this.autowrap = true;
    this.savedCursor = { x: 0, y: 0, attrs: defaultAttrs() };
    this.clear();
  }

  /** DECSTR (CSI ! p): soft reset — modes/attrs/region, keep screen content. */
  softReset() {
    this.attrs = defaultAttrs();
    this.cursorVisible = true;
    this.applicationCursor = false;
    this.autowrap = true;
    this.scrollTop = 0;
    this.scrollBottom = this.rows - 1;
    this.pendingWrap = false;
  }

  // -- resize ---------------------------------------------------------------

  _resizeBuffer(buf, cols, rows) {
    if (!buf || !Array.isArray(buf.lines)) return;
    const oldCols = buf.lines.length ? buf.lines[0].length : cols;
    for (let y = 0; y < buf.lines.length; y++) {
      const row = buf.lines[y];
      if (row.length < cols) {
        while (row.length < cols) row.push(blankCell());
      } else if (row.length > cols) {
        row.length = cols;
        if (row.length && row[row.length - 1].wide === 1) row[row.length - 1] = blankCell();
      }
      this._normalizeRow(row);
    }
    if (rows > buf.lines.length) {
      while (buf.lines.length < rows) buf.lines.push(this._blankRow());
    } else if (rows < buf.lines.length) {
      if (!buf.cursor || buf.cursor.y < rows) {
        buf.lines.length = rows;
      } else {
        // Cursor was on a row that no longer fits: push top lines to scrollback.
        const drop = Math.min(buf.lines.length - rows, buf.cursor.y - rows + 1);
        buf.lines.splice(0, drop);
        buf.cursor.y -= drop;
        // Rows below the cursor are discarded; the grid is exactly `rows` tall.
        if (buf.lines.length > rows) buf.lines.length = rows;
        while (buf.lines.length < rows) buf.lines.push(this._blankRow());
      }
    }
    if (buf.cursor) {
      buf.cursor.x = clampInt(buf.cursor.x, 0, cols - 1);
      buf.cursor.y = clampInt(buf.cursor.y, 0, rows - 1);
      // Growing exposes the column after the old right edge: the deferred wrap
      // becomes a real cursor position. Shrinking keeps the wrap pending.
      if (buf.pendingWrap && cols > oldCols) {
        buf.pendingWrap = false;
        buf.cursor.x = Math.min(cols - 1, oldCols);
      }
    } else {
      buf.pendingWrap = false;
    }
    buf.scrollTop = 0;
    buf.scrollBottom = rows - 1;
  }

  /**
   * Resize the screen grid. Returns true when the size changed.
   * Columns are padded/truncated; rows are appended/removed at the bottom.
   * When the cursor would fall off the bottom in normal mode, the top lines
   * are pushed into scrollback so the cursor stays visible.
   */
  resize(cols, rows) {
    const parseDim = (value, fallback) => {
      if (value === null || value === undefined || value === '') return fallback;
      const n = Number(value);
      if (!Number.isFinite(n)) return fallback;
      return clampInt(n, 2, 500);
    };
    cols = parseDim(cols, this.cols);
    rows = parseDim(rows, this.rows);
    if (cols === this.cols && rows === this.rows) return false;
    const oldCols = this.cols;
    const oldRows = this.rows;
    this.cols = cols;
    this.rows = rows;

    for (let y = 0; y < this.lines.length; y++) {
      const row = this.lines[y];
      if (row.length < cols) {
        while (row.length < cols) row.push(blankCell());
      } else if (row.length > cols) {
        row.length = cols;
        if (row.length && row[row.length - 1].wide === 1) row[row.length - 1] = blankCell();
      }
      this._normalizeRow(row);
    }

    if (rows > this.lines.length) {
      while (this.lines.length < rows) this.lines.push(this._blankRow());
    } else if (rows < this.lines.length) {
      if (this.cursor.y < rows) {
        // Cursor still on screen: drop trailing rows.
        this.lines.length = rows;
      } else {
        // Cursor was on a row that no longer fits: push top lines to scrollback.
        const drop = Math.min(this.lines.length - rows, this.cursor.y - rows + 1);
        const removed = this.lines.splice(0, drop);
        if (!this.alternate) {
          for (const row of removed) this._pushScrollback(row);
        }
        this.cursor.y -= drop;
        // Rows below the cursor are discarded; keep the grid exactly `rows` tall.
        if (this.lines.length > rows) this.lines.length = rows;
        while (this.lines.length < rows) this.lines.push(this._blankRow());
      }
    }

    this.cursor.x = clampInt(this.cursor.x, 0, cols - 1);
    this.cursor.y = clampInt(this.cursor.y, 0, rows - 1);
    if (this.pendingWrap && cols > oldCols) {
      // Growing exposes the column after the old right edge: the deferred wrap
      // becomes a real cursor position. Shrinking keeps the wrap pending at the
      // new last column (the next printable character wraps to the next line).
      this.pendingWrap = false;
      this.cursor.x = Math.min(cols - 1, oldCols);
    }
    this.scrollTop = 0;
    this.scrollBottom = rows - 1;

    if (this.alternate && this._main) {
      this._resizeBuffer(this._main, cols, rows);
    }
    return oldCols !== cols || oldRows !== rows;
  }

  // -- text / snapshots -----------------------------------------------------

  rowText(y) {
    return rowToText(this.lines[y]);
  }

  lineText(y) {
    return this.rowText(y);
  }

  /**
   * Plain text of the screen (optionally prefixed with scrollback).
   * Trailing blanks on each row are trimmed; trailing empty rows are dropped.
   */
  getText(options = {}) {
    const includeScrollback = Boolean(options && options.includeScrollback);
    const trimEnd = options && options.trimEnd !== undefined ? Boolean(options.trimEnd) : true;
    const rows = [];
    if (includeScrollback) {
      for (const row of this.scrollback) rows.push(rowToText(row));
    }
    for (const row of this.lines) rows.push(rowToText(row));
    if (trimEnd) {
      while (rows.length && rows[rows.length - 1] === '') rows.pop();
    }
    return rows.join('\n');
  }

  /** Serializable deep copy of the full screen state (used by tests). */
  snapshot() {
    return {
      cols: this.cols,
      rows: this.rows,
      cursor: { x: this.cursor.x, y: this.cursor.y },
      attrs: { ...this.attrs },
      pendingWrap: this.pendingWrap,
      scrollTop: this.scrollTop,
      scrollBottom: this.scrollBottom,
      alternate: this.alternate,
      cursorVisible: this.cursorVisible,
      applicationCursor: this.applicationCursor,
      autowrap: this.autowrap,
      title: this.title,
      scrollbackDropped: this.scrollbackDropped,
      scrollback: this.scrollback.map((row) => row.map((cell) => ({ ...cell }))),
      lines: this.lines.map((row) => row.map((cell) => ({ ...cell }))),
    };
  }
}

// ---------------------------------------------------------------------------
// VTParser
// ---------------------------------------------------------------------------

function parseParams(str) {
  if (!str) return [];
  return str.split(';').map((part) => {
    if (part === '') return [null];
    return part.split(':').map((sub) => (sub === '' ? null : Number(sub)));
  });
}

function param(params, index, fallback) {
  const group = params[index];
  if (!group) return fallback;
  const value = group[0];
  if (value === null || value === undefined || Number.isNaN(value)) return fallback;
  return value;
}

function clampByte(n) {
  const v = Number(n);
  if (!Number.isFinite(v)) return 0;
  return Math.max(0, Math.min(255, Math.trunc(v)));
}

function rgbHex(r, g, b) {
  const hex = (v) => clampByte(v).toString(16).padStart(2, '0');
  return `#${hex(r)}${hex(g)}${hex(b)}`;
}

function extendedColor(params, index, group) {
  if (group && group.length > 1) {
    // Colon form: 38:5:n  /  38:2:r:g:b  /  38:2::r:g:b
    const mode = group[1];
    if (mode === 5) {
      return { value: clampByte(group[2] === null || group[2] === undefined ? 0 : group[2]), next: index };
    }
    if (mode === 2) {
      if (group.length >= 6) {
        return { value: rgbHex(group[3], group[4], group[5]), next: index };
      }
      return { value: rgbHex(group[2], group[3], group[4]), next: index };
    }
    return null;
  }
  const modeGroup = params[index + 1];
  if (!modeGroup) return null;
  const mode = modeGroup[0];
  if (mode === 5) {
    const nGroup = params[index + 2];
    const n = nGroup && nGroup[0] !== null ? nGroup[0] : 0;
    return { value: clampByte(n), next: index + 2 };
  }
  if (mode === 2) {
    const r = params[index + 2] ? params[index + 2][0] : 0;
    const g = params[index + 3] ? params[index + 3][0] : 0;
    const b = params[index + 4] ? params[index + 4][0] : 0;
    return { value: rgbHex(r, g, b), next: index + 4 };
  }
  return null;
}

export class VTParser {
  /**
   * @param {VTScreen} screen
   * @param {{ onResponse?: (seq: string) => void }} [options]
   *   onResponse receives terminal replies (DSR cursor position, device attributes).
   */
  constructor(screen, options = {}) {
    if (!screen) throw new TypeError('VTParser requires a VTScreen');
    this.screen = screen;
    this.onResponse = options && typeof options.onResponse === 'function' ? options.onResponse : null;
    this.state = 'ground';
    this.csiBuf = '';
    this.oscBuf = '';
    this.oscOverflow = false;
    this._pendingHigh = '';
  }

  /** Feed a string chunk. Sequences (and surrogate pairs) may split across calls. */
  write(text) {
    if (text === null || text === undefined) return;
    let str = this._pendingHigh + String(text);
    this._pendingHigh = '';
    if (str.length) {
      const last = str.charCodeAt(str.length - 1);
      if (last >= 0xd800 && last <= 0xdbff) {
        this._pendingHigh = str[str.length - 1];
        str = str.slice(0, -1);
      }
    }
    for (let i = 0; i < str.length; i++) {
      const code = str.charCodeAt(i);
      if (code >= 0xd800 && code <= 0xdbff && i + 1 < str.length) {
        const low = str.charCodeAt(i + 1);
        if (low >= 0xdc00 && low <= 0xdfff) {
          const cp = ((code - 0xd800) << 10) + (low - 0xdc00) + 0x10000;
          const pair = str.slice(i, i + 2);
          i += 1;
          this._consume(cp, pair);
          continue;
        }
      }
      this._consume(code, str[i]);
    }
  }

  // -- state machine --------------------------------------------------------

  _consume(cp, ch) {
    if (cp === 0x18 || cp === 0x1a) {
      // CAN / SUB abort any escape or control string in progress.
      this.state = 'ground';
      this.csiBuf = '';
      this.oscBuf = '';
      return;
    }
    switch (this.state) {
      case 'ground':
        this._ground(cp, ch);
        break;
      case 'escape':
        this._escape(cp, ch);
        break;
      case 'escape_intermediate':
        this._escapeIntermediate(cp, ch);
        break;
      case 'charset':
        if (cp === 0x1b) this.state = 'escape';
        else if (cp < 0x20 || cp === 0x7f) this._executeControl(cp);
        else this.state = 'ground';
        break;
      case 'csi':
        this._csi(cp, ch);
        break;
      case 'osc':
        this._osc(cp);
        break;
      case 'osc_esc':
        this._oscEsc(cp, ch);
        break;
      case 'string':
        if (cp === 0x1b) this.state = 'string_esc';
        else if (cp === 0x9c) this.state = 'ground';
        break;
      case 'string_esc':
        if (cp === 0x5c) this.state = 'ground';
        else if (cp === 0x1b) this.state = 'string_esc';
        else this.state = 'string';
        break;
      default:
        this.state = 'ground';
        break;
    }
  }

  _respond(seq) {
    if (this.onResponse) {
      try {
        this.onResponse(seq);
      } catch {
        /* response sink failure must not break parsing */
      }
    }
  }

  _ground(cp, ch) {
    if (cp === 0x1b) {
      this.state = 'escape';
      return;
    }
    if (cp < 0x20 || cp === 0x7f) {
      this._executeControl(cp);
      return;
    }
    this.screen._putChar(ch, charWidth(cp));
  }

  _executeControl(cp) {
    const s = this.screen;
    switch (cp) {
      case 0x07: // BEL
        break;
      case 0x08: // BS
        s.pendingWrap = false;
        if (s.cursor.x > 0) s.cursor.x -= 1;
        break;
      case 0x09: // TAB (8-column stops)
        s.pendingWrap = false;
        s.cursor.x = Math.min(s.cols - 1, (Math.floor(s.cursor.x / 8) + 1) * 8);
        break;
      case 0x0a: // LF
      case 0x0b: // VT
      case 0x0c: // FF
        s.pendingWrap = false;
        s._index();
        break;
      case 0x0d: // CR
        s.pendingWrap = false;
        s.cursor.x = 0;
        break;
      case 0x0e: // SO
      case 0x0f: // SI
        break;
      default:
        break;
    }
  }

  _escape(cp, ch) {
    const s = this.screen;
    switch (cp) {
      case 0x1b:
        this.state = 'escape';
        return;
      case 0x5b: // '[' CSI
        this.state = 'csi';
        this.csiBuf = '';
        return;
      case 0x5d: // ']' OSC
        this.state = 'osc';
        this.oscBuf = '';
        this.oscOverflow = false;
        return;
      case 0x50: // 'P' DCS
      case 0x58: // 'X' SOS
      case 0x5e: // '^' PM
      case 0x5f: // '_' APC
        this.state = 'string';
        return;
      case 0x28: // '('
      case 0x29: // ')'
      case 0x2a: // '*'
      case 0x2b: // '+'
      case 0x2d: // '-'
      case 0x2e: // '.'
      case 0x2f: // '/'
        this.state = 'charset';
        return;
      case 0x20:
      case 0x21:
      case 0x22:
      case 0x23:
      case 0x24:
      case 0x25:
      case 0x26:
      case 0x27:
      case 0x2c:
        this.state = 'escape_intermediate';
        return;
      case 0x37: // '7' DECSC
        s.saveCursor();
        this.state = 'ground';
        return;
      case 0x38: // '8' DECRC
        s.restoreCursor();
        this.state = 'ground';
        return;
      case 0x63: // 'c' RIS
        s.reset();
        this.state = 'ground';
        return;
      case 0x44: // 'D' IND
        s.pendingWrap = false;
        s._index();
        this.state = 'ground';
        return;
      case 0x45: // 'E' NEL
        s.pendingWrap = false;
        s.cursor.x = 0;
        s._index();
        this.state = 'ground';
        return;
      case 0x4d: // 'M' RI
        s.pendingWrap = false;
        s._reverseIndex();
        this.state = 'ground';
        return;
      case 0x48: // 'H' HTS (tab stops are fixed)
        this.state = 'ground';
        return;
      case 0x3d: // '=' DECKPAM
      case 0x3e: // '>' DECKPNM
      case 0x5c: // '\' ST
        this.state = 'ground';
        return;
      case 0x5a: // 'Z' DECID
        this._respond('\x1b[?1;2c');
        this.state = 'ground';
        return;
      default:
        if (cp < 0x20 || cp === 0x7f) {
          this._executeControl(cp);
          return;
        }
        this.state = 'ground';
        return;
    }
  }

  _escapeIntermediate(cp, ch) {
    if (cp === 0x1b) {
      this.state = 'escape';
      return;
    }
    if (cp < 0x20 || cp === 0x7f) {
      this._executeControl(cp);
      return;
    }
    if (cp >= 0x20 && cp <= 0x2f) return; // more intermediates
    this.state = 'ground';
  }

  _csi(cp, ch) {
    if (cp === 0x1b) {
      this.state = 'escape';
      this.csiBuf = '';
      return;
    }
    if (cp < 0x20 || cp === 0x7f) {
      this._executeControl(cp);
      return;
    }
    if (cp >= 0x40 && cp <= 0x7e) {
      const buf = this.csiBuf;
      this.csiBuf = '';
      this.state = 'ground';
      this._dispatchCsi(buf, ch);
      return;
    }
    if (cp >= 0x20 && cp <= 0x3f) {
      if (this.csiBuf.length < 256) this.csiBuf += ch;
      return;
    }
    // Unexpected printable: abort the CSI and print it.
    this.csiBuf = '';
    this.state = 'ground';
    this._ground(cp, ch);
  }

  _osc(cp) {
    if (cp === 0x07) {
      this._finishOsc();
      this.state = 'ground';
      return;
    }
    if (cp === 0x1b) {
      this.state = 'osc_esc';
      return;
    }
    if (cp === 0x9c) {
      this._finishOsc();
      this.state = 'ground';
      return;
    }
    if (this.oscBuf.length < 4096) this.oscBuf += String.fromCodePoint(cp);
    else this.oscOverflow = true;
  }

  _oscEsc(cp, ch) {
    if (cp === 0x5c) {
      this._finishOsc();
      this.state = 'ground';
      return;
    }
    this._finishOsc();
    this.state = 'escape';
    this._escape(cp, ch);
  }

  _finishOsc() {
    const buf = this.oscBuf;
    const overflow = this.oscOverflow;
    this.oscBuf = '';
    this.oscOverflow = false;
    if (overflow || !buf) return;
    const idx = buf.indexOf(';');
    const ps = idx >= 0 ? buf.slice(0, idx) : buf;
    const pt = idx >= 0 ? buf.slice(idx + 1) : '';
    if ((ps === '0' || ps === '2') && pt) {
      this.screen.title = pt.slice(0, 512);
    }
  }

  // -- CSI dispatch ---------------------------------------------------------

  _dispatchCsi(buf, final) {
    const s = this.screen;
    let rest = buf;
    let prefix = '';
    let guard = 0;
    while (guard < 2 && rest.length && '<=>?'.includes(rest[0])) {
      prefix += rest[0];
      rest = rest.slice(1);
      guard += 1;
    }
    let intermediates = '';
    const match = rest.match(/[ -/]+$/);
    if (match) {
      intermediates = match[0];
      rest = rest.slice(0, rest.length - intermediates.length);
    }
    const P = parseParams(rest);

    const n1 = Math.max(1, param(P, 0, 1));
    const n2 = Math.max(1, param(P, 1, 1));
    const n0 = Math.max(0, param(P, 0, 0));

    switch (final) {
      case 'A': {
        const min = s.cursor.y >= s.scrollTop ? s.scrollTop : 0;
        s.cursor.y = Math.max(min, s.cursor.y - n1);
        s.pendingWrap = false;
        break;
      }
      case 'B': {
        const max = s.cursor.y <= s.scrollBottom ? s.scrollBottom : s.rows - 1;
        s.cursor.y = Math.min(max, s.cursor.y + n1);
        s.pendingWrap = false;
        break;
      }
      case 'C':
        s.cursor.x = Math.min(s.cols - 1, s.cursor.x + n1);
        s.pendingWrap = false;
        break;
      case 'D':
        s.cursor.x = Math.max(0, s.cursor.x - n1);
        s.pendingWrap = false;
        break;
      case 'E': {
        const max = s.cursor.y <= s.scrollBottom ? s.scrollBottom : s.rows - 1;
        s.cursor.y = Math.min(max, s.cursor.y + n1);
        s.cursor.x = 0;
        s.pendingWrap = false;
        break;
      }
      case 'F': {
        const min = s.cursor.y >= s.scrollTop ? s.scrollTop : 0;
        s.cursor.y = Math.max(min, s.cursor.y - n1);
        s.cursor.x = 0;
        s.pendingWrap = false;
        break;
      }
      case 'G':
        s.cursor.x = clampInt(n1 - 1, 0, s.cols - 1);
        s.pendingWrap = false;
        break;
      case 'd':
        s.cursor.y = clampInt(n1 - 1, 0, s.rows - 1);
        s.pendingWrap = false;
        break;
      case 'H':
      case 'f':
        s.cursor.y = clampInt(n1 - 1, 0, s.rows - 1);
        s.cursor.x = clampInt(n2 - 1, 0, s.cols - 1);
        s.pendingWrap = false;
        break;
      case 'J':
        s.eraseInDisplay(n0);
        break;
      case 'K':
        s.eraseInLine(n0);
        break;
      case 'L':
        s.insertLines(n1);
        break;
      case 'M':
        s.deleteLines(n1);
        break;
      case '@':
        s.insertChars(n1);
        break;
      case 'P':
        s.deleteChars(n1);
        break;
      case 'X':
        s._eraseCells(s.cursor.y, s.cursor.x, Math.min(s.cols, s.cursor.x + n1));
        s.pendingWrap = false;
        break;
      case 'S':
        s._scrollUp(n1, s.scrollTop, s.scrollBottom, true);
        s.pendingWrap = false;
        break;
      case 'T':
        s._scrollDown(n1, s.scrollTop, s.scrollBottom);
        s.pendingWrap = false;
        break;
      case 'r':
        if (prefix === '') {
          const top = clampInt(param(P, 0, 1), 1, s.rows);
          const bottom = clampInt(param(P, 1, s.rows), 1, s.rows);
          if (top < bottom) {
            s.scrollTop = top - 1;
            s.scrollBottom = bottom - 1;
            s.cursor.x = 0;
            s.cursor.y = 0;
          }
          s.pendingWrap = false;
        }
        break;
      case 's':
        if (prefix === '') s.saveCursor();
        break;
      case 'u':
        if (prefix === '') s.restoreCursor();
        break;
      case 'm':
        if (prefix === '') this._sgr(P);
        break;
      case 'n':
        this._dsr(P, prefix);
        break;
      case 'h':
        this._setMode(P, prefix, true);
        break;
      case 'l':
        this._setMode(P, prefix, false);
        break;
      case 'c':
        if (prefix !== '>') this._respond('\x1b[?1;2c');
        break;
      case 'I': {
        // CHT: cursor forward tabulation
        for (let i = 0; i < n1; i++) {
          s.cursor.x = Math.min(s.cols - 1, (Math.floor(s.cursor.x / 8) + 1) * 8);
        }
        s.pendingWrap = false;
        break;
      }
      case 'Z': {
        // CBT: cursor backward tabulation
        for (let i = 0; i < n1; i++) {
          s.cursor.x = Math.max(0, (Math.ceil(s.cursor.x / 8) - 1) * 8);
        }
        s.pendingWrap = false;
        break;
      }
      case 'p':
        if (prefix === '' && intermediates === '!') s.softReset();
        break;
      default:
        break;
    }
  }

  _dsr(P, prefix) {
    const s = this.screen;
    const n = param(P, 0, 0);
    if (prefix === '?') {
      if (n === 6) this._respond(`\x1b[?${s.cursor.y + 1};${s.cursor.x + 1}R`);
      else if (n === 5) this._respond('\x1b[0n');
      return;
    }
    if (prefix !== '') return;
    if (n === 5) this._respond('\x1b[0n');
    else if (n === 6) this._respond(`\x1b[${s.cursor.y + 1};${s.cursor.x + 1}R`);
  }

  _setMode(P, prefix, on) {
    const s = this.screen;
    if (prefix === '?') {
      for (const group of P) {
        const mode = group && group[0] !== null && group[0] !== undefined ? group[0] : 0;
        switch (mode) {
          case 1:
            s.applicationCursor = on;
            break;
          case 7:
            s.autowrap = on;
            if (!on) s.pendingWrap = false;
            break;
          case 25:
            s.cursorVisible = on;
            break;
          case 47:
          case 1047:
            if (on) s.enterAltScreen(false);
            else s.leaveAltScreen(false);
            break;
          case 1048:
            if (on) s.saveCursor();
            else s.restoreCursor();
            break;
          case 1049:
            if (on) s.enterAltScreen(true);
            else s.leaveAltScreen(true);
            break;
          default:
            // Mouse tracking, bracketed paste, cursor blink, etc. — ignored.
            break;
        }
      }
      return;
    }
    // ANSI modes (IRM/LNM/…) are not tracked.
  }

  _sgr(P) {
    const attrs = this.screen.attrs;
    if (!P || P.length === 0) {
      resetAttrs(attrs);
      return;
    }
    for (let i = 0; i < P.length; i++) {
      const group = P[i];
      const code = group && group[0] !== null && group[0] !== undefined ? group[0] : 0;
      switch (code) {
        case 0:
          resetAttrs(attrs);
          break;
        case 1:
          attrs.bold = true;
          break;
        case 2:
          attrs.dim = true;
          break;
        case 3:
          break; // italic not modelled
        case 4:
        case 21:
          attrs.underline = true;
          break;
        case 7:
          attrs.reverse = true;
          break;
        case 22:
          attrs.bold = false;
          attrs.dim = false;
          break;
        case 23:
          break;
        case 24:
          attrs.underline = false;
          break;
        case 27:
          attrs.reverse = false;
          break;
        case 30:
        case 31:
        case 32:
        case 33:
        case 34:
        case 35:
        case 36:
        case 37:
          attrs.fg = code - 30;
          break;
        case 39:
          attrs.fg = null;
          break;
        case 40:
        case 41:
        case 42:
        case 43:
        case 44:
        case 45:
        case 46:
        case 47:
          attrs.bg = code - 40;
          break;
        case 49:
          attrs.bg = null;
          break;
        case 90:
        case 91:
        case 92:
        case 93:
        case 94:
        case 95:
        case 96:
        case 97:
          attrs.fg = code - 90 + 8;
          break;
        case 100:
        case 101:
        case 102:
        case 103:
        case 104:
        case 105:
        case 106:
        case 107:
          attrs.bg = code - 100 + 8;
          break;
        case 38:
        case 48: {
          const res = extendedColor(P, i, group);
          if (res) {
            if (code === 38) attrs.fg = res.value;
            else attrs.bg = res.value;
            i = res.next;
          }
          break;
        }
        default:
          break;
      }
    }
  }
}


// ---------------------------------------------------------------------------
// Keyboard mapping (pure; used by the terminal page and tested under Node)
// ---------------------------------------------------------------------------

/** Sentinel: the browser should handle the key itself (printable text arrives via `input`). */
export const KEY_NO_SEQUENCE = null;
/** Sentinel: preventDefault but send nothing to the shell. */
export const KEY_SWALLOW = '';

const IGNORED_NAMED_KEYS = new Set([
  'Shift',
  'Control',
  'Alt',
  'Meta',
  'CapsLock',
  'NumLock',
  'ScrollLock',
  'AltGraph',
  'Dead',
  'Process',
  'Unidentified',
  'ContextMenu',
  'OS',
]);

function ctrlCharFor(key) {
  if (!key || key.length !== 1) return null;
  const lower = key.toLowerCase();
  if (lower >= 'a' && lower <= 'z') return String.fromCharCode(lower.charCodeAt(0) - 96);
  switch (key) {
    case ' ':
    case '@':
    case '2':
      return '\x00';
    case '[':
    case '3':
      return '\x1b';
    case '\\':
    case '4':
      return '\x1c';
    case ']':
    case '5':
      return '\x1d';
    case '^':
    case '6':
      return '\x1e';
    case '_':
    case '7':
    case '/':
      return '\x1f';
    case '?':
    case '8':
      return '\x7f';
    default:
      return '';
  }
}

function modifierParam(shift, alt, ctrl) {
  return 1 + (shift ? 1 : 0) + (alt ? 2 : 0) + (ctrl ? 4 : 0);
}

function cursorKeySeq(letter, appMode, m) {
  if (m > 1) return `\x1b[1;${m}${letter}`;
  return appMode ? `\x1bO${letter}` : `\x1b[${letter}`;
}

function tildeSeq(num, m) {
  return m > 1 ? `\x1b[${num};${m}~` : `\x1b[${num}~`;
}

function fnKeySeq(letter, m) {
  return m > 1 ? `\x1b[1;${m}${letter}` : `\x1bO${letter}`;
}

/**
 * Map a keydown event to bytes for the terminal.
 *
 * Returns:
 *   KEY_NO_SEQUENCE (null) — let the browser handle it (plain printable text
 *                            is delivered through the textarea `input` event;
 *                            paste via Ctrl+V; OS/browser shortcuts)
 *   KEY_SWALLOW ('')       — preventDefault but send nothing (e.g. Ctrl+Shift+letter)
 *   string                 — the sequence to send as `{type:'in', data}`
 *
 * F6 is intentionally left mapped to `ESC [ 17 ~` here; the page intercepts
 * plain F6 before calling this function to release keyboard capture.
 */
export function keyToSequence(ev, appCursor = false) {
  const key = ev && ev.key;
  if (!key) return KEY_NO_SEQUENCE;
  const altGraph = typeof ev.getModifierState === 'function' && ev.getModifierState('AltGraph');
  const ctrl = Boolean(ev.ctrlKey) && !altGraph;
  const alt = Boolean(ev.altKey) && !altGraph;
  const shift = Boolean(ev.shiftKey);
  const meta = Boolean(ev.metaKey);
  if (meta && !ctrl && !alt) return KEY_NO_SEQUENCE; // OS / browser shortcuts
  const m = modifierParam(shift, alt, ctrl);
  const app = Boolean(appCursor);

  switch (key) {
    case 'Enter':
      return alt ? '\x1b\r' : '\r';
    case 'Backspace':
      return ctrl ? '\x08' : alt ? '\x1b\x7f' : '\x7f';
    case 'Tab':
      return shift ? '\x1b[Z' : '\t';
    case 'Escape':
      return '\x1b';
    case 'ArrowUp':
      return cursorKeySeq('A', app, m);
    case 'ArrowDown':
      return cursorKeySeq('B', app, m);
    case 'ArrowRight':
      return cursorKeySeq('C', app, m);
    case 'ArrowLeft':
      return cursorKeySeq('D', app, m);
    case 'Home':
      return cursorKeySeq('H', app, m);
    case 'End':
      return cursorKeySeq('F', app, m);
    case 'Insert':
      return tildeSeq(2, m);
    case 'Delete':
      return tildeSeq(3, m);
    case 'PageUp':
      return tildeSeq(5, m);
    case 'PageDown':
      return tildeSeq(6, m);
    case 'F1':
      return fnKeySeq('P', m);
    case 'F2':
      return fnKeySeq('Q', m);
    case 'F3':
      return fnKeySeq('R', m);
    case 'F4':
      return fnKeySeq('S', m);
    case 'F5':
      return tildeSeq(15, m);
    case 'F6':
      return tildeSeq(17, m);
    case 'F7':
      return tildeSeq(18, m);
    case 'F8':
      return tildeSeq(19, m);
    case 'F9':
      return tildeSeq(20, m);
    case 'F10':
      return tildeSeq(21, m);
    case 'F11':
      return tildeSeq(23, m);
    case 'F12':
      return tildeSeq(24, m);
    default:
      break;
  }
  if (IGNORED_NAMED_KEYS.has(key)) return KEY_NO_SEQUENCE;
  if (key.length !== 1) return KEY_NO_SEQUENCE;

  if (ctrl) {
    const lower = key.toLowerCase();
    // Ctrl+V / Ctrl+Shift+V: let the browser paste into the hidden textarea.
    if (lower === 'v') return KEY_NO_SEQUENCE;
    // Ctrl+Shift+letter: swallow (no ^X) and avoid browser shortcuts (e.g. devtools).
    if (shift && lower >= 'a' && lower <= 'z') return KEY_SWALLOW;
    const seq = ctrlCharFor(key);
    if (seq === null) return KEY_NO_SEQUENCE;
    if (!seq) return alt ? KEY_NO_SEQUENCE : KEY_SWALLOW;
    return alt ? `\x1b${seq}` : seq;
  }
  if (alt) {
    return `\x1b${shift ? key : key.toLowerCase()}`;
  }
  // Plain printable characters are delivered by the textarea `input` event
  // (handles IME, dead keys, AltGr, paste and CDP Input.insertText).
  return KEY_NO_SEQUENCE;
}

// ---------------------------------------------------------------------------
// Colors (renderer helpers)
// ---------------------------------------------------------------------------

function color256(n) {
  const v = clampByte(n);
  if (v < 16) return ANSI_16[v];
  if (v < 232) {
    const i = v - 16;
    const r = CUBE_LEVELS[Math.floor(i / 36) % 6];
    const g = CUBE_LEVELS[Math.floor(i / 6) % 6];
    const b = CUBE_LEVELS[i % 6];
    return rgbHex(r, g, b);
  }
  const gray = 8 + (v - 232) * 10;
  return rgbHex(gray, gray, gray);
}

/** Convert a cell color value (null | 0..255 | css string) to a CSS color. */
export function toCssColor(value) {
  if (value === null || value === undefined) return null;
  if (typeof value === 'number') return color256(value);
  if (typeof value === 'string' && value) return value;
  return null;
}

const DEFAULT_STYLE_KEY = `${TERM_DEFAULT_FG}|${TERM_DEFAULT_BG}|0|0|0|0`;
const BLANK_CELL = blankCell();

/**
 * Resolve the CSS style for a cell. Returns `{ key, cls, style }`; an empty
 * `key` means "default terminal style" and needs no span styling.
 */
export function computeCellStyle(cell, isCursor = false) {
  if (isCursor) {
    return {
      key: 'CURSOR',
      cls: 'term-cursor',
      style: { color: TERM_DEFAULT_BG, background: TERM_DEFAULT_FG },
    };
  }
  const c = cell || BLANK_CELL;
  const bold = Boolean(c.bold);
  const dim = Boolean(c.dim);
  const underline = Boolean(c.underline);
  const reverse = Boolean(c.reverse);
  let fg = c.fg;
  const bg = c.bg;
  // Classic behavior: bold promotes the 8 basic foreground colors to bright.
  if (bold && typeof fg === 'number' && fg >= 0 && fg < 8) fg += 8;
  let fgCss = toCssColor(fg) || TERM_DEFAULT_FG;
  let bgCss = toCssColor(bg) || TERM_DEFAULT_BG;
  if (reverse) {
    const tmp = fgCss;
    fgCss = bgCss;
    bgCss = tmp;
  }
  const key = `${fgCss}|${bgCss}|${bold ? 1 : 0}|${dim ? 1 : 0}|${underline ? 1 : 0}|${reverse ? 1 : 0}`;
  if (key === DEFAULT_STYLE_KEY) return { key: '', cls: '', style: null };
  const style = {};
  if (fgCss !== TERM_DEFAULT_FG) style.color = fgCss;
  if (bgCss !== TERM_DEFAULT_BG) style.background = bgCss;
  if (bold) style.fontWeight = '700';
  if (dim) style.opacity = '0.62';
  if (underline) style.textDecoration = 'underline';
  return { key, cls: '', style };
}


/**
 * Build the styled text runs for one terminal row (pure; used by the renderer
 * and unit-tested under Node).
 *
 * Trailing default cells are omitted; the cursor cell is always emitted. A
 * cursor sitting on the continuation half of a wide glyph (cell.ch === '')
 * gets a single space so the block cursor stays visible.
 *
 * @returns {{ text: string, key: string, cls: string, style: object|null }[]}
 */
export function buildRowRuns(row, cols, cursorCol = -1, showCursor = false) {
  const runs = [];
  const hasCursor = Boolean(showCursor) && cursorCol >= 0;
  if (!row && !hasCursor) return runs;
  let end = 0;
  if (row) {
    for (let x = cols - 1; x >= 0; x--) {
      const c = row[x];
      if (c && !isDefaultCell(c)) {
        end = x + 1;
        break;
      }
    }
  }
  if (hasCursor && cursorCol >= end) end = cursorCol + 1;
  end = Math.min(cols, end);
  let cur = null;
  for (let x = 0; x < end; x++) {
    const c = row ? row[x] : null;
    const isCursor = hasCursor && x === cursorCol;
    const st = computeCellStyle(c, isCursor);
    if (!cur || cur.key !== st.key || cur.cls !== st.cls) {
      cur = { text: '', key: st.key, cls: st.cls, style: st.style };
      runs.push(cur);
    }
    let ch;
    if (c) ch = c.ch === '' ? (isCursor ? ' ' : '') : c.ch;
    else ch = ' ';
    cur.text += ch;
  }
  return runs.filter((run) => run.text !== '');
}

// ---------------------------------------------------------------------------
// TerminalRenderer (DOM grid; browser only)
// ---------------------------------------------------------------------------

export class TerminalRenderer {
  /**
   * @param {HTMLElement} viewport  the `.term-viewport` element (absolutely fills the stage)
   * @param {VTScreen} screen
   * @param {{ onScroll?: (offset: number) => void }} [options]
   */
  constructor(viewport, screen, options = {}) {
    if (!viewport) throw new TypeError('TerminalRenderer requires a viewport element');
    if (!screen) throw new TypeError('TerminalRenderer requires a VTScreen');
    this.viewport = viewport;
    this.screen = screen;
    this.onScroll = options && typeof options.onScroll === 'function' ? options.onScroll : null;
    this.scrollOffset = 0;
    // Absolute (cumulative) stream line number of the top visible row while
    // scrolled back; null when following the bottom. Anchoring keeps the viewed
    // content stable while new output keeps arriving.
    this._anchorAbs = null;
    this._cellW = 8;
    this._cellH = 18;
    this._renderedCellW = 0;
    this._renderedCellH = 0;
    this._prevCols = 0;
    this._rows = [];
    this._rowEls = [];
    this._rowsEl = null;
    this._measureProbe = null;
    this._raf = 0;
    this._cancelRaf = null;
    this._destroyed = false;
    this._build();
  }

  _doc() {
    return this.viewport.ownerDocument || document;
  }

  _build() {
    const doc = this._doc();
    const probe = doc.createElement('span');
    probe.className = 'term-measure';
    probe.setAttribute('aria-hidden', 'true');
    probe.textContent = 'M'.repeat(64);
    const rowsEl = doc.createElement('div');
    rowsEl.className = 'term-rows';
    this._measureProbe = probe;
    this._rowsEl = rowsEl;
    this.viewport.replaceChildren(probe, rowsEl);
    this.measure();
  }

  /** Measure the monospace cell box and publish CSS variables. */
  measure() {
    const probe = this._measureProbe;
    if (!probe || this._destroyed) return { cellW: this._cellW, cellH: this._cellH };
    let rect = null;
    try {
      rect = probe.getBoundingClientRect();
    } catch {
      rect = null;
    }
    let cs = null;
    try {
      cs = getComputedStyle(probe);
    } catch {
      cs = null;
    }
    let cellH = cs ? parseFloat(cs.lineHeight) : NaN;
    if (!Number.isFinite(cellH) || cellH <= 0) cellH = rect && rect.height > 0 ? rect.height : 18;
    let cellW = rect && rect.width > 0 ? rect.width / 64 : NaN;
    if (!Number.isFinite(cellW) || cellW < 2) {
      const fs = cs ? parseFloat(cs.fontSize) : NaN;
      cellW = Number.isFinite(fs) && fs > 0 ? fs * 0.6 : 8;
    }
    if (!Number.isFinite(cellH) || cellH < 6) cellH = 18;
    this._cellW = cellW;
    this._cellH = cellH;
    try {
      // Only publish the cell width; the row height comes from the stylesheet
      // (`--term-row-h`) and must not be overwritten with a pre-CSS fallback.
      this.viewport.style.setProperty('--term-cell-w', `${cellW}px`);
    } catch {
      /* ignore */
    }
    return { cellW, cellH };
  }

  /** Compute grid cols/rows that fit the viewport (client area minus padding). */
  computeSize(fallbackCols = 80, fallbackRows = 24) {
    const { cellW, cellH } = this.measure();
    let availW = 0;
    let availH = 0;
    try {
      const cs = getComputedStyle(this.viewport);
      const pl = parseFloat(cs.paddingLeft) || 0;
      const pr = parseFloat(cs.paddingRight) || 0;
      const pt = parseFloat(cs.paddingTop) || 0;
      const pb = parseFloat(cs.paddingBottom) || 0;
      availW = this.viewport.clientWidth - pl - pr;
      availH = this.viewport.clientHeight - pt - pb;
    } catch {
      availW = 0;
      availH = 0;
    }
    if (!(availW > cellW * 2) || !(availH > cellH * 2)) {
      return { cols: fallbackCols, rows: fallbackRows };
    }
    return {
      cols: clampInt(Math.floor(availW / cellW), 2, 500),
      rows: clampInt(Math.floor(availH / cellH), 2, 500),
    };
  }

  /** Schedule a render on the next animation frame (throttled). */
  render() {
    if (this._destroyed || this._raf) return;
    if (typeof requestAnimationFrame === 'function') {
      this._cancelRaf = typeof cancelAnimationFrame === 'function' ? cancelAnimationFrame : null;
      this._raf = requestAnimationFrame(() => {
        this._raf = 0;
        if (!this._destroyed) this.renderNow();
      });
    } else {
      this._cancelRaf = clearTimeout;
      this._raf = setTimeout(() => {
        this._raf = 0;
        if (!this._destroyed) this.renderNow();
      }, 16);
    }
  }

  clearCache() {
    this._rows = [];
    this._rowEls = [];
    this._prevCols = 0;
    if (this._rowsEl) this._rowsEl.replaceChildren();
  }

  setScreen(screen) {
    if (!screen) return;
    this.screen = screen;
    this.scrollOffset = 0;
    this._anchorAbs = null;
    this.clearCache();
    this.render();
  }

  _rowSignature(row, cols, cursorCol, showCursor) {
    let sig = '';
    if (row) {
      for (let x = 0; x < cols; x++) {
        const c = row[x];
        if (!c) {
          sig += ' ';
          continue;
        }
        sig += c.ch;
        const flags = (c.bold ? 1 : 0) | (c.dim ? 2 : 0) | (c.underline ? 4 : 0) | (c.reverse ? 8 : 0);
        if (c.fg !== null || c.bg !== null || flags) {
          sig += `\x1f${c.fg === null ? '' : c.fg},${c.bg === null ? '' : c.bg},${flags}`;
        }
      }
    }
    if (showCursor && cursorCol >= 0) sig += `\x1e${cursorCol}`;
    return sig;
  }

  _renderRow(el, row, cols, cursorCol, showCursor) {
    const doc = this._doc();
    const frag = doc.createDocumentFragment();
    const runs = buildRowRuns(row, cols, cursorCol, showCursor);
    for (const run of runs) {
      const span = doc.createElement('span');
      if (run.cls) span.className = run.cls;
      if (run.style) {
        if (run.style.color) span.style.color = run.style.color;
        if (run.style.background) span.style.backgroundColor = run.style.background;
        if (run.style.fontWeight) span.style.fontWeight = run.style.fontWeight;
        if (run.style.textDecoration) span.style.textDecoration = run.style.textDecoration;
        if (run.style.opacity) span.style.opacity = run.style.opacity;
      }
      span.textContent = run.text;
      frag.appendChild(span);
    }
    el.replaceChildren(frag);
  }

  /** Render the visible rows immediately (normally called via render()). */
  renderNow() {
    if (this._destroyed || !this._rowsEl) return;
    const s = this.screen;
    const rows = s.rows;
    const cols = s.cols;
    const sb = s.scrollback;
    const metricsChanged = this._renderedCellH !== this._cellH || this._renderedCellW !== this._cellW;
    const total = sb.length + s.lines.length;
    const sbDropped = s.scrollbackDropped || 0;
    let nextOffset = this.scrollOffset;
    let nextAnchor = this._anchorAbs;

    if (s.alternate) {
      // Alternate screen has no scrollback: always live.
      nextOffset = 0;
      nextAnchor = null;
    } else if (nextOffset > 0 || nextAnchor !== null) {
      if (nextAnchor === null) {
        // Adopt the current offset as an anchor on the absolute stream line.
        const combinedTop = Math.max(0, Math.min(sb.length, total - rows - nextOffset));
        nextAnchor = sbDropped + combinedTop;
      }
      // Recompute the offset from the anchor so the viewed content stays put
      // when lines are appended to / evicted from the scrollback.
      const combinedTop = nextAnchor - sbDropped;
      const wanted = total - rows - combinedTop;
      nextOffset = Math.max(0, Math.min(sb.length, wanted));
      if (nextOffset <= 0) {
        nextOffset = 0;
        nextAnchor = null;
      }
    }
    if (nextOffset < 0) {
      nextOffset = 0;
      nextAnchor = null;
    }
    if (nextOffset !== this.scrollOffset) {
      this.scrollOffset = nextOffset;
      if (this.onScroll) {
        try {
          this.onScroll(nextOffset);
        } catch {
          /* ignore */
        }
      }
    }
    this._anchorAbs = nextAnchor;

    const startIdx = total - rows - this.scrollOffset;
    const doc = this._doc();

    if (this._rowEls.length !== rows) {
      this._rows = [];
      this._rowEls = [];
      const frag = doc.createDocumentFragment();
      for (let r = 0; r < rows; r++) {
        const el = doc.createElement('div');
        el.className = 'term-row';
        el.style.height = `${this._cellH}px`;
        el.style.lineHeight = `${this._cellH}px`;
        el.style.width = `${cols * this._cellW}px`;
        frag.appendChild(el);
        this._rowEls.push(el);
        this._rows.push({ sig: null });
      }
      this._rowsEl.replaceChildren(frag);
      this._prevCols = cols;
    } else if (this._prevCols !== cols || metricsChanged) {
      for (let r = 0; r < this._rowEls.length; r++) {
        const el = this._rowEls[r];
        if (this._prevCols !== cols) el.style.width = `${cols * this._cellW}px`;
        if (metricsChanged) {
          el.style.height = `${this._cellH}px`;
          el.style.lineHeight = `${this._cellH}px`;
        }
        this._rows[r].sig = null;
      }
      this._prevCols = cols;
    }
    this._renderedCellH = this._cellH;
    this._renderedCellW = this._cellW;

    const showCursor = Boolean(s.cursorVisible);
    const liveCursorRow = this.scrollOffset === 0 ? s.cursor.y : -1;
    const liveCursorCol = this.scrollOffset === 0 ? s.cursor.x : -1;

    for (let r = 0; r < rows; r++) {
      const idx = startIdx + r;
      let row = null;
      if (idx >= 0 && idx < total) row = idx < sb.length ? sb[idx] : s.lines[idx - sb.length];
      const cursorCol = r === liveCursorRow ? liveCursorCol : -1;
      const sig = this._rowSignature(row, cols, cursorCol, showCursor && cursorCol >= 0);
      if (sig === this._rows[r].sig) continue;
      this._rows[r].sig = sig;
      this._renderRow(this._rowEls[r], row, cols, cursorCol, showCursor);
    }
  }

  /** Scroll the scrollback view by `delta` lines (+ = older lines). */
  scrollLines(delta) {
    if (this._destroyed) return;
    const s = this.screen;
    const max = s.alternate ? 0 : s.scrollback.length;
    const cur = this.scrollOffset;
    const next = Math.max(0, Math.min(max, cur + Math.trunc(delta)));
    if (next === cur) return;
    if (next === 0) {
      this._anchorAbs = null;
    } else {
      const total = s.scrollback.length + s.lines.length;
      const dropped = s.scrollbackDropped || 0;
      const combinedTop = Math.max(0, Math.min(s.scrollback.length, total - s.rows - next));
      this._anchorAbs = dropped + combinedTop;
    }
    this.scrollOffset = next;
    if (this.onScroll) {
      try {
        this.onScroll(next);
      } catch {
        /* ignore */
      }
    }
    this.render();
  }

  /** Explicit jump back to the live bottom (also resumes auto-follow). */
  scrollToBottom() {
    if (this._destroyed) return;
    const changed = this.scrollOffset !== 0 || this._anchorAbs !== null;
    this.scrollOffset = 0;
    this._anchorAbs = null;
    if (changed && this.onScroll) {
      try {
        this.onScroll(0);
      } catch {
        /* ignore */
      }
    }
    this.render();
  }

  /** Drop scrollback view state without rendering (used when the screen is reset). */
  resetScroll() {
    this.scrollOffset = 0;
    this._anchorAbs = null;
  }

  /**
   * New terminal output arrived. Auto-follow only when already at the bottom
   * (scrollOffset === 0); when scrolled back, the anchored view is preserved
   * and renderNow() recomputes the offset from the absolute line anchor.
   */
  onOutput() {
    if (this._destroyed) return;
    this.render();
  }

  destroy() {
    if (this._destroyed) return;
    this._destroyed = true;
    if (this._raf) {
      try {
        if (this._cancelRaf) this._cancelRaf(this._raf);
      } catch {
        /* ignore */
      }
      this._raf = 0;
    }
    if (this._rowsEl) {
      try {
        this._rowsEl.replaceChildren();
      } catch {
        /* ignore */
      }
    }
    if (this._measureProbe && this._measureProbe.parentNode) {
      try {
        this._measureProbe.remove();
      } catch {
        /* ignore */
      }
    }
    this._rowsEl = null;
    this._measureProbe = null;
    this._rowEls = [];
    this._rows = [];
  }
}

export default { VTScreen, VTParser, TerminalRenderer, keyToSequence, buildRowRuns };
