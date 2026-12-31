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


# ---------------------------------------------------------------------------
# Renewals
# ---------------------------------------------------------------------------
RENEWALS = """
  const c = card((msg) => ({ id: "r1", title: "Gym", undo: "tok", renewal: { id: "r1", title: "Gym", due_date: "2028-03-15" } }));
  const item = { id: "r1", plan_id: "p", title: "Gym", category: "membership", due_date: "2027-03-15", repeat_every: 1, repeat_unit: "years", repeat_label: "every year", autopay: false, amount: 300,
    cancel_notice_days: null, remind_days: 7, remind_target: null, assigned_to: null, link_url: null, notes: null, active: true, status: "due_soon", verb: "due", days_left: 5, can_cancel: false, needs_action: true, object: null, documents: [] };
  c._today = () => "2027-03-10";
  c._idx = { plans: new Map([["p", { id: "p", archetype: "renewals" }]]) };
  c._currentTab = () => "p";
  c._call = c._store.call;
  c._loadRenewals = async () => null;
  c._undoWith = () => async () => null;
  c._closeDialog = () => { c._dialog = null; };
  c._openDialog = (d) => { c._dialog = d; };
  c._renderDialog = () => {};
  c._renewalBoards = { p: { items: [item], ended: [], objects: [], currency: "$" } };
"""


def test_renewal_wording(tmp_path: Path) -> None:
    script = (
        RENEWALS
        + """
      const when = (verb, days_left) => c._rnWhen({ verb, days_left });
      const cancel = (days, extra = {}) => c._rnCancelBy({ can_cancel: true, cancel_by: "2027-03-20", cancel_days_left: days, ...extra });
      return [when("renews", 12), when("renews", 1), when("renews", 0), when("renews", -1), when("due", -1), when("due", -3), when("expires", -30), when("expires", 1),
        cancel(10), cancel(1), cancel(0), cancel(5, { can_cancel: false }), c._rnMoney(15.5, { currency: "$" }), c._rnMoney(300, { currency: "$" }), c._rnMoney(20, { currency: "CHF" }), c._rnMoney(0, {}), c._rnMoney(null, {})];
    """
    )
    assert run(tmp_path, script) == [
        "Renews in 12 days", "Renews tomorrow", "Renews today", "Renews today", "1 day overdue", "3 days overdue", "Expired 30 days ago", "Expires tomorrow",
        "Cancel by Mar 20 (10 days left)", "Cancel by Mar 20 (1 day left)", "Cancel by Mar 20 (last day)", "",
        "$15.50", "$300", "20 CHF", "$0", "",
    ]  # fmt: skip


def test_renewal_buttons_name_the_date_they_were_shown_with(tmp_path: Path) -> None:
    script = (
        RENEWALS
        + """
      for (const action of ["rn-renew", "rn-keep", "rn-cancel"]) await c._renewalAction(action, { dataset: { id: "r1", due: "2027-03-15" } });
      return [c.sent, c.toasts];
    """
    )
    sent, toasts = run(tmp_path, script)
    assert sent == [{"type": f"taskdragon/renewal_{kind}", "renewal_id": "r1", "due_date": "2027-03-15"} for kind in ("renew", "keep", "cancel")]
    assert toasts == ["Gym: next is Mar 15, 2028", "Keeping Gym", "Gym moved to Ended"]


def test_renewal_buttons_only_show_when_they_apply(tmp_path: Path) -> None:
    script = (
        RENEWALS
        + """
      const flat = (part) => Array.isArray(part) ? part.map(flat).join("") : part && typeof part === "object" ? flat(Object.values(part)) : String(part ?? "");
      const shown = (extra, row) => [...new Set(flat(c._rnButtonsHtml({ ...item, ...extra }, row)).match(/data-action="[a-z-]+"/g) || [])].map((x) => x.slice(13, -1));
      return [
        shown({}, true), shown({ needs_action: false }, true), shown({ needs_action: false }, false),
        shown({ autopay: true, verb: "renews", needs_action: false }, true), shown({ autopay: true, verb: "renews", can_cancel: true, status: "decide" }, true), shown({ can_cancel: true, status: "ok", needs_action: false }, true),
        shown({ verb: "expires", category: "document", status: "overdue" }, true), shown({ verb: "expires", category: "warranty" }, false), shown({ active: false }, true),
      ];
    """
    )
    assert run(tmp_path, script) == [
        ["rn-renew"], [], ["rn-renew"],
        [], ["rn-keep", "rn-cancel"], [],
        ["rn-renew-with"], [], ["rn-resume"],
    ]  # fmt: skip


