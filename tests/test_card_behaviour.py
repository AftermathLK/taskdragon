"""What the card does with taps, typed text, repeats and dates.

The built card is loaded in Node with a few stand-ins for the browser, and its own methods are called.
Skipped where Node isn't installed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from taskdragon import maintenance as m

CARD = Path(__file__).resolve().parents[1] / "custom_components" / "taskdragon" / "frontend" / "taskdragon-card.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed")

HARNESS = """
import { readFileSync } from "node:fs";
const defined = {};
class HTMLElement { attachShadow() { this.shadowRoot = {}; } dispatchEvent() {} }
class Input extends HTMLElement {
  constructor(dataset = {}, value = "") { super(); Object.assign(this, { dataset, value, defaultValue: "", tagName: "INPUT", isConnected: true }); }
  getAttribute() { return null; } setAttribute() {} removeAttribute() {} closest() { return null; } focus() {} setSelectionRange() {}
}
Object.assign(globalThis, { window: globalThis, HTMLElement, HTMLInputElement: Input, HTMLSelectElement: class {}, CSS: { escape: (s) => s },
  customElements: { get: (n) => defined[n], define: (n, c) => { defined[n] = c; } },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} }, CustomEvent: class { constructor(type, init) { Object.assign(this, init, { type }); } } });
