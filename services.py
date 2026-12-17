"""Business logic for the grocery app.

Routes in app.py stay thin: they read the request, call a function here,
and render a template. Keeping the rules here means they can be tested
without a browser and reused by later stages.

Every function that changes data commits (or rolls back) its own
transaction, so related changes either all happen or none do.
"""

import re
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta

from sqlalchemy.exc import IntegrityError

import receipts
import restock
import route_order
import store_finder
from text_cleaning import singular, singular_words, tidy_text

from models import (
    TRIP_ACTIVE,
    TRIP_COMPLETED,
    AisleMapping,
    AppSetting,
    ReceiptAlias,
    ReceiptImport,
    ReceiptLine,
    Item,
    NudgeSnooze,
    PurchaseHistory,
    SectionOrder,
    Store,
    Trip,
    TripItem,
    db,
    utc_now,
)

MAX_NAME_LENGTH = 100

# Shown when a double-tap or a second open tab got there first. Nothing
# was saved by this request, and the other request's change is intact.
TRY_AGAIN_MESSAGE = "That changed while you were tapping. Please check the list and try again."

# SQLite stores ids as 64-bit numbers. A bigger id in a URL can't exist,
# and asking SQLite for one raises OverflowError, so we check first.
LARGEST_POSSIBLE_ID = 2**63 - 1

# Used by the category dropdown when editing a staple, and by
# guess_category() for new items. Also the default order the Trip list is
# grouped in when a store's aisles aren't known yet: roughly the order you
# meet these sections walking through a typical store.
CATEGORIES = [
    "Produce",
    "Dairy",
    "Meat",
    "Frozen",
    "Bakery",
    "Pantry",
    "Snacks",
    "Drinks",
    "Household",
    "Personal Care",
    "Other",
]


class GroceryError(Exception):
    """A problem we can explain to the user in plain words.

    The app shows the message instead of crashing (see app.py).
    """


class ConflictError(GroceryError):
    """Another request (a double-tap, or a second phone) changed the same data first."""


@contextmanager
def saving_changes(message_if_conflict):
    """Run a block of database changes as one transaction.

    Usage:
        with saving_changes("Milk is already on your trip."):
            ...make changes...

    Everything inside the block is committed together at the end. If the
    database refuses because one of its rules was broken (IntegrityError),
    nothing is saved and the user sees `message_if_conflict` instead.
    That happens when two requests race each other, e.g. a double-tap.

    The error can be raised at commit OR earlier (SQLAlchemy sends changes
    to the database whenever it needs to), so the whole block is covered.
    """
    try:
        yield
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise ConflictError(message_if_conflict)
    except Exception:
        # Any other stop (e.g. a GroceryError raised inside the block) also
        # throws away the half-made changes, so they can't be saved later.
        db.session.rollback()
        raise


def retry_once_if_conflict(action):
    """Run action(); if another phone got there first, run it once more.

    The second run sees what the other phone did (say, Milk is now on the
    trip) and answers sensibly ("Milk is already on your trip.") instead of
    showing an error for something that actually worked.
    """
    try:
        return action()
    except ConflictError:
        db.session.expire_all()  # forget what we read before; read it fresh
        return action()


class TripAlreadyFinished(Exception):
    """Used inside finish_trip only: another request finished the trip first."""


def get_row(model, row_id):
    """Look up a row by id, or return None if there is no such row."""
    if row_id is None or not 0 < row_id <= LARGEST_POSSIBLE_ID:
        return None
    return db.session.get(model, row_id)


# ---------------------------------------------------------------------------
# Item names
# ---------------------------------------------------------------------------


def clean_display_name(raw_name):
    """Tidy up a typed item name, or raise GroceryError if it isn't usable.

    Keeps the user's capitalisation, but trims the ends and turns runs of
    spaces into one space ("  Oat   Milk " -> "Oat Milk").
    """
    name = tidy_text(raw_name)
    if not name:
        raise GroceryError("Please type an item name.")
    if len(name) > MAX_NAME_LENGTH:
        raise GroceryError(
            f"That name is too long. Please use {MAX_NAME_LENGTH} characters or fewer."
        )
    return name


def normalize_name(raw_name):
    """The matching key for an item: "  MILK " and "milk" both become "milk".

    Accepts a raw, untidied name (it tidies it first).

    casefold() is a stronger lower() that also handles letters like the
    German "ß". NFKC treats look-alike characters (e.g. full-width
    letters) as the same letter.
    """
    name = clean_display_name(raw_name)
    return unicodedata.normalize("NFKC", name).casefold()


def get_item(item_id):
    """An item by id, or a friendly error if it doesn't exist."""
    item = get_row(Item, item_id)
    if item is None:
        raise GroceryError("That item no longer exists.")
    return item


def find_item_by_name(raw_name):
    """Return the Item matching this name (ignoring case/spaces), or None."""
    return Item.query.filter_by(normalized_name=normalize_name(raw_name)).first()


# ---------------------------------------------------------------------------
# Trips
# ---------------------------------------------------------------------------


def get_active_trip():
    """The current shopping trip, or None if there isn't one."""
    return Trip.query.filter_by(status=TRIP_ACTIVE).first()


def get_or_create_active_trip():
    """Return the active trip, starting a new one if needed.

    Does not commit: the caller commits together with whatever it is
    adding to the trip, so we never leave an empty trip behind by accident.
    """
    trip = get_active_trip()
    if trip is None:
        trip = _start_trip(utc_now())
        _add_due_items_if_wanted(trip)
    return trip


def _start_trip(now):
    """A new, empty active trip (not committed). Every new trip starts here."""
    trip = Trip(status=TRIP_ACTIVE, started_at=now)
    db.session.add(trip)
    db.session.flush()  # Gives the trip an id we can use right away.
    return trip


def _add_due_items_if_wanted(trip):
    """If I ticked "Add these to each new trip automatically" in Pantry, put
    what's probably running low on this new trip. Off unless I turn it on.
    (Suggestions already leave out anything on the trip, e.g. carried over.)"""
    if not setting_is_on(AUTO_ADD_DUE):
        return
    for suggestion in get_restock_suggestions():
        db.session.add(TripItem(trip_id=trip.id, item_id=suggestion["item"].id, added_at=trip.started_at))
    db.session.flush()


# A trip with no activity for this long counts as over, even if Finish trip
# was never tapped (forgetting is easy). Long enough for one shopping run.
STALE_TRIP_AFTER = timedelta(hours=12)


def last_activity(trip):
    """The latest moment anything happened on this trip."""
    moments = [trip.started_at]
    for trip_item in trip.trip_items:
        moments.append(trip_item.added_at)
        moments.append(trip_item.checked_at)
    return max(moment for moment in moments if moment is not None)


def trip_is_stale(trip, now=None):
    """True for a trip left open with nothing happening for STALE_TRIP_AFTER."""
    now = now or utc_now()
    return now - last_activity(trip) > STALE_TRIP_AFTER


def _finish_old_trip_if_already_bought(item, now=None):
    """If this item was bought on a trip that was left open for ages, finish
    that trip first, so the item can go on a new one. Returns a message
    ("" if nothing was done).

    Without this, forgetting to tap Finish would leave Milk stuck as
    "bought" forever: it couldn't go back on the list.
    """
    trip = get_active_trip()
    if trip is None:
        return ""
    trip_item = find_trip_item(trip, item)
    if trip_item is None or not trip_item.is_checked or not trip_is_stale(trip, now):
        return ""
    started = trip.started_at
    finish_trip(trip.id, carry_over_unchecked=True, now=now)
    return f"Finished your trip from {started:%b} {started.day} (it was still open). "


def find_trip_item(trip, item):
    """The row for this item on this trip, or None."""
    if trip is None:
        return None
    return TripItem.query.filter_by(trip_id=trip.id, item_id=item.id).first()


def _put_item_on_trip(item):
    """Make sure the item is on the active trip. Returns a message."""
    had_a_trip = get_active_trip() is not None
    trip = get_or_create_active_trip()
    trip_item = find_trip_item(trip, item)
    if trip_item is None:
        db.session.add(TripItem(trip_id=trip.id, item_id=item.id, added_at=utc_now()))
        return f"Added {item.display_name} to your trip."
    if not had_a_trip and not trip_item.is_checked:
        # The new trip's automatic additions (see _add_due_items_if_wanted)
        # already included it: from my point of view, it was just added.
        return f"Added {item.display_name} to your trip."
    if trip_item.is_checked:
        return f"You already bought {item.display_name} on this trip."
    return f"{item.display_name} is already on your trip."



# ---------------------------------------------------------------------------
# Adding items
# ---------------------------------------------------------------------------


def should_add_to_trip(page, as_staple, also_to_trip=False):
    """Decide whether a newly typed item goes on the shopping list.

    - From Trip: always (that's why I'm typing it there).
    - From Pantry: one-off items, because a one-off item has no other
      place to live. Staples typed in Pantry just get saved, unless I
      ticked "Add to trip too" (also_to_trip).
    """
    return page == "trip" or not as_staple or also_to_trip


def add_item(raw_name, as_staple, add_to_trip):
    """Add an item by name. Returns (item, message for the user).

    Never creates a duplicate: if an item with the same name already
    exists, that item is reused. Adding something as a staple promotes an
    existing one-off item; adding a staple as a one-off never demotes it.
    """
    display_name = clean_display_name(raw_name)
    note = ""
    existing = find_item_by_name(display_name)
    if existing is not None and add_to_trip:
        note = _finish_old_trip_if_already_bought(existing)
    messages = [note] if note else []
    with saving_changes(TRY_AGAIN_MESSAGE):
        item = find_item_by_name(display_name)
        if item is None:
            item = Item(
                display_name=display_name,
                normalized_name=normalize_name(display_name),
                category=guess_category(display_name),
                is_staple=as_staple,
            )
            db.session.add(item)
            db.session.flush()  # Gives the item an id for the trip below.
            if as_staple:
                messages.append(f"Added {item.display_name} to your pantry.")
        elif as_staple and not item.is_staple:
            item.is_staple = True
            messages.append(f"{item.display_name} is now a staple.")
        elif as_staple:
            messages.append(f"{item.display_name} is already in your pantry.")

        if add_to_trip:
            messages.append(_put_item_on_trip(item))

    return item, " ".join(message.strip() for message in messages)


