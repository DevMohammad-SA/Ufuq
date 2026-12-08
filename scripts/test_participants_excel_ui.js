/* Roster export interactions in Node VM only: no browser, network or app data.
 * Optional: --pdf-source /path/to/pre-excel-participants-data.js exercises the
 * same PDF contract against the unchanged prior script, not a rewritten mock.
 */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const legacy = process.argv[2] === '--pdf-source';
if (legacy && !process.argv[3]) throw Error('Supply the prior PDF script path');
const filename = legacy ? process.argv[3] : path.join(root, 'static/js/participants-data.js');
const source = fs.readFileSync(filename, 'utf8');
const PAGE = 'https://rahhal.example/participants/data/?status=active';
const sortColumns = [
  ['full_name', 1, 'text'], ['group', 3, 'text'], ['academic_stage', 4, 'text'],
  ['miles', 5, 'number'], ['points', 6, 'number'], ['purchase_points', 7, 'number'],
  ['circle_days_attended', 8, 'number'], ['meetings_attended', 9, 'number'],
];
let tests = 0;

class Element {
  constructor(attrs = {}, text = '') {
    this.attrs = {...attrs}; this.textContent = text; this.hidden = false;
    this.listeners = {}; this.children = []; this.checked = true; this.value = '';
    const classes = new Set();
    this.classList = {add: (...items) => items.forEach(item => classes.add(item)),
      remove: (...items) => items.forEach(item => classes.delete(item))};
  }
  getAttribute(name) { return this.attrs[name] ?? null; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  hasAttribute(name) { return Object.hasOwn(this.attrs, name); }
  addEventListener(name, callback) { (this.listeners[name] ||= []).push(callback); }
  dispatch(name, extra = {}) {
    const event = {currentTarget: this, target: this, defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; }, ...extra};
    for (const callback of this.listeners[name] || []) callback.call(this, event);
    return event;
  }
  querySelector(selector) { return selector === '.row-number' ? this.children[0] : null; }
}

function fixture({pdf = true, excel = true, noGroups = false, noTable = false, noStatus = false} = {}) {
  const elements = {};
  const search = elements['roster-search'] = new Element();
  const status = new Element(); status.value = 'all';
  if (!noStatus) elements['participant-status-filter'] = status;
  const all = elements['group-filter-all'] = new Element();
  const none = elements['group-filter-none'] = new Element();
  elements['roster-empty'] = new Element();
  const groups = noGroups ? [] : ['بيئة أ', 'بيئة ب'].map(value => {
    const element = new Element(); element.value = value; return element;
  });
  const headers = sortColumns.map(([key, col, type]) => new Element({'data-sort-key': key, 'data-col': String(col), 'data-sort': type}));
  const rowValues = [
    ['0', 'أحمد', '0000000001', 'بيئة أ', 'خامس ابتدائي', '200', '10', '30', '2', '3'],
    ['0', 'بدر', '0000000002', 'بيئة ب', 'أول متوسط', '300', '20', '10', '3', '1'],
    ['0', 'خالد', '0000000003', 'بيئة أ', 'سادس ابتدائي', '100', '30', '20', '1', '2'],
  ];
  const rows = rowValues.map(values => {
    const row = new Element({'data-group': values[3], 'data-search': values[1] + ' ' + values[2]});
    row.children = values.map(value => new Element({}, value)); return row;
  });
  const body = new Element();
  body.querySelectorAll = selector => selector === 'tr' ? rows.slice() : [];
  body.appendChild = row => { rows.splice(rows.indexOf(row), 1); rows.push(row); };
  const table = new Element(); table.querySelectorAll = () => headers;
  if (!noTable) { elements['roster-body'] = body; elements['roster-table'] = table; }
  if (pdf) elements['export-pdf-btn'] = new Element({href: '/participants/data/export-pdf/?status=active&group=stale', download: ''});
  if (excel) elements['export-excel-btn'] = new Element({href: '/participants/data/export-excel/?status=active&group=stale', download: ''});
  const window = {location: {href: PAGE}};
  const document = {getElementById: id => elements[id] || null, querySelectorAll: () => groups};
  const forbidden = () => { throw Error('No network, storage, timer or browser automation'); };
  vm.runInNewContext(source, {document, window, URL, WeakMap, fetch: forbidden,
    localStorage: {setItem: forbidden}, setTimeout: forbidden, setInterval: forbidden}, {filename});
  return {elements, groups, search, status, all, none, headers, rows, window,
    download(kind) {
      window.location.href = PAGE;
      const button = elements['export-' + kind + '-btn'];
      const event = button.dispatch('click');
      if (!legacy) {
        assert.equal(window.location.href, PAGE, 'Native download leaves the roster location alone');
        assert.equal(event.defaultPrevented, false, 'No synthetic page navigation');
        assert.ok(button.hasAttribute('download'));
      }
      return new URL(legacy ? window.location.href : button.getAttribute('href'));
    }};
}
function test(name, run) { run(); tests++; console.log('PASS ' + name); }
function check(f, {groups = ['بيئة أ', 'بيئة ب'], status = 'all', key, dir} = {}) {
  for (const kind of legacy ? ['pdf'] : ['pdf', 'excel']) {
    const url = f.download(kind);
    assert.equal(url.origin, 'https://rahhal.example');
    assert.equal(url.pathname, '/participants/data/export-' + kind + '/');
    const expected = new URLSearchParams(); expected.set('status', status);
    for (const group of groups) expected.append('group', group);
    if (key) { expected.set('sort_by', key); expected.set('sort_dir', dir); }
    url.searchParams.sort(); expected.sort();
    assert.deepEqual(Array.from(url.searchParams), Array.from(expected));
    assert.equal(url.searchParams.has('q'), false);
    assert.doesNotMatch(url.href, /0000000001|search=/);
  }
}

