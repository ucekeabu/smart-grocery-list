"""Database models for the grocery app.

The schema is designed up front for all five stages, so later stages only
add behaviour, not table rewrites. Tables that later stages use
(AisleMapping, SectionOrder) are defined here but nothing writes to them yet.

Key ideas:
- Records change *status*; they are never moved between tables.
- "Is this item on my trip?" is worked out from TripItem rows rather than
  stored as a flag on Item, so the two can never disagree.
- The database itself enforces the most important rules (unique names,
  one active trip, one purchase per trip item), so even a bug or a
  double-tap in the app cannot break them.
"""

from datetime import datetime, timezone

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import CheckConstraint, Index, UniqueConstraint, event, text
from sqlalchemy.engine import Engine

db = SQLAlchemy()


def utc_now():
    """Current time in UTC, without tzinfo.

    SQLite has no timezone type, so we always store naive UTC datetimes
    and never mix them with local times.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


@event.listens_for(Engine, "connect")
def _enable_sqlite_foreign_keys(dbapi_connection, connection_record):
    # SQLite ignores foreign keys unless this is switched on for every
    # connection. Without it, "ON DELETE" rules would silently do nothing.
    if dbapi_connection.__class__.__module__.startswith("sqlite3"):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


# Trip statuses. Plain strings keep the data readable in any SQLite viewer.
TRIP_ACTIVE = "active"
TRIP_COMPLETED = "completed"


class Item(db.Model):
    """Anything I have ever put on a list: staples and one-off items alike.

    One-off items are kept (with is_staple=False) so they can be
    suggested by autocomplete and keep their purchase history.
    """

    id = db.Column(db.Integer, primary_key=True)
    # What I typed, tidied up (e.g. "Oat Milk").
    display_name = db.Column(db.String(100), nullable=False)
    # Lower-cased, whitespace-collapsed version used for matching
    # ("oat milk"). UNIQUE so the database refuses duplicates. Text (no
    # length limit) because normalizing can expand a few rare characters:
    # one Arabic ligature becomes 18 letters.
    normalized_name = db.Column(db.Text, nullable=False, unique=True)
    category = db.Column(db.String(30), nullable=False, default="Other")
    is_staple = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    # The app never deletes Item rows (removing a staple just sets
    # is_staple=False). passive_deletes leaves any delete rules to the
    # database, which refuses to delete an item that has purchase history.
    trip_items = db.relationship("TripItem", back_populates="item", passive_deletes=True)
    purchases = db.relationship("PurchaseHistory", back_populates="item", passive_deletes="all")

    def __repr__(self):
        return f"<Item {self.display_name!r} staple={self.is_staple}>"


class Store(db.Model):
    """One physical store location.

    Two ShopRite locations are two rows. chain_key groups them so a later
    stage can borrow aisle guesses across a chain without mixing up the
    confirmed aisles of each location.
    """

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    chain_name = db.Column(db.String(120))  # As displayed, e.g. "ShopRite"
    chain_key = db.Column(db.String(120), index=True)  # Normalized, e.g. "shoprite"
    address = db.Column(db.String(255))
    # These are the STORE's coordinates (from OpenStreetMap), never mine.
    latitude = db.Column(db.Float)
    longitude = db.Column(db.Float)
    osm_id = db.Column(db.String(40), unique=True)  # e.g. "node/123456"
    is_favorite = db.Column(db.Boolean, nullable=False, default=False)
    last_visited_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    trips = db.relationship("Trip", back_populates="store")

    def __repr__(self):
        return f"<Store {self.name!r}>"


class Trip(db.Model):
    """One shopping run. Exactly one trip can be active at a time."""

    id = db.Column(db.Integer, primary_key=True)
    # Nullable: in Stage 1 trips have no store yet, and a store
    # may be picked part-way through a trip.
    store_id = db.Column(db.Integer, db.ForeignKey("store.id", ondelete="SET NULL"))
    started_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    completed_at = db.Column(db.DateTime)
    status = db.Column(db.String(20), nullable=False, default=TRIP_ACTIVE)

    store = db.relationship("Store", back_populates="trips")
    trip_items = db.relationship(
        "TripItem",
        back_populates="trip",
        order_by="TripItem.id",
        # If a trip is ever deleted, its checklist rows go with it.
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    __table_args__ = (
        CheckConstraint(
            f"status IN ('{TRIP_ACTIVE}', '{TRIP_COMPLETED}')", name="valid_trip_status"
        ),
        # Partial unique index: among rows whose status is 'active', the
        # status value must be unique -> at most one active trip, enforced
        # by the database even if two requests race each other.
        Index(
            "only_one_active_trip",
            "status",
            unique=True,
            sqlite_where=text(f"status = '{TRIP_ACTIVE}'"),
            # Same rule if the app is ever moved to PostgreSQL.
            postgresql_where=text(f"status = '{TRIP_ACTIVE}'"),
        ),
    )

    def __repr__(self):
        return f"<Trip {self.id} {self.status}>"


class TripItem(db.Model):
    """An item on a particular trip's checklist."""

    id = db.Column(db.Integer, primary_key=True)
    trip_id = db.Column(
        db.Integer, db.ForeignKey("trip.id", ondelete="CASCADE"), nullable=False
    )
    item_id = db.Column(
        db.Integer, db.ForeignKey("item.id", ondelete="CASCADE"), nullable=False
    )
    is_checked = db.Column(db.Boolean, nullable=False, default=False)
    checked_at = db.Column(db.DateTime)
    added_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    trip = db.relationship("Trip", back_populates="trip_items")
    # selectin: when a trip's items are loaded, all their Item rows are
    # fetched in one extra query, instead of one query per row.
    item = db.relationship("Item", back_populates="trip_items", lazy="selectin")
    purchase = db.relationship(
        "PurchaseHistory", back_populates="trip_item", uselist=False
    )

    __table_args__ = (
        # The same item can't appear twice on one trip.
        UniqueConstraint("trip_id", "item_id", name="one_row_per_item_per_trip"),
        # Never reuse the id of a removed row. Without this, SQLite gives a
        # new row the id of the last deleted one, and a second phone still
        # showing the removed row would check off (or remove) the new one.
        {"sqlite_autoincrement": True},
    )

    def __repr__(self):
        return f"<TripItem trip={self.trip_id} item={self.item_id} checked={self.is_checked}>"