def mark_running_low(item_id):
    """Pantry's "Running low" button: put a staple on the active trip."""
    item = get_item(item_id)
    note = _finish_old_trip_if_already_bought(item)

    def put_on_trip():
        with saving_changes(TRY_AGAIN_MESSAGE):
            return _put_item_on_trip(item)

    return note + retry_once_if_conflict(put_on_trip)


# ---------------------------------------------------------------------------
# Editing the pantry
# ---------------------------------------------------------------------------


def update_staple(item_id, raw_name, category):
    """Rename a staple and/or change its category."""
    item = get_item(item_id)
    if category not in CATEGORIES:
        raise GroceryError("Please pick a category from the list.")

    display_name = clean_display_name(raw_name)
    key = normalize_name(display_name)
    other = Item.query.filter(Item.normalized_name == key, Item.id != item.id).first()
    if other is not None:
        raise GroceryError(f"You already have an item called {other.display_name}.")

    with saving_changes(f"You already have an item called {display_name}."):
        item.display_name = display_name
        item.normalized_name = key
        item.category = category
    return item


def remove_staple(item_id):
    """Take an item out of the Pantry.

    The item row is kept (as a non-staple) so its purchase history and
    autocomplete suggestion survive. If it's on the current trip it stays
    there; I can remove it from the trip separately.
    """
    item = get_item(item_id)
    item.is_staple = False
    db.session.commit()
    return item


def restore_staple(item_id):
    """Undo "Remove from pantry": make the item a staple again."""
    item = get_item(item_id)
    item.is_staple = True
    db.session.commit()
    return f"{item.display_name} is back in your pantry."


def put_back_on_trip(item_id):
    """Undo "Remove from trip": put the item back on the active trip."""
    item = get_item(item_id)

    def put_on_trip():
        with saving_changes(TRY_AGAIN_MESSAGE):
            return _put_item_on_trip(item)

    return retry_once_if_conflict(put_on_trip)


# ---------------------------------------------------------------------------
# Shopping: check off, undo, remove, finish
# ---------------------------------------------------------------------------


def _get_editable_trip_item(trip_item_id):
    """A trip item that can still be changed, i.e. on the active trip."""
    trip_item = get_row(TripItem, trip_item_id)
    if trip_item is None:
        raise GroceryError("That item is no longer on your trip.")
    if trip_item.trip.status != TRIP_ACTIVE:
        raise GroceryError("That trip is already finished.")
    return trip_item


# Two phones can tap at the same moment: one checks Milk off while the
# other finishes the trip, say. So every change below starts with a GUARDED
# write: "change this row only if it is still in the state I expect, and
# still on the active trip". The database answers how many rows changed:
#   1 -> we won; our transaction now holds the database's write lock, so
#        nobody else can change the trip until we commit, and anything we
#        read from here on is up to date.
#   0 -> another request got there first; _explain_lost_race() says what.


def _on_active_trip():
    """SQL condition: "this trip item belongs to the active trip"."""
    return TripItem.trip_id.in_(db.select(Trip.id).where(Trip.status == TRIP_ACTIVE))


def _explain_lost_race(trip_item_id):
    """A guarded write changed nothing: find out why.

    Raises a GroceryError if the item is gone or its trip is finished.
    Otherwise (another tap did the same thing already) returns the item,
    because the result is what was wanted.
    """
    db.session.rollback()
    db.session.expire_all()
    trip_item = get_row(TripItem, trip_item_id)
    if trip_item is None:
        raise GroceryError("That item is no longer on your trip.")
    if trip_item.trip.status != TRIP_ACTIVE:
        raise GroceryError("That trip is already finished.")
    return trip_item


def check_off(trip_item_id, now=None):
    """Mark an item as bought and record the purchase.

    Safe to call twice, or from two phones at once: only one call can
    change the row, and the UNIQUE rule on PurchaseHistory.trip_item_id
    makes a duplicate purchase impossible anyway.
    """
    now = now or utc_now()
    trip_item = _get_editable_trip_item(trip_item_id)  # friendly errors first
    if trip_item.is_checked:
        return trip_item

    changed = (
        TripItem.query.filter(
            TripItem.id == trip_item_id, TripItem.is_checked.is_(False), _on_active_trip()
        ).update({"is_checked": True, "checked_at": now}, synchronize_session=False)
    )
    if changed == 0:
        return _explain_lost_race(trip_item_id)

    # Read the store only now (see above), so it's the store chosen at this
    # moment; switching stores later must not change where this was bought.
    store_id = db.session.execute(
        db.select(Trip.store_id).where(Trip.id == trip_item.trip_id)
    ).scalar()
    from_receipt = _receipt_purchase_same_day(trip_item.item_id, now)
    if from_receipt is not None:
        # I already scanned a receipt with this on it, that day: it's the
        # same purchase, so link it to this check-off instead of adding a
        # second one.
        from_receipt.trip_item_id = trip_item_id
    else:
        db.session.add(
            PurchaseHistory(
                item_id=trip_item.item_id,
                store_id=store_id,
                trip_item_id=trip_item_id,
                purchased_at=now,
            )
        )
    try:
        db.session.commit()
    except IntegrityError:
        # Another request recorded this purchase first: same result.
        db.session.rollback()
    db.session.expire_all()
    return get_row(TripItem, trip_item_id)


def undo_check_off(trip_item_id):
    """Reverse an accidental check-off.

    The purchase record is deleted, because it was a mistake, not a real
    purchase. Leaving it in would distort later purchase predictions.
    """
    trip_item = _get_editable_trip_item(trip_item_id)
    if not trip_item.is_checked:
        return trip_item

    changed = (
        TripItem.query.filter(
            TripItem.id == trip_item_id, TripItem.is_checked.is_(True), _on_active_trip()
        ).update({"is_checked": False, "checked_at": None}, synchronize_session=False)
    )
    if changed == 0:
        return _explain_lost_race(trip_item_id)
    purchase = PurchaseHistory.query.filter_by(trip_item_id=trip_item_id).first()
    if purchase is not None:
        confirming_line = _receipt_line_confirming(purchase)
        if confirming_line is not None:
            # A receipt I saved confirms this purchase: keep it, just no
            # longer as this check-off, and let the receipt line own it.
            purchase.trip_item_id = None
            confirming_line.purchase_id = purchase.id
        else:
            db.session.delete(purchase)
    db.session.commit()
    db.session.expire_all()
    return get_row(TripItem, trip_item_id)


def item_id_on_trip_row(trip_item_id):
    """Which item a trip row is for (None if the row is gone)."""
    trip_item = get_row(TripItem, trip_item_id)
    return trip_item.item_id if trip_item else None


def remove_from_trip(trip_item_id):
    """Take an unbought item off the current trip."""
    trip_item = _get_editable_trip_item(trip_item_id)
    if trip_item.is_checked:
        raise GroceryError("Undo the check-off first, then remove it.")
    name = trip_item.item.display_name

    # Only an UNBOUGHT item on the active trip may be deleted: deleting a
    # bought one would leave its purchase without a way to undo it.
    deleted = (
        TripItem.query.filter(
            TripItem.id == trip_item_id, TripItem.is_checked.is_(False), _on_active_trip()
        # "fetch": also forget the deleted row in this session's memory.
        ).delete(synchronize_session="fetch")
    )
    if deleted == 0:
        current = _explain_lost_race(trip_item_id)
        if current.is_checked:
            raise GroceryError("Undo the check-off first, then remove it.")
    db.session.commit()
    db.session.expire_all()
    return name


# Returned when the trip was finished already (by a double tap or the other
# phone). The route checks for it, so it only offers Undo when THIS tap
# finished the trip.
ALREADY_FINISHED = "That trip is already finished."


def finish_trip(trip_id, carry_over_unchecked=True, now=None):
    """Complete a trip. Returns a message for the user.

    - Purchases were already recorded at check-off, so nothing is lost.
    - Unchecked items can be carried into a fresh trip.
    - Finishing an already-finished trip does nothing (double-tap safe).
    """
    now = now or utc_now()
    trip = get_row(Trip, trip_id)
    if trip is None:
        raise GroceryError("That trip doesn't exist.")
    if trip.status == TRIP_COMPLETED:
        return ALREADY_FINISHED

    carried_count = 0
    try:
        with saving_changes("That trip was already finished."):
            # Guarded write (see "Two phones can tap..." above): mark
            # it finished ONLY IF it's still active. If another tap finished
            # it a moment ago, that changes 0 rows and nothing else happens,
            # so a trip is never finished or learned twice. (The status must
            # also be saved before a new trip is started below: the "only
            # one active trip" rule would refuse it otherwise.)
            finished_now = (
                Trip.query.filter_by(id=trip.id, status=TRIP_ACTIVE)
                .update({"status": TRIP_COMPLETED, "completed_at": now}, synchronize_session=False)
            )
            if finished_now == 0:
                raise TripAlreadyFinished()

            # Only now read what was bought: an item checked off on the
            # other phone a moment ago is included, not carried over.
            db.session.expire_all()
            trip = db.session.get(Trip, trip_id)
            unchecked_item_ids = [ti.item_id for ti in trip.trip_items if not ti.is_checked]
            bought_count = sum(1 for ti in trip.trip_items if ti.is_checked)

            if carry_over_unchecked and unchecked_item_ids:
                next_trip = _start_trip(now)
                for item_id in unchecked_item_ids:
                    db.session.add(TripItem(trip_id=next_trip.id, item_id=item_id, added_at=now))
                db.session.flush()
                carried_count = len(unchecked_item_ids)
                _add_due_items_if_wanted(next_trip)
    except TripAlreadyFinished:
        db.session.rollback()
        return ALREADY_FINISHED

    message = f"Trip finished. You bought {bought_count} item{'s' if bought_count != 1 else ''}."
    if carried_count:
        message += f" {carried_count} carried to your next trip."
    return message