console.info = console.error = console.debug = () => {};
await import("data:text/javascript;base64," + readFileSync(process.argv[2]).toString("base64"));
const Card = defined["taskdragon-card"], Editor = defined["taskdragon-card-editor"];
const wait = (ms) => new Promise((done) => setTimeout(done, ms));
/** A card without a page: every request is logged, and answered by ``reply``. */
function card(reply = () => ({})) {
  const c = Object.create(Card.prototype), sent = [], toasts = [];
  const Store = Card.prototype.constructor && defined.store;
  Object.assign(c, { _dialog: null, _ui: { expanded: new Set(), showDone: new Set() }, shadowRoot: { querySelector: () => null, querySelectorAll: () => [] },
    _store: { call: async (msg) => { sent.push(msg); return reply(msg); } }, _showToast: (text) => toasts.push(text), sent, toasts });
  return c;
}
const args = JSON.parse(process.argv[3] || "null");
const result = await (async () => { %s })();
process.stdout.write(JSON.stringify(result ?? null));
process.exit(0);
"""


def run(tmp_path: Path, script: str, args: Any = None) -> Any:
    harness = tmp_path / "harness.mjs"
    harness.write_text(HARNESS.replace("%s", script), encoding="utf-8")
    done = subprocess.run([NODE, str(harness), str(CARD), json.dumps(args)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)  # type: ignore[list-item]
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


def test_repeats_the_form_cannot_show_are_kept(tmp_path: Path) -> None:
    rules = {
        "FREQ=MONTHLY;BYMONTHDAY=1,15": "custom",
        "FREQ=MONTHLY": "custom",
        "FREQ=MONTHLY;BYMONTHDAY=-1": "custom",
        "FREQ=MONTHLY;BYDAY=1SA": "custom",
        "FREQ=WEEKLY;BYDAY=+1MO": "custom",
        "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO": "custom",
        "FREQ=MONTHLY;BYMONTHDAY=31": "monthly",
        "FREQ=WEEKLY;BYDAY=MO,TH": "weekly",
        "FREQ=DAILY": "daily",
    }
    script = "const c = card(); return args.map((rule) => c._recurrenceForm({ recurrence_mode: 'calendar', recurrence_rule: rule }).kind);"
    assert dict(zip(rules, run(tmp_path, script, list(rules)))) == rules


def test_second_tap_while_saving_does_nothing(tmp_path: Path) -> None:
    script = """
      const c = card(async () => { await wait(60); return {}; }), el = (id) => new Input({ action: "x", id });
      const tap = (action, target) => c._once(action, target, () => c._call({ type: action, id: target.dataset.id }));
      const done = el("a");
      const both = [tap("m-complete", done), tap("m-complete", done), tap("m-complete", el("b"))];  // b is another task
      await Promise.all(both);
      await tap("m-complete", done);  // right after the reply: still the same double tap
      const early = c.sent.length;
      await wait(900);
      await tap("m-complete", done);
      const later = c.sent.length;
      const step = el("part");
      await Promise.all([tap("m-stock", step), tap("m-stock", step)]);  // +1 +1 means two
      return [early, later, c.sent.length];
    """
    assert run(tmp_path, script) == [2, 3, 5]


def test_failed_save_can_be_tried_again(tmp_path: Path) -> None:
    script = """
      const c = card(() => { throw { message: "no" }; }), el = new Input({ id: "a" });
      for (let i = 0; i < 2; i += 1) { await c._once("dialog-save", el, () => c._call({ type: "save" })).catch(() => {}); await wait(900); }
      return c.sent.length;
    """
    assert run(tmp_path, script) == 2


@pytest.mark.parametrize("action", ["r-review-save", "r-plan-save", "s-use", "s-restock", "m-complete", "m-skip", "dialog-save", "trip-save", "plan-save", "h-purchase-save"])
def test_saving_buttons_are_guarded(tmp_path: Path, action: str) -> None:
    script = "const c = card(); let n = 0; const el = new Input({}); c._once(args, el, () => wait(50)); await c._once(args, el, async () => { n += 1; }); return n;"
    assert run(tmp_path, script, action) == 0


def test_errors_are_readable_and_typed_text_comes_back(tmp_path: Path) -> None:
    script = """
      const lost = { type: "result", success: false, error: { code: 3, message: "Connection lost" } };
      const out = [];
      for (const err of [lost, 3, { code: "invalid", message: "Pick a day" }, {}, undefined]) { const c = card(); c._fail(err); out.push(c.toasts[0]); }
      const c = card(() => { throw lost; }), box = new Input({ shopInput: "p1" }, "oat milk");
      c.shadowRoot.querySelector = () => box;
      await c._shopAdd("p1").catch(() => {});
      return [out, box.value];
    """
    messages, kept = run(tmp_path, script)
    offline = "No connection to Home Assistant. Try again in a moment."
    assert messages == [offline, offline, "Pick a day", *["Something went wrong. Try again in a moment."] * 2]
    assert kept == "oat milk"


def test_typed_text_survives_a_redraw(tmp_path: Path) -> None:
    script = """
      const c = card(), root = (...fields) => ({ querySelectorAll: () => fields });
      const field = (key, drawn, value = drawn) => Object.assign(new Input({ hrecord: key }), { defaultValue: drawn, value });
      const drafts = c._captureDrafts(root(field("typed", "", "19.99"), field("untouched", "5"), field("changed", "7", "8")));
      const after = [field("typed", ""), field("untouched", "6"), field("changed", "9")];
      c._restoreDrafts(root(...after), drafts);
      return after.map((el) => el.value);
    """
    # What was typed stays; a box nobody touched, or whose saved value changed meanwhile, shows the new value.
    assert run(tmp_path, script) == ["19.99", "6", "9"]


def test_refused_link_does_not_add_the_item_twice(tmp_path: Path) -> None:
    script = """
      const c = card((msg) => { if (msg.type.endsWith("add_url")) throw { message: "That store is blocked" }; return { ...msg.item, id: "i1", plan_id: "w" }; });
      const opened = [];
      Object.assign(c, { _dialog: { kind: "hoard-edit", planId: "w", item: {} }, _hFormValues: () => ({ title: "Lego", first_url: "https://x.test/1" }), _hPut() {}, _hOpenDetail: (...a) => opened.push(a) });
      await c._hSave();
      await c._hSave();
      return [c.sent.map((msg) => msg.type.slice(11)), opened, c.toasts];
    """
    sent, opened, toasts = run(tmp_path, script)
    assert sent == ["hoard_save_item", "hoard_add_url"]
    assert opened == [["w", "i1", True]] and toasts == ["Added Lego, but not its link: That store is blocked"]


def test_changing_the_list_keeps_the_checklist(tmp_path: Path) -> None:
    script = """
      const c = card(), el = Object.assign(new Input({}, "p2"), { name: "plan_id" });
      Object.assign(c, { _dialog: { kind: "task", task: {} }, _maintChange() {}, _recipeChange() {}, _extrasChange() {}, _hoardChange() {}, _renderDialog() {},
        _readTaskForm: () => ({ task: { summary: "Shelf" }, subtasks: ["Buy screws", "Mark studs"] }) });
      c._onChange({ composedPath: () => [el] });
      return [c._dialog.checklist, c._dialog.task.plan_id];
    """
    assert run(tmp_path, script) == [["Buy screws", "Mark studs"], "p2"]


def test_checklist_failure_goes_on_with_the_same_task(tmp_path: Path) -> None:
    script = """
      let fail = true;
      const c = card((msg) => { if (msg.task.summary === "two" && fail) { fail = false; throw { message: "no" }; } return { uid: "t1", plan_id: "p", ...msg.task }; });
      const lines = new Input({}, "one\\ntwo");
      c._idx = { plans: new Map() };
      c._dialog = { kind: "task", task: {} };
      c.shadowRoot.querySelector = () => lines;
      c._readTaskForm = () => ({ task: { summary: "Shelf" }, subtasks: lines.value.split("\\n") });
      c._closeDialog = () => { c._dialog = null; };
      await c._saveTaskDialog();
      await c._saveTaskDialog();
      return c.sent.map((msg) => [msg.task.summary, msg.task.uid || msg.task.parent_uid || null]);
    """
    assert run(tmp_path, script) == [["Shelf", None], ["one", "t1"], ["two", "t1"], ["Shelf", "t1"], ["two", "t1"]]


def test_card_editor_keeps_categories_while_they_load(tmp_path: Path) -> None:
    script = """
      const e = Object.create(Editor.prototype), title = Object.assign(new Input({ key: "title" }, "Kitchen"), { type: "text" }), plan = Object.assign(new Input({ key: "plan" }, ""), { type: "select" });
      e.shadowRoot = { querySelectorAll: (s) => (s === "[data-key]" ? [title, plan] : []) };
      Object.assign(e, { _config: { plan: "p1", plans: ["p1", "p2"] }, _plans: [] });
      e._changed();
      const early = e._config;
      e._plans = [{ id: "p1" }];
      e._changed();
      return [early.title, early.plan, early.plans, e._config.plan ?? null, e._config.plans ?? null];
    """
    assert run(tmp_path, script) == ["Kitchen", "p1", ["p1", "p2"], None, None]


@pytest.mark.parametrize(
    "task",
    [
        {"schedule_mode": "planned", "interval_value": 1, "interval_unit": "months", "next_due": "2027-01-31", "anchor_date": "2027-01-31"},
        {"schedule_mode": "planned", "interval_value": 1, "interval_unit": "months", "next_due": "2027-02-28", "anchor_date": "2026-10-31"},
        {"schedule_mode": "rolling", "interval_value": 1, "interval_unit": "months", "next_due": "2027-01-31"},
        {"schedule_mode": "planned", "interval_value": 1, "interval_unit": "weeks", "next_due": "2027-01-04", "anchor_date": "2026-12-07"},
        {"schedule_mode": "rolling", "interval_value": 3, "interval_unit": "days", "next_due": "2027-01-04"},
        {"schedule_mode": "planned", "interval_value": 1, "interval_unit": "years", "next_due": "2028-02-29", "anchor_date": "2024-02-29"},
        {"schedule_mode": "planned", "interval_value": 1, "interval_unit": "months", "next_due": "2027-08-15", "anchor_date": "2027-08-15", "active_months": [4, 5, 6, 7, 8]},
        {"schedule_mode": "rolling", "interval_value": 2, "interval_unit": "months", "next_due": "2027-08-15", "active_months": [4, 5, 6, 7, 8]},
        {"schedule_mode": "none", "interval_value": 1, "interval_unit": "months", "next_due": "2027-01-31"},
    ],
)
def test_calendar_shows_the_dates_that_will_come(tmp_path: Path, task: dict[str, Any]) -> None:
    """The preview matches what the server works out when each one is done on its day, for five years."""
    until = date(2032, 1, 31)
    expected, due = [], date.fromisoformat(task["next_due"])
    while True:
        due = m.next_due_after(
            mode=task["schedule_mode"], value=task["interval_value"], unit=task["interval_unit"], anchor=m.to_date(task.get("anchor_date")),
            previous_due=due, completed_on=due, active_months=task.get("active_months"),
        )
        if due is None or due > until:
            break
        expected.append(due.isoformat())
    assert run(tmp_path, "return [...card()._mUpcoming(args, args.next_due, '2032-01-31')];", task) == expected