test('both buttons preserve exactly status and repeated selected names with no initial sort', () => check(fixture()));
test('checkbox and status interactions use click-time values; search stays local', () => {
  const f = fixture();
  f.groups[0].checked = false; f.groups[0].dispatch('change');
  f.status.value = 'inactive'; f.status.dispatch('change');
  f.search.value = '0000000001'; f.search.dispatch('input');
  check(f, {groups: ['بيئة ب'], status: 'inactive'});
  assert.ok(f.rows.every(row => row.hidden));
});
test('each allowlisted header exports asc then desc after interaction for both formats', () => {
  for (let index = 0; index < sortColumns.length; index++) {
    const f = fixture(); const key = sortColumns[index][0];
    f.headers[index].dispatch('click'); check(f, {key, dir: 'asc'});
    f.headers[index].dispatch('click'); check(f, {key, dir: 'desc'});
    f.headers[(index + 1) % f.headers.length].dispatch('click');
    check(f, {key: sortColumns[(index + 1) % f.headers.length][0], dir: 'asc'});
  }
});
test('keyboard sorting and changing filters preserve the latest sort in both URLs', () => {
  const f = fixture();
  f.headers[5].dispatch('keydown', {key: 'Enter'});
  f.groups[1].checked = false; f.groups[1].dispatch('change');
  f.status.value = 'active';
  check(f, {groups: ['بيئة أ'], status: 'active', key: 'purchase_points', dir: 'asc'});
  const event = f.headers[5].dispatch('keydown', {key: ' '});
  assert.equal(event.defaultPrevented, true);
  check(f, {groups: ['بيئة أ'], status: 'active', key: 'purchase_points', dir: 'desc'});
});
test('none/all controls follow the existing PDF group contract, without empty sentinel', () => {
  const f = fixture(); f.none.dispatch('click'); check(f, {groups: []});
  f.all.dispatch('click'); check(f);
});
test('no checkboxes/no status retain native href status; not an identity query', () => {
  const f = fixture({noGroups: true, noStatus: true});
  check(f, {groups: [], status: 'active'});
});
test('sorting remains numeric, rows renumber after filtering and ties retain baseline', () => {
  const f = fixture(); f.headers[5].dispatch('click');
  assert.deepEqual(f.rows.map(row => row.children[1].textContent), ['بدر', 'خالد', 'أحمد']);
  f.groups[1].checked = false; f.groups[1].dispatch('change');
  assert.deepEqual(f.rows.filter(row => !row.hidden).map(row => row.children[0].textContent), [1, 2]);
  f.rows.forEach(row => { row.children[6].textContent = '7'; });
  f.headers[4].dispatch('click');
  assert.deepEqual(f.rows.map(row => row.children[1].textContent), ['أحمد', 'بدر', 'خالد']);
  f.headers[4].dispatch('click');
  assert.deepEqual(f.rows.map(row => row.children[1].textContent), ['أحمد', 'بدر', 'خالد']);
});
if (!legacy) {
  test('missing controls or either export button do not break initialization', () => {
    for (const options of [{pdf: false}, {excel: false}, {pdf: false, excel: false},
                           {pdf: false, excel: false, noGroups: true, noTable: true, noStatus: true}]) fixture(options);
  });
  test('actual template has adjacent permission-gated native downloads, wrapping and exact JS version', () => {
    const template = fs.readFileSync(path.join(root, 'participants/templates/participants/participants_data.html'), 'utf8');
    assert.match(template, /{% if can_prepare_reports %}\s*<div class="roster-export-actions">[\s\S]*?id="export-pdf-btn"[^>]*\bdownload[\s\S]*?id="export-excel-btn"[^>]*\bdownload[\s\S]*?<\/div>\s*{% endif %}/);
    assert.match(template, /js\/participants-data.js' %}\?v=20261208-excel1/);
    assert.match(template, /\.roster-export-actions\{[^}]*flex-wrap:wrap/);
    assert.match(template, /min-height:44px/);
    assert.doesNotMatch(source, /searchParams\.(?:set|append)\(["'](?:q|search|national_id)["']/);
  });
}
console.log(`Participants ${legacy ? 'prior PDF' : 'Excel/PDF'} Node VM: ${tests} contract groups passed; no browser or network.`);