# ---------------------------------------------------------------------------
# Data for the screens
# ---------------------------------------------------------------------------


# "Undo" after Finish trip only works for a short while: after that, the
# old trip may have been followed by real shopping, and reopening it
# would be more confusing than helpful.
REOPEN_TRIP_WITHIN = timedelta(minutes=15)


def reopen_trip(trip_id, now=None):
    """Undo "Finish trip": make it the active trip again. Returns a message.

    Items carried over to the new trip go back to where they were, and
    anything added to the new trip since joins the old one. Refused:
    - after REOPEN_TRIP_WITHIN, or if a later trip was finished since;
    - once something on the new trip was checked off (it's real shopping);
    - if something I bought on the old trip was added again since (it
      can't be "bought" and "still to buy" on one trip).
    Purchases are never touched: they were real either way.
    """
    now = now or utc_now()
    trip = get_row(Trip, trip_id)
    if trip is None or trip.status != TRIP_COMPLETED or trip.completed_at is None:
        raise GroceryError("That trip can't be reopened.")
    if now - trip.completed_at > REOPEN_TRIP_WITHIN:
        raise GroceryError("That trip was finished a while ago, so it stays finished.")
    finished_later = Trip.query.filter(
        Trip.status == TRIP_COMPLETED, Trip.completed_at > trip.completed_at
    ).first()
    if finished_later is not None:
        raise GroceryError("You've finished another trip since, so this one stays finished.")
    new_trip = get_active_trip()
    if new_trip is not None and any(trip_item.is_checked for trip_item in new_trip.trip_items):
        raise GroceryError("You've already checked things off on your new trip, so the old one stays finished.")

    bought_on_old_trip = {ti.item_id for ti in trip.trip_items if ti.is_checked}
    left_on_old_trip = {ti.item_id for ti in trip.trip_items if not ti.is_checked}
    if new_trip is not None:
        added_again = [ti.item.display_name for ti in new_trip.trip_items if ti.item_id in bought_on_old_trip]
        if added_again:
            raise GroceryError(f"You've added {added_again[0]} again since, so the old trip stays finished.")

    with saving_changes(TRY_AGAIN_MESSAGE):
        if new_trip is not None:
            # Guarded writes (see "Two phones can tap..."): each one only
            # touches rows that are still unchecked, so a check-off on the
            # other phone a moment ago is never deleted or moved.
            unchecked_on_new_trip = TripItem.query.filter(
                TripItem.trip_id == new_trip.id, TripItem.is_checked.is_(False)
            )
            # Carried-over copies: the old trip still has these rows.
            unchecked_on_new_trip.filter(TripItem.item_id.in_(left_on_old_trip)).delete(
                synchronize_session=False)
            # Added since: move them to the old trip.
            unchecked_on_new_trip.filter(TripItem.item_id.notin_(left_on_old_trip)).update(
                {"trip_id": trip.id}, synchronize_session=False)
            # Anything left on the new trip was checked off meanwhile: stop,
            # and undo all of the above.
            if TripItem.query.filter_by(trip_id=new_trip.id).count() > 0:
                raise ConflictError("You've already checked things off on your new trip, "
                                    "so the old one stays finished.")
            if trip.store_id is None:
                trip.store_id = new_trip.store_id
            # Only one trip can be active, so the new (now empty) one goes first.
            db.session.expire(new_trip, ["trip_items"])
            db.session.delete(new_trip)
            db.session.flush()
        reopened = (
            Trip.query.filter_by(id=trip.id, status=TRIP_COMPLETED)
            .update({"status": TRIP_ACTIVE, "completed_at": None}, synchronize_session=False)
        )
        if reopened == 0:
            raise ConflictError(TRY_AGAIN_MESSAGE)
    db.session.expire_all()
    return "Trip reopened."


def _trip_status_by_item_id():
    """{item_id: "needed" or "bought"} for everything on the active trip."""
    trip = get_active_trip()
    if trip is None:
        return {}
    # On a trip left open for ages, "bought" is old news: Pantry should
    # offer "Running low" again (see _finish_old_trip_if_already_bought).
    stale = trip_is_stale(trip)
    statuses = {}
    for trip_item in trip.trip_items:
        if not trip_item.is_checked:
            statuses[trip_item.item_id] = "needed"
        elif not stale:
            statuses[trip_item.item_id] = "bought"
    return statuses


def get_pantry_rows():
    """Staples for the Pantry screen, each with its trip status.

    Returns a list of dicts: {"item": Item, "trip_status": None | "needed" | "bought"}
    """
    staples = Item.query.filter_by(is_staple=True).all()
    staples.sort(key=lambda item: item.display_name.casefold())
    status_by_item_id = _trip_status_by_item_id()
    return [
        {"item": item, "trip_status": status_by_item_id.get(item.id)}
        for item in staples
    ]


# ---------------------------------------------------------------------------
# Smart nudges: "Probably running low?"
# ---------------------------------------------------------------------------
#
# The idea, kept simple on purpose (the maths is in restock.py):
#   1. Take the days a staple was bought (several on one day count once).
#   2. Take the gaps between those days and their middle value (median) over
#      the last 5 gaps, e.g. gaps 7, 7, 21, 7 -> "usually every 7 days".
#      The median ignores one odd gap (a holiday) better than an average.
#   3. If it has been at least that long since the last purchase, suggest it.
# It's an estimate from shopping habits, not a count of what's in the house.
# Undone check-offs never reach this: undo deletes the purchase record.
#
# Dates are UTC calendar days, like every timestamp the app saves.


def purchase_days_by_item(item_ids):
    """{item_id: sorted list of the distinct days it was bought} for these items."""
    if not item_ids:
        return {}
    days_by_item = {item_id: set() for item_id in item_ids}
    purchases = PurchaseHistory.query.filter(PurchaseHistory.item_id.in_(item_ids))
    for purchase in purchases:
        # A set: two purchases on the same day count as one.
        days_by_item[purchase.item_id].add(purchase.purchased_at.date())
    return {item_id: sorted(days) for item_id, days in days_by_item.items()}


def average_days_between(days):
    """The plain average gap, in days, between consecutive purchase days.

    None with fewer than two days. Kept for comparison and tests: the app's
    predictions use restock.usual_gap (see restock_estimate below).
    """
    return restock.usual_gap(days, method="mean")


def restock_estimate(days, today):
    """How a staple's buying rhythm compares with today, or None if unknown.

    The maths lives in restock.py (pure Python, benchmarked); see there.
    Returns {"usual_days": 7.0, "days_since_last": 9, "is_due": True}.
    """
    return restock.restock_estimate(days, today)


def snooze_suggestion(item_id, today=None):
    """"Not yet" on a suggestion: hide it for about half its usual gap.

    Half, so a weekly item comes back in 3-4 days and a monthly one in
    about two weeks; at least 2 days, so it doesn't pop straight back.
    Returns a message.
    """
    today = today or utc_now().date()
    item = get_item(item_id)
    days = purchase_days_by_item([item.id])[item.id]
    usual = restock.usual_gap(days) or 0
    hide_for = max(2, round(usual / 2))
    hidden_until = today + timedelta(days=hide_for)
    with saving_changes(TRY_AGAIN_MESSAGE):
        snooze = NudgeSnooze.query.filter_by(item_id=item.id).first()
        if snooze is None:
            db.session.add(NudgeSnooze(item_id=item.id, hidden_until=hidden_until))
        else:
            snooze.hidden_until = hidden_until
    return f"OK, I'll ask about {item.display_name} again in {hide_for} days."


def _snoozed_item_ids(today):
    """Items whose suggestion I said "Not yet" to, still hidden today."""
    return {snooze.item_id for snooze in NudgeSnooze.query.filter(NudgeSnooze.hidden_until > today)}


def get_restock_suggestions(today=None):
    """Staples that are probably running low, most overdue first.

    Checks staples and frequently bought items (see frequent_item_ids), and
    leaves out anything already on the active trip, bought or not, and
    anything I said "Not yet" to.

    Returns a list of dicts: {"item": Item, "usual_days": 7, "days_since_last": 9}
    with the days rounded to whole numbers for display.
    """
    today = today or utc_now().date()
    on_trip = _trip_status_by_item_id()
    hidden = _snoozed_item_ids(today)
    # Staples, plus items I don't keep in Pantry but buy often anyway
    # (e.g. found on receipts): their rhythm is just as real.
    frequent = frequent_item_ids(today)
    staples = [item for item in Item.query.filter(Item.is_staple.is_(True) | Item.id.in_(frequent))
               if item.id not in on_trip and item.id not in hidden]
    days_by_item = purchase_days_by_item([item.id for item in staples])

    suggestions = []
    for item in staples:
        estimate = restock_estimate(days_by_item[item.id], today)
        if estimate is None or not estimate["is_due"]:
            continue
        suggestions.append({
            "item": item,
            # Whole days for display. (Python's round() sends exact halves to
            # the even number: 6.5 -> 6, 7.5 -> 8. Close enough for an estimate.)
            "usual_days": max(1, round(estimate["usual_days"])),
            "days_since_last": estimate["days_since_last"],
            # How late it is compared with its own rhythm (2.0 = twice as long).
            # Used only for sorting, so a weekly item 2 weeks late comes before
            # a monthly item 2 days late.
            "overdue_ratio": estimate["days_since_last"] / max(estimate["usual_days"], 1),
        })
    # Most overdue first (the minus sign reverses the order), then by name.
    suggestions.sort(key=lambda row: (-row["overdue_ratio"], row["item"].display_name.casefold()))
    return suggestions


MAX_SUGGESTIONS = 6


