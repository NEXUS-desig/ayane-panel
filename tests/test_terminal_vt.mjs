// Unit tests for the built-in VT emulator (static/js/terminal.js).
// Run: node --test tests/test_terminal_vt.mjs
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  VTScreen,
  VTParser,
  charWidth,
  computeCellStyle,
  buildRowRuns,
  keyToSequence,
  toCssColor,
  SCROLLBACK_LIMIT,
  TERM_DEFAULT_BG,
  TERM_DEFAULT_FG,
} from '../static/js/terminal.js';

function make(cols = 20, rows = 6, opts = {}) {
  const screen = new VTScreen(cols, rows, opts);
  const responses = [];
  const parser = new VTParser(screen, { onResponse: (seq) => responses.push(seq) });
  return { screen, parser, responses };
}

function cellAt(screen, x, y) {
  return screen.lines[y][x];
}

function snapshotJson(screen) {
  return JSON.stringify(screen.snapshot());
}

// ---------------------------------------------------------------------------
// Basic output, wrap and control characters
// ---------------------------------------------------------------------------

test('printable output, cursor advance and deferred wrap', () => {
  const { screen, parser } = make(10, 3);
  parser.write('hello');
  assert.equal(screen.lineText(0), 'hello');
  assert.deepEqual({ ...screen.cursor }, { x: 5, y: 0 });
  assert.equal(screen.pendingWrap, false);

  parser.write('world'); // fills the row exactly
  assert.equal(screen.lineText(0), 'helloworld');
  assert.equal(screen.cursor.x, 9);
  assert.equal(screen.pendingWrap, true);

  parser.write('!'); // pending wrap wraps before printing
  assert.equal(screen.lineText(0), 'helloworld');
  assert.equal(screen.lineText(1), '!');
  assert.deepEqual({ ...screen.cursor }, { x: 1, y: 1 });
  assert.equal(screen.pendingWrap, false);
});

test('CR, LF, BS and TAB semantics', () => {
  {
    const { screen, parser } = make(10, 3);
    parser.write('abc\rX');
    assert.equal(screen.lineText(0), 'Xbc');
    assert.deepEqual({ ...screen.cursor }, { x: 1, y: 0 });
  }
  {
    const { screen, parser } = make(10, 3);
    parser.write('ab\ncd'); // LF moves down but keeps the column
    assert.equal(screen.lineText(0), 'ab');
    assert.equal(screen.lineText(1), '  cd');
    assert.deepEqual({ ...screen.cursor }, { x: 4, y: 1 });
  }
  {
    const { screen, parser } = make(10, 3);
    parser.write('abc\b\bX');
    assert.equal(screen.lineText(0), 'aXc');
    assert.deepEqual({ ...screen.cursor }, { x: 2, y: 0 });
  }
  {
    const { screen, parser } = make(20, 2);
    parser.write('a\tb');
    assert.equal(screen.lineText(0), 'a       b');
    assert.deepEqual({ ...screen.cursor }, { x: 9, y: 0 });
    parser.write('\t\t\t'); // tab clamps at last column
    assert.equal(screen.cursor.x, 19);
  }
  {
    const { screen, parser } = make(10, 3);
    parser.write('\x07\x00\x0e\x0f'); // BEL / NUL / SO / SI are ignored
    assert.equal(screen.getText(), '');
    assert.deepEqual({ ...screen.cursor }, { x: 0, y: 0 });
  }
});

test('LF at the bottom scrolls and pushes lines into scrollback', () => {
  const { screen, parser } = make(10, 3);
  parser.write('1\r\n2\r\n3');
  assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['1', '2', '3']);
  parser.write('\n');
  assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['2', '3', '']);
  assert.equal(screen.scrollback.length, 1);
  assert.equal(screen.rowText(0), '2');
  assert.equal(screen.scrollback[0].map((c) => c.ch).join('').trim(), '1');
  assert.deepEqual({ ...screen.cursor }, { x: 1, y: 2 });
});

test('ESC D (IND), ESC E (NEL), ESC M (reverse index)', () => {
  {
    const { screen, parser } = make(8, 3);
    parser.write('ab\x1bDcd');
    assert.equal(screen.lineText(0), 'ab');
    assert.equal(screen.lineText(1), '  cd');
  }
  {
    const { screen, parser } = make(8, 3);
    parser.write('ab\x1bEcd');
    assert.equal(screen.lineText(0), 'ab');
    assert.equal(screen.lineText(1), 'cd');
  }
  {
    const { screen, parser } = make(8, 3);
    parser.write('a\r\nb\r\nc');
    parser.write('\x1b[1;1H\x1bM'); // reverse index at top scrolls down
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['', 'a', 'b']);
    assert.deepEqual({ ...screen.cursor }, { x: 0, y: 0 });
    assert.equal(screen.scrollback.length, 0);
  }
});

// ---------------------------------------------------------------------------
// SGR
// ---------------------------------------------------------------------------

test('SGR 16-color foreground/background and reset', () => {
  const { screen, parser } = make(20, 2);
  parser.write('\x1b[31mR\x1b[1;32mG\x1b[0mN');
  assert.equal(cellAt(screen, 0, 0).fg, 1);
  assert.equal(cellAt(screen, 1, 0).fg, 2);
  assert.equal(cellAt(screen, 1, 0).bold, true);
  assert.equal(cellAt(screen, 2, 0).fg, null);
  assert.equal(cellAt(screen, 2, 0).bold, false);

  parser.write('\x1b[91;104mB');
  assert.equal(cellAt(screen, 3, 0).fg, 9);
  assert.equal(cellAt(screen, 3, 0).bg, 12);

  parser.write('\x1b[44m\x1b[33mY');
  assert.equal(cellAt(screen, 4, 0).fg, 3);
  assert.equal(cellAt(screen, 4, 0).bg, 4);

  parser.write('\x1b[39m\x1b[49mD');
  assert.equal(cellAt(screen, 5, 0).fg, null);
  assert.equal(cellAt(screen, 5, 0).bg, null);

  parser.write('\x1b[0;35;46mM\x1b[mZ');
  assert.equal(cellAt(screen, 6, 0).fg, 5);
  assert.equal(cellAt(screen, 6, 0).bg, 6);
  assert.equal(cellAt(screen, 7, 0).fg, null);
  assert.equal(cellAt(screen, 7, 0).bg, null);
});

test('SGR 256-color and truecolor (semicolon and colon forms)', () => {
  const { screen, parser } = make(20, 2);
  parser.write('\x1b[38;5;196mA\x1b[48;5;21mB');
  assert.equal(cellAt(screen, 0, 0).fg, 196);
  assert.equal(cellAt(screen, 1, 0).fg, 196);
  assert.equal(cellAt(screen, 1, 0).bg, 21);

  parser.write('\x1b[38;2;1;2;3mC\x1b[48;2;255;0;16mD');
  assert.equal(cellAt(screen, 2, 0).fg, '#010203');
  assert.equal(cellAt(screen, 2, 0).bg, 21);
  assert.equal(cellAt(screen, 3, 0).fg, '#010203');
  assert.equal(cellAt(screen, 3, 0).bg, '#ff0010');

  parser.write('\x1b[38:5:33mE\x1b[38:2::10:20:30mF\x1b[48:2:9:8:7mG');
  assert.equal(cellAt(screen, 4, 0).fg, 33);
  assert.equal(cellAt(screen, 5, 0).fg, '#0a141e');
  assert.equal(cellAt(screen, 6, 0).fg, '#0a141e');
  assert.equal(cellAt(screen, 6, 0).bg, '#090807');
});