def test_a_new_kind_changes_only_what_nobody_filled_in(tmp_path: Path) -> None:
    script = (
        RENEWALS
        + """
      const form = (over = {}) => ({ title: "Visa", category: "document", provider: "", due_date: "", repeat_every: "1", repeat_unit: "months", amount: "", autopay: true, cancel_notice_days: "", remind_days: "3", remind_target: "", assigned_to: "", link_url: "", notes: "", ...over });
      const pick = (values, name = "category", id = null) => {
        c._dialog = { kind: "renewal-edit", planId: "p", item: { ...c._rnNew("p"), id } };
        c._hFormValues = () => form(values);
        c._rnFormChange({ name });
        const { title, repeat_unit, autopay, remind_days, category } = c._dialog.item;
        return [title, category, repeat_unit, autopay, remind_days];
      };
      return [pick({}), pick({ remind_days: "10" }), pick({ repeat_unit: "years" }), pick({ category: "subscription", repeat_unit: "" }, "repeat_unit"), pick({}, "category", "r1")];
    """
    )
    assert run(tmp_path, script) == [
        ["Visa", "document", "", False, 90],
        ["Visa", "document", "", False, 10],
        ["Visa", "document", "years", False, 90],
        ["Visa", "subscription", "", False, 3],
        ["Visa", "document", "months", True, 3],  # editing one that exists: only the kind changes
    ]


def test_saving_a_renewal_sends_the_whole_form(tmp_path: Path) -> None:
    script = (
        RENEWALS
        + """
      const values = { title: " Gym ", category: "membership", provider: "", due_date: "2027-03-15", repeat_every: undefined, repeat_unit: "", amount: "", autopay: false, cancel_notice_days: "", remind_days: "", remind_target: "off", assigned_to: "", link_url: "", notes: "", maint_object_id: "" };
      c._hFormValues = () => values;
      c._rnOpen = () => {};
      c._dialog = { kind: "renewal-edit", planId: "p", item: c._rnNew("p") };
      await c._rnSave();
      c._dialog = { kind: "renewal-edit", planId: "p", item: { ...item, object: { id: "o1" } } };
      c._renewalBoards.p.items = [{ ...item, object: { id: "o1" } }];
      values.maint_object_id = "o1";
      await c._rnSave();
      values.maint_object_id = "";
      c._dialog = { kind: "renewal-edit", planId: "p", item };
      await c._rnSave();
      values.title = " ";
      c._dialog = { kind: "renewal-edit", planId: "p", item: c._rnNew("p") };
      await c._rnSave();
      return [c.sent.map((msg) => msg.renewal), c._dialog !== null];
    """
    )
    (added, same, unlinked), still_open = run(tmp_path, script)
    assert added == {
        "plan_id": "p", "title": "Gym", "category": "membership", "provider": None, "due_date": "2027-03-15", "repeat_every": None, "repeat_unit": None, "autopay": False, "amount": None,
        "cancel_notice_days": None, "remind_days": None, "remind_target": "off", "assigned_to": None, "link_url": None, "notes": None,
    }  # fmt: skip
    assert "maint_object_id" not in same and same["id"] == "r1" and "plan_id" not in same
    assert unlinked["maint_object_id"] is None and still_open


def test_renewing_with_a_date_needs_one_when_it_does_not_repeat(tmp_path: Path) -> None:
    script = (
        RENEWALS
        + """
      const save = async (over, values, resume = false) => { c._dialog = { kind: "renewal-renew", planId: "p", item: { ...item, ...over }, resume }; c._hFormValues = () => values; await c._rnRenewSave(); };
      await save({ repeat_label: null }, { next_date: "", amount: "" });
      await save({ repeat_label: null }, { next_date: "2037-03-15", amount: "165" });
      await save({}, { next_date: "", amount: "" });
      await save({ repeat_label: null, active: false }, { next_date: "2030-01-01" }, true);
      return c.sent;
    """
    )
    assert run(tmp_path, script) == [
        {"type": "taskdragon/renewal_renew", "renewal_id": "r1", "due_date": "2027-03-15", "amount": 165, "next_date": "2037-03-15"},
        {"type": "taskdragon/renewal_renew", "renewal_id": "r1", "due_date": "2027-03-15", "amount": None},
        {"type": "taskdragon/renewal_resume", "renewal_id": "r1", "next_date": "2030-01-01"},
    ]