def suggest_items(typed_text):
    """Autocomplete: previously entered items matching what's been typed.

    Matching ignores case and extra spaces. Names that START with the
    typed text come first ("mi" -> "Milk" before "Hummus"), then names
    that contain it anywhere.

    Returns a list of dicts like get_pantry_rows(), at most MAX_SUGGESTIONS.
    """
    try:
        key = normalize_name(typed_text)
    except GroceryError:
        return []  # Nothing (usable) typed yet: no suggestions.

    # autoescape=True makes "%" and "_" in what I type match literally,
    # instead of acting as SQL wildcards.
    starts_with = (
        Item.query.filter(Item.normalized_name.startswith(key, autoescape=True))
        .order_by(Item.normalized_name)
        .limit(MAX_SUGGESTIONS)
        .all()
    )
    contains = (
        Item.query.filter(
            Item.normalized_name.contains(key, autoescape=True),
            ~Item.normalized_name.startswith(key, autoescape=True),
        )
        .order_by(Item.normalized_name)
        .limit(MAX_SUGGESTIONS)
        .all()
    )
    matches = (starts_with + contains)[:MAX_SUGGESTIONS]

    status_by_item_id = _trip_status_by_item_id()
    return [{"item": item, "trip_status": status_by_item_id.get(item.id)} for item in matches]


def get_trip_lists():
    """The active trip split into what's left and what's bought.

    Returns (trip, to_buy, bought). Bought items go last, most recent
    first, so the list I'm working through stays at the top.
    """
    trip = get_active_trip()
    if trip is None:
        return None, [], []

    to_buy = [ti for ti in trip.trip_items if not ti.is_checked]
    bought = [ti for ti in trip.trip_items if ti.is_checked]
    to_buy.sort(key=lambda ti: ti.item.display_name.casefold())
    bought.sort(key=lambda ti: ti.checked_at, reverse=True)
    return trip, to_buy, bought


def group_by_category(trip_items):
    """Split trip items into category groups, in CATEGORIES order.

    Returns [("Produce", [trip_item, ...]), ("Dairy", [...]), ...].
    Empty categories are left out. Items keep their order inside a group.
    """
    groups = []
    for category in CATEGORIES:
        in_category = [ti for ti in trip_items if _category_of(ti.item) == category]
        if in_category:
            groups.append((category, in_category))
    return groups


def _category_of(item):
    # Anything unexpected in the database is shown under "Other" rather
    # than disappearing from the list.
    return item.category if item.category in CATEGORIES else "Other"


def trip_progress(to_buy, bought):
    """Numbers for the progress bar: (done, total, percent 0-100).

    Normal rounding (2 of 3 is 67%), except the bar never looks full while
    something is still left: 199 of 200 would round to 100%, so it's 99%.
    """
    done = len(bought)
    total = len(to_buy) + len(bought)
    if total == 0:
        return 0, 0, 0
    percent = round(100 * done / total)
    if done < total:
        percent = min(percent, 99)
    return done, total, percent



# ---------------------------------------------------------------------------
# Stores (Stage 3)
# ---------------------------------------------------------------------------

MAX_STORE_NAME_LENGTH = 120
MAX_ADDRESS_LENGTH = 255
RECENT_STORES_SHOWN = 5

# OpenStreetMap ids look like "node/123", "way/456" or "relation/789".
# No leading zeros, so "node/0123" can't sneak in as a copy of "node/123".
OSM_ID_PATTERN = re.compile(r"(node|way|relation)/[1-9][0-9]{0,18}")


def normalize_chain_name(raw_chain):
    """A matching key for chain names, or None for independent stores.

    "ShopRite", "Shoprite" and "Shop-Rite" -> "shoprite";
    "Trader Joe's" and "Trader Joes" -> "trader joes".
    Later stages use this to share aisle guesses across a chain's stores.
    """
    text = unicodedata.normalize("NFKC", tidy_text(raw_chain)).casefold()
    # Apostrophes and hyphens vanish ("joe's" -> "joes", "shop-rite" ->
    # "shoprite"); other punctuation becomes a space.
    text = re.sub(r"['’`-]", "", text)
    text = re.sub(r"[^\w\s]", " ", text)
    text = " ".join(text.split())
    return text or None


def _clean_store_field(raw_text, max_length, label, required=False):
    """Tidy one store form field. Returns the text, or None if left empty."""
    text = tidy_text(raw_text)
    if not text:
        if required:
            raise GroceryError(f"Please type the store's {label}.")
        return None
    if len(text) > max_length:
        raise GroceryError(f"The store's {label} is too long (max {max_length} characters).")
    return text


def get_store(store_id):
    """A store by id, or a friendly error if it doesn't exist."""
    store = get_row(Store, store_id)
    if store is None:
        raise GroceryError("That store no longer exists.")
    return store


def add_manual_store(raw_name, raw_chain=None, raw_address=None):
    """Save a store I typed in (one OpenStreetMap doesn't know about).

    Returns the store. Typing the same name and address again (ignoring
    case and spaces) reuses the existing store instead of making a copy.
    """
    name = _clean_store_field(raw_name, MAX_STORE_NAME_LENGTH, "name", required=True)
    chain = _clean_store_field(raw_chain, MAX_STORE_NAME_LENGTH, "chain")
    address = _clean_store_field(raw_address, MAX_ADDRESS_LENGTH, "address")

    for store in Store.query.filter(Store.osm_id.is_(None)).all():
        same_name = store.name.casefold() == name.casefold()
        same_address = (store.address or "").casefold() == (address or "").casefold()
        if same_name and same_address:
            return store

    store = Store(name=name, chain_name=chain, chain_key=normalize_chain_name(chain), address=address)
    with saving_changes(TRY_AGAIN_MESSAGE):
        db.session.add(store)
    return store


def save_nearby_store(osm_id, raw_name, raw_chain, raw_address, latitude, longitude):
    """Save a store picked from the "Near you" list, or reuse it if saved before.

    The details come back from the browser (they were in the list it was
    shown), so every field is checked again here.
    """
    details = _clean_map_details(osm_id, raw_name, raw_chain, raw_address, latitude, longitude)
    store = Store.query.filter_by(osm_id=details["osm_id"]).first()
    with saving_changes(TRY_AGAIN_MESSAGE):
        if store is None:
            store = Store(osm_id=details["osm_id"])
            db.session.add(store)
        # Refresh the details: the map may have been corrected since.
        store.name = details["name"]
        store.chain_name = details["chain_name"]
        store.chain_key = normalize_chain_name(details["chain_name"])
        store.address = details["address"]
        store.latitude = details["latitude"]
        store.longitude = details["longitude"]
    return store


def pick_nearby_store(osm_id, raw_name, raw_chain, raw_address, latitude, longitude):
    """The store I tapped in the "Near you" list: an existing one if I've
    used it before, otherwise a new one saved from the map's details.

    The details come from hidden form fields, which anyone could edit, so
    an existing store is reused AS IT IS: a tampered form can't rename it,
    change its chain or move it.
    """
    details = _clean_map_details(osm_id, raw_name, raw_chain, raw_address, latitude, longitude)
    existing = find_saved_store(details)
    if existing is not None:
        return existing
    return save_nearby_store(osm_id, raw_name, raw_chain, raw_address, latitude, longitude)


def _clean_map_details(osm_id, raw_name, raw_chain, raw_address, latitude, longitude):
    """Check every field of a store from the map. Returns a dict like
    store_finder's results, or raises GroceryError."""
    if not isinstance(osm_id, str) or not OSM_ID_PATTERN.fullmatch(osm_id):
        raise GroceryError("That store couldn't be found. Please search again.")
    name = _clean_store_field(raw_name, MAX_STORE_NAME_LENGTH, "name", required=True)
    chain = _clean_store_field(raw_chain, MAX_STORE_NAME_LENGTH, "chain")
    address = _clean_store_field(raw_address, MAX_ADDRESS_LENGTH, "address")
    try:
        latitude, longitude = float(latitude), float(longitude)
    except (TypeError, ValueError):
        latitude = longitude = None
    if not store_finder.is_valid_coordinate(latitude, longitude):
        latitude = longitude = None
    return {"osm_id": osm_id, "name": name, "chain_name": chain, "address": address,
            "latitude": latitude, "longitude": longitude}


def find_saved_store(map_result, saved_stores=None):
    """The saved Store for a map result, or None.

    Matches by OpenStreetMap id first. If that fails, a saved store with the
    same name within 75 m counts too: OpenStreetMap sometimes re-maps a shop
    (a point becomes a building outline) and gives it a new id, but it's
    still the same physical store and must keep its history and aisles.
    `saved_stores` can be passed in to avoid querying again for every result.
    """
    if saved_stores is None:
        saved_stores = Store.query.filter(Store.latitude.isnot(None)).all()
    same_id = Store.query.filter_by(osm_id=map_result["osm_id"]).first()
    if same_id is not None:
        return same_id
    for store in saved_stores:
        saved = {"name": store.name, "latitude": store.latitude, "longitude": store.longitude}
        if store_finder.is_same_shop(saved, map_result):
            return store
    return None


def choose_store_for_trip(store_id, now=None):
    """Shop at this store: set it on the active trip (starting one if needed).

    Switching stores part-way through a trip only changes where FUTURE
    check-offs are recorded. Items stay on the list, and purchases already
    made keep the store they were made at.
    """
    now = now or utc_now()
    store = get_store(store_id)
    with saving_changes(TRY_AGAIN_MESSAGE):
        trip = get_or_create_active_trip()
        trip.store_id = store.id
        # "Recent" means recently CHOSEN: a store I picked by mistake shows up
        # there too until five others push it out. Simple and predictable.
        store.last_visited_at = now
    return store


def toggle_favorite(store_id, wanted=None):
    """Star or un-star a store. Returns the store.

    wanted=True/False sets that state; None flips it. The page sends the
    state it wants, so an out-of-date page tapping "add" can't un-star a
    store that another phone starred meanwhile.
    """
    store = get_store(store_id)
    store.is_favorite = (not store.is_favorite) if wanted is None else wanted
    db.session.commit()
    return store


