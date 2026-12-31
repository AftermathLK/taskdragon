# Changelog

## 1.8.0 (2026-12-31)

Points for chores, and rewards to spend them on. It's off until an administrator turns it on. The database gets two new tables and a points column for tasks; everything you have stays as it is.

- **Chores earn points.** An administrator turns it on under **⋮ → Points & rewards** and sets how many a chore is worth. Any task, project or maintenance task can have its own number. Extra points for taking a chore nobody was assigned to, or for doing one on time several times in a row, are optional.
- **Rewards that you make up**: a movie night, a later bedtime, some allowance. Each has its price, who can have it, and whether an administrator has to say yes first.
- **Asking and approving.** Administrators get a notification with **Approve** and **Decline**, and whoever asked gets the answer. The points are held while a request waits, so they can't be spent twice.
- **A history for everyone**, with where each point came from. Administrators can give or take points and take back an entry. Undoing a chore takes its points back too.
- **The right person gets the credit on a shared tablet.** A chore ticked off in somebody's column in the family view now counts for them, also in *Who did what*. With points on, the tablet asks who did it when a chore isn't assigned to one person, and **Done by…** on a phone does the same.
- **Who did what** shows the points each person earned, and a line in each bar for an even split.
- **Private lists never earn points**, and neither do shopping, packing, wishlists and single checklist items.
- **In Home Assistant**: a points sensor per person, the events `taskdragon_reward_requested` and `taskdragon_reward_redeemed`, the actions `taskdragon.adjust_points` and `taskdragon.redeem_reward`, and a `person` for `taskdragon.complete_task`.
- **Backups include it.**

## 1.7.0 (2026-12-31)

A renewal tracker for what renews, expires or has to be cancelled in time. The database gets three new tables; everything you have stays as it is.

- **A new Renewals list** for subscriptions, memberships, insurance, registrations, warranties and documents like passports. Each has its next date, how often it repeats, a price, who handles it, notes, and files or links. It's added once; hide or delete it if you don't want it, or make a private one of your own.
- **Last day to cancel.** Give something its notice period, and TaskDragon reminds you before the last day to cancel and on that day. **Keep it** or **I cancelled it** settles it, on the card or on the notification.
- **Reminders on your phone** a number of days ahead that you choose, and on the day itself for what you pay by hand. They go to whoever handles it, or to everyone in the household. Change that under the list's **⋮ → Category settings**.
- **Renewed** moves it to its next date in one tap, with Undo. Things on **autopay** move on by themselves. Every renewal is kept in the history with what it cost.
- **What it all costs** a month and a year, and how much of that is on autopay.
- **Linked to home maintenance.** A renewal can belong to an appliance or a car and shows on its page. Warranties you already entered in maintenance are listed too.
- **In Home Assistant**: a calendar with due dates and last days to cancel, sensors for renewals due in 30 days and overdue, a *needs attention* sensor, a `taskdragon_renewal_due` event and the action `taskdragon.mark_renewed`. Prices are left out of all of them.
- **Backups include it**, with its files.

## 1.6.9 (2026-12-31)

Fixes for twenty bugs found in a second review. No database changes.

**Adding things**

- **Brain Dump keeps dates and times.** *Add dentist appointment tomorrow at 3* used to lose the day. It now also understands *every Tuesday*, *the 1st of every month*, *1.5 hours* (it read 5) and the curly apostrophes iPhones type.
- **Brain Dump splits and reads names better.** *Milk and water*, *Dr. Smith* and *M&Ms* come out right, *add milk to groceries* adds Milk instead of "Milk to groceries", *Declutter 2 closets* is no longer a date in December, and *Remind Sam to…* gives the task to Sam with a capital R too.
- **A second tap while something is being saved is ignored.** On a slow connection it used to add recipe groceries, scanned parts, tasks, trips and categories twice, and log maintenance twice.
- **Typed text isn't lost.** It comes back when saving fails, and stays when something else on the card updates. A lost connection now says so instead of *[object Object]*.
- **Changing the list on a new task keeps its checklist.**
- **A wishlist link that's refused** no longer empties the form after the item was already added. The item opens so you can try another link.

**Meals**