test('SGR bold/dim/underline/reverse flags and their off-codes', () => {
  const { screen, parser } = make(20, 2);
  parser.write('\x1b[1;2;4;7mX');
  let c = cellAt(screen, 0, 0);
  assert.equal(c.bold, true);
  assert.equal(c.dim, true);
  assert.equal(c.underline, true);
  assert.equal(c.reverse, true);

  parser.write('\x1b[22;24;27mY');
  c = cellAt(screen, 1, 0);
  assert.equal(c.bold, false);
  assert.equal(c.dim, false);
  assert.equal(c.underline, false);
  assert.equal(c.reverse, false);
});

test('SGR unknown parameters are ignored and do not corrupt state', () => {
  const { screen, parser } = make(10, 2);
  parser.write('\x1b[31;3;25;38;5;200;999;1mX');
  const c = cellAt(screen, 0, 0);
  assert.equal(c.fg, 200);
  assert.equal(c.bold, true);
  assert.equal(c.ch, 'X');
});

// ---------------------------------------------------------------------------
// Cursor movement
// ---------------------------------------------------------------------------

test('CSI cursor movement and positioning (A B C D E F G H f d)', () => {
  const { screen, parser } = make(10, 6);
  parser.write('\x1b[3;4H');
  assert.deepEqual({ ...screen.cursor }, { x: 3, y: 2 });
  parser.write('\x1b[A');
  assert.deepEqual({ ...screen.cursor }, { x: 3, y: 1 });
  parser.write('\x1b[2B');
  assert.deepEqual({ ...screen.cursor }, { x: 3, y: 3 });
  parser.write('\x1b[4C');
  assert.deepEqual({ ...screen.cursor }, { x: 7, y: 3 });
  parser.write('\x1b[3D');
  assert.deepEqual({ ...screen.cursor }, { x: 4, y: 3 });
  parser.write('\x1b[G');
  assert.deepEqual({ ...screen.cursor }, { x: 0, y: 3 });
  parser.write('\x1b[5G');
  assert.deepEqual({ ...screen.cursor }, { x: 4, y: 3 });
  parser.write('\x1b[2E');
  assert.deepEqual({ ...screen.cursor }, { x: 0, y: 5 });
  parser.write('\x1b[1F');
  assert.deepEqual({ ...screen.cursor }, { x: 0, y: 4 });
  parser.write('\x1b[3d');
  assert.deepEqual({ ...screen.cursor }, { x: 0, y: 2 });
  parser.write('\x1b[99;99f');
  assert.deepEqual({ ...screen.cursor }, { x: 9, y: 5 });
  parser.write('\x1b[0;0H');
  assert.deepEqual({ ...screen.cursor }, { x: 0, y: 0 });
  parser.write('\x1b[4;6H\x1b[0A'); // 0 counts as 1
  assert.deepEqual({ ...screen.cursor }, { x: 5, y: 2 });
  parser.write('\x1b[99C\x1b[99D\x1b[99A');
  assert.deepEqual({ ...screen.cursor }, { x: 0, y: 0 });
});

test('cursor movement stays inside the scroll region', () => {
  const { screen, parser } = make(10, 6);
  parser.write('\x1b[2;4r'); // scroll region rows 1..3
  parser.write('\x1b[2;1H'); // y=1 (inside, top of region)
  parser.write('\x1b[5A'); // clamped to scrollTop
  assert.equal(screen.cursor.y, 1);
  parser.write('\x1b[5B'); // clamped to scrollBottom
  assert.equal(screen.cursor.y, 3);
  parser.write('\x1b[1;1H'); // above region
  parser.write('\x1b[5B'); // 0 <= scrollBottom → clamp to scrollBottom
  assert.equal(screen.cursor.y, 3);
  parser.write('\x1b[6;1H'); // below region
  parser.write('\x1b[5A'); // y >= scrollTop → clamp to scrollTop
  assert.equal(screen.cursor.y, 1);
});

test('CSI s / u and ESC 7 / 8 save and restore cursor + attributes', () => {
  const { screen, parser } = make(10, 4);
  parser.write('abc');
  parser.write('\x1b[31m\x1b7');
  parser.write('\x1b[3;5H\x1b[0mxyz');
  assert.deepEqual({ ...screen.cursor }, { x: 7, y: 2 });
  assert.equal(screen.attrs.fg, null);
  parser.write('\x1b8');
  assert.deepEqual({ ...screen.cursor }, { x: 3, y: 0 });
  assert.equal(screen.attrs.fg, 1);

  parser.write('\x1b[0m\x1b[2;2H\x1b[s\x1b[4;4Hdef\x1b[u');
  assert.deepEqual({ ...screen.cursor }, { x: 1, y: 1 });
});

// ---------------------------------------------------------------------------
// Erase / insert / delete
// ---------------------------------------------------------------------------

function fill4x4() {
  const ctx = make(10, 4);
  ctx.parser.write('AAAA\r\nBBBB\r\nCCCC\r\nDDDD');
  return ctx;
}

test('EL (K): erase to end, to cursor, whole line', () => {
  {
    const { screen, parser } = fill4x4();
    parser.write('\x1b[2;2H\x1b[0K');
    assert.equal(screen.lineText(1), 'B');
    assert.equal(screen.lineText(0), 'AAAA');
    assert.equal(screen.lineText(2), 'CCCC');
  }
  {
    const { screen, parser } = fill4x4();
    parser.write('\x1b[2;3H\x1b[1K');
    assert.equal(screen.lineText(1), '   B');
  }
  {
    const { screen, parser } = fill4x4();
    parser.write('\x1b[2;3H\x1b[2K');
    assert.equal(screen.lineText(1), '');
    assert.equal(screen.lineText(0), 'AAAA');
    assert.equal(screen.lineText(2), 'CCCC');
  }
  {
    const { screen, parser } = fill4x4();
    parser.write('\x1b[2;3H\x1b[K'); // default mode 0
    assert.equal(screen.lineText(1), 'BB');
  }
});

test('ED (J): erase below, above, all, and scrollback', () => {
  {
    const { screen, parser } = fill4x4();
    parser.write('\x1b[2;3H\x1b[0J');
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['AAAA', 'BB', '', '']);
    assert.deepEqual({ ...screen.cursor }, { x: 2, y: 1 });
  }
  {
    const { screen, parser } = fill4x4();
    parser.write('\x1b[2;3H\x1b[1J');
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['', '   B', 'CCCC', 'DDDD']);
  }
  {
    const { screen, parser } = fill4x4();
    parser.write('\x1b[3;2H\x1b[2J');
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['', '', '', '']);
    assert.deepEqual({ ...screen.cursor }, { x: 1, y: 2 });
  }
  {
    // ED 2 clears the visible screen but keeps scrollback.
    const { screen, parser } = make(10, 2);
    parser.write('1\r\n2\r\n3\r\n4'); // rows ['3','4'], scrollback ['1','2']
    assert.equal(screen.scrollback.length, 2);
    parser.write('\x1b[2J');
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['', '']);
    assert.equal(screen.scrollback.length, 2);
    assert.equal(screen.scrollback[0].map((c) => c.ch).join('').trim(), '1');
  }
  {
    // ED 3 (xterm semantics) erases saved lines only; the screen is untouched.
    const { screen, parser } = make(10, 2);
    parser.write('1\r\n2\r\n3\r\n4'); // rows ['3','4'], scrollback ['1','2']
    assert.equal(screen.scrollback.length, 2);
    parser.write('\x1b[2;2H\x1b[3J');
    assert.equal(screen.scrollback.length, 0);
    assert.equal(screen.scrollbackDropped, 0);
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['3', '4']);
    assert.deepEqual({ ...screen.cursor }, { x: 1, y: 1 });
  }
});