# ---------------------------------------------------------------------------
# Points and rewards
# ---------------------------------------------------------------------------
POINTS = """
      const flat = (part) => Array.isArray(part) ? part.map(flat).join("") : part && typeof part === "object" ? flat(Object.values(part)) : String(part ?? "");
      const people = [{ entity_id: "person.alex", name: "Alex" }, { entity_id: "person.sam", name: "Sam" }];
      const plans = { chores: { id: "chores", archetype: "daily_chores" }, mine: { id: "mine", archetype: "daily_chores", is_private: true }, shop: { id: "shop", archetype: "shopping_errands" }, fix: { id: "fix", archetype: "projects_diy" } };
      const setup = ({ me = "person.alex", mode = "personal", admin = true, person = null, rewards = {}, reply } = {}) => {
        const c = card(reply);
        c._config = { view_mode: mode, person };
        c._board = { me, today: "2026-10-27", people, user: { is_admin: admin }, rewards: { enabled: true, chore_points: 5, points: { "person.alex": 0, "person.sam": 12 }, waiting: 1, ...rewards } };
        c._idx = { people: new Map(people.map((p) => [p.entity_id, p])), plans: new Map(Object.entries(plans)), tasks: new Map() };
        c._planOf = (task) => plans[task.plan_id];
        c._store.patchTask = () => {};
        c._openDialog = (d) => { c._dialog = d; };
        c._closeDialog = () => { c._dialog = null; };
        return c;
      };
      const task = (over = {}) => ({ uid: "t", plan_id: "chores", summary: "Dishes", status: "needs_action", assigned_to: [], points: null, ...over });
      const at = (column) => ({ closest: () => (column ? { dataset: { value: column } } : null) });
"""


def test_the_card_and_the_server_agree_on_what_a_task_is_worth(tmp_path: Path) -> None:
    from taskdragon import points as pt

    settings = {**pt.DEFAULTS, "enabled": True}
    plans = {"chores": {"archetype": "daily_chores"}, "mine": {"archetype": "daily_chores", "is_private": True}, "shop": {"archetype": "shopping_errands"}, "fix": {"archetype": "projects_diy"}}
    tasks = [{"plan_id": plan, "points": own, "parent_uid": parent} for plan in plans for own in (None, 0, 8) for parent in (None, "x")]
    shown = run(tmp_path, POINTS + "const c = setup(); return args.map((t) => c._taskPoints(t));", tasks)
    assert shown == [pt.task_points(t, plans[t["plan_id"]], settings) for t in tasks]
    assert set(run(tmp_path, POINTS + "const c = setup({ rewards: { enabled: false } }); return args.map((t) => c._taskPoints(t));", tasks)) == {0}


def test_who_gets_the_credit_depends_on_the_screen(tmp_path: Path) -> None:
    script = (
        POINTS
        + """
      const ask = (options, over, column) => { const by = setup(options)._doneBy(task(over), at(column)); return by === undefined ? "ask" : by; };
      const wall = { me: null, mode: "auto" }, kiosk = { mode: "kiosk_split" };
      return [
        ask({}, {}), ask({}, { assigned_to: ["person.sam"] }), ask({}, {}, "person.sam"),
        ask(wall, { assigned_to: ["person.sam"] }, "person.sam"), ask(kiosk, { assigned_to: ["person.sam"] }, "person.sam"), ask(kiosk, { assigned_to: ["person.sam"] }),
        ask(kiosk, {}, "pool"), ask(wall, { assigned_to: ["person.sam", "person.alex"] }, "pool"), ask(kiosk, { points: 0 }, "pool"), ask({ ...kiosk, rewards: { enabled: false } }, {}, "pool"),
        ask(wall, { plan_id: "shop" }), ask(wall, { plan_id: "mine" }), ask(wall, { parent_uid: "x" }), ask(wall, { status: "completed" }),
        ask({ me: null, person: "person.sam" }, {}), ask({ person: "person.alex" }, {}),
      ];
    """
    )
    assert run(tmp_path, script) == [
        None, None, None,  # on your own phone it's you
        "person.sam", "person.sam", "person.sam",
        "ask", "ask", None, None,
        None, None, None, None,
        "person.sam", None,
    ]  # fmt: skip