- **A dinner you remove or move in Mealie** doesn't leave a leftovers task behind, and a note like *Eating out* isn't something to cook.
- **Prep and cook tasks you edit or delete stay that way.** The next sync used to put them back.
- **Planning a meal** adds its groceries only once Mealie has saved the meal, so trying again doesn't double them.
- **Tags that describe a recipe** (*Under 30 min*) don't turn into prep steps, and a pork stew with chicken broth tells you to thaw the pork.

**Maintenance, scanning and prices**

- **Saving a chore keeps its repeat.** *The 1st and 15th* turned into only the 1st.
- **Small UPC-E barcodes can be linked** and are found again, whichever way the phone reads them.
- **Undoing a scanned part or a completed maintenance task** also takes the part off the shopping list, and leaves stock you changed in the meantime alone.
- **Price tracking** skips used and related items, and reads *$1,299 00* as $1,299.00.
- **The maintenance calendar** shows the right dates for tasks due on the 29th, 30th or 31st, and as far ahead as you look.
- **Printed service records** continue long notes on the next page, and wrap long names.

**Settings**

- **Settings can be saved while Mealie is offline.** Only a new address or token is checked. Emptied text boxes now stay empty.
- The card's visual editor keeps the chosen categories if you change something before the list has loaded.

## 1.6.8 (2026-12-30)

- **Who did what.** A new view in the **⋮** menu shows what each person finished in a week or a month: how many, their share, roughly how much time it took and what they did most. Arrows take you back to earlier weeks and months. It counts chores, to-dos, projects and maintenance on household lists, for whoever ticked them off. A checklist counts once, with its task. Private lists, wishlists, shopping and packing are never included.
- The time comes from **Takes about (minutes)** in a task, and from the duration you enter when completing maintenance.

The database gains two columns when you update, so that the numbers stay the same after finished tasks are cleared away. Going back to 1.6.7 keeps working, but backups made with 1.6.8 can only be restored in 1.6.8 or later.

## 1.6.7 (2026-12-30)

- **Remind me ahead of time.** A phone reminder can also go out 1 day to 2 months before the due date, at the same time of day (*Also remind* in the task editor). The reminder on the due date still follows. Handy for registrations, renewals and anything you need to start early. A repeating task you finished comes back on the list on the day of its early reminder, so you can do it then and tick it off.
- **Warranty dates are on the maintenance calendar**, as an all-day event on the day an object's warranty expires.
- Fixed: tapping **Snooze** on an old reminder, after the task had been moved to a later date, could use up the new date's reminder.

The database gains two columns when you update. Going back to 1.6.6 keeps working, but backups made with 1.6.7 can only be restored in 1.6.7 or later.

## 1.6.6 (2026-12-30)

Three small additions for chores and maintenance. No database changes.

- **Done on maintenance notifications.** Tap it to log the task as done, with its usual parts, as whoever's phone it is. It does nothing if somebody already did the task. Tasks that need an NFC scan, private tasks and warranty notices don't have the button.
- **Skip this one.** A repeating task can move on to its next date without being logged as done. The button is next to Snooze (point at the task, or tap it open on a phone), and the message has Undo. The streak stays as it is, a checklist starts over, and tasks waiting for this one keep waiting.
- **Takes about … minutes** in the task editor. Shift balancing uses it to share the work fairly, and a task with a due time takes that long on the calendar. Until now only automations could set it.

## 1.6.5 (2026-12-30)

Fixes for nine bugs found in a review. No database changes.

- **Undo works on lists synced with Mealie.** An item you deleted or cleared and then brought back with Undo was removed again by the next sync. An open item now goes back to Mealie as well.
- **Names that start with a number stay whole.** *2% milk*, *7up*, *9V batteries* and *5 hour energy* used to lose the number, so 2% milk and 1% milk both ended up as extra Milk. Items already on a list aren't changed; add those again.
- **Merge import keeps every maintenance record.** When an object's or task's number had been used again since the backup, the merge left it out without saying so. It now gets the next free number, and the report tells you.
- **Snooze on a notification always brings the reminder back.** It didn't when you tapped it more than five hours after the reminder's time.
- **Monthly on day 29, 30 or 31** uses the last day of shorter months instead of skipping them.
- **Undo works for a wishlist item whose section is gone too.** It goes where the section's other items went, and a gift that the section kept secret stays secret.
- **Unarchived lists get their entities back** (to-do list and calendar) right away, not only after the next restart.
- **Moving a plain weekly task moves its repeats.** They used to jump back to the old day after the next completion. Tasks with chosen days (*every Tuesday*, *monthly on day 5*) keep them.
- **Cookie and Cookies are one item** on a shopping list, like pie and pies.