test('IL (L) and DL (M) shift lines inside the scroll region', () => {
  {
    const { screen, parser } = make(10, 5);
    parser.write('1\r\n2\r\n3\r\n4\r\n5');
    parser.write('\x1b[1;1H\x1b[2L');
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['', '', '1', '2', '3']);
  }
  {
    const { screen, parser } = make(10, 5);
    parser.write('1\r\n2\r\n3\r\n4\r\n5');
    parser.write('\x1b[2;1H\x1b[2M');
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['1', '4', '5', '', '']);
  }
  {
    const { screen, parser } = make(10, 5);
    parser.write('1\r\n2\r\n3\r\n4\r\n5');
    parser.write('\x1b[2;4r'); // region rows 1..3 = 2,3,4
    parser.write('\x1b[2;1H\x1b[L'); // insert at top of region
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['1', '', '2', '3', '5']);
    parser.write('\x1b[3;1H\x1b[2M'); // delete 2 lines at y=2 inside region
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['1', '', '', '', '5']);
  }
  {
    // Outside the region IL/DL do nothing.
    const { screen, parser } = make(10, 5);
    parser.write('1\r\n2\r\n3\r\n4\r\n5');
    parser.write('\x1b[2;4r\x1b[1;1H\x1b[L\x1b[5;1H\x1b[M');
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['1', '2', '3', '4', '5']);
  }
});

test('ICH (@) and DCH (P) insert and delete characters', () => {
  {
    const { screen, parser } = make(8, 2);
    parser.write('ABCDEFGH\x1b[1;3H\x1b[1@');
    assert.equal(screen.lineText(0), 'AB CDEFG');
    assert.deepEqual({ ...screen.cursor }, { x: 2, y: 0 });
    parser.write('\x1b[1P');
    assert.equal(screen.lineText(0), 'ABCDEFG');
  }
  {
    const { screen, parser } = make(8, 2);
    parser.write('ABCDEFGH\x1b[1;3H\x1b[5@');
    assert.equal(screen.lineText(0), 'AB     C');
    parser.write('\x1b[3P');
    assert.equal(screen.lineText(0), 'AB  C');
  }
  {
    const { screen, parser } = make(8, 2);
    parser.write('ABCDEFGH\x1b[1;6H\x1b[9@'); // clamp to remaining columns
    assert.equal(screen.lineText(0), 'ABCDE');
    assert.deepEqual(screen.lines[0].map((c) => c.ch).join(''), 'ABCDE   ');
    parser.write('\x1b[1;1H\x1b[9P');
    assert.equal(screen.lineText(0), '');
  }
});

test('ECH (X) erases n characters from the cursor', () => {
  const { screen, parser } = make(10, 2);
  parser.write('ABCDEFGH\x1b[1;3H\x1b[3X');
  assert.equal(screen.lineText(0), 'AB   FGH');
});

// ---------------------------------------------------------------------------
// Scroll regions and scrolling sequences
// ---------------------------------------------------------------------------

test('scroll region (DECSTBM) + LF at region bottom + SU/SD', () => {
  const { screen, parser } = make(10, 5);
  parser.write('L1\r\nL2\r\nL3\r\nL4\r\nL5');
  parser.write('\x1b[2;4r'); // rows 1..3
  assert.equal(screen.scrollTop, 1);
  assert.equal(screen.scrollBottom, 3);
  assert.deepEqual({ ...screen.cursor }, { x: 0, y: 0 }); // DECSTBM homes the cursor

  parser.write('\x1b[4;1H\nX');
  assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['L1', 'L3', 'L4', 'X', 'L5']);
  assert.equal(screen.scrollback.length, 0); // partial region never fills scrollback
  assert.deepEqual({ ...screen.cursor }, { x: 1, y: 3 });

  parser.write('\x1b[1S'); // scroll up inside region
  assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['L1', 'L4', 'X', '', 'L5']);
  assert.equal(screen.scrollback.length, 0);

  parser.write('\x1b[1T'); // scroll down inside region
  assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['L1', '', 'L4', 'X', 'L5']);
});

test('full-screen SU pushes lines to scrollback; SD does not', () => {
  const { screen, parser } = make(10, 3);
  parser.write('a\r\nb\r\nc\x1b[2S');
  assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['c', '', '']);
  assert.equal(screen.scrollback.length, 2);
  parser.write('\x1b[1T');
  assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['', 'c', '']);
  assert.equal(screen.scrollback.length, 2);
});

test('CSI S and T clear a pending wrap', () => {
  {
    const { screen, parser } = make(5, 2);
    parser.write('abcde'); // row full, wrap pending
    assert.equal(screen.pendingWrap, true);
    parser.write('\x1b[1S');
    assert.equal(screen.pendingWrap, false);
    assert.equal(screen.lineText(0), '');
    assert.equal(screen.lineText(1), '');
    assert.equal(screen.scrollback.length, 1);
    assert.equal(screen.scrollback[0].map((c) => c.ch).join('').trim(), 'abcde');
  }
  {
    const { screen, parser } = make(5, 2);
    parser.write('abcde');
    assert.equal(screen.pendingWrap, true);
    parser.write('\x1b[1T');
    assert.equal(screen.pendingWrap, false);
    assert.equal(screen.lineText(0), '');
    assert.equal(screen.lineText(1), 'abcde');
  }
});

test('invalid DECSTBM parameters are ignored; region resets on RIS', () => {
  const { screen, parser } = make(10, 5);
  parser.write('\x1b[3;3r'); // top == bottom → ignored
  assert.equal(screen.scrollTop, 0);
  assert.equal(screen.scrollBottom, 4);
  parser.write('\x1b[4;2r'); // reversed → ignored
  assert.equal(screen.scrollTop, 0);
  parser.write('\x1b[2;4r\x1b[r'); // reset to full screen
  assert.equal(screen.scrollTop, 0);
  assert.equal(screen.scrollBottom, 4);
  parser.write('\x1b[2;4r\x1bc');
  assert.equal(screen.scrollTop, 0);
  assert.equal(screen.scrollBottom, 4);
});

// ---------------------------------------------------------------------------
// Alternate screen, cursor visibility, modes
// ---------------------------------------------------------------------------