def all_stores():
    """Every saved store, A-Z (for the receipt's "Where?" list)."""
    return Store.query.order_by(Store.name).all()


def get_current_store():
    """The store chosen for the active trip, or None."""
    trip = get_active_trip()
    return trip.store if trip is not None else None


def get_store_picker_lists(nearby_stores=None):
    """The store picker's sections, with no store shown twice.

    Returns {"favorites": [Store], "recent": [Store], "nearby": [dict]}.
    Each nearby dict is a store_finder result plus "saved_store" (the
    matching Store row if I've picked it before, else None).
    Nearby stores already listed under Favorites or Recent are left out.
    """
    favorites = Store.query.filter_by(is_favorite=True).order_by(Store.name).all()
    recent = (
        Store.query.filter(Store.is_favorite.is_(False), Store.last_visited_at.isnot(None))
        .order_by(Store.last_visited_at.desc())
        .limit(RECENT_STORES_SHOWN)
        .all()
    )
    already_listed_ids = {store.id for store in favorites + recent}

    nearby = []
    if nearby_stores:
        saved_stores = Store.query.filter(Store.latitude.isnot(None)).all()
        for result in nearby_stores:
            saved = find_saved_store(result, saved_stores)
            if saved is not None and saved.id in already_listed_ids:
                continue
            row = dict(result)  # a copy, so store_finder's cache isn't changed
            row["saved_store"] = saved
            nearby.append(row)
    return {"favorites": favorites, "recent": recent, "nearby": nearby}


def saved_store_ids_listed():
    """Ids of stores shown under Favorites or Recent right now."""
    lists = get_store_picker_lists()
    return {store.id for store in lists["favorites"] + lists["recent"]}


def locate_store(latitude, longitude, accuracy_meters, allow_auto_pick=True):
    """Search near my location, picking a store automatically if it's clear.

    Returns (chosen_store, nearby_rows):
    - chosen_store: the Store now set on my trip, or None if I need to pick;
    - nearby_rows: the "Near you" list for the picker (see get_store_picker_lists).
    Raises store_finder.StoreLookupError if the search itself failed.

    My coordinates are only passed along to the search, never saved.
    allow_auto_pick=False always returns the list: used when I asked to
    change store, because the automatic pick may be exactly what was wrong.
    """
    try:
        latitude, longitude = float(latitude), float(longitude)
    except (TypeError, ValueError):
        raise store_finder.StoreLookupError("That location doesn't look right.")
    try:
        accuracy_meters = float(accuracy_meters)
    except (TypeError, ValueError):
        accuracy_meters = None
    if not store_finder.is_usable_accuracy(accuracy_meters):
        accuracy_meters = None  # Unknown accuracy: never pick automatically.

    nearby = store_finder.find_nearby_stores(latitude, longitude)
    best = store_finder.choose_store_automatically(nearby, accuracy_meters) if allow_auto_pick else None
    if best is not None:
        store = pick_nearby_store(
            best["osm_id"], best["name"], best["chain_name"], best["address"],
            best["latitude"], best["longitude"],
        )
        choose_store_for_trip(store.id)
        return store, []
    return None, get_store_picker_lists(nearby)["nearby"]


# ---------------------------------------------------------------------------
# Guessing an item's category (Stage 4)
# ---------------------------------------------------------------------------

# Keywords are written in the singular ("banana", not "bananas"); plurals
# in item names are matched too (see _singular). Multi-word keywords like
# "peanut butter" beat single words like "butter" (see guess_category).
CATEGORY_KEYWORDS = {
    "Produce": [
        "apple", "banana", "orange", "lemon", "lime", "grape", "berry", "strawberry",
        "blueberry", "raspberry", "avocado", "tomato", "potato", "sweet potato", "onion",
        "garlic", "carrot", "celery", "lettuce", "spinach", "kale", "cucumber",
        "bell pepper", "broccoli", "cauliflower", "mushroom", "zucchini", "squash",
        "cilantro", "parsley", "ginger", "mango", "pineapple", "peach", "pear", "plum",
        "cherry", "melon", "watermelon", "cabbage", "salad", "scallion", "plantain",
        "yam", "jalapeño", "jalapeno", "fruit", "vegetable", "veggie", "herb", "pepper",
    ],
    "Dairy": [
        "milk", "cheese", "yogurt", "yoghurt", "butter", "cream", "sour cream", "egg",
        "creamer", "half and half", "kefir", "mozzarella", "cheddar", "parmesan", "feta",
        "cottage cheese", "cream cheese",
    ],
    "Meat": [
        "chicken", "beef", "ground beef", "pork", "turkey", "bacon", "sausage", "ham",
        "steak", "lamb", "salmon", "fish", "shrimp", "hot dog", "meatball", "tilapia",
        "cod", "crab", "chicken breast", "chicken thigh",
    ],
    "Frozen": ["ice cream", "ice", "popsicle"],
    "Bakery": [
        "bread", "bagel", "baguette", "croissant", "muffin", "tortilla", "bun", "roll",
        "cake", "donut", "doughnut", "pita", "naan", "sourdough", "brioche", "brownie",
        "pie", "apple pie", "hot dog bun", "hamburger bun",
    ],
    "Pantry": [
        "rice", "pasta", "spaghetti", "noodle", "flour", "sugar", "salt", "oil",
        "olive oil", "vinegar", "cereal", "oat", "oatmeal", "bean", "lentil", "soup",
        "broth", "sauce", "tomato sauce", "ketchup", "mustard", "mayo", "mayonnaise",
        "honey", "jam", "peanut butter", "tuna", "spice", "black pepper", "cinnamon",
        "baking soda", "yeast", "syrup", "quinoa", "couscous", "chicken broth",
        "coconut milk",
    ],
    "Snacks": [
        "chip", "crisp", "cookie", "cracker", "pretzel", "popcorn", "candy",
        "chocolate", "granola bar", "nut", "almond", "peanut", "walnut", "cashew",
        "pecan", "pistachio", "trail mix", "gum",
    ],
    "Drinks": [
        "water", "juice", "soda", "coffee", "tea", "beer", "wine", "seltzer",
        "kombucha", "lemonade", "sparkling water", "energy drink", "coconut water",
        "orange juice", "smoothie",
    ],
    "Household": [
        "paper towel", "toilet paper", "tissue", "detergent", "dish soap", "sponge",
        "trash bag", "garbage bag", "foil", "aluminum foil", "plastic wrap", "bleach",
        "cleaner", "laundry", "napkin", "light bulb", "battery",
    ],
    "Personal Care": [
        "toothpaste", "toothbrush", "shampoo", "conditioner", "deodorant", "lotion",
        "razor", "floss", "mouthwash", "sunscreen", "body wash", "soap", "hand soap",
        "tampon", "vitamin", "medicine", "baby oil",
    ],
}


# Words that say WHERE something is kept, whatever the food is:
# "Frozen spinach" is in the freezer, not with the fresh spinach.
STORAGE_WORDS = {"frozen": "Frozen", "canned": "Pantry"}


def guess_category(name):
    """Guess an item's category from its name, or "Other" if nothing matches.

    Only WHOLE words match, so "Pineapple" isn't "Apple"'s category by
    accident and "Scallion" doesn't match "lion". When several keywords
    match, the rules are simple and predictable:
    0. "Frozen" or "canned" anywhere decides it (see STORAGE_WORDS).
    1. The longest keyword wins: "peanut butter" (2 words) beats "butter".
    2. Then the one nearer the END of the name, because the last word is
       usually what the thing is: "chocolate milk" is milk (Dairy),
       "milk chocolate" is chocolate (Snacks).
    """
    words = _words_of(name)
    for word, category in STORAGE_WORDS.items():
        if word in words:
            return category
    best = None  # (keyword length, end position) of the best match so far
    best_category = "Other"
    for category, keywords in CATEGORY_KEYWORDS.items():
        for keyword in keywords:
            keyword_words = _words_of(keyword)
            end = _find_phrase(words, keyword_words)
            if end is None:
                continue
            score = (len(keyword_words), end)
            if best is None or score > best:
                best = score
                best_category = category
    return best_category


# The word rules live in text_cleaning.py, shared with receipts.py so a
# receipt line and a category keyword are split into words the same way.
_words_of = singular_words
_singular = singular


def _find_phrase(words, phrase):
    """Where `phrase` (a list of words) ends inside `words`, or None.
    If it appears more than once, the last place counts."""
    found_end = None
    for start in range(len(words) - len(phrase) + 1):
        if words[start:start + len(phrase)] == phrase:
            found_end = start + len(phrase)
    return found_end


# ---------------------------------------------------------------------------
# Aisles: where items are in each store (Stage 4)
# ---------------------------------------------------------------------------
#
# A location is EITHER a numbered aisle (aisle_number, e.g. 5) OR a named
# section (section_label, e.g. "Back wall" or "Produce"), never both.
#
# - Confirmed: I told the app where an item is at THIS store (AisleMapping).
# - Estimated: no confirmed spot here, but other stores of the same chain
#   have one. Worked out on the fly and never saved, so a guess can't
#   overwrite anything real.
# - Category: nothing known, so the item is grouped by its category.

PICKER_AISLE_NUMBERS = range(1, 31)  # the 1-30 grid in the aisle picker
MAX_AISLE_NUMBER = 200  # bigger numbers can be typed in ("Aisle 42")
MAX_SECTION_LABEL_LENGTH = 40
EXAMPLE_SECTIONS = ["Front", "Back wall", "Left wall", "Right wall", "Freezer section",
                    "Deli", "Checkout area"]

LOCATION_CONFIRMED = "confirmed"
LOCATION_ESTIMATED = "estimated"
LOCATION_CATEGORY = "category"