## 1.6.4 (2026-12-10)

Pantry items can have a use-by date.

- **Use-by dates.** A pantry item has an optional **Use by** date. From three days before it, the item moves to a **Use soon** group at the top of the pantry, with a badge that says how long it has left.
- **Find recipes.** With Mealie connected, each of those items has a button that lists the recipes using it. It looks through the ingredients, not just the names.
- **Use-by reminders** (off until you pick a phone in the pantry's category settings): at most one notification a day, and only when something has three days left or is at its last day.
- **Restocking clears the date.** Marking an item In stock again, scanning it or buying it off the shopping list drops the old date, and the message offers to set the new one. Undoing a scan brings the old date back.
- A new sensor, `sensor.taskdragon_pantry_use_soon`, counts them for automations.
- Database schema 8: `use_by` on pantry items. Older backups restore as before.

## 1.6.3 (2026-12-10)

Fixes for phone reminders that didn't arrive. No database changes.

- **A repeating task keeps reminding you.** A task on a schedule that wasn't ticked off used to go silent until somebody completed it. It now reminds you on every day its schedule comes round, done or not.
- **Reminders that get lost are sent again.** Home Assistant doesn't report it when a notification fails, for example while the internet is out. Android phones now confirm each task reminder; without a confirmation it's sent again after 2 and 10 minutes, and a warning is logged if it still didn't arrive. iPhones can't confirm, so theirs go out once.
- **Reminders stand out on Android.** Everything TaskDragon sends now has its own high-importance notification channel, *TaskDragon reminders*, instead of sharing the app's General one. Its sound and priority are yours to change in Android's notification settings.

## 1.6.2 (2026-12-10)

A shopping list can now remind you when you get to the store. No database changes.

- **Store reminders.** Pick a **Store** (a Home Assistant zone) in a shopping list's category settings. When someone in the household arrives there, what's left on the list goes to that person's phone, and nobody else's. Tapping the notification opens the list.
- **Not a nag.** You get at most one reminder per store every two hours, and none when the list is empty. **Not today** on the notification keeps that store quiet for you until midnight.
- **Private lists stay private.** They only remind people they're shared with, and wishlists never do.
- For automations, the new `taskdragon_store_arrival` event fires along with each reminder, except for private lists.

## 1.6.1 (2026-12-10)

A cleaner, Material-style look. No new features and no database changes.

- **Lists are rounded tiles with softer, tonal colors** taken from your Home Assistant theme, light or dark. Buttons, chips, menus and dialogs match.
- **Less in the header.** People's pictures show only on the views they filter (My Day, Family, chores and projects), and the Mealie button only when Mealie can't be reached; recipes are under **⋮ → Browse recipes**. On a phone the category's name is no longer squeezed out.
- **Quick List sections have one ⋮ menu** (rename, move up, move down, delete) instead of four buttons, and adding a task is a single line.
- **Fewer buttons on each task.** Move and Snooze appear when you point at a task or, on a phone, tap it open.
- Phone fixes: the snooze date picker no longer runs off the screen, the pantry's buttons line up, and maintenance's summary and filters take less room.

## 1.6.0 (2026-12-01)

TaskDragon now shows up in Home Assistant's own calendar, dashboards and automations, not just its card. No database changes.

- **A calendar for every household plan** (`calendar.taskdragon_*`, read-only). Due dates show on the Calendar dashboard, in calendar cards and to `calendar.get_events` and calendar triggers. Timed tasks last their estimate, repeating tasks show their coming repeats, maintenance shows next due dates and packing shows trips. Meal-plan cook and prep tasks appear on the chores calendar. Shopping and packing calendars start disabled. Pantries, wishlists and private plans get none.
- **Sensors for automations**: tasks due today and overdue, tasks left per household member, maintenance overdue and due soon, pantry items low or out, and each water softener's salt level and days left. Binary sensors turn on while tasks are overdue, maintenance needs attention, the pantry runs low or a softener's salt drops below its warning level. Only household plans count; private plans, wishlists and templates never do.
- No sensor for wishlist price alerts: a count of deals could give away a gift. The `taskdragon_price_alert` event (which already hides secret gifts) remains the way to automate on them.
- See *Calendars, sensors and binary sensors* in the reference for every entity and attribute.

## 1.5.2 (2026-11-12)

Fixes from a code review. No new features and no database changes.

- **A repeating rule can no longer freeze Home Assistant.** Rules repeat daily, weekly, monthly or yearly. Per-second, per-minute and hourly rules, and rules that can never occur (30 February), are refused when the task is saved. A rule whose start is decades back gives up instead of walking every date since.
- **Restoring the oldest backup no longer deletes it.** The safety snapshot taken before a restore used to count against the number of snapshots kept, so the one being restored could be pruned first and the restore then failed.
- **A missed backup is caught up.** If Home Assistant was restarting or busy at the scheduled minute, the day's backup is taken at the next check instead of being skipped.
- **Secret gift categories stay secret.** Deleting an occasion that holds a category hidden from you is refused. It used to remove the category and leave its gifts unsorted, where the recipient could see them.
- **Completing a maintenance task checks everything first.** A rejected completion (a negative cost, an unknown person) used to take the parts out of stock anyway. Two completions at the same moment now get their own record numbers and both come out of stock.
- **One completion, one record.** Two people ticking off the same task at once, or a reminder's Done button racing the card, logged it twice and fired `taskdragon_task_completed` twice. Two people adding the same shopping item at once now merge it as usual.
- A write interrupted at the wrong moment could block every later change until a restart. It now always leaves the database ready for the next one.

## 1.5.1 (2026-11-02)

- **Maintenance tasks can notify a phone.** The maintenance task editor has a **Phone notification** field under *Who*, with the same choices as a task's phone reminder: whoever it's assigned to, a companion-app phone or tablet, or (administrators) any `notify.*` service. It gets the task's Due soon, Overdue and Triggered notifications. Tasks without one keep using the notify service in the maintenance settings.
- **Pick an NFC tag from a list.** The maintenance task editor lists Home Assistant's tags by name. **Another tag ID…** still takes a pasted ID.
- The Brain Dump bar is hidden on maintenance, as it already was on the wishlist.
- **Wishlist quantity.** An item can be for several of the same thing (*×4* on the card). Target and paid prices are for one; spending and price-protection refunds count all of them (*$40.00 less than you paid … for all 4*).
- **Paste a product link to add it.** A link in **Add an idea**, or in the full form's name or store link, fills in the product's name and photo from the store's page (without the store's own name around it) and starts tracking that store. A store that blocks the lookup still gets a name from the link where it has one.
- Backups' `hardware_bindings_bridge` now lists the notify services that task reminders and maintenance notifications use.
- Database schema 7: `notify_target` on maintenance tasks, `quantity` on wishlist items.