test('alternate screen 1049 saves/restores the main buffer and cursor', () => {
  const { screen, parser } = make(10, 3);
  parser.write('main\x1b[31m\r\ntwo');
  assert.deepEqual({ ...screen.cursor }, { x: 3, y: 1 });
  assert.equal(screen.attrs.fg, 1);

  parser.write('\x1b[?1049h');
  assert.equal(screen.alternate, true);
  assert.deepEqual({ ...screen.cursor }, { x: 0, y: 0 });
  assert.equal(screen.getText(), '');

  // Scrolling and output on the alternate screen never touch scrollback.
  parser.write('alt\r\n1\r\n2\r\n3\r\n4');
  assert.equal(screen.scrollback.length, 0);
  assert.equal(screen.lineText(2), '4');

  parser.write('\x1b[?1049l');
  assert.equal(screen.alternate, false);
  assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['main', 'two', '']);
  assert.deepEqual({ ...screen.cursor }, { x: 3, y: 1 });
  assert.equal(screen.attrs.fg, 1);
  assert.equal(screen.scrollback.length, 0);

  // Main-screen scrollback survives an alternate-screen excursion.
  parser.write('\x1b[10;1H\nq'); // scroll one main line into history
  const before = screen.scrollback.length;
  assert.equal(before, 1);
  parser.write('\x1b[?1049hALT\x1b[?1049l');
  assert.equal(screen.scrollback.length, 1);
  assert.equal(screen.lineText(0), 'two');
  assert.equal(screen.lineText(2), 'q');
});

test('alternate screen enter/leave are idempotent; ?1048 saves/restores cursor', () => {
  const { screen, parser } = make(10, 3);
  parser.write('ab\x1b[?1049h\x1b[?1049h\x1b[?1049l\x1b[?1049l');
  assert.equal(screen.alternate, false);
  assert.equal(screen.lineText(0), 'ab');
  assert.deepEqual({ ...screen.cursor }, { x: 2, y: 0 });

  parser.write('\x1b[2;2H\x1b[?1048h\x1b[3;4H\x1b[?1048l');
  assert.deepEqual({ ...screen.cursor }, { x: 1, y: 1 });
});

test('cursor visibility (?25h / ?25l) and application cursor mode (?1h / ?1l)', () => {
  const { screen, parser } = make(10, 2);
  assert.equal(screen.cursorVisible, true);
  parser.write('\x1b[?25l');
  assert.equal(screen.cursorVisible, false);
  parser.write('\x1b[?25h');
  assert.equal(screen.cursorVisible, true);

  assert.equal(screen.applicationCursor, false);
  parser.write('\x1b[?1h');
  assert.equal(screen.applicationCursor, true);
  parser.write('\x1b[?1l');
  assert.equal(screen.applicationCursor, false);

  // Unknown private modes are ignored without side effects.
  parser.write('\x1b[?1000h\x1b[?2004h\x1b[?12l');
  assert.equal(screen.cursorVisible, true);
  assert.equal(screen.alternate, false);
});

test('autowrap off (?7l) overwrites the last column instead of wrapping', () => {
  const { screen, parser } = make(5, 2);
  parser.write('\x1b[?7l');
  assert.equal(screen.autowrap, false);
  parser.write('abcdef');
  assert.equal(screen.lineText(0), 'abcdf');
  assert.equal(screen.lineText(1), '');
  assert.deepEqual({ ...screen.cursor }, { x: 4, y: 0 });
  assert.equal(screen.pendingWrap, false);
  parser.write('\x1b[?7h\r\nx');
  assert.equal(screen.autowrap, true);
  assert.equal(screen.lineText(1), 'x');
});

// ---------------------------------------------------------------------------
// Wide (CJK) characters and combining marks
// ---------------------------------------------------------------------------

test('wide CJK characters occupy two cells and wrap at the right edge', () => {
  assert.equal(charWidth('中'.codePointAt(0)), 2);
  assert.equal(charWidth('a'.codePointAt(0)), 1);
  assert.equal(charWidth('😀'.codePointAt(0)), 2);
  assert.equal(charWidth(0x0301), 0);

  const { screen, parser } = make(6, 3);
  parser.write('中a');
  assert.equal(cellAt(screen, 0, 0).ch, '中');
  assert.equal(cellAt(screen, 0, 0).wide, 1);
  assert.equal(cellAt(screen, 1, 0).ch, '');
  assert.equal(cellAt(screen, 1, 0).wide, 2);
  assert.equal(cellAt(screen, 2, 0).ch, 'a');
  assert.deepEqual({ ...screen.cursor }, { x: 3, y: 0 });
  assert.equal(screen.lineText(0), '中a');
  assert.equal(screen.getText(), '中a');

  // Filling the row with wide glyphs sets pending wrap at the last column.
  {
    const ctx = make(4, 2);
    ctx.parser.write('中中');
    assert.equal(ctx.screen.lineText(0), '中中');
    assert.equal(ctx.screen.pendingWrap, true);
    ctx.parser.write('x');
    assert.equal(ctx.screen.lineText(1), 'x');
    assert.deepEqual({ ...ctx.screen.cursor }, { x: 1, y: 1 });
  }

  // A wide glyph that cannot fit at the last column blanks it and wraps.
  {
    const ctx = make(5, 2);
    ctx.parser.write('\x1b[1;5H中');
    assert.equal(ctx.screen.lineText(0), '');
    assert.equal(ctx.screen.lineText(1), '中');
    assert.deepEqual({ ...ctx.screen.cursor }, { x: 2, y: 1 });
  }

  // Overwriting the lead of a wide glyph also clears its continuation cell.
  {
    const ctx = make(6, 2);
    ctx.parser.write('中a\x1b[1;1Hx');
    assert.equal(ctx.screen.lineText(0), 'x a');
    assert.equal(cellAt(ctx.screen, 1, 0).ch, ' ');
    assert.equal(cellAt(ctx.screen, 1, 0).wide, 0);
  }
});

test('combining marks attach to the preceding cell without advancing', () => {
  const { screen, parser } = make(6, 2);
  parser.write('e\u0301x');
  assert.equal(cellAt(screen, 0, 0).ch, 'e\u0301');
  assert.equal(cellAt(screen, 1, 0).ch, 'x');
  assert.deepEqual({ ...screen.cursor }, { x: 2, y: 0 });
});

test('enlarging a wide glyph clobbers a stale continuation cell', () => {
  const { screen, parser } = make(6, 2);
  // Cells before: a b 中 '' c d. Writing 中 at column 1 occupies 1-2 and
  // blanks the orphaned continuation at column 3; later columns do not shift.
  parser.write('ab中cd\x1b[1;2H中');
  assert.equal(screen.lineText(0), 'a中 cd');
  assert.equal(cellAt(screen, 1, 0).wide, 1);
  assert.equal(cellAt(screen, 2, 0).wide, 2);
  assert.equal(cellAt(screen, 3, 0).ch, ' ');
  assert.equal(cellAt(screen, 3, 0).wide, 0);
  assert.equal(cellAt(screen, 4, 0).ch, 'c');
});

// ---------------------------------------------------------------------------
// DSR / responses
// ---------------------------------------------------------------------------

test('DSR (n): cursor position, device status and private ?6n', () => {
  const { screen, parser, responses } = make(20, 8);
  parser.write('abc');
  parser.write('\x1b[6n');
  assert.deepEqual(responses.splice(0), ['\x1b[1;4R']);
  parser.write('\x1b[3;5H\x1b[6n');
  assert.deepEqual(responses.splice(0), ['\x1b[3;5R']);
  parser.write('\x1b[5n');
  assert.deepEqual(responses.splice(0), ['\x1b[0n']);
  parser.write('\x1b[?6n');
  assert.deepEqual(responses.splice(0), ['\x1b[?3;5R']);
  parser.write('\x1b[?5n');
  assert.deepEqual(responses.splice(0), ['\x1b[0n']);
  parser.write('\x1b[1n\x1b[9n'); // unknown DSR → no response
  assert.deepEqual(responses.splice(0), []);
  parser.write('\x1bZ'); // DECID
  assert.deepEqual(responses.splice(0), ['\x1b[?1;2c']);
  assert.deepEqual({ ...screen.cursor }, { x: 4, y: 2 });
});