# Sort positions for places with no learned walking order: after every
# numbered aisle and learned section, categories in CATEGORIES order,
# then any other labels alphabetically.
UNLEARNED_CATEGORY_POSITION = 1000
UNLEARNED_LABEL_POSITION = 2000


def location_label(aisle_number, section_label):
    """What to show for a location: "Aisle 5" or "Back wall"."""
    if aisle_number is not None:
        return f"Aisle {aisle_number}"
    return section_label


def parse_location(aisle_number=None, section_label=None, typed_text=None):
    """Turn what the aisle picker sent into (aisle_number, section_label).

    Exactly one of the three should be filled in. Typed text like "12" or
    "aisle 12" counts as a numbered aisle; anything else is a section name.
    Raises GroceryError with a friendly message if it isn't usable.
    """
    typed = tidy_text(typed_text)
    if typed:
        # NFKC turns full-width "４２" (from some phone keyboards) into "42".
        simple = unicodedata.normalize("NFKC", typed).casefold()
        match = re.fullmatch(r"(?:aisle\s*)?([0-9]+)", simple)
        if match:
            aisle_number = match.group(1)
        elif _is_number_like(simple.removeprefix("aisle")):
            # "-5", "5.5", "aisle -1": meant as an aisle, but not a usable one.
            raise GroceryError("Please type an aisle number like 12, or a section name.")
        else:
            section_label = typed

    if aisle_number not in (None, ""):
        text = str(aisle_number).strip()
        out_of_range = GroceryError(f"Aisle numbers go from 1 to {MAX_AISLE_NUMBER}.")
        # Plain 0-9 only (with an optional minus, to say "out of range"):
        # int() alone would also accept "1_0" (as 10) and other alphabets' digits.
        if not re.fullmatch(r"-?[0-9]+", text):
            raise GroceryError("Please choose an aisle number.")
        # Checked before int(): Python refuses to convert numbers with
        # thousands of digits, and none of them is a real aisle anyway.
        if text.startswith("-") or len(text) > 4:
            raise out_of_range
        number = int(text)
        if not 1 <= number <= MAX_AISLE_NUMBER:
            raise out_of_range
        return number, None

    label = tidy_text(section_label)
    if not label:
        raise GroceryError("Please choose an aisle or a section.")
    if len(label) > MAX_SECTION_LABEL_LENGTH:
        raise GroceryError(
            f"That section name is too long. Please use {MAX_SECTION_LABEL_LENGTH} characters or fewer."
        )
    return None, label


def _is_number_like(text):
    """True for text made of digits and number punctuation only, like "-5",
    "5.5" or "1_0". ("Aisle 5B" or "{{7*7}}" are fine as section names.)"""
    return re.fullmatch(r"[0-9\s.,+\-_]+", text) is not None and re.search(r"[0-9]", text) is not None


def sections_used_at(store_id):
    """Section labels already used at this store, in walking order."""
    labels = {}
    for mapping in AisleMapping.query.filter(
        AisleMapping.store_id == store_id, AisleMapping.section_label.isnot(None)
    ):
        labels.setdefault(mapping.section_label.casefold(), mapping.section_label)
    for order in SectionOrder.query.filter_by(store_id=store_id):
        labels.setdefault(order.section_label.casefold(), order.section_label)
    route = walking_route(db.session.get(Store, store_id))
    rank = {place: index for index, place in enumerate(route)}
    return sorted(labels.values(), key=lambda label: (rank.get(("section", label.casefold()), len(rank)), label.casefold()))


def _same_spelling_as_before(store_id, label):
    """Reuse the existing spelling of a section at this store, so "back wall"
    and "Back Wall" don't become two different sections."""
    for existing in sections_used_at(store_id):
        if existing.casefold() == label.casefold():
            return existing
    return label


def set_item_location(store_id, item_id, aisle_number=None, section_label=None, now=None):
    """Confirm where an item is at one store. Replaces any earlier answer
    for that store only: other stores (even of the same chain) are never touched."""
    now = now or utc_now()
    if section_label is not None:
        section_label = _same_spelling_as_before(store_id, section_label)
    mapping = AisleMapping.query.filter_by(store_id=store_id, item_id=item_id).first()
    with saving_changes(TRY_AGAIN_MESSAGE):
        if mapping is None:
            mapping = AisleMapping(store_id=store_id, item_id=item_id)
            db.session.add(mapping)
        mapping.aisle_number = aisle_number
        mapping.section_label = section_label
        mapping.updated_at = now
    return mapping


def clear_item_location(store_id, item_id):
    """Forget where an item is at one store (for a wrong answer)."""
    AisleMapping.query.filter_by(store_id=store_id, item_id=item_id).delete()
    db.session.commit()


def get_item_location(store, item):
    """Where to expect an item at a store. Returns a dict:
    {"aisle_number", "section_label", "label", "status", "evidence"}.

    status is LOCATION_CONFIRMED, LOCATION_ESTIMATED or LOCATION_CATEGORY.
    `evidence` (estimates only) = how many other stores of the chain agree.
    """
    mapping = AisleMapping.query.filter_by(store_id=store.id, item_id=item.id).first()
    if mapping is not None:
        return _location(mapping.aisle_number, mapping.section_label, LOCATION_CONFIRMED)

    estimate = estimate_from_chain(store, item.id)
    if estimate is not None:
        return estimate

    category = _category_of(item)
    return _location(None, category, LOCATION_CATEGORY)


def _location(aisle_number, section_label, status, evidence=0):
    return {
        "aisle_number": aisle_number,
        "section_label": section_label,
        "label": location_label(aisle_number, section_label),
        "status": status,
        "evidence": evidence,
    }


def estimate_from_chain(store, item_id):
    """A guess from the item's confirmed spots at OTHER stores of the same
    chain, or None (no chain, or no other store of it knows the item).

    If those stores disagree, the guess is decided in this order:
    1. the spot the most stores agree on;
    2. then the spot confirmed most recently;
    3. then the lowest aisle number / alphabetical label (so the answer
       never depends on database order).
    """
    if not store.chain_key:
        return None
    mappings = (
        AisleMapping.query.join(Store, AisleMapping.store_id == Store.id)
        .filter(
            Store.chain_key == store.chain_key,
            Store.id != store.id,
            AisleMapping.item_id == item_id,
        )
        # A fixed order, so even the spelling shown ("Back wall" vs
        # "back wall") never depends on how the database happens to return rows.
        .order_by(AisleMapping.id)
        .all()
    )
    if not mappings:
        return None

    # Group identical spots: {spot: [number of stores, latest update]}.
    votes = {}
    for mapping in mappings:
        spot = (mapping.aisle_number, (mapping.section_label or "").casefold())
        if spot not in votes:
            votes[spot] = {"stores": 0, "latest": mapping.updated_at, "mapping": mapping}
        votes[spot]["stores"] += 1
        if mapping.updated_at > votes[spot]["latest"]:
            votes[spot]["latest"] = mapping.updated_at
            votes[spot]["mapping"] = mapping

    # Two sorts, simplest rule last: Python's sort keeps the earlier order
    # for ties, so the result is "most stores, then most recent, then lowest
    # aisle / first label". (Times are compared as stored, in UTC.)
    def lowest_first(spot):
        aisle_number, label = spot
        no_aisle = MAX_AISLE_NUMBER + 1  # sections after numbered aisles
        return (aisle_number if aisle_number is not None else no_aisle, label)

    def most_evidence_first(spot):
        return (votes[spot]["stores"], votes[spot]["latest"])

    spots = sorted(votes, key=lowest_first)
    spots.sort(key=most_evidence_first, reverse=True)
    best_spot = spots[0]
    winner = votes[best_spot]
    return _location(winner["mapping"].aisle_number, winner["mapping"].section_label,
                     LOCATION_ESTIMATED, evidence=winner["stores"])


# --- Sorting the Trip list by where things are --------------------------------


def group_by_location(trip_items, store):
    """Group trip items by where they are in this store, in walking order.

    Returns (groups, locations):
    - groups: [("Aisle 3", [trip_item, ...]), ("Back wall", [...]), ...]
    - locations: {trip_item.id: location dict from get_item_location}

    Order of groups: numbered aisles go 1, 2, ... 10 (numbers, not text);
    sections go where I usually walk them (learned from finished trips);
    anything else goes last, by category. Items whose category matches a
    section's name (e.g. unplaced "Produce" items and a confirmed "Produce"
    section) share one group.
    """
    locations = {}
    groups = {}  # place -> {"label", "items"}
    for trip_item in trip_items:
        location = get_item_location(store, trip_item.item)
        locations[trip_item.id] = location
        place = place_of(location["aisle_number"], location["section_label"])
        if place not in groups:
            groups[place] = {"label": location["label"], "items": []}
        groups[place]["items"].append(trip_item)

    route = walking_route(store, extra_places=groups.keys())
    ordered = [groups[place] for place in route if place in groups]
    return [(group["label"], group["items"]) for group in ordered], locations


def _section_sort_key(label, positions):
    """Where a named section goes in the walking order (see group_by_location)."""
    key = label.casefold()
    if key in positions:
        return (positions[key], 1, key)
    for index, category in enumerate(CATEGORIES):
        if category.casefold() == key:
            return (float(UNLEARNED_CATEGORY_POSITION + index), 1, key)
    return (float(UNLEARNED_LABEL_POSITION), 1, key)


def place_of(aisle_number, section_label):
    """The key route_order uses for a place in a store: ("aisle", 3) or
    ("section", "back wall"). Section names ignore case."""
    if aisle_number is not None:
        return ("aisle", aisle_number)
    return ("section", section_label.casefold())


def _starting_guess_key(place, positions):
    """Sort key for the order assumed before learning (see walking_route)."""
    kind, value = place
    if kind == "aisle":
        return (float(value), 0, "")
    return _section_sort_key(value, positions)


# How many of a store's latest finished trips the route is learned from.
# Older ones would count very little anyway (see route_order.RECENCY_FADE),
# and this keeps the work per page small.
ROUTE_TRIPS_REMEMBERED = 30