## 1.5.0 (2026-11-01)

- **Phone reminders on tasks.** The task editor has a **Phone reminder** field. It lists the phones and tablets that have the Home Assistant companion app, plus "whoever it's assigned to". The reminder goes out on the due date at the time you pick, or at the due time, and again every time the task repeats. Each notification has **Done** and **Snooze 60 min** buttons that act as the person whose phone it was. Administrators can also pick any other `notify.*` service. A reminder set after its time waits for the next occurrence. One that Home Assistant couldn't send on time is dropped once it's more than six hours late.
- **Swipe away tasks.** On a phone, swipe a task right to tick it off (or un-tick it), and left to clear it off the list (deleting asks first for repeating tasks). Finished one-off tasks also get a **Clear** button. Both have Undo.
- **Wishlist categories.** An occasion can hold categories, one per person or group: Christmas → Ellie, Grandma, Stocking stuffers. Each category has its own budget, recipient and secret setting, and shares its occasion's date and countdown. The occasion's budget bar counts everything inside it. A category for a household member is hidden from that person, along with everything in it. Everything in a gift occasion's categories counts as a gift, so wall tablets cover it. Deleting a category moves its items up to the occasion.
- **A quieter header.** Search is now a magnifier button in the header instead of a permanent row; Escape closes it. On the wishlist, the Brain Dump bar is hidden and the second scan button is gone. Adding an idea and **Price check** share one row, and the tracker settings moved to the ⋮ menu.
- Making a starter section (Want to Buy, Christmas, Birthdays) secret now hides it from everyone else. It used to have no owner, so the setting had no effect. Whoever makes it secret becomes its owner.
- A **Support on Ko-fi** link in the README and on GitHub.
- Database schema 6: reminder columns on tasks, `parent_id` on wishlist sections. Older backups restore as before.