def test_ticking_off_names_the_person(tmp_path: Path) -> None:
    script = (
        POINTS
        + """
      const c = setup({ mode: "kiosk_split", reply: (m) => ({ points: m.person ? { points: 7, person: m.person } : null }) });
      c._idx.tasks.set("t", task());
      await c._toggleTask("t", null, at("pool"));
      const asked = [c._dialog?.kind, c.sent.length];
      const html = flat(c._whoDidItHtml(c._dialog));
      await c._rewardAction("w-done-by", { dataset: { id: "t", person: "person.sam" } });
      c._idx.tasks.set("t", task({ status: "completed" }));
      await c._toggleTask("t", "person.sam");
      const afterDone = c.sent.length;
      await c._toggleTask("t");
      return [asked, html.includes("5 points") && html.includes('data-person="person.sam"'), c._dialog, c.sent, afterDone, c.toasts];
    """
    )
    asked, names, dialog, sent, after_done, toasts = run(tmp_path, script)
    assert asked == ["done-by", 0] and names and dialog is None
    assert sent == [
        {"type": "taskdragon/set_completed", "uid": "t", "completed": True, "person": "person.sam"},
        {"type": "taskdragon/set_completed", "uid": "t", "completed": False},
    ]
    assert after_done == 1, "somebody else ticked it off while the question was open: it isn't re-opened"
    assert toasts == ["Done: Dishes · +7 for Sam"]


REWARDS_BOARD = """
      const data = (over = {}) => ({ enabled: true, admin: true, ask_for: "anyone", more: false,
        people: [{ person: "person.alex", points: 0, recent: 0 }, { person: "person.sam", points: 12, recent: 5 }],
        rewards: [{ id: "r1", title: "Movie <b>night</b>", cost: 50, people: [], needs_approval: true }, { id: "r2", title: "Sticker", cost: 3, people: ["person.sam"], needs_approval: false }],
        requests: [{ id: "e1", title: "Ice cream", points: -4, person_entity_id: "person.sam", created_at: "2026-10-27T15:00:00Z", mine: false, status: "pending", kind: "reward" }],
        history: [{ id: "e2", title: "Dishes", points: 7, detail: { claim: 2 }, person_entity_id: "person.sam", created_at: "2026-10-27T15:00:00Z", status: "done", kind: "chore" }], ...over });
      const actions = (c, d) => [...new Set(flat(c._wHtml({ kind: "rewards", ...d })).match(/data-action="w-[a-z-]+"/g) || [])].map((x) => x.slice(13, -1)).sort();
"""


def test_the_wall_shows_rewards_but_does_not_manage_them(tmp_path: Path) -> None:
    script = (
        POINTS
        + REWARDS_BOARD
        + """
      const html = flat(setup()._wHtml({ kind: "rewards", data: data(), person: "person.sam" }));
      return [
        actions(setup(), { data: data(), person: null }), actions(setup(), { data: data(), person: "person.sam" }),
        actions(setup({ mode: "kiosk_split" }), { data: data(), person: "person.sam" }),
        actions(setup({ me: "person.sam", admin: false }), { data: data({ admin: false, ask_for: "person.sam" }), person: "person.sam" }),
        actions(setup({ me: "person.sam", admin: false }), { data: data({ admin: false, ask_for: "person.sam" }), person: "person.alex" }),
        html.includes("<b>night"), html.includes("38 points to go"), html.includes("+2 for taking it"),
        [setup()._wWaiting(), setup({ mode: "kiosk_split" })._wWaiting(), setup({ admin: false })._wWaiting()],
      ];
    """
    )
    manage = ["w-add", "w-adjust", "w-approve", "w-decline", "w-edit", "w-person", "w-settings", "w-void"]
    assert run(tmp_path, script) == [
        manage, sorted([*manage, "w-redeem"]),
        ["w-person", "w-redeem"], ["w-person", "w-redeem"], ["w-person"],
        False, True, True,
        [1, 0, 0],
    ]  # fmt: skip