// ---------------------------------------------------------------------------
// OSC / charset / reset
// ---------------------------------------------------------------------------

test('OSC titles are captured (BEL and ST terminated); other OSC ignored', () => {
  const { screen, parser } = make(20, 2);
  parser.write('\x1b]0;My Terminal\x07');
  assert.equal(screen.title, 'My Terminal');
  parser.write('\x1b]2;Two\x1b\\');
  assert.equal(screen.title, 'Two');
  parser.write('\x1b]1;icon-name\x07');
  assert.equal(screen.title, 'Two');
  parser.write('\x1b]8;;https://example.com\x1b\\');
  assert.equal(screen.title, 'Two');
  // Unterminated OSC is buffered across chunks.
  parser.write('\x1b]0;Spl');
  parser.write('it\x07X');
  assert.equal(screen.title, 'Split');
  assert.equal(screen.lineText(0), 'X');
});

test('charset designations and intermediate escapes are ignored', () => {
  const { screen, parser } = make(10, 2);
  parser.write('\x1b(0abc\x1b)Bdef\x1b*Bghi\x1b+0\x1b#8j');
  assert.equal(screen.lineText(0), 'abcdefghij');
});

test('DCS / APC / PM / SOS strings are swallowed until ST', () => {
  const { screen, parser } = make(10, 2);
  parser.write('A\x1bPq#0;2;0;0;0\x1b\\B\x1b_apc\x1b\\C\x1b^pm\x1b\\D\x1bXsos\x1b\\E');
  assert.equal(screen.lineText(0), 'ABCDE');
});

test('ESC c (RIS) resets attributes, modes and content', () => {
  const { screen, parser } = make(10, 3);
  parser.write('\x1b[31;1m\x1b[?25l\x1b[?1h\x1b[2;3r\x1b[?1049hALT');
  assert.equal(screen.alternate, true);
  parser.write('\x1bc');
  const snap = screen.snapshot();
  assert.equal(snap.alternate, false);
  assert.equal(snap.cursorVisible, true);
  assert.equal(snap.applicationCursor, false);
  assert.equal(snap.autowrap, true);
  assert.deepEqual(snap.cursor, { x: 0, y: 0 });
  assert.deepEqual(snap.attrs, {
    fg: null,
    bg: null,
    bold: false,
    dim: false,
    underline: false,
    reverse: false,
  });
  assert.equal(snap.scrollTop, 0);
  assert.equal(snap.scrollBottom, 2);
  assert.equal(snap.scrollback.length, 0);
  assert.ok(snap.lines.every((row) => row.every((c) => c.ch === ' ' && c.fg === null)));
});

test('soft reset (CSI ! p) clears modes but keeps screen content', () => {
  const { screen, parser } = make(10, 3);
  parser.write('keep\x1b[31;7m\x1b[?25l\x1b[2;3r');
  parser.write('\x1b[!p');
  assert.equal(screen.lineText(0), 'keep');
  assert.equal(screen.attrs.fg, null);
  assert.equal(screen.attrs.reverse, false);
  assert.equal(screen.cursorVisible, true);
  assert.equal(screen.scrollTop, 0);
  assert.equal(screen.scrollBottom, 2);
});

test('CAN / SUB abort an in-progress escape sequence', () => {
  const { screen, parser } = make(10, 2);
  parser.write('\x1b[31\x18X');
  assert.equal(screen.lineText(0), 'X');
  assert.equal(cellAt(screen, 0, 0).fg, null);
  parser.write('\x1b[32\x1aY');
  assert.equal(cellAt(screen, 1, 0).fg, null);
  assert.equal(screen.lineText(0), 'XY');
  // CAN inside an OSC terminates it without changing the title.
  parser.write('\x1b]0;nope\x18Z');
  assert.equal(screen.title, '');
  assert.equal(screen.lineText(0), 'XYZ');
});

// ---------------------------------------------------------------------------
// Scrollback
// ---------------------------------------------------------------------------

test('scrollback is capped at SCROLLBACK_LIMIT (1000) lines', () => {
  assert.equal(SCROLLBACK_LIMIT, 1000);
  const { screen, parser } = make(8, 2);
  for (let i = 0; i < 1505; i++) parser.write(`${i}\r\n`);
  assert.equal(screen.scrollback.length, 1000);
  const first = screen.scrollback[0].map((c) => c.ch).join('').trim();
  const last = screen.scrollback[screen.scrollback.length - 1].map((c) => c.ch).join('').trim();
  assert.equal(first, '504');
  assert.equal(last, '1503');
  assert.equal(screen.lineText(0), '1504');
  assert.equal(screen.lineText(1), '');
  // 1504 lines were pushed; 504 were evicted from the front.
  assert.equal(screen.scrollbackDropped, 504);
  screen.clear();
  assert.equal(screen.scrollbackDropped, 0);
});

test('custom scrollbackLimit of 0 disables history; getText includes history on demand', () => {
  {
    const { screen, parser } = make(6, 2, { scrollbackLimit: 0 });
    parser.write('a\r\nb\r\nc');
    assert.equal(screen.scrollback.length, 0);
  }
  {
    const { screen, parser } = make(6, 2);
    parser.write('one\r\ntwo\r\nthree');
    assert.equal(screen.scrollback.length, 1);
    assert.equal(screen.getText(), 'two\nthree');
    assert.equal(screen.getText({ includeScrollback: true }), 'one\ntwo\nthree');
    assert.equal(screen.getText({ includeScrollback: true, trimEnd: false }), 'one\ntwo\nthree');
  }
});

// ---------------------------------------------------------------------------
// Resize
// ---------------------------------------------------------------------------

test('resize grows columns/rows and keeps content + cursor', () => {
  const { screen } = make(5, 3);
  const parser = new VTParser(screen);
  parser.write('abc\r\ndef');
  assert.equal(screen.resize(8, 5), true);
  assert.equal(screen.cols, 8);
  assert.equal(screen.rows, 5);
  assert.equal(screen.lines.length, 5);
  assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['abc', 'def', '', '', '']);
  assert.ok(screen.lines.every((row) => row.length === 8));
  assert.deepEqual({ ...screen.cursor }, { x: 3, y: 1 });
  assert.equal(screen.scrollTop, 0);
  assert.equal(screen.scrollBottom, 4);
  assert.equal(screen.resize(8, 5), false);
});

test('resize shrinking columns truncates rows and keeps the deferred wrap', () => {
  const { screen, parser } = make(8, 2);
  parser.write('abcdefgh'); // fills the row: cursor at col 7 with wrap pending
  assert.equal(screen.pendingWrap, true);
  screen.resize(4, 2);
  assert.equal(screen.cols, 4);
  assert.equal(screen.lineText(0), 'abcd');
  assert.equal(screen.cursor.x, 3);
  assert.equal(screen.pendingWrap, true); // shrink keeps the pending wrap
  assert.equal(screen.lines[0].length, 4);
  parser.write('X'); // the deferred wrap now takes effect on the next character
  assert.equal(screen.lineText(0), 'abcd');
  assert.equal(screen.lineText(1), 'X');
  assert.deepEqual({ ...screen.cursor }, { x: 1, y: 1 });
  assert.equal(screen.pendingWrap, false);

  // A wide glyph cut by column truncation is blanked entirely.
  const ctx = make(6, 2);
  ctx.parser.write('abc中');
  ctx.screen.resize(4, 2);
  assert.equal(ctx.screen.lineText(0), 'abc');
  assert.equal(ctx.screen.lines[0][3].ch, ' ');
  assert.equal(ctx.screen.lines[0][3].wide, 0);
});

