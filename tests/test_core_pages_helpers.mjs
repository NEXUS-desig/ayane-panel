// Unit checks for the pure helpers exported by static/js/pages/core.js.
// Run: node tests/test_core_pages_helpers.mjs
import {
  clampPercent,
  levelFor,
  buildQuery,
  normalizeLoad,
  maxOfSeries,
  processStatusInfo,
  serviceStatusKind,
  serviceStatusKey,
  serviceStartTypeKey,
  serviceActionsFor,
  serviceActionMeta,
  serviceConfirmKey,
} from '../static/js/pages/core.js';

const failures = [];
const eq = (label, actual, expected) => {
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a !== e) failures.push(`${label}: expected ${e}, got ${a}`);
};

// ---- percentage helpers ----------------------------------------------------
eq('clampPercent(42)', clampPercent(42), 42);
eq('clampPercent(-5)', clampPercent(-5), 0);
eq('clampPercent(120)', clampPercent(120), 100);
eq('clampPercent(NaN)', clampPercent(NaN), 0);
eq('clampPercent("x")', clampPercent('x'), 0);

eq('levelFor(10)', levelFor(10), 'ok');
eq('levelFor(74.9)', levelFor(74.9), 'ok');
eq('levelFor(75)', levelFor(75), 'warn');
eq('levelFor(89.9)', levelFor(89.9), 'warn');
eq('levelFor(90)', levelFor(90), 'err');
eq('levelFor(101)', levelFor(101), 'err');
eq('levelFor(NaN)', levelFor(NaN), 'ok');
eq('levelFor(70, 70, 90)', levelFor(70, 70, 90), 'warn');

// ---- query building --------------------------------------------------------
eq('buildQuery empty', buildQuery({}), '');
eq('buildQuery drops empties', buildQuery({ query: '  ', sort: '', limit: null, level: undefined }), '');
eq('buildQuery encodes', buildQuery({ query: 'chrome.exe', sort: 'cpu', limit: 200 }), '?query=chrome.exe&sort=cpu&limit=200');
eq('buildQuery spaces', buildQuery({ query: 'a b&c' }), '?query=a+b%26c');
eq('buildQuery no leading ?', buildQuery({ level: 'error' }), '?level=error');

// ---- load / series helpers -------------------------------------------------
eq('normalizeLoad(null)', normalizeLoad(null), []);
eq('normalizeLoad([])', normalizeLoad([]), []);
eq('normalizeLoad(3 items)', normalizeLoad([0.12, 0.5, 1]), [0.12, 0.5, 1]);
eq('normalizeLoad trims', normalizeLoad([1, 2, 3, 4]), [1, 2, 3]);
eq('normalizeLoad bad', normalizeLoad([1, 'x', null]), [1, null, null]);
eq('normalizeLoad not array', normalizeLoad('1 2 3'), []);

eq('maxOfSeries empty', maxOfSeries(), 0);
eq('maxOfSeries combines', maxOfSeries([1, 5], [3, 9, 'x']), 9);
eq('maxOfSeries ignores non-array', maxOfSeries(null, [2], undefined), 2);
eq('maxOfSeries negative', maxOfSeries([-1, -2]), 0);

// ---- process status --------------------------------------------------------
eq('process running', processStatusInfo('running'), { key: 'common.running', kind: 'ok' });
eq('process sleeping', processStatusInfo('SLEEPING'), { key: 'processes.statusSleeping', kind: 'muted' });
eq('process stopped', processStatusInfo('stopped'), { key: 'common.stopped', kind: 'warn' });
eq('process zombie', processStatusInfo('zombie'), { key: 'processes.statusZombie', kind: 'err' });
eq('process other', processStatusInfo('other'), { key: 'processes.statusOther', kind: 'muted' });
eq('process unknown', processStatusInfo('weird'), { raw: 'weird', kind: 'muted' });
eq('process empty', processStatusInfo(''), { raw: '', kind: 'muted' });

// ---- service helpers -------------------------------------------------------
eq('svc kind running', serviceStatusKind('running'), 'ok');
eq('svc kind stopped', serviceStatusKind('stopped'), 'muted');
eq('svc kind other', serviceStatusKind('starting'), 'warn');
eq('svc key running', serviceStatusKey('running'), 'common.running');
eq('svc key stopped', serviceStatusKey('stopped'), 'common.stopped');
eq('svc key other', serviceStatusKey(''), 'services.statusOther');

eq('start type automatic', serviceStartTypeKey('automatic'), 'services.typeAutomatic');
eq('start type manual', serviceStartTypeKey('Manual'), 'services.typeManual');
eq('start type enabled', serviceStartTypeKey('enabled'), 'services.typeEnabled');
eq('start type unknown', serviceStartTypeKey('something-else'), null);
eq('start type empty', serviceStartTypeKey(''), null);

eq('actions running automatic', serviceActionsFor({ status: 'running', start_type: 'automatic' }), ['stop', 'restart', 'disable']);
eq('actions stopped disabled', serviceActionsFor({ status: 'stopped', start_type: 'disabled' }), ['start', 'enable']);
eq('actions stopped manual', serviceActionsFor({ status: 'stopped', start_type: 'manual' }), ['start', 'disable']);
eq('actions other masked', serviceActionsFor({ status: 'other', start_type: 'masked' }), ['start', 'enable']);
eq('actions running static', serviceActionsFor({ status: 'running', start_type: 'static' }), ['stop', 'restart']);
eq('actions empty service', serviceActionsFor({}), ['start']);
eq('actions undefined', serviceActionsFor(undefined), ['start']);

eq('meta stop', serviceActionMeta('stop'), { label: 'services.stop', icon: 'stop', danger: true });
eq('meta start', serviceActionMeta('start').danger, false);
eq('meta disable', serviceActionMeta('disable').danger, true);
eq('meta unknown fallback', serviceActionMeta('bogus').icon, 'info');
eq('confirm start', serviceConfirmKey('start'), 'services.confirmStart');
eq('confirm disable', serviceConfirmKey('disable'), 'services.confirmDisable');
eq('confirm fallback', serviceConfirmKey('bogus'), 'services.confirmStart');

if (failures.length > 0) {
  console.error(`core page helper checks FAILED (${failures.length}):`);
  for (const message of failures) console.error(`  - ${message}`);
  process.exit(1);
}
console.log('core page helper checks OK');