## 1.4.1 (2026-10-31)

Fixes from a security review. Nothing was exploitable without being signed in to Home Assistant, and none of it was Critical or High.

- **On-complete device actions** are stamped with the administrator who saved them and only run while that person is still an active administrator. Actions that come back through a backup restore are paused until an administrator saves the task again; the restore report and the task say so. Actions saved before this version keep working.
- **Uploads** read their form fields with a size limit, so a huge field can't exhaust Home Assistant's memory, and a document can only be attached to a service record of the same object.
- **Price tracker**: IPv6 addresses that carry an IPv4 address (NAT64, 6to4, IPv4-mapped) are judged by that address, so they can't reach your network; Teredo is refused.
- **Wishlist photos** are fetched by Home Assistant and shown through an authenticated endpoint, so viewers' browsers never contact a store (and a gift's photo stays hidden from its recipient). A product page's photo on a private or plain-http address is ignored.
- **Per-user limits**: 120 store checks, deal searches and photo downloads and 40 UPC lookups an hour, 30 Brain Dumps per ten minutes, and at most 2,000 items per wishlist.
- **Administrator-only**: the `taskdragon.run_shift_balance` service (as over WebSocket), the household recipe-import filter, and picking another conversation agent in `taskdragon.parse_brain_dump`.
- **Fixed**: person pictures and product photos never appeared. The card's style check removed every quoted `url('…')`. It now allows `http(s)` and same-origin images again and still refuses everything else, including protocol-relative `//host` addresses.
- Signed download links live 60 seconds (30 for backups) instead of 5 minutes; non-administrators no longer receive people's work-calendar entities; a malformed time in a Brain Dump action fails only that action; a deal search or feed with an unknown character set no longer stops the rest of the round; two dashboards opening a new wishlist at once, or two tabs creating a personal Quick List, no longer create duplicates; an alert can't be sent twice when "Check now" overlaps the scheduled check.
- The docs now say plainly that gift privacy doesn't extend to Home Assistant administrators, who can read backups and files.

## 1.4.0 (2026-10-31)

**Wishlist, gifts & price tracker.** A new category type (`wishlist_hoard`) for everything that isn't groceries; existing installations get a **Wishlist & Gifts** category.

- **Sections**: Want to Buy, Christmas and Birthdays to start, plus any occasion, each with an optional budget (*Spent $420 / $1,000 budget · 6 bought · 3 watching · 2 wrapped*), a date or yearly countdown, and a recipient.
- **Three tiers**: concept tags with spec notes, a target price and a **deal radar** (Slickdeals and Reddit deal searches); products tracked at up to 12 stores, with price and stock checked every few hours, history, a 30-day sparkline, the best price in green and *% below average*; and after purchase a 14- or 30-day **price-protection** watch.
- **Price extraction** runs a four-stage cascade: schema.org JSON-LD, product meta tags, built-in layouts for 14 large retailers, then an optional custom CSS selector per store (`selector@attribute`).
- **Alerts** at the target price, a new all-time low, and a drop below what you paid (*"💰 Price Drop Alert! … Claim your price adjustment!"*). They arrive as a persistent notification, through the wishlist's notify service, and as the new `taskdragon_price_alert` event.
- **In-store scan & price check**: scan a barcode for the product (UPCitemdb, then Open Food Facts), recorded online prices and one-tap store searches. Type the shelf price for a **Buy here / Cheaper online** verdict, then add to Want to Buy, add as a stealth gift, or mark **bought here**. That last one starts price protection.
- **Anti-spoiler privacy** enforced on the server: gifts are hidden from the person they're for (*🐉 1 secret gift hidden by Sam*), stealth items and sections are seen only by whoever added them, and kiosk views cover secret gifts until tapped. Alerts about secret gifts carry no details.
- **Gift pipeline** (Idea → Watching → Purchased → Shipped → Stashed → Wrapped → Gifted) with an encrypted **hiding spot** note. Portable backups carry its key (`secrets/hoard.key`).
- **7-day impulse cooldown** for bigger Want to Buy items.
- Store links can never reach your own network: only public `http(s)` addresses, every redirect re-checked, and DNS answers pointing inside the network refused.
- Database schema 5. New requirement `beautifulsoup4` (installed automatically).