test('resize growing columns turns a pending wrap into a real cursor column', () => {
  const { screen, parser } = make(4, 2);
  parser.write('abcd'); // row full: cursor at col 3, wrap pending
  assert.equal(screen.pendingWrap, true);
  assert.equal(screen.cursor.x, 3);
  screen.resize(8, 2);
  assert.equal(screen.cols, 8);
  assert.equal(screen.pendingWrap, false);
  assert.equal(screen.cursor.x, 4); // newly exposed column after the old right edge
  parser.write('X'); // no wrap: prints in the same row at column 4
  assert.equal(screen.lineText(0), 'abcdX');
  assert.equal(screen.lineText(1), '');
  assert.deepEqual({ ...screen.cursor }, { x: 5, y: 0 });
  assert.equal(screen.pendingWrap, false);
  assert.equal(screen.scrollback.length, 0);
});

test('resize shrinking rows keeps the cursor visible, pushing top lines to scrollback', () => {
  {
    const { screen, parser } = make(5, 4);
    parser.write('a\r\nb\r\nc\r\nd'); // cursor at row 3
    screen.resize(5, 2);
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['c', 'd']);
    assert.equal(screen.cursor.y, 1);
    assert.equal(screen.scrollback.length, 2);
    assert.equal(screen.scrollback[0].map((c) => c.ch).join('').trim(), 'a');
    assert.equal(screen.scrollback[1].map((c) => c.ch).join('').trim(), 'b');
  }
  {
    const { screen, parser } = make(5, 4);
    parser.write('a\r\nb'); // cursor at row 1, still visible after shrink
    screen.resize(5, 2);
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['a', 'b']);
    assert.equal(screen.cursor.y, 1);
    assert.equal(screen.scrollback.length, 0);
  }
  {
    // Cursor in the middle of removed rows: drop only enough top lines to
    // keep it visible, then discard rows below the cursor.
    const { screen, parser } = make(5, 5);
    parser.write('r0\r\nr1\r\nr2\r\nr3\r\nr4');
    parser.write('\x1b[4;1H'); // cursor on row 3 (0-based)
    screen.resize(5, 3);
    assert.equal(screen.lines.length, 3);
    assert.deepEqual(screen.lines.map((_, y) => screen.lineText(y)), ['r1', 'r2', 'r3']);
    assert.equal(screen.cursor.y, 2);
    assert.equal(screen.scrollback.length, 1);
    assert.equal(screen.scrollback[0].map((c) => c.ch).join('').trim(), 'r0');
  }
});

test('resize while on the alternate screen also resizes the saved main buffer', () => {
  const { screen, parser } = make(6, 3);
  parser.write('main\x1b[?1049hALT');
  assert.equal(screen.alternate, true);
  screen.resize(10, 4);
  assert.equal(screen.cols, 10);
  assert.equal(screen.rows, 4);
  assert.equal(screen.alternate, true);
  assert.equal(screen.lineText(0), 'ALT');
  assert.equal(screen.lines[0].length, 10);
  parser.write('\x1b[?1049l');
  assert.equal(screen.alternate, false);
  assert.equal(screen.lineText(0), 'main');
  assert.equal(screen.lines.length, 4);
  assert.ok(screen.lines.every((row) => row.length === 10));
  assert.deepEqual({ ...screen.cursor }, { x: 4, y: 0 });
  assert.equal(screen.scrollBottom, 3);
});

test('resize clamps dimensions to 2..500', () => {
  const { screen } = make(10, 5);
  screen.resize(1, 1);
  assert.equal(screen.cols, 2);
  assert.equal(screen.rows, 2);
  assert.equal(screen.lines.length, 2);
  assert.equal(screen.lines[0].length, 2);
  screen.resize(1000, 1000);
  assert.equal(screen.cols, 500);
  assert.equal(screen.rows, 500);
  assert.equal(screen.lines.length, 500);
  assert.equal(screen.lines[0].length, 500);
  screen.resize('bogus', null);
  assert.equal(screen.cols, 500); // invalid cols keeps current value
  assert.equal(screen.rows, 500);
});

// ---------------------------------------------------------------------------
// Streaming / chunk-split equivalence
// ---------------------------------------------------------------------------

test('escape sequences and UTF-8 split across chunks behave identically', () => {
  const complex = [
    '\x1b]0;Ayane 终端 😀\x07',
    'plain 中文 e\u0301 ok\r\n',
    '\x1b[1;31mRED \x1b[38;5;208mORANGE\x1b[48;2;1;2;3mBG\x1b[m\r\n',
    '\x1b[1;33m标题\x1b[0m\tTabbed\b!\r\n',
    '\x1b[2;4r\x1b[3;2Hline\nscroll\nmore\x1b[r',
    '\x1b[?25l',
    '\x1b[6n',
    '\x1b[?1049h\x1b[2J\x1b[H\x1b[7mALT\x1b[0m\x1b[2;3H\x1b[6n\x1b[?1049l',
    '\x1b[?25h',
    '\x1b(0\x1b)0\x1b#8',
    '\x1b[?1hA\x1b[?1l',
    '\x1b[38:5:44mC\x1b[38;2;9;8;7mT\x1b[0m',
    'end 😀',
  ].join('');

  function run(chunks) {
    const screen = new VTScreen(24, 8);
    const responses = [];
    const parser = new VTParser(screen, { onResponse: (seq) => responses.push(seq) });
    for (const chunk of chunks) parser.write(chunk);
    return { snapshot: screen.snapshot(), responses };
  }

  const whole = run([complex]);
  assert.ok(whole.responses.length >= 2, 'DSR responses expected');
  assert.equal(whole.snapshot.title, 'Ayane 终端 😀');

  // Whole string at once vs one code unit at a time (also splits surrogate pairs).
  const perCodeUnit = [];
  for (let i = 0; i < complex.length; i++) perCodeUnit.push(complex[i]);
  assert.deepEqual(run(perCodeUnit), whole);

  // Fixed-size string chunks.
  for (const size of [1, 2, 3, 5, 7, 13]) {
    const chunks = [];
    for (let i = 0; i < complex.length; i += size) chunks.push(complex.slice(i, i + size));
    assert.deepEqual(run(chunks), whole, `string chunks of ${size}`);
  }

  // Byte-by-byte through a streaming TextDecoder (splits multi-byte UTF-8).
  const bytes = new TextEncoder().encode(complex);
  const decoder = new TextDecoder('utf-8', { stream: true });
  const chunks = [];
  for (const b of bytes) {
    const piece = decoder.decode(new Uint8Array([b]), { stream: true });
    if (piece) chunks.push(piece);
  }
  assert.deepEqual(run(chunks), whole);
});