class PurchaseHistory(db.Model):
    """A record that I actually bought something.

    Created when a trip item is checked off (deleted again if that
    check-off is undone: it was a mistake, not a purchase), or when I save
    a receipt (see ReceiptLine).
    """

    id = db.Column(db.Integer, primary_key=True)
    # RESTRICT: the database refuses to delete an item that has purchase
    # history, so history can never be wiped out by accident.
    item_id = db.Column(
        db.Integer, db.ForeignKey("item.id", ondelete="RESTRICT"), nullable=False
    )
    # Copied at check-off time, so switching stores later never rewrites
    # where a past purchase happened.
    store_id = db.Column(db.Integer, db.ForeignKey("store.id", ondelete="SET NULL"))
    # UNIQUE: one check-off can only ever produce one purchase record,
    # which makes double-taps harmless.
    trip_item_id = db.Column(
        db.Integer,
        db.ForeignKey("trip_item.id", ondelete="SET NULL"),
        unique=True,
    )
    purchased_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    item = db.relationship("Item", back_populates="purchases")
    store = db.relationship("Store")
    trip_item = db.relationship("TripItem", back_populates="purchase")

    __table_args__ = (
        # "Was Milk already bought that day?" (receipts) and "when was Milk
        # bought?" (restocking) look purchases up by item and time.
        Index("ix_purchase_item_day", "item_id", "purchased_at"),
    )

    def __repr__(self):
        return f"<Purchase item={self.item_id} at={self.purchased_at}>"


# ---------------------------------------------------------------------------
# Stage 4 tables. Defined now so the schema is stable; not used yet.
# ---------------------------------------------------------------------------


class AisleMapping(db.Model):
    """Where I confirmed an item is, in one specific physical store.

    Only confirmed observations are stored. Chain-level guesses will be
    calculated on the fly, so they can never overwrite real data.
    """

    id = db.Column(db.Integer, primary_key=True)
    store_id = db.Column(
        db.Integer, db.ForeignKey("store.id", ondelete="CASCADE"), nullable=False
    )
    item_id = db.Column(
        db.Integer, db.ForeignKey("item.id", ondelete="CASCADE"), nullable=False
    )
    # A number for numbered aisles (so 2 sorts before 10), or a label
    # for places like "Back wall". At least one is set.
    aisle_number = db.Column(db.Integer)
    section_label = db.Column(db.String(60))
    updated_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    __table_args__ = (
        UniqueConstraint("store_id", "item_id", name="one_mapping_per_item_per_store"),
        CheckConstraint(
            "aisle_number IS NOT NULL OR section_label IS NOT NULL",
            name="mapping_has_location",
        ),
    )


class SectionOrder(db.Model):
    """A starting guess for where a section comes in one store's walking order.

    Since the MVP update this is only a starting point (the sample data
    sets some). The real order is learned from past trips each time it's
    needed: see services.walking_route and route_order.py. Trips no longer
    write here.
    """

    id = db.Column(db.Integer, primary_key=True)
    store_id = db.Column(
        db.Integer, db.ForeignKey("store.id", ondelete="CASCADE"), nullable=False
    )
    section_label = db.Column(db.String(60), nullable=False)
    # Lower = visited earlier. A float so it can be an average position.
    walking_position = db.Column(db.Float, nullable=False, default=0.0)
    observations = db.Column(db.Integer, nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint("store_id", "section_label", name="one_order_per_section"),
    )


