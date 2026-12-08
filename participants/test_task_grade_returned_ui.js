/* Focused VM logic check, without browser/network or the older preview harness. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
let source = fs.readFileSync(path.join(__dirname, '../static/js/task-review-preview.js'), 'utf8');
source = source.replace(/\}\)\(\);\s*$/, 'window.testHooks = {copyFormValues, syncGradeReason, confirmGradeChange, bindReviewForm};})();');
const confirmations = [];
const context = {
  document: {getElementById: () => null, querySelectorAll: () => []},
  window: {confirm: message => { confirmations.push(message); return true; }},
};
vm.runInNewContext(source, context);
const hooks = context.window.testHooks;
assert.ok(hooks);

function field(tagName, value) {
  return {tagName, value, type: '', required: false};
}
function select(value, disabledReturn = false) {
  const options = ['featured', 'accepted', 'rejected', 'returned'].map(option => ({
    value: option, selected: option === value, disabled: option === 'returned' && disabledReturn,
  }));
  const element = Object.assign(field('SELECT', value), {options, selectedIndex: options.findIndex(option => option.selected)});
  Object.defineProperty(element, 'value', {
    get() { return this.options[this.selectedIndex].value; },
    set(next) { this.selectedIndex = this.options.findIndex(option => option.value === next); },
  });
  return element;
}
function fixture(value, disabledReturn = false) {
  const grade = select(value, disabledReturn);
  const reason = field('TEXTAREA', '');
  const hidden = [field('INPUT', 'synthetic-csrf'), field('INPUT', 'revise_grade'), field('INPUT', '12'), field('INPUT', '2026-12-08T09:00:00+03:00')];
  const controls = [...hidden, grade, reason];
  const label = {textContent: ''};
  const listeners = {};
  const form = {
    classList: {contains: name => name === 'grade-revision-form'},
    getAttribute: name => name === 'data-award' ? '12' : null,
    querySelector: selector => ({'[name="grade"]': grade, '[name="reason"]': reason, '[data-grade-reason-label]': label}[selector] || null),
    querySelectorAll: selector => selector === 'input, select, textarea' ? controls : [],
    addEventListener: (name, handler) => { listeners[name] = handler; },
    checkValidity: () => !grade.options[grade.selectedIndex].disabled && (!reason.required || !!reason.value),
  };
  grade.addEventListener = (name, handler) => { listeners['grade-' + name] = handler; };
  return {form, controls, hidden, grade, reason, label, listeners};
}
function choose(fixture, value) {
  fixture.grade.value = value;
  fixture.grade.selectedIndex = fixture.grade.options.findIndex(option => option.value === value);
  fixture.grade.options.forEach(option => { option.selected = option.value === value; });
  if (fixture.listeners['grade-change']) fixture.listeners['grade-change']();
}

const original = fixture('accepted');
hooks.bindReviewForm(original.form, false);
assert.equal(original.reason.required, true);
choose(original, 'returned');
assert.equal(original.reason.required, false);
original.reason.value = '  ملاحظة اختيارية  ';
const copy = fixture('accepted');
hooks.copyFormValues(original.form, copy.form);
hooks.bindReviewForm(copy.form, true);
assert.equal(copy.grade.selectedIndex, 3);
assert.equal(copy.grade.options[3].selected, true);
assert.equal(copy.reason.required, false);
assert.equal(copy.reason.value, original.reason.value);
assert.deepEqual(copy.hidden.map(control => control.value), original.hidden.map(control => control.value));
copy.reason.value = '';
assert.equal(copy.form.checkValidity(), true);
assert.equal(hooks.confirmGradeChange(copy.form), true);
assert.match(confirmations.at(-1), /12 ← 0/);
assert.match(confirmations.at(-1), /-12/);
assert.match(confirmations.at(-1), /اختيارية/);
for (const grade of ['featured', 'accepted', 'rejected']) {
  choose(copy, grade);
  assert.equal(copy.reason.required, true);
  assert.equal(copy.form.checkValidity(), false);
  assert.equal(original.grade.value, 'returned');
  assert.equal(original.reason.required, false);
}
choose(copy, 'returned');
assert.equal(copy.reason.required, false);
assert.equal(copy.form.checkValidity(), true);
const closed = fixture('accepted', true);
const closedCopy = fixture('accepted', true); // cloneNode retains the disabled option.
hooks.copyFormValues(closed.form, closedCopy.form);
hooks.bindReviewForm(closedCopy.form, true);
assert.equal(closedCopy.grade.options[3].disabled, true);
console.log('PASS: returned selection, copied metadata, optional note, conditional other reasons, zero-award confirmation and disabled option preserved.');