test('incomplete CSI / OSC / ESC are buffered until the next chunk completes them', () => {
  const { screen, parser } = make(10, 3);
  parser.write('\x1b[3');
  assert.equal(screen.getText(), '');
  parser.write('1mR');
  assert.equal(screen.lineText(0), 'R');
  assert.equal(cellAt(screen, 0, 0).fg, 1);

  parser.write('\x1b[2;5');
  parser.write('HX');
  assert.equal(screen.lineText(1), '    X');

  parser.write('\x1b]');
  parser.write('0;Half');
  assert.equal(screen.title, '');
  parser.write('\x1b');
  parser.write('\\Y');
  assert.equal(screen.title, 'Half');
  assert.equal(screen.lineText(1), '    XY');

  parser.write('A\x1b');
  parser.write('[?25');
  parser.write('l');
  assert.equal(screen.lineText(1), '    XYA');
  assert.equal(screen.cursorVisible, false);
});

test('trailing high surrogate alone does not print and completes on the next write', () => {
  const { screen, parser } = make(8, 2);
  const emoji = '😀';
  parser.write(`a${emoji[0]}`);
  assert.equal(screen.lineText(0), 'a');
  parser.write(`${emoji[1]}b`);
  assert.equal(screen.lineText(0), 'a😀b');
  assert.equal(cellAt(screen, 1, 0).ch, '😀');
  assert.equal(cellAt(screen, 2, 0).wide, 2);
  assert.equal(cellAt(screen, 3, 0).ch, 'b');
});

// ---------------------------------------------------------------------------
// Row runs (renderer text-run builder, pure)
// ---------------------------------------------------------------------------

test('buildRowRuns: cursor on the continuation half of a wide glyph stays visible', () => {
  const { screen, parser } = make(6, 2);
  parser.write('中a');
  // Row: [中 (wide 1), '' (wide 2), a, ...]. Put the cursor on the continuation cell.
  parser.write('\x1b[1;2H');
  assert.equal(screen.cursor.x, 1);
  assert.equal(screen.lines[0][1].wide, 2);
  assert.equal(screen.lines[0][1].ch, '');

  const runs = buildRowRuns(screen.lines[0], screen.cols, screen.cursor.x, true);
  const cursorRuns = runs.filter((r) => r.cls === 'term-cursor');
  assert.equal(cursorRuns.length, 1);
  assert.equal(cursorRuns[0].text, ' '); // non-zero width block cursor
  assert.equal(cursorRuns[0].style.color, TERM_DEFAULT_BG);
  assert.equal(cursorRuns[0].style.background, TERM_DEFAULT_FG);
  // The wide glyph, a cursor space on the continuation cell, then the 'a'.
  assert.equal(runs.map((r) => r.text).join(''), '中 a');
  assert.equal(runs[0].text, '中');
  assert.equal(runs[0].cls, '');
  assert.equal(runs[2].text, 'a');

  // Without the cursor the continuation cell contributes nothing.
  const plain = buildRowRuns(screen.lines[0], screen.cols, -1, false);
  assert.equal(plain.map((r) => r.text).join(''), '中a');
  assert.ok(plain.every((r) => r.cls !== 'term-cursor'));
});

test('buildRowRuns: styled runs, trailing blanks and cursor beyond the text', () => {
  const { screen, parser } = make(8, 2);
  parser.write('\x1b[31mRR\x1b[0m ok');
  const runs = buildRowRuns(screen.lines[0], screen.cols, -1, false);
  assert.equal(runs.map((r) => r.text).join(''), 'RR ok');
  assert.equal(runs[0].text, 'RR');
  assert.equal(runs[0].style.color, toCssColor(1));
  assert.equal(runs[1].text, ' ok');
  assert.equal(runs[1].style, null);

  // Cursor on a blank cell far to the right extends the row to the cursor.
  parser.write('\x1b[1;7H');
  const withCursor = buildRowRuns(screen.lines[0], screen.cols, screen.cursor.x, true);
  const cur = withCursor.filter((r) => r.cls === 'term-cursor');
  assert.equal(cur.length, 1);
  assert.equal(cur[0].text, ' ');
  assert.equal(withCursor.map((r) => r.text).join(''), 'RR ok  ');

  // Completely empty row with no cursor produces no runs.
  assert.deepEqual(buildRowRuns(screen.lines[1], screen.cols, -1, false), []);
});

// ---------------------------------------------------------------------------
// Keyboard mapping (keyToSequence)
// ---------------------------------------------------------------------------

function keyEv(over = {}) {
  return {
    key: 'a',
    ctrlKey: false,
    altKey: false,
    shiftKey: false,
    metaKey: false,
    getModifierState: () => false,
    ...over,
  };
}

test('keyToSequence: printable keys defer to the browser; named keys map to bytes', () => {
  assert.equal(keyToSequence(keyEv({ key: 'a' })), null);
  assert.equal(keyToSequence(keyEv({ key: ' ' })), null);
  assert.equal(keyToSequence(keyEv({ key: '中' })), null);
  assert.equal(keyToSequence(keyEv({ key: 'Shift' })), null);
  assert.equal(keyToSequence(keyEv({ key: 'F6' })), '\x1b[17~'); // the page intercepts plain F6 first
  assert.equal(keyToSequence(keyEv({ key: 'Enter' })), '\r');
  assert.equal(keyToSequence(keyEv({ key: 'Enter', altKey: true })), '\x1b\r');
  assert.equal(keyToSequence(keyEv({ key: 'Backspace' })), '\x7f');
  assert.equal(keyToSequence(keyEv({ key: 'Backspace', ctrlKey: true })), '\x08');
  assert.equal(keyToSequence(keyEv({ key: 'Tab' })), '\t');
  assert.equal(keyToSequence(keyEv({ key: 'Tab', shiftKey: true })), '\x1b[Z');
  assert.equal(keyToSequence(keyEv({ key: 'Escape' })), '\x1b');
  assert.equal(keyToSequence(keyEv({ key: 'ArrowUp' })), '\x1b[A');
  assert.equal(keyToSequence(keyEv({ key: 'ArrowDown' })), '\x1b[B');
  assert.equal(keyToSequence(keyEv({ key: 'ArrowRight' })), '\x1b[C');
  assert.equal(keyToSequence(keyEv({ key: 'ArrowLeft' })), '\x1b[D');
  assert.equal(keyToSequence(keyEv({ key: 'Home' })), '\x1b[H');
  assert.equal(keyToSequence(keyEv({ key: 'End' })), '\x1b[F');
  assert.equal(keyToSequence(keyEv({ key: 'Insert' })), '\x1b[2~');
  assert.equal(keyToSequence(keyEv({ key: 'Delete' })), '\x1b[3~');
  assert.equal(keyToSequence(keyEv({ key: 'PageUp' })), '\x1b[5~');
  assert.equal(keyToSequence(keyEv({ key: 'PageDown' })), '\x1b[6~');
  assert.equal(keyToSequence(keyEv({ key: 'F1' })), '\x1bOP');
  assert.equal(keyToSequence(keyEv({ key: 'F2' })), '\x1bOQ');
  assert.equal(keyToSequence(keyEv({ key: 'F3' })), '\x1bOR');
  assert.equal(keyToSequence(keyEv({ key: 'F4' })), '\x1bOS');
  assert.equal(keyToSequence(keyEv({ key: 'F5' })), '\x1b[15~');
  assert.equal(keyToSequence(keyEv({ key: 'F7' })), '\x1b[18~');
  assert.equal(keyToSequence(keyEv({ key: 'F8' })), '\x1b[19~');
  assert.equal(keyToSequence(keyEv({ key: 'F9' })), '\x1b[20~');
  assert.equal(keyToSequence(keyEv({ key: 'F10' })), '\x1b[21~');
  assert.equal(keyToSequence(keyEv({ key: 'F11' })), '\x1b[23~');
  assert.equal(keyToSequence(keyEv({ key: 'F12' })), '\x1b[24~');
});

