# TaskDragon reference

Services, events, the security model and how the code is organised. For day-to-day use see the [user guide](GUIDE.md).

- [Services](#services)
- [Privacy & security](#privacy--security)
- [How it fits together](#how-it-fits-together)
- [Development](#development)

## Services

All services return data when called with `response_variable`.

| Service | What it does |
| --- | --- |
| `taskdragon.parse_brain_dump` | Free text → tasks and shopping items (`dry_run: true` only parses). |
| `taskdragon.add_task` | Create a task (`plan` takes a name, id, or the plan's `todo.*` entity). |
| `taskdragon.complete_task` | Complete or re-open by `uid` or exact `summary`. `person` is who did it, if that isn't whoever runs the action; they get the credit and any points. |
| `taskdragon.snooze_task` | `time`, `person_home`, `all_home`, `weekend_dry` or `entity_state`. |
| `taskdragon.add_shopping_item` | Adds an item and merges quantities with an existing entry. |
| `taskdragon.trigger_pantry_low` | Set stock and run the item's low-stock action. |
| `taskdragon.run_shift_balance` | Run today's shift-aware assignment now. |
| `taskdragon.sync_mealie` | Sync now. |
| `taskdragon.create_trip` | Start a trip in a packing plan; repeatable items are copied onto it. |
| `taskdragon.clone_plan` | Duplicate a plan (its sections and every item that isn't part of a trip). |
| `taskdragon.reset_plan` | Un-check every item in a plan. |
| `taskdragon.complete_maintenance` | Log a maintenance task as done (`task`: id, `#3.1`, `Furnace / Replace Filter` or a unique name; optional `cost`, `duration_minutes`, `notes`). NFC-only tasks refuse. |
| `taskdragon.log_salt_level` | `fill` (with `level` or `bags`), `level` or `empty` for a water softener `object` (name, id or `#2`). |
| `taskdragon.mark_renewed` | Move a renewal to its next date (`renewal`: its id or exact title; optional `next_date`, needed for one that doesn't repeat, and `amount`). |
| `taskdragon.adjust_points` | Give somebody points, or take them away with a negative number (`person`, `points`, optional `reason`). Administrators and automations. Returns the new balance. |
| `taskdragon.redeem_reward` | Use somebody's points for a reward (`reward`: its id or name, `person`: whoever runs the action when left out). One that needs a yes becomes a request. Returns `granted`, `points` (what's left) and `entry_id`. |
| `taskdragon.create_backup` | Write a portable snapshot to `/config/backups/taskdragon/` and prune old ones (administrators; automations may call it, e.g. before an update). Returns the file name, size and row count. |

A service call made by a signed-in user (a dashboard button, a script they run, Assist) acts as that user, so it only sees household plans and that user's private lists. Calls from automations act as TaskDragon itself.

### Voice Brain Dump through Assist

```yaml
automation:
  - alias: TaskDragon brain dump by voice
    triggers:
      - trigger: conversation
        command:
          - "brain dump {text}"
          - "remind me to {text}"
          - "add {text} to the grocery list"
    actions:
      - action: taskdragon.parse_brain_dump
        data:
          text: "{{ trigger.sentence }}"
        response_variable: dump
      - set_conversation_response: >-
          Added {{ dump.results | selectattr('ok') | map(attribute='summary') | join(', ') or 'nothing' }}.
```

### Events for automations

| Event | Data |
| --- | --- |
| `taskdragon_task_completed` | `uid`, `summary`, `plan_id`, `person` (who did it), `user_name` (who is signed in), `points` (earned, 0 for none), `next_due`, `unblocked` (for private lists `summary` is `null` and `private` is `true`) |
| `taskdragon_task_unsnoozed` | `uid`, `summary`, `plan_id`, `reason`, `assigned_to` |
| `taskdragon_pantry_low` | `item_id`, `name`, `state`, `action` |
| `taskdragon_maintenance_due` | `task_id`, `object_id`, `plan_id`, `code`, `name`, `object_name`, `status` (`due_soon`, `overdue` or `triggered`), `countdown`, `assigned_to` |
| `taskdragon_maintenance_completed` | `uid` (the task id), `name`, `object`, `code`, `method` (`manual`, `nfc`, `qr`, `todo`, `service`, `auto_recovery`), `person`, `user_name`, `next_due`, `plan_id`, `points` |
| `taskdragon_barcode_action` | `barcode`, `target_type` (`pantry_item` or `maintenance_part`), `target_id`, `name`, `action` (`use_one`, `restock_qty`, `set_pantry_status`), `quantity` or `status`, `user_id` |
| `taskdragon_price_alert` | `kind` (`target`, `all_time_low` or `protection`), `item_id`, `plan_id`, `title`, `price`, `retailer`, `url`, `target_price`, `paid_price`, `savings`, `days_left` (for secret gifts everything but the ids and `kind` is `null` and `secret` is `true`) |
| `taskdragon_store_arrival` | `person`, `zone`, `zone_name`, `plan_ids`, `items` (how many things are left to get); private lists are left out, and it isn't fired when only private lists match |
| `taskdragon_renewal_due` | `renewal_id`, `plan_id`, `title`, `category`, `stage` (`ahead`, `day`, `decide` or `last_day`; the last two are about cancelling), `due_date`, `days_left`, `cancel_by`, `autopay`. Fired for each reminder, also when no phone is set to get it. |
| `taskdragon_reward_requested` | `entry_id`, `reward_id`, `title`, `cost`, `person`, `points_left`: somebody asked for a reward that needs a yes |
| `taskdragon_reward_redeemed` | the same, and `approved_by`: a reward was granted, right away or after a yes |
| `taskdragon_updated` | `plan_ids` |

For private lists, the name fields are `null` and `private` is `true`. For example, to notify the assignee when a "next time I'm home" task wakes up, trigger on `taskdragon_task_unsnoozed`.

### Calendars, sensors and binary sensors

Besides one `todo.*` entity per household plan (renewals lists have none), TaskDragon adds these entities to its **TaskDragon** device. Entity state is readable by every Home Assistant user, so private plans, wishlists and templates never count toward any of them.

**Calendars** (`calendar.taskdragon_<plan>`): one read-only calendar per household plan except pantries. They work with the Calendar dashboard, calendar cards, `calendar.get_events` and calendar triggers. Editing stays on the to-do entity and the card.

- A task with a due time is a timed event lasting its estimate (30 minutes without one); a due date alone is an all-day event. Snoozed tasks, subtasks, finished one-off tasks and items of archived trips are left out.
- A task that repeats on a calendar rule (*Weekly on Tue*) also shows its coming repeats, up to about 13 months ahead. They follow the same rule as completing it: an overdue weekly chore shows its missed day and then the repeats after today. A task that repeats *N days after it was done* only shows its current due date.
- Maintenance calendars show each task's next due date and the day each object's warranty expires. Renewals calendars show every coming date in the period you look at, and the last day to cancel, without prices. Packing calendars also show trips from their start to end date. Cook and prep tasks from Mealie meal plans are on the chores plan's calendar.
- Shopping and packing calendars start disabled; enable them under the entity's settings if you want them.

**Sensors and binary sensors** update a couple of seconds after any change and every 5 minutes (dates roll over and softener meters tick without a change):

| Entity | State | Attributes |
| --- | --- | --- |
| `sensor.taskdragon_tasks_due_today` | open tasks due today on quick lists, chore plans and projects | `tasks` (summary, plan, due, assigned_to; first 20) |
| `sensor.taskdragon_tasks_overdue` | open tasks due before today, same plans | `tasks` |
| `sensor.taskdragon_<person>_tasks_left` | one per household member: their open tasks due today or overdue | `person`, `due_today`, `overdue`, `tasks` |
| `sensor.taskdragon_<person>_points` | one per person who collects points, while points are on: their balance, without what waiting requests hold | `person`, `earned_last_7_days`, `requests_waiting` |
| `sensor.taskdragon_maintenance_overdue` | overdue maintenance tasks | `triggered`, `tasks` (overdue and triggered, worst first) |
| `sensor.taskdragon_maintenance_due_soon` | maintenance tasks due soon | `tasks` |
| `sensor.taskdragon_pantry_low_stock` | pantry items marked low or out | `low`, `out`, `items` |
| `sensor.taskdragon_pantry_use_soon` | pantry items whose use-by date is at most three days off or has passed (not those marked out) | `past_use_by`, `items` (name, use_by, days_left, plan; soonest first) |
| `sensor.taskdragon_renewals_due_in_30_days` | renewals coming up in the next 30 days | `items` (without prices) |
| `sensor.taskdragon_renewals_overdue` | renewals paid by hand, or expired documents, past their date | `items` |
| `sensor.taskdragon_<softener>_salt_level` | one per water softener: estimated salt level, % | `level`, `label`, `below_warning`, `confidence` |
| `sensor.taskdragon_<softener>_salt_days_left` | days until the salt runs out at recent water use | `days_until_refill` (until the warning level), `daily_use`, `unit`, `confidence` |
| `binary_sensor.taskdragon_tasks_overdue` | on while any household task is overdue (problem) | |
| `binary_sensor.taskdragon_maintenance_needs_attention` | on while any maintenance task is overdue or triggered | |
| `binary_sensor.taskdragon_pantry_low_stock` | on while any pantry item is low or out | |
| `binary_sensor.taskdragon_renewals_need_attention` | on while a renewal is overdue or close to its last day to cancel | `overdue`, `to_decide` |
| `binary_sensor.taskdragon_<softener>_salt_low` | on while the salt is below its warning level (unknown until the softener has a reading) | `percent`, `label`, `days_until_refill` |

Softener sensors stay unknown until the salt model has a fill or level to start from, and the days-left sensor until it has seen a few days of water use. Wishlist price alerts have no sensor, because a count of deals can give a gift away; automate on the `taskdragon_price_alert` event instead.

```yaml
# Turn the hallway light amber while chores are overdue
triggers:
  - trigger: state
    entity_id: binary_sensor.taskdragon_tasks_overdue
    to: "on"
actions:
  - action: light.turn_on
    target: { entity_id: light.hallway }
    data: { color_name: orange }
```

**Phone reminders** (the task editor's *Phone reminder*) call `notify.<service>` with `title` (the task), `message` (*Due today* or *Due at 14:30*, the repeat and the list; *Due in 14 days (Jan 13)* or *Due tomorrow* for one sent `remind_days_before` days ahead) and companion-app `data`: `tag: taskdragon-task-<uid>` (a newer reminder replaces an older one), `url` / `clickAction` (`/taskdragon?task=<uid>`, which opens the task) and two `actions`, `TASKDRAGON_DONE_<uid>` and `TASKDRAGON_SNOOZE_<uid>`. TaskDragon listens for `mobile_app_notification_action` and completes or snoozes the task (60 minutes) as the user whose phone sent it, provided that user can see the task's list. On Android the `data` also has `channel`, `importance` and `priority` (its own high-importance channel) and `confirmation: true`; without a `mobile_app_notification_received` event from that phone, the reminder is sent again after 2 and 10 minutes with `alert_once`, and a warning is logged after 15. The phone list comes from `mobile_app` config entries whose `notify.mobile_app_<device>` service exists. For maintenance, a task's **Phone notification** (a phone, `assigned`, or for administrators any `notify.*` service) gets its Due soon / Overdue / Triggered notifications; tasks without one use the `notify.*` service in the plan's **Settings** (administrators). Those notifications have one action, `TASKDRAGON_MAINT_DONE_<task_id>`, which completes the task with its usual parts as the user whose phone sent it, if that user can see the plan and the task is still due soon, overdue or triggered. Private tasks, NFC-only tasks and warranty notices don't have it. Or build your own automation on `taskdragon_maintenance_due`.

**Store reminders** (a shopping list's *Store*, stored as `zone_entity_id` in the list's settings) go out when a household member is added to that zone's `persons` attribute, to the companion-app phones of that person. Nothing is sent while Home Assistant is starting. The `data` has `tag: taskdragon-store-<zone>` (a newer reminder replaces an older one), `url` / `clickAction` (`/taskdragon?plan=<plan_id>`, which opens the list) and one action, `TASKDRAGON_STORE_MUTE_<zone>`, which keeps that zone quiet until midnight for whoever tapped it. Otherwise a person is reminded about a zone at most every two hours.

**Use-by reminders** (a pantry's `use_by_target`, which is `assigned` for everyone or a `notify.*` service, and `use_by_time`, in its settings) go out once a day at that time, when an item has exactly three days left or none. The `data` has `tag: taskdragon-useby-<plan_id>` and `url` / `clickAction` (`/taskdragon?plan=<plan_id>`).

**Renewal reminders** go to a renewal's `remind_target`, or its list's `renew_target` (`assigned`, a `notify.*` service, or `off`), at the list's `renew_time`. The `data` has `tag: taskdragon-renewal-<id>`, `url` / `clickAction` (`/taskdragon?renewal_plan=<plan_id>&renewal=<id>`) and, where they apply, the actions `TASKDRAGON_RENEW_DONE_…`, `TASKDRAGON_RENEW_KEEP_…` and `TASKDRAGON_RENEW_STOP_…`, each ending in `<yyyymmdd>_<id>`. The date is the due date the notification was about, so an old notification can't renew something twice. They act as the user whose phone sent them.

**Reward requests** go to the companion-app phones of the household's administrators, and the answer to the phones of whoever asked, unless that's turned off in the points settings. The `data` has `url` / `clickAction` (`/taskdragon?rewards=1`, which opens the rewards) and, for a request, the actions `TASKDRAGON_REWARD_OK_<entry_id>` and `TASKDRAGON_REWARD_NO_<entry_id>`. They act as the user whose phone sent them, who has to be an administrator. If no household member is an administrator with a phone, nobody is notified.

## Privacy & security

- **Private lists are filtered on the server.** A private category, including each user's "My Quick List", is returned only to its owner and the household members it's explicitly shared with. Every WebSocket command checks each plan, task, section, trip, pantry or BOM id it's given against the signed-in user before doing anything. Ids the user can't see answer `not_found`, exactly like ids that don't exist. Administrators get no back door through the API. Private lists have no `todo.*` or `calendar.*` entity and never count toward TaskDragon's sensors, because entity state is readable by every Home Assistant user, and bus events for them carry no task text.
- **Admin-only changes**: deleting a household category (`taskdragon/delete_plan`), listing Mealie shopping lists and running shift balancing use Home Assistant's `require_admin`. Changing routing roles, Mealie links, archiving, or making a household list private also need an administrator (or the list's creator). Owners delete their own private lists with `taskdragon/delete_private_plan`. Tab order, hidden tabs and collapsed sections are per-user preferences.
- **Mealie credentials** live in the config entry's `data` (`.storage/core.config_entries`; protected by file permissions, not encrypted), never in options, entity attributes, WebSocket payloads or the card. The card receives a sync status and, in the recipe browser, recipe names, categories and Mealie links, but never the token. Recipe photos are fetched by Home Assistant and passed to the card through an authenticated endpoint (`/api/taskdragon/mealie_image/…`), so they work away from home. That endpoint only accepts recipe ids, only passes through real image types up to 3 MB, and serves them with `nosniff` and a sandboxing CSP. All Mealie traffic goes from Home Assistant's own HTTP session, with a 10-second timeout, no redirects (so the token is never replayed to another host), percent-encoded path segments and validated recipe slugs. Error messages and logs never contain the URL, the token or response bodies. Upgrading from 1.0 moves an existing token out of options automatically.
- **Diagnostics** (Settings → Devices & services → TaskDragon → ⋮ → Download diagnostics) contain settings and counts only; the token, URLs, user ids, calendars and private list names are `**REDACTED**`.
- **SQL**: every value is a `?` parameter. The only text spliced into SQL is table and column names, which must appear in the schema allow-list (for a backup restore, in the live database's own schema). A unit test fails the build if an f-string or `%` formatting builds SQL anywhere in the integration.
- **XSS**: the card renders through an escape-by-default `html` tagged template (the same model as Lit's bindings). Every interpolated value is HTML-escaped unless it is itself trusted template output, and an allow-list sanitizer then strips any element or attribute TaskDragon doesn't use (scripts, `on*` handlers, `javascript:` links) before anything reaches the live page. Links are only ever `http(s)`, both when stored and when rendered.
- **Undo** data stays on the server behind single-use tokens tied to your user, so a client can never "restore" records into someone else's list.
- **Barcodes**: lookups, links and scan actions go through the same per-plan checks. A barcode linked to something in a list you can't see behaves like an unknown code, the pickers only list what you can see, and you can't re-link someone else's private item. The camera feed never leaves the phone; only the decoded number goes to Home Assistant. For unknown retail codes Home Assistant asks Open Food Facts about that number only (no account, no household data, 4-second timeout, no redirects, 512 KB cap, answers cached). An administrator can switch that lookup off in Settings.
- **Backups**: listing, creating, downloading, deleting and restoring backups is administrator-only, over WebSocket (`require_admin`) and HTTP (`/api/taskdragon/backup/…`, which also accepts short-lived signed paths so downloads save natively in the Companion apps). Uploads stream to disk with a 1 GB cap, and the small form fields of every upload are read with a size limit. Signed download links (`auth/sign_path`) live 60 seconds, 30 for backups. Zip members are read by exact name with size limits, so nothing is ever extracted to a path taken from the archive. Restored table and column names are checked against the live schema before they reach SQL, and values must be plain scalars. A backup holds the whole household's data, including private lists and people's names, so keep the file somewhere safe.
- **Wishlist and gifts**: anti-spoiler rules are applied on the server for every read and write. A gift for a household member is left out of everything sent to the Home Assistant user linked to that person (the board, scans, item sheets, history), unless that user added it. Stealth items and sections go only to the user who added them, and only that user can change their stealth setting (a starter section has no owner until someone makes it secret). Categories (`parent_id`, one level deep) are hidden whenever their occasion is, and a hidden category of a visible occasion is announced as a count under the occasion. Hidden items come back as anonymous counts per buyer, and any command naming one answers `not_found`. Kiosk masking is an extra, client-side cover on shared screens. Hiding-spot notes are encrypted at rest with Fernet (`cryptography`, part of Home Assistant). The key is `.storage/taskdragon_hoard.key` (owner-only permissions), portable backups carry it as `secrets/hoard.key` with a checksum, and a restore re-encrypts notes under the local key. Wishlists get no `todo.*` entity, and price-alert notifications and events for secret gifts carry no title, price or store. Tracker settings can be changed by administrators only. Product photos are fetched by Home Assistant through the guarded client and served from `/api/taskdragon/hoard_image/<item>` (authenticated, gift rules applied, only PNG/JPEG/GIF/WebP recognized by their bytes, 3 MB at most, cached), so viewers' browsers never contact a store. The anti-spoiler rules are not a boundary against administrators: portable backups hold every gift together with the hiding-spot key, and administrators can read Home Assistant's files.
- **Price tracker network access**: store pages, deal feeds and UPC lookups go through one guarded client. It allows only `http`/`https` on ports 80 and 443 and no credentials in URLs, and refuses names like `localhost` or `*.local` and literal private, loopback, link-local and CGNAT addresses. A DNS resolver inside the connection drops non-public answers, so DNS rebinding can't reach the LAN either. Redirects are followed manually (at most five), each one re-checked. Requests time out after 10 seconds, read at most 4 MB of pages (1 MB of feeds and JSON), keep no cookies and wait 3 seconds between requests to the same host. Pages are parsed with BeautifulSoup's pure-Python parser in the executor, and scripts never run. RSS with a DTD or entities is refused. IPv6 forms that carry an IPv4 address (IPv4-mapped, 6to4, NAT64 `64:ff9b::/96` and `64:ff9b:1::/48`) are judged by that IPv4 address, and Teredo is refused. Custom price selectors are validated CSS of at most 300 characters; free-form regular expressions aren't accepted, because a slow pattern could stall the parser. Each user can start at most 120 fetches (store checks, deal searches, photo downloads) and 40 UPC lookups an hour, a wishlist holds at most 2,000 items, and the per-store bookkeeping is capped. Sent out: only the page address, the deal search words and the barcode digits.
- **Renewals**: renewals and their documents go through the same per-plan checks, on every command, upload and download. A link to a maintenance object on a list you can't see isn't shown to you. Sensors, calendars and events never carry a price, and events for private lists no title.
- **Points and rewards**: only administrators can change the settings, rewards and what a task is worth, answer requests, and give, take or take back points. Everybody else can ask for a reward for themselves and withdraw their own request. All of that is checked on the server, and a balance is checked again in the same database transaction that spends it. A Home Assistant user that isn't linked to a person counts as a shared screen: it can ask for anybody, and never gets a reward without a yes. The rest rests on trust: any member can add chores to a household list, tick off anything on it, and say that somebody else did it. Everybody in the household sees the balances and the history. Private lists never earn points, and what was done on a list that became private later isn't named to others. The sensors only carry numbers.
- **Maintenance**: objects, tasks, parts and documents go through the same per-plan access checks as everything else, including the upload, download and PDF endpoints (`/api/taskdragon/…`, Home Assistant authentication required). The card opens files through short-lived signed URLs. Uploads are accepted by their content (magic bytes), not their name or claimed type. Anything outside the allowed types is refused, filenames are sanitized, and files are served with `nosniff` and a sandboxing CSP. Only administrators can set a task's on-complete service call or a plan's notify service, because both run with Home Assistant's privileges. A task's phone reminder, and a maintenance task's phone notification, can be aimed by anyone at a companion-app phone or at "whoever it's assigned to"; other `notify.*` services need an administrator. Reminder buttons act as the phone's user and are ignored for lists that user can't see. An on-complete action is stamped with the administrator who saved it and only runs while that user is still an active administrator; actions that arrive through a backup restore are paused until an administrator opens the task and saves it again (the restore report says how many). Reorder and document links must be `http(s)`.

## How it fits together

```
custom_components/taskdragon/
├── __init__.py        setup/unload, static path + extra JS module, sidebar panel
├── config_flow.py     household → per-person shifts → Mealie → schedule (also the options flow)
├── coordinator.py     timers, state listeners, shift balancing, weekend weather, Mealie sync, leftovers
├── planner.py         all task rules: completion + audit log, recurrence, dependencies, snoozes, pantry, BOM,
│                      quick-list sections, trips, access control, undo tokens, per-user preferences
├── database.py        aiosqlite schema + migrations (plans, tasks, sections, trips, task_dependencies,
│                      completion_logs, pantry_items, snooze_rules, bom_items, item_history, user_prefs, barcode_mappings,
│                      hoard_sections, hoard_items, tracked_item_urls, price_history, hoard_deals, renewals, renewal_events, renewal_documents, rewards, point_entries, …)
├── todo.py            one native TodoListEntity per household plan
├── calendar.py        one read-only CalendarEntity per household plan (events from calendar_feed.py)
├── calendar_feed.py   task, repeat, maintenance, renewal and trip events for the calendars
├── sensor.py          household counts, per-person tasks left, softener salt level and days left
├── binary_sensor.py   overdue / attention / low-stock / salt-low problem flags
├── household_stats.py the household snapshot behind the sensors (household plans only)
├── entity.py          shared device info, stats-driven entities, per-person / per-softener entity groups
├── websocket_api.py   taskdragon/* commands (each with an access guard) + per-user taskdragon/subscribe
├── diagnostics.py     redacted diagnostics download
├── services.py        taskdragon.* services
├── brain_dump.py      LLM prompt + JSON validation, deterministic rules fallback
├── mealie_client.py   async Mealie REST client (v2 household routes, v1 group fallback)
├── recipes.py         recipe summaries and the seasoning / pantry import filter
├── recipe_browser.py  cached recipe list, image cache, recipe → groceries and meal planning
├── units.py           quantity parsing, unit normalization/merging, aisle categorization
├── kitchen.py         prep-rule discovery, leftover naming, ingredient lines
├── dependencies.py    blocking-dependency resolution and cycle detection
├── recurrence.py      RRULE and rolling recurrence
├── reminders.py       phone reminders: when one is due, its text and its Done / Snooze buttons
├── store_nudges.py    store reminders: who arrived, quiet times and the notification
├── use_by.py          pantry use-by dates: what to use up soon and the daily reminder
├── shift_balance.py   PRN / shift-aware assignment
├── snooze.py          context-snooze rule evaluation
├── maintenance.py     intervals, seasons, trigger state machines, status, Weibull/EWA learning,
│                      salt scales and estimates, spend reports, templates, battery fleet
├── maintenance_manager.py   objects, tasks, parts, documents, completions, NFC, salt learning, board views
├── maintenance_runtime.py   HA glue: state + tag events, zone-gated notifications, document files
├── maintenance_ws.py  taskdragon/maint_* WebSocket commands
├── renewals.py        renewal dates, costs, last days to cancel, reminder stages, wording and buttons
├── renewal_manager.py renewals, their history and documents, autopay roll-over, reminders, undo
├── renewal_ws.py      taskdragon/renewal_* WebSocket commands
├── points.py          what earns points, bonuses, wording and buttons of reward requests
├── rewards_manager.py points settings, balances, rewards, requests, corrections, undo
├── rewards_ws.py      taskdragon/rewards_* WebSocket commands
├── http_views.py      document upload/download, service-record PDF, Mealie image proxy, backup download/restore
├── barcodes.py        GTIN normalization (UPC-A/E, EAN), Open Food Facts response parsing, name matching
├── barcode_manager.py barcode → pantry item / part links, lookups, use / restock / stock actions with undo
├── barcode_ws.py      taskdragon/barcode_* WebSocket commands
├── openfoodfacts.py   cached, size-capped Open Food Facts product lookups
├── backup_manager.py  portable zip export, users / hardware bridge maps, verified replace / merge restore, snapshots
├── backup_ws.py       taskdragon/backup_* WebSocket commands (administrators)
├── hoard.py           wishlist sections and items, anti-spoiler masking, store links, price checks, alerts,
│                      price protection, deal radar, in-store scans, encrypted hiding spots
├── hoard_ws.py        taskdragon/hoard_* and taskdragon/scan_price_check WebSocket commands
├── price_tracker.py   guarded HTTP client (public addresses only), JSON-LD / meta / retailer / custom-selector
│                      price extraction, Slickdeals + Reddit deal feeds, UPCitemdb lookups
├── migration.py       carries an installation over from the integration's former name (OmniPlan)
├── qr.py              QR-code encoder (Reed–Solomon, byte mode)
├── pdf.py             minimal PDF table writer
└── frontend/
    ├── taskdragon-card.js   zero-dependency card, panel and card editor (escape-by-default rendering)
    └── vendor/            ZXing barcode reader (Apache-2.0), loaded only where the browser has no BarcodeDetector
```

The modules that hold the logic (`planner`, `database`, `units`, `dependencies`, `recurrence`, `shift_balance`, `snooze`, `kitchen`, `brain_dump`, `maintenance`, `maintenance_manager`, `qr`, `pdf`, `recipes`, `recipe_browser`, `barcodes`, `barcode_manager`, `backup_manager`, `migration`, `hoard`, `price_tracker`, `reminders`, `store_nudges`, `use_by`, `renewals`, `renewal_manager`, `points`, `rewards_manager`) don't import Home Assistant, which is why most of the behaviour can be unit-tested without it.

The database file and the `taskdragon_docs` folder are included in Home Assistant backups because they live in `.storage`, and so are the portable snapshots in `backups/taskdragon/`. Deleting the integration leaves them all in place.

`frontend/vendor/zxing-library-0.23.0.min.js` is the unmodified UMD build of [`@zxing/library`](https://github.com/zxing-js/library) 0.23.0, © ZXing authors, under the Apache License 2.0 (`frontend/vendor/zxing-library-LICENSE.txt`).

## Development

```bash
pip install -r requirements_test.txt
pytest tests          # pure logic, no Home Assistant needed
pytest tests_ha       # end-to-end against a real HA core (pytest-homeassistant-custom-component)
```

`tests_ha/conftest.py` contains two Windows-only shims (the proactor event loop's socket pair, and aiodns). On Linux CI the Home Assistant test plugin's socket guard stays fully active.