def past_routes_at(store_id):
    """My finished trips at this store, as lists of places in check-off order.

    Oldest trip first. Uses each item's CONFIRMED spot at this store today,
    so fixing a wrong aisle also fixes what earlier trips taught. Items I
    skipped (no confirmed spot) and undone check-offs (no purchase) aren't
    counted.
    """
    rows = (
        db.session.query(TripItem.trip_id, TripItem.checked_at, AisleMapping.aisle_number,
                         AisleMapping.section_label, Trip.completed_at)
        .join(PurchaseHistory, PurchaseHistory.trip_item_id == TripItem.id)
        .join(Trip, Trip.id == TripItem.trip_id)
        .join(AisleMapping, (AisleMapping.item_id == TripItem.item_id)
              & (AisleMapping.store_id == PurchaseHistory.store_id))
        .filter(PurchaseHistory.store_id == store_id, Trip.status == TRIP_COMPLETED)
        .order_by(Trip.completed_at, Trip.id, TripItem.checked_at, TripItem.id)
        .all()
    )
    trips = {}  # trip id -> places; dicts keep the order trips were added
    for trip_id, _checked_at, aisle_number, section_label, _completed_at in rows:
        trips.setdefault(trip_id, []).append(place_of(aisle_number, section_label))
    return list(trips.values())[-ROUTE_TRIPS_REMEMBERED:]


def walking_route(store, extra_places=()):
    """Every known place in this store, in the order I usually walk them.

    Learned from past trips by route_order.learn_route. Before there's any
    history (or for places never visited), the starting guess decides:
    numbered aisles in number order, sections at their saved position
    (SectionOrder, e.g. from sample data), then the usual category order.
    """
    positions = _learned_positions(store.id)
    places = set(extra_places)
    for mapping in AisleMapping.query.filter_by(store_id=store.id):
        places.add(place_of(mapping.aisle_number, mapping.section_label))
    for label in positions:
        places.add(("section", label))
    starting_order = sorted(places, key=lambda place: _starting_guess_key(place, positions))
    return route_order.learn_route(past_routes_at(store.id), starting_order)


def _learned_positions(store_id):
    """{section label (lower case): saved walking position} for one store.
    (Called "learned" for history: Stage 4 learned these from trips.)

    These SectionOrder rows are a starting guess (the sample data has some),
    not something trips change any more: see walking_route."""
    positions = {}
    for order in SectionOrder.query.filter_by(store_id=store_id).order_by(SectionOrder.id):
        # setdefault: the oldest row wins, matching find_section_order.
        positions.setdefault(order.section_label.casefold(), order.walking_position)
    return positions


def find_section_order(store_id, section_label):
    """A store's saved walking position (a starting guess) for a section,
    ignoring case, or None.
    (The oldest row wins if case variants were ever saved, so it's always the same one.)"""
    for existing in SectionOrder.query.filter_by(store_id=store_id).order_by(SectionOrder.id):
        if existing.section_label.casefold() == section_label.casefold():
            return existing
    return None


# --- The aisle picker ---------------------------------------------------------


def store_for_aisles(trip_item):
    """The store a trip item's location should be saved for, or None.

    A bought item belongs to the store where I checked it off (even if
    I've switched stores since); anything else to the trip's current store.
    """
    if trip_item.is_checked:
        # Bought without a store (or the store was deleted since): there's
        # no store to save it for. Not the current one: it wasn't bought there.
        if trip_item.purchase is not None and trip_item.purchase.store_id:
            return trip_item.purchase.store
        return None
    if trip_item.trip.store_id:
        return trip_item.trip.store
    return None


def needs_aisle_prompt(trip_item):
    """Ask "where was it?" after a check-off? Only the first time this
    item is bought at this store: when no confirmed spot exists there."""
    store = store_for_aisles(trip_item)
    if store is None or not trip_item.is_checked:
        return False
    return AisleMapping.query.filter_by(store_id=store.id, item_id=trip_item.item_id).first() is None


def aisle_picker(trip_item_id):
    """Everything the aisle picker shows for one trip item.

    Raises GroceryError if no store is chosen (aisles belong to a store).
    """
    trip_item = _get_editable_trip_item(trip_item_id)
    store = store_for_aisles(trip_item)
    if store is None:
        raise GroceryError("Choose a store first, then you can save where things are.")
    location = get_item_location(store, trip_item.item)
    used_here = sections_used_at(store.id)
    used_lower = {label.casefold() for label in used_here}
    aisles_used = sorted({
        mapping.aisle_number
        for mapping in AisleMapping.query.filter(
            AisleMapping.store_id == store.id, AisleMapping.aisle_number.isnot(None)
        )
    })
    return {
        "trip_item": trip_item,
        "store": store,
        "current": location if location["status"] == LOCATION_CONFIRMED else None,
        "guess": location if location["status"] == LOCATION_ESTIMATED else None,
        "category": _category_of(trip_item.item),
        "sections_used_here": used_here,
        "aisles_used_here": aisles_used,
        "example_sections": [label for label in EXAMPLE_SECTIONS if label.casefold() not in used_lower],
        "category_sections": [c for c in CATEGORIES if c != "Other" and c.casefold() not in used_lower],
        "aisle_numbers": PICKER_AISLE_NUMBERS,
    }


def save_location_from_picker(trip_item_id, aisle_number=None, section_label=None, typed_text=None,
                              clear=False, now=None, picker_store_id=None):
    """Save (or clear) what I chose in the aisle picker. Returns a message.

    picker_store_id: the store the panel named when it opened. If the
    trip's store changed since (on another phone), nothing is saved: the
    aisle I picked was for the other store.
    """
    trip_item = _get_editable_trip_item(trip_item_id)
    store = store_for_aisles(trip_item)
    if store is None:
        raise GroceryError("Choose a store first, then you can save where things are.")
    if picker_store_id not in (None, "") and str(picker_store_id) != str(store.id):
        raise GroceryError(f"The store changed to {store.name} since this opened. Nothing was saved.")
    name = trip_item.item.display_name
    if clear:
        clear_item_location(store.id, trip_item.item_id)
        return f"Forgot where {name} is at {store.name}."
    aisle_number, section_label = parse_location(aisle_number, section_label, typed_text)
    mapping = set_item_location(store.id, trip_item.item_id, aisle_number, section_label, now=now)
    where = location_label(mapping.aisle_number, mapping.section_label)
    return f"Saved: {name} is in {where} at {store.name}."


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

AUTO_ADD_DUE = "auto_add_due"


def setting_is_on(name):
    setting = AppSetting.query.filter_by(name=name).first()
    return setting is not None and setting.value == "on"


def set_setting(name, turned_on):
    with saving_changes(TRY_AGAIN_MESSAGE):
        setting = AppSetting.query.filter_by(name=name).first()
        if setting is None:
            setting = AppSetting(name=name, value="off")
            db.session.add(setting)
        setting.value = "on" if turned_on else "off"


# ---------------------------------------------------------------------------
# Frequently bought (Stage 6)
# ---------------------------------------------------------------------------

# "Frequent" = bought on at least this many different days in the last
# FREQUENT_WINDOW_DAYS. Four, so it takes a real habit, not a few visits.
FREQUENT_MIN_DAYS = 4
FREQUENT_WINDOW_DAYS = 120


def _recent_purchase_days(today):
    """{item_id: set of days bought} over the last FREQUENT_WINDOW_DAYS,
    from trips and receipts alike. A set, so three on one day count once."""
    since = datetime.combine(today - timedelta(days=FREQUENT_WINDOW_DAYS), time())
    days_by_item = {}
    for purchase in PurchaseHistory.query.filter(PurchaseHistory.purchased_at >= since):
        days_by_item.setdefault(purchase.item_id, set()).add(purchase.purchased_at.date())
    return days_by_item


def frequent_item_ids(today=None):
    """Ids of every item bought on at least FREQUENT_MIN_DAYS days lately."""
    today = today or utc_now().date()
    return {item_id for item_id, days in _recent_purchase_days(today).items()
            if len(days) >= FREQUENT_MIN_DAYS}


def most_bought(today=None, limit=10):
    """My most bought items lately, most first (for "Your most bought").

    Counts distinct DAYS in the last FREQUENT_WINDOW_DAYS.
    Returns [{"item", "days", "is_frequent", "is_staple"}].
    """
    today = today or utc_now().date()
    rows = []
    for item_id, days in _recent_purchase_days(today).items():
        if len(days) < 2:
            continue
        item = db.session.get(Item, item_id)
        rows.append({"item": item, "days": len(days), "is_frequent": len(days) >= FREQUENT_MIN_DAYS,
                     "is_staple": item.is_staple})
    rows.sort(key=lambda row: (-row["days"], row["item"].display_name.casefold()))
    return rows[:limit]


# ---------------------------------------------------------------------------
# Receipts (Stage 6)
# ---------------------------------------------------------------------------

MAX_RECEIPT_TEXT = 20_000
MAX_RECEIPT_LINES = 80


def match_receipt_line(product_text, items):
    """The item a receipt line most likely is, or None (see receipts.py).

    A wording I confirmed before wins; otherwise the best word match.
    """
    alias = ReceiptAlias.query.filter_by(receipt_key=receipts.alias_key(product_text)).first()
    if alias is not None:
        return db.session.get(Item, alias.item_id)
    return receipts.best_match(product_text, items)


def review_receipt(text, today=None):
    """Turn receipt text into rows for me to check before anything is saved.

    Returns {"purchased_on": date, "date_found": bool, "rows": [
        {"raw": "GV 2% MLK GAL", "name": "Milk", "matched": True}, ...]}.
    """
    today = today or utc_now().date()
    text = (text or "")[:MAX_RECEIPT_TEXT]
    found = receipts.find_date(text, today)
    items = Item.query.all()
    rows = []
    for product_text in receipts.product_lines(text)[:MAX_RECEIPT_LINES]:
        item = match_receipt_line(product_text, items)
        rows.append({
            "raw": product_text,
            "name": item.display_name if item else receipts.guessed_name(product_text),
            "matched": item is not None,
        })
    return {"purchased_on": found or today, "date_found": found is not None, "rows": rows}