test('keyToSequence: application cursor mode and modifier parameters', () => {
  assert.equal(keyToSequence(keyEv({ key: 'ArrowUp' }), true), '\x1bOA');
  assert.equal(keyToSequence(keyEv({ key: 'End' }), true), '\x1bOF');
  assert.equal(keyToSequence(keyEv({ key: 'ArrowUp', ctrlKey: true }), true), '\x1b[1;5A');
  assert.equal(keyToSequence(keyEv({ key: 'ArrowRight', shiftKey: true })), '\x1b[1;2C');
  assert.equal(keyToSequence(keyEv({ key: 'ArrowLeft', altKey: true })), '\x1b[1;3D');
  assert.equal(keyToSequence(keyEv({ key: 'Delete', ctrlKey: true })), '\x1b[3;5~');
  assert.equal(keyToSequence(keyEv({ key: 'PageUp', shiftKey: true })), '\x1b[5;2~');
  assert.equal(keyToSequence(keyEv({ key: 'F5', ctrlKey: true })), '\x1b[15;5~');
  assert.equal(keyToSequence(keyEv({ key: 'F2', shiftKey: true })), '\x1b[1;2Q');
});

test('keyToSequence: Ctrl/Alt combos, paste passthrough and browser shortcuts', () => {
  assert.equal(keyToSequence(keyEv({ key: 'a', ctrlKey: true })), '\x01');
  assert.equal(keyToSequence(keyEv({ key: 'Z', ctrlKey: true, shiftKey: true })), ''); // Ctrl+Shift+letter swallowed
  assert.equal(keyToSequence(keyEv({ key: 'c', ctrlKey: true })), '\x03');
  assert.equal(keyToSequence(keyEv({ key: 'c', ctrlKey: true, shiftKey: true })), ''); // page handles copy selection
  assert.equal(keyToSequence(keyEv({ key: 'r', ctrlKey: true })), '\x12');
  assert.equal(keyToSequence(keyEv({ key: ' ', ctrlKey: true })), '\x00');
  assert.equal(keyToSequence(keyEv({ key: '2', ctrlKey: true })), '\x00');
  assert.equal(keyToSequence(keyEv({ key: '[', ctrlKey: true })), '\x1b');
  assert.equal(keyToSequence(keyEv({ key: '\\', ctrlKey: true })), '\x1c');
  assert.equal(keyToSequence(keyEv({ key: ']', ctrlKey: true })), '\x1d');
  assert.equal(keyToSequence(keyEv({ key: '^', ctrlKey: true })), '\x1e');
  assert.equal(keyToSequence(keyEv({ key: '_', ctrlKey: true })), '\x1f');
  assert.equal(keyToSequence(keyEv({ key: '?', ctrlKey: true })), '\x7f');
  // Ctrl+V / Ctrl+Shift+V paste through the browser.
  assert.equal(keyToSequence(keyEv({ key: 'v', ctrlKey: true })), null);
  assert.equal(keyToSequence(keyEv({ key: 'V', ctrlKey: true, shiftKey: true })), null);
  // Alt (not AltGr) sends ESC + key.
  assert.equal(keyToSequence(keyEv({ key: 'b', altKey: true })), '\x1bb');
  assert.equal(keyToSequence(keyEv({ key: 'B', altKey: true, shiftKey: true })), '\x1bB');
  assert.equal(keyToSequence(keyEv({ key: 'a', ctrlKey: true, altKey: true })), '\x1b\x01');
  // AltGr characters are printable text, not ESC-prefixed.
  const altGr = keyEv({ key: '@', ctrlKey: true, altKey: true, getModifierState: (m) => m === 'AltGraph' });
  assert.equal(keyToSequence(altGr), null);
  // Meta (OS) shortcuts are left to the browser.
  assert.equal(keyToSequence(keyEv({ key: 'c', metaKey: true })), null);
  assert.equal(keyToSequence(keyEv({ key: 'Tab', metaKey: true })), null);
});

// ---------------------------------------------------------------------------
// Renderer color helpers
// ---------------------------------------------------------------------------

test('color helpers: 16/256 palette, truecolor, default, cursor', () => {
  assert.equal(toCssColor(null), null);
  assert.equal(toCssColor(undefined), null);
  assert.equal(toCssColor(0), '#000000');
  assert.equal(toCssColor(1), '#cd3131');
  assert.equal(toCssColor(7), '#e5e5e5');
  assert.equal(toCssColor(8), '#666666');
  assert.equal(toCssColor(15), '#ffffff');
  assert.equal(toCssColor(16), '#000000');
  assert.equal(toCssColor(196), '#ff0000');
  assert.equal(toCssColor(21), '#0000ff');
  assert.equal(toCssColor(231), '#ffffff');
  assert.equal(toCssColor(232), '#080808');
  assert.equal(toCssColor(255), '#eeeeee');
  assert.equal(toCssColor('#123456'), '#123456');
  assert.equal(toCssColor(999), '#eeeeee'); // clamped to 255

  const def = computeCellStyle(null, false);
  assert.equal(def.key, '');
  assert.equal(def.style, null);

  const cursor = computeCellStyle(null, true);
  assert.equal(cursor.cls, 'term-cursor');
  assert.equal(cursor.style.color, TERM_DEFAULT_BG);
  assert.equal(cursor.style.background, TERM_DEFAULT_FG);

  const boldRed = computeCellStyle({ ch: 'X', fg: 1, bg: null, bold: true, dim: false, underline: false, reverse: false });
  assert.equal(boldRed.style.color, '#f14c4c'); // bold promotes basic red → bright red
  assert.equal(boldRed.style.fontWeight, '700');

  const boldIndexed = computeCellStyle({ ch: 'X', fg: 88, bg: null, bold: true, dim: false, underline: false, reverse: false });
  assert.notEqual(boldIndexed.style.fontWeight, undefined);
  assert.equal(boldIndexed.style.color, toCssColor(88)); // 256-color unchanged by bold

  const reversed = computeCellStyle({ ch: 'X', fg: 1, bg: 4, bold: false, dim: false, underline: false, reverse: true });
  assert.equal(reversed.style.color, '#2472c8'); // bg becomes text color
  assert.equal(reversed.style.background, '#cd3131'); // fg becomes background

  const reverseDefault = computeCellStyle({ ch: 'X', fg: null, bg: null, bold: false, dim: false, underline: false, reverse: true });
  assert.equal(reverseDefault.style.color, TERM_DEFAULT_BG);
  assert.equal(reverseDefault.style.background, TERM_DEFAULT_FG);

  const styled = computeCellStyle({ ch: 'X', fg: null, bg: null, bold: false, dim: true, underline: true, reverse: false });
  assert.equal(styled.style.opacity, '0.62');
  assert.equal(styled.style.textDecoration, 'underline');
});

test('VTScreen and VTParser work without a DOM (importable under Node)', () => {
  // The DOM-free classes must remain usable under Node.
  const screen = new VTScreen(80, 24);
  const parser = new VTParser(screen);
  parser.write('ok');
  assert.equal(screen.lineText(0), 'ok');
  assert.equal(typeof VTParser, 'function');
  assert.equal(typeof screen.snapshot, 'function');
});