def test_only_administrators_get_a_points_field(tmp_path: Path) -> None:
    script = (
        POINTS
        + """
      plans.home = { id: "home", archetype: "home_maintenance" };
      const field = (c, plan) => flat(c._pointsFieldHtml(null, c._idx.plans.get(plan))).match(/placeholder="([^"]*)"/)?.[1] ?? null;
      // The maintenance editor only gets part of its list from the server, without the kind of list.
      const maint = (options) => {
        const c = setup(options);
        c._mBoard = () => ({ plan: { id: "home", settings: {} }, objects: [], parts: [], documents: [] });
        for (const name of ["_mOptions", "_notifyOptionsHtml", "_mTriggerEditor"]) c[name] = () => "";
        c._hasPhones = () => true;
        return flat(c._mTaskDialogHtml({ task: { id: "m1", name: "Filter", points: 20 } })).includes('name="points" value="20"');
      };
      return [["chores", "fix", "home", "mine", "shop", "gone"].map((p) => field(setup(), p)), field(setup({ admin: false }), "chores"), field(setup({ rewards: { enabled: false } }), "chores"), maint(), maint({ admin: false })];
    """
    )
    assert run(tmp_path, script) == [["5 (the usual)", "none", "none", None, None, None], None, None, True, False]


def test_get_it_or_ask_for_it(tmp_path: Path) -> None:
    script = (
        POINTS
        + REWARDS_BOARD
        + """
      const label = (options, over, who) => {
        const d = data({ people: [{ person: "person.alex", points: 99, recent: 0 }, { person: "person.sam", points: 99, recent: 0 }], ...over });
        return d.rewards.map((r) => (flat(setup(options)._wRewardHtml(r, d, d.people.find((p) => p.person === who), false)).match(/Get it|Ask for it/) || [null])[0]);
      };
      const sam = { me: "person.sam", admin: false }, wall = { me: null, admin: false, mode: "auto" };
      return [
        label({}, {}, "person.alex"), label({}, {}, "person.sam"),
        label(sam, { admin: false, ask_for: "person.sam" }, "person.sam"), label(sam, { admin: false, ask_for: "person.sam" }, "person.alex"),
        label(wall, { admin: false }, "person.sam"),
      ];
    """
    )
    assert run(tmp_path, script) == [
        ["Get it", None], ["Ask for it", "Get it"],  # the sticker is only for Sam
        ["Ask for it", "Get it"], [None, None],
        ["Ask for it", "Ask for it"],  # on a shared account somebody always has to say yes
    ]  # fmt: skip


def test_reward_forms_check_before_sending(tmp_path: Path) -> None:
    script = (
        POINTS
        + """
      const c = setup({ reply: () => ({ title: "Movie night", points: 5 }) });
      const ticked = { n: 2 };
      c.shadowRoot = { querySelectorAll: () => ["person.alex", "person.sam"].slice(0, ticked.n).map((value) => ({ value })), querySelector: () => (ticked.n ? { value: "mdi:pizza" } : null) };
      c._call = async (m) => { c.sent.push(m); return { title: "Movie night", points: 5 }; };
      c._wOpen = async () => {};
      const save = async (values, n = 2) => { ticked.n = n; c._hFormValues = () => ({ title: "Movie night", cost: "50", notes: "", needs_approval: true, ...values }); c._dialog = { kind: "rewards-edit", item: { id: null }, people: ["person.alex", "person.sam"] }; await c._rewardAction("w-save", { dataset: {} }); };
      await save({ title: " " }); await save({ cost: "" }); await save({ cost: "2.5" }); await save({ cost: "-3" }); await save({}, 0); await save({}); await save({}, 1);
      const saved = c.sent.splice(0);
      const give = async (values) => { c._hFormValues = () => ({ person: "person.sam", sign: "-1", points: "4", reason: " ", ...values }); c._dialog = { kind: "rewards-adjust" }; await c._rewardAction("w-adjust-save", { dataset: {} }); };
      await give({ points: "0" }); await give({});
      return [saved.map((m) => m.reward), c.sent, c.toasts];
    """
    )
    saved, sent, toasts = run(tmp_path, script)
    everybody = {"title": "Movie night", "cost": 50, "notes": None, "icon": "mdi:pizza", "people": [], "needs_approval": True}
    assert saved == [everybody, {**everybody, "people": ["person.alex"]}]
    assert sent == [{"type": "taskdragon/rewards_adjust", "person": "person.sam", "points": -4, "reason": None}]
    assert toasts == [
        "Give it a name, like Movie night", *["Say how many points it costs"] * 3, "Pick who can have it", "Added Movie night", "Added Movie night",
        "Say how many points", "Sam has 5 points",
    ]  # fmt: skip