class NudgeSnooze(db.Model):
    """"Not yet" on a "Probably running low?" suggestion: hide it until a day.

    A table of its own (rather than a new column on Item) because
    db.create_all() adds new tables to an existing database by itself, but
    never new columns, so existing data needs no migration.
    """

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(
        db.Integer, db.ForeignKey("item.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    hidden_until = db.Column(db.Date, nullable=False)


class ReceiptImport(db.Model):
    """One receipt I scanned and confirmed (Stage 6).

    The photo itself is never stored or even uploaded: the phone reads the
    text, and only the lines I confirmed are kept (see ReceiptLine).
    """

    id = db.Column(db.Integer, primary_key=True)
    store_id = db.Column(db.Integer, db.ForeignKey("store.id", ondelete="SET NULL"))
    purchased_on = db.Column(db.Date, nullable=False)
    imported_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    # The same receipt confirmed twice would double my purchases. This is a
    # summary of its date and lines (see receipts.receipt_fingerprint); the
    # database refuses a second receipt with the same one.
    fingerprint = db.Column(db.String(64), nullable=False, unique=True)

    lines = db.relationship("ReceiptLine", back_populates="receipt", cascade="all, delete-orphan")


class ReceiptLine(db.Model):
    """A product line from a receipt, kept for reference.

    raw_text is what the receipt said ("GV 2% MLK GAL"); item is the generic
    product I confirmed it was (Milk); detail is the optional brand or
    variant ("Great Value 2%"). Predictions and aisles use the item only,
    so buying a different brand doesn't split Milk's history in two.
    """

    id = db.Column(db.Integer, primary_key=True)
    receipt_id = db.Column(
        db.Integer, db.ForeignKey("receipt_import.id", ondelete="CASCADE"), nullable=False
    )
    raw_text = db.Column(db.String(120), nullable=False)
    item_id = db.Column(db.Integer, db.ForeignKey("item.id", ondelete="CASCADE"), nullable=False)
    detail = db.Column(db.String(100))
    # The purchase this line created, or None if it was already recorded
    # (bought on a trip that day, or twice on one receipt).
    purchase_id = db.Column(db.Integer, db.ForeignKey("purchase_history.id", ondelete="SET NULL"))

    receipt = db.relationship("ReceiptImport", back_populates="lines")
    item = db.relationship("Item")


class ReceiptAlias(db.Model):
    """What a receipt wording turned out to be, so next time it matches.

    After I confirm that "GV 2% MLK GAL" is Milk, that wording (cleaned up,
    see receipts.alias_key) points straight at Milk. Fixing a wrong match
    replaces the old answer.
    """

    id = db.Column(db.Integer, primary_key=True)
    receipt_key = db.Column(db.String(120), nullable=False, unique=True)
    item_id = db.Column(db.Integer, db.ForeignKey("item.id", ondelete="CASCADE"), nullable=False)


class AppSetting(db.Model):
    """A simple on/off preference, stored by name (e.g. "auto_add_due").

    A tiny key/value table rather than one column per setting, so adding a
    setting later needs no change to the database.
    """

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(40), nullable=False, unique=True)
    value = db.Column(db.String(40), nullable=False)


# ---------------------------------------------------------------------------
# Upgrading a database made by an older version of the app
# ---------------------------------------------------------------------------


def upgrade_database():
    """Bring an existing database up to date. Safe to run on every start.

    db.create_all() adds missing tables, but never changes existing ones, so
    the two changes made after the first release are done here:
    1. The purchase index (CREATE INDEX IF NOT EXISTS does nothing if it's there).
    2. trip_item gets AUTOINCREMENT (see TripItem). SQLite can't add that
       to an existing table, so the table is rebuilt with the same rows,
       following SQLite's own recipe: foreign keys off, rename the old
       table, create the new one, copy, drop the old one, check, all in
       one transaction so a failure changes nothing.
    """
    with db.engine.connect() as connection:
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_purchase_item_day ON purchase_history (item_id, purchased_at)"
        )
        connection.commit()

        table_sql = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'trip_item'"
        ).scalar()
        if table_sql is None or "AUTOINCREMENT" in table_sql.upper():
            return

        # Must be set outside a transaction. Off: dropping the old table
        # mustn't touch purchase_history's links to it. legacy_alter_table:
        # renaming mustn't rewrite those links to point at the old name.
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
        try:
            # Python's sqlite3 doesn't start a transaction for ALTER/CREATE
            # by itself, so start one, or a failure halfway would stick.
            connection.exec_driver_sql("BEGIN")
            connection.exec_driver_sql("ALTER TABLE trip_item RENAME TO trip_item_before_upgrade")
            TripItem.__table__.create(connection)
            columns = "id, trip_id, item_id, is_checked, checked_at, added_at"
            connection.exec_driver_sql(
                f"INSERT INTO trip_item ({columns}) SELECT {columns} FROM trip_item_before_upgrade"
            )
            connection.exec_driver_sql("DROP TABLE trip_item_before_upgrade")
            problems = connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
            if problems:
                raise RuntimeError(f"Database upgrade stopped, broken links: {problems[:5]}")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