## 1.3.4 (2026-10-31)

**OmniPlan is now TaskDragon.** Same integration, new name and emblem (a monochrome ouroboros dragon).

- Domain `taskdragon`: folder `custom_components/taskdragon`, services `taskdragon.*`, events `taskdragon_*`, WebSocket commands `taskdragon/*`, card `custom:taskdragon-card` (bundle `/taskdragon_static/taskdragon-card.js`), sidebar panel `/taskdragon`.
- The repository is now [AftermathLK/taskdragon](https://github.com/AftermathLK/taskdragon); the old `AftermathLK/omniplan` address redirects.
- The card header and the sidebar show the TaskDragon emblem (the `taskdragon:dragon` icon, also usable anywhere Home Assistant takes an icon).
- **Upgrading**: the first start copies the previous installation's database and documents, the config flow imports its people, schedule and Mealie connection, dashboards that still say `custom:omniplan-card` keep working, old `/omniplan` QR links still open, and old backups and Mealie `omniplan:` prep notes are still understood. See [Coming from OmniPlan?](README.md#coming-from-omniplan).

Versions below were released as OmniPlan.

## 1.3.3 (2026-10-29)

- **Docs**: new README with screenshots and a ten-minute setup, a full [user guide](docs/GUIDE.md), a [reference](docs/REFERENCE.md), an app icon and a social preview image.
- **Fix**: the default Home Maintenance category icon (`mdi:home-wrench`) doesn't exist in Material Design Icons, so it showed blank in the card and on its `todo.*` entity. New installs use `mdi:tools`, and existing plans are updated on startup.
- **Fix**: long grocery tile names no longer run under the tile's ⋯ button.
- Buttons that showed both an icon and an emoji (Scan, Add missing ingredients, timers, backup actions) now show just the icon, matching Home Assistant.

## 1.3.2 (2026-10-29)

- **Barcode scanner** for the pantry, maintenance parts and the card header: the browser's built-in reader where available and a bundled ZXing reader elsewhere, with flashlight, camera switch and manual entry. Parts get *Use* and *Restock* actions, pantry staples are marked In Stock, and new barcodes are linked in one tap with Open Food Facts suggestions.
- **Cooking view** for Mealie recipes: keep-screen-on (wake lock), ½× to 3× batch sizes, tick-off ingredients, step tracking, timers found in the instructions, notes and nutrition.
- **Portable backups**: a downloadable `.zip` (database, JSON dump, documents, checksum manifest, users and hardware bridge maps), daily rolling snapshots, the `taskdragon.create_backup` service, and verified restore with *Merge* or *Full replace*.

## 1.3.0 (2026-10-29)

- One **category dropdown** in the header replaces the tab bar; menus stay inside the screen on phones.
- **Mealie recipe browser** inside Groceries: photos (through an authenticated proxy), filters, sorting, search, one-tap *Add ingredients* that skips seasonings and in-stock pantry items, *Review*, and *Plan meal*.
- **Pantry & Excluded Spices** drawer to edit the ignored-seasonings list and mark staples in stock.
- Removed the duration and context filters ("Quick wins").
- Fix: service-record PDFs no longer count a part's cost twice.

## 1.2.0 (2026-10-28)

First public release: Quick List with sections, time-blocked chores with streaks and shift-aware assignment, shopping grid with quantity merging, Kanban projects with bills of materials, trip packing, pantry, context snoozes, blocking dependencies, Brain Dump, home maintenance with sensor triggers, NFC and QR completion, learning intervals and the water-softener salt model, two-way Mealie sync with prep timelines and leftovers, native `todo.*` entities, and server-side privacy for private lists.
