const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
function card(selected = [], checked = true) {
  const enabled = {checked, addEventListener(_, fn) { this.change = fn; }};
  const select = {
    options: [],
    appendChild(option) {
      option.remove(); this.options.push(option); option.parent = this;
    },
    setCustomValidity(message) { this.validationMessage = message; },
    addEventListener(_, fn) { this.change = fn; },
  };
  ['A', 'B', 'C'].forEach(value => select.appendChild({
    value, selected: selected.includes(value), parent: null,
    remove() {
      if (this.parent) this.parent.options.splice(this.parent.options.indexOf(this), 1);
      this.parent = null;
    },
  }));
  return {enabled, select, querySelector(selector) { return selector.startsWith('select') ? select : enabled; }};
}
const ocvs = [card(['A']), card(['B']), card([], false)];
const hybrid = [card(['A']), card([], false)];
const legacy = [card(['C']), card(['C'])];
vm.runInNewContext(fs.readFileSync('static/js/cluster-source-picker.js', 'utf8'), {
  document: {querySelectorAll: () => [ocvs, hybrid, legacy].map(cards => ({querySelectorAll: () => cards}))},
});
const values = c => c.select.options.map(o => o.value);
assert.deepEqual(values(ocvs[0]), ['A', 'C']);
assert.deepEqual(values(ocvs[1]), ['B', 'C']);
assert.deepEqual(values(ocvs[2]), ['C']);
assert.deepEqual(values(hybrid[0]), ['A', 'B', 'C'], 'Scenario assignments are independent');
ocvs[0].select.options.find(o => o.value === 'A').selected = false;
ocvs[0].select.change();
assert.deepEqual(values(ocvs[1]), ['A', 'B', 'C'], 'Deselecting releases a source');
ocvs[1].enabled.checked = false; ocvs[1].enabled.change();
assert.deepEqual(values(ocvs[0]), ['A', 'B', 'C'], 'Disabling a target releases its sources');
assert.equal(ocvs[1].select.options.find(o => o.value === 'B').selected, true, 'Disabled target retains its draft');
assert.ok(legacy.every(c => c.select.validationMessage), 'Legacy duplicates are flagged, not silently deleted');
legacy[1].select.options.find(o => o.value === 'C').selected = false; legacy[1].select.change();
assert.ok(legacy.every(c => !c.select.validationMessage), 'Resolving a duplicate clears its error');
assert.ok(!values(legacy[1]).includes('C'));
console.log('PASS: unique assignments, release/reassign, disabled targets, independent scenarios and legacy duplicate recovery');