def receipt_lines_left_out(text):
    """How many product lines review_receipt didn't show (over MAX_RECEIPT_LINES)."""
    text = (text or "")[:MAX_RECEIPT_TEXT]
    return max(0, len(receipts.product_lines(text)) - MAX_RECEIPT_LINES)


def review_from_form(rows, raw_date):
    """The review screen again, from what I sent (after an error), so
    nothing I typed is lost. Rows not matching an existing item keep their
    "New" note."""
    existing = {normalize_name(name) for name in all_item_names()}
    return {"purchased_on": raw_date or "", "date_found": True,
            "rows": [{**row, "matched": normalize_name(row.get("name") or "") in existing} for row in rows]}


def parse_receipt_date(raw_date, today=None):
    """The date from the review form (YYYY-MM-DD), checked, or a GroceryError."""
    today = today or utc_now().date()
    try:
        purchased_on = date.fromisoformat((raw_date or "").strip())
    except ValueError:
        raise GroceryError("Please enter the receipt's date.")
    if purchased_on > today:
        raise GroceryError("The receipt's date can't be in the future.")
    if (today - purchased_on).days > 366:
        raise GroceryError("That receipt is more than a year old.")
    return purchased_on


# Receipts and trips meet here. A receipt says a LOCAL date ("12/16"); a
# check-off is saved in UTC. The app doesn't know my time zone, so a
# check-off counts as "that day" if it was that date anywhere on Earth:
# from 14 hours before the date starts in UTC (UTC+14) to 12 hours after
# it ends (UTC-12). An 8 pm check-off in New York (1 am UTC the next day)
# then matches its receipt. The price: something bought on a trip late one
# evening and again (on a receipt) the next day counts once.
EARLIEST_TIME_ZONE = timedelta(hours=14)
LATEST_TIME_ZONE = timedelta(hours=12)
RECEIPT_TIME_OF_DAY = time(12)  # receipts have no time: noon, saved as UTC


def _could_be_that_day(moment, day):
    """True if this UTC moment was on `day` in some time zone."""
    start = datetime.combine(day, time()) - EARLIEST_TIME_ZONE
    end = datetime.combine(day + timedelta(days=1), time()) + LATEST_TIME_ZONE
    return start <= moment < end


def _purchase_that_day(item_id, purchased_on):
    """A purchase of this item already recorded for a receipt's date, or None:
    another receipt's for that exact date, or a check-off that could have
    been that day (see above)."""
    nearby = PurchaseHistory.query.filter(
        PurchaseHistory.item_id == item_id,
        PurchaseHistory.purchased_at >= datetime.combine(purchased_on, time()) - EARLIEST_TIME_ZONE,
        PurchaseHistory.purchased_at < datetime.combine(purchased_on + timedelta(days=2), time()),
    ).order_by(PurchaseHistory.id)
    for purchase in nearby:
        if purchase.trip_item_id is None:
            if purchase.purchased_at.date() == purchased_on:
                return purchase
        elif _could_be_that_day(purchase.purchased_at, purchased_on):
            return purchase
    return None


def _receipt_line_confirming(purchase):
    """A saved receipt line for the same item and day as this check-off's
    purchase, or None. (A line's purchase_id is the purchase it created, or
    None when it found this check-off already recorded.)"""
    lines = (ReceiptLine.query.join(ReceiptImport)
             .filter(ReceiptLine.item_id == purchase.item_id)
             .order_by(ReceiptLine.id))
    for line in lines:
        if line.purchase_id in (None, purchase.id) and _could_be_that_day(
                purchase.purchased_at, line.receipt.purchased_on):
            return line
    return None


def _receipt_purchase_same_day(item_id, moment):
    """A purchase from a receipt (not yet linked to a check-off) whose date
    could be the day of this check-off, or None."""
    nearby = PurchaseHistory.query.filter(
        PurchaseHistory.item_id == item_id,
        PurchaseHistory.trip_item_id.is_(None),
        PurchaseHistory.purchased_at >= moment - timedelta(days=2),
        PurchaseHistory.purchased_at <= moment + timedelta(days=2),
    ).order_by(PurchaseHistory.id)
    for purchase in nearby:
        is_from_receipt = ReceiptLine.query.filter_by(purchase_id=purchase.id).first() is not None
        if is_from_receipt and _could_be_that_day(moment, purchase.purchased_at.date()):
            return purchase
    return None


def save_receipt(rows, raw_date, store_id=None, today=None):
    """Save the lines I confirmed on the review screen. Returns a message.
    (Same as import_receipt, for callers that don't need the receipt's id.)"""
    message, _receipt_id = import_receipt(rows, raw_date, store_id, today)
    return message


def import_receipt(rows, raw_date, store_id=None, today=None):
    """Save the lines I confirmed on the review screen.
    Returns (message, receipt id), the id for "Undo".

    rows: [{"raw": receipt text, "name": generic product name,
            "detail": optional brand/variant, "include": bool}].
    Each included line becomes a purchase of the named item on the
    receipt's date, unless that item already has a purchase that day (say,
    checked off on a trip): then nothing new is recorded, so the trip
    and the receipt never count the same shopping twice.
    """
    purchased_on = parse_receipt_date(raw_date, today)
    store = get_row(Store, store_id) if store_id else None
    chosen = []
    for row in rows:
        if not row.get("include"):
            continue
        raw = tidy_text((row.get("raw") or "")[:receipts.MAX_LINE_LENGTH]) or "?"
        name = clean_display_name(row.get("name"))  # GroceryError for blank or too long
        detail = tidy_text((row.get("detail") or "")[:MAX_NAME_LENGTH]) or None
        chosen.append((raw, name, detail))
    if not chosen:
        raise GroceryError("Tick at least one line to save, or cancel.")

    fingerprint = receipts.receipt_fingerprint(purchased_on, store.id if store else None,
                                               [raw for raw, _, _ in chosen])
    already_saved = "This receipt was already saved, so nothing was added."
    if ReceiptImport.query.filter_by(fingerprint=fingerprint).first() is not None:
        raise GroceryError(already_saved)

    recorded = already = 0
    try:
        with saving_changes(TRY_AGAIN_MESSAGE):
            receipt = ReceiptImport(store_id=store.id if store else None, purchased_on=purchased_on,
                                    fingerprint=fingerprint)
            db.session.add(receipt)
            db.session.flush()
            for raw, name, detail in chosen:
                item = find_item_by_name(name)
                if item is None:
                    # New things from a receipt start as one-offs; I can make
                    # them staples ("+ Pantry") if I keep buying them.
                    item = Item(display_name=name, normalized_name=normalize_name(name),
                                category=guess_category(name), is_staple=False)
                    db.session.add(item)
                    db.session.flush()
                purchase = None
                if _purchase_that_day(item.id, purchased_on) is None:
                    purchase = PurchaseHistory(item_id=item.id, store_id=receipt.store_id,
                                               purchased_at=datetime.combine(purchased_on, RECEIPT_TIME_OF_DAY))
                    db.session.add(purchase)
                    db.session.flush()
                    recorded += 1
                else:
                    # Already recorded (e.g. checked off on a trip): the line
                    # is kept for reference, without a purchase of its own.
                    already += 1
                db.session.add(ReceiptLine(receipt_id=receipt.id, raw_text=raw, item_id=item.id,
                                           detail=detail, purchase_id=purchase.id if purchase else None))
                _remember_receipt_wording(raw, item.id)
            receipt_id = receipt.id
    except ConflictError:
        # Two phones saving the same receipt at once: the database's unique
        # fingerprint stops the second. Anything else: please try again.
        if ReceiptImport.query.filter_by(fingerprint=fingerprint).first() is not None:
            raise GroceryError(already_saved)
        raise
    message = f"Saved {recorded} purchase{'s' if recorded != 1 else ''} from your receipt."
    if already:
        message += f" {already} {'was' if already == 1 else 'were'} already recorded that day."
    return message, receipt_id


def undo_receipt(receipt_id):
    """"Undo" after saving a receipt: remove it and the purchases it added.

    Purchases that were already there (checked off on a trip) stay: the
    receipt only pointed at them. Remembered wordings stay too: they're
    still right. Safe to call twice. Returns a message.
    """
    receipt = get_row(ReceiptImport, receipt_id)
    if receipt is None:
        return "That receipt was already removed."
    with saving_changes(TRY_AGAIN_MESSAGE):
        for line in receipt.lines:
            purchase = db.session.get(PurchaseHistory, line.purchase_id) if line.purchase_id else None
            if purchase is None:
                continue
            others = ReceiptLine.query.filter(ReceiptLine.purchase_id == purchase.id,
                                              ReceiptLine.receipt_id != receipt.id).first()
            if purchase.trip_item_id is None and others is None:
                db.session.delete(purchase)
        db.session.delete(receipt)
    return "Removed that receipt and the purchases it added."


def _remember_receipt_wording(raw, item_id):
    """Next time this wording appears, match it to the same item."""
    key = receipts.alias_key(raw)
    if not key:
        return
    alias = ReceiptAlias.query.filter_by(receipt_key=key).first()
    if alias is None:
        db.session.add(ReceiptAlias(receipt_key=key, item_id=item_id))
    else:
        alias.item_id = item_id
    db.session.flush()


def make_staple(item_id):
    """"Make staple" for a frequently bought item that isn't in Pantry yet."""
    item = get_item(item_id)
    item.is_staple = True
    db.session.commit()
    return f"{item.display_name} is now in your pantry."


def all_item_names():
    """Every item name, A-Z, for the receipt review screen's suggestions."""
    return sorted((item.display_name for item in Item.query.all()), key=str.casefold)
