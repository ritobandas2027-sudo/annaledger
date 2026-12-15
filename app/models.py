"""Database tables. Everything is dated so it lands in the daily kitchen ledger."""
from datetime import date, datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

SLOTS = ["breakfast", "lunch", "snacks"]
WASTE_SOURCES = ["plate", "kitchen", "washing"]


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


# ---------------------------------------------------------------- kitchen setup
class Ingredient(Base):
    __tablename__ = "ingredients"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    category: Mapped[str] = mapped_column(String(40), default="other")
    unit: Mapped[str] = mapped_column(String(10), default="kg")  # purchase unit: kg or l or pc
    pack_size: Mapped[float] = mapped_column(Float, default=1.0)  # in purchase units
    price_per_unit: Mapped[float] = mapped_column(Float, default=0.0)  # ₹ per unit, last paid
    mandi_commodity: Mapped[str | None] = mapped_column(String(80), nullable=True)
    shelf_life_days: Mapped[int] = mapped_column(Integer, default=7)


class Dish(Base):
    __tablename__ = "dishes"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    category: Mapped[str] = mapped_column(String(40), default="main")
    slots: Mapped[str] = mapped_column(String(60), default="lunch")  # comma separated
    price: Mapped[float] = mapped_column(Float, default=0.0)  # selling price ₹
    portion_g: Mapped[float] = mapped_column(Float, default=250.0)  # cooked weight per portion
    batch_kg: Mapped[float] = mapped_column(Float, default=10.0)  # cooked kg per batch/vessel
    min_portions: Mapped[int] = mapped_column(Integer, default=0)  # contracted minimum, if any
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    reference_photo: Mapped[str | None] = mapped_column(String(200), nullable=True)
    recipe: Mapped[list["RecipeLine"]] = relationship(
        back_populates="dish", cascade="all, delete-orphan"
    )

    @property
    def slot_list(self):
        return [s.strip() for s in self.slots.split(",") if s.strip()]


class RecipeLine(Base):
    __tablename__ = "recipe_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    dish_id: Mapped[int] = mapped_column(ForeignKey("dishes.id"))
    ingredient_id: Mapped[int] = mapped_column(ForeignKey("ingredients.id"))
    qty_per_portion: Mapped[float] = mapped_column(Float)  # in grams (or ml / pieces)
    prep_loss_pct: Mapped[float] = mapped_column(Float, default=0.0)
    dish: Mapped[Dish] = relationship(back_populates="recipe")
    ingredient: Mapped[Ingredient] = relationship()


# ---------------------------------------------------------------- kitchen data
class Sale(Base):
    __tablename__ = "sales"
    __table_args__ = (UniqueConstraint("date", "slot", "dish_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    slot: Mapped[str] = mapped_column(String(20))
    dish_id: Mapped[int] = mapped_column(ForeignKey("dishes.id"), index=True)
    qty: Mapped[float] = mapped_column(Float)
    price: Mapped[float] = mapped_column(Float, default=0.0)
    source: Mapped[str] = mapped_column(String(40), default="upload")


class Production(Base):
    """What the kitchen actually cooked (its own plan before AnnaLedger, or the approved plan)."""

    __tablename__ = "production"
    __table_args__ = (UniqueConstraint("date", "slot", "dish_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    slot: Mapped[str] = mapped_column(String(20))
    dish_id: Mapped[int] = mapped_column(ForeignKey("dishes.id"), index=True)
    cooked: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(40), default="upload")


class Purchase(Base):
    __tablename__ = "purchases"
    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    ingredient_id: Mapped[int | None] = mapped_column(ForeignKey("ingredients.id"), nullable=True)
    raw_name: Mapped[str] = mapped_column(String(120), default="")
    qty: Mapped[float] = mapped_column(Float)  # purchase units
    unit_price: Mapped[float] = mapped_column(Float, default=0.0)
    supplier: Mapped[str] = mapped_column(String(80), default="")
    status: Mapped[str] = mapped_column(String(20), default="confirmed")  # pending | confirmed
    source: Mapped[str] = mapped_column(String(40), default="upload")
    bill_id: Mapped[int | None] = mapped_column(ForeignKey("bills.id"), nullable=True)
    ingredient: Mapped[Ingredient | None] = relationship()


class Bill(Base):
    """A raw bill (photo or file) kept unchanged, plus its parse status."""

    __tablename__ = "bills"
    id: Mapped[int] = mapped_column(primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    file_path: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | parsed | confirmed | failed
    message: Mapped[str] = mapped_column(Text, default="")
    supplier: Mapped[str] = mapped_column(String(80), default="")
    bill_date: Mapped[date | None] = mapped_column(Date, nullable=True)


class StockCount(Base):
    __tablename__ = "stock_counts"
    __table_args__ = (UniqueConstraint("date", "ingredient_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)  # closing stock at end of this day
    ingredient_id: Mapped[int] = mapped_column(ForeignKey("ingredients.id"))
    qty: Mapped[float] = mapped_column(Float)  # purchase units
    source: Mapped[str] = mapped_column(String(40), default="count")


class BinEvent(Base):
    __tablename__ = "bin_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    # The bin's own id for the throw. Re-sent events (retries, the pull connector) are ignored, not doubled.
    event_id: Mapped[str | None] = mapped_column(String(80), nullable=True, unique=True)
    received_via: Mapped[str] = mapped_column(String(20), default="push")  # push | pull | manual
    bin_id: Mapped[str] = mapped_column(String(40))
    ts: Mapped[datetime] = mapped_column(DateTime, index=True)
    weight_before_g: Mapped[float] = mapped_column(Float)
    weight_after_g: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(20), default="plate")  # plate | kitchen | washing
    dish_id: Mapped[int | None] = mapped_column(ForeignKey("dishes.id"), nullable=True)
    dish_guess: Mapped[str | None] = mapped_column(String(80), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    reviewed: Mapped[bool] = mapped_column(Boolean, default=False)
    label_correct: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    media: Mapped[list] = mapped_column(JSON, default=list)
    firmware_version: Mapped[str] = mapped_column(String(40), default="")
    dish: Mapped[Dish | None] = relationship()

    @property
    def grams(self):
        return max(0.0, self.weight_after_g - self.weight_before_g)


class BinDevice(Base):
    """A smart bin we have heard from: when it last sent anything, so a silent bin shows up as a gap."""

    __tablename__ = "bin_devices"
    bin_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    firmware_version: Mapped[str] = mapped_column(String(40), default="")
    battery_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    location: Mapped[str] = mapped_column(String(80), default="")


# ---------------------------------------------------------------- context data
class CalendarDay(Base):
    __tablename__ = "calendar_days"
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    is_holiday: Mapped[bool] = mapped_column(Boolean, default=False)
    holiday_name: Mapped[str] = mapped_column(String(120), default="")
    is_fasting: Mapped[bool] = mapped_column(Boolean, default=False)
    fasting_name: Mapped[str] = mapped_column(String(120), default="")
    office_open: Mapped[bool] = mapped_column(Boolean, default=True)
    headcount_pct: Mapped[float] = mapped_column(Float, default=100.0)
    source: Mapped[str] = mapped_column(String(40), default="builtin")


EVENT_KINDS = {
    # kind: (label, default effect on demand in % before the kitchen has its own history of such days)
    "cricket": ("Cricket match", -8.0),
    "concert": ("Concert or big event nearby", 10.0),
    "exam": ("Exams", -5.0),
    "election": ("Election or dry day", -10.0),
    "dry_day": ("Dry day", -5.0),
    "wedding": ("Wedding season day", -6.0),
    "bandh": ("Strike, bandh or road closure", -35.0),
    "pollution": ("Pollution curbs (GRAP)", -8.0),
    "promo": ("Offer or promotion", 15.0),
    "other": ("Other event", 0.0),
}


class LocalEvent(Base):
    """Things outside the festival calendar that move demand: matches, concerts, exams, elections,
    dry days, bandhs, pollution curbs, the kitchen's own promotions. From a calendar feed, the
    built-in table or typed in by the team."""

    __tablename__ = "local_events"
    __table_args__ = (UniqueConstraint("date", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    name: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(20), default="other")
    impact_pct: Mapped[float | None] = mapped_column(Float, nullable=True)  # the team's own guess, if any
    slots: Mapped[str] = mapped_column(String(60), default="")  # empty = all day
    source: Mapped[str] = mapped_column(String(40), default="manual")


class MacroIndicator(Base):
    """Monthly economy-wide numbers (food inflation, fuel, LPG) and the kitchen's own cost index."""

    __tablename__ = "macro_indicators"
    __table_args__ = (UniqueConstraint("month", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    month: Mapped[date] = mapped_column(Date, index=True)  # first day of the month
    name: Mapped[str] = mapped_column(String(60))  # cpi_food_yoy | cpi_yoy | lpg_19kg | kitchen_basket
    value: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(40), default="manual")
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class MandiPrice(Base):
    __tablename__ = "mandi_prices"
    __table_args__ = (UniqueConstraint("date", "market", "commodity"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    market: Mapped[str] = mapped_column(String(80))
    commodity: Mapped[str] = mapped_column(String(80), index=True)
    min_price: Mapped[float] = mapped_column(Float)  # ₹ per quintal
    max_price: Mapped[float] = mapped_column(Float)
    modal_price: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(40))
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Weather(Base):
    __tablename__ = "weather"
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    tmax: Mapped[float] = mapped_column(Float)
    tmin: Mapped[float] = mapped_column(Float)
    rain_mm: Mapped[float] = mapped_column(Float, default=0.0)
    aqi: Mapped[float | None] = mapped_column(Float, nullable=True)  # US AQI, daily max (Open-Meteo air quality)
    source: Mapped[str] = mapped_column(String(40))
    is_forecast: Mapped[bool] = mapped_column(Boolean, default=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class SourceRun(Base):
    __tablename__ = "source_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(40), index=True)
    adapter: Mapped[str] = mapped_column(String(60), default="")
    ran_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    status: Mapped[str] = mapped_column(String(20))  # ok | fallback | failed
    rows: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(Text, default="")


# ---------------------------------------------------------------- engine outputs
class Forecast(Base):
    __tablename__ = "forecasts"
    __table_args__ = (UniqueConstraint("target_date", "slot", "dish_id", "run_date"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    run_date: Mapped[date] = mapped_column(Date, index=True)
    target_date: Mapped[date] = mapped_column(Date, index=True)
    slot: Mapped[str] = mapped_column(String(20))
    dish_id: Mapped[int] = mapped_column(ForeignKey("dishes.id"))
    predicted: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    baseline: Mapped[float] = mapped_column(Float, default=0.0)
    model: Mapped[str] = mapped_column(String(40))
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    dish: Mapped[Dish] = relationship()


class Plan(Base):
    __tablename__ = "plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    target_date: Mapped[date] = mapped_column(Date, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | approved
    buffer_pct: Mapped[float] = mapped_column(Float, default=10.0)
    buffer_mode: Mapped[str] = mapped_column(String(10), default="flat")  # flat | smart
    approved_by: Mapped[str] = mapped_column(String(80), default="")
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    lines: Mapped[list["PlanLine"]] = relationship(back_populates="plan", cascade="all, delete-orphan")
    buy_lines: Mapped[list["BuyLine"]] = relationship(back_populates="plan", cascade="all, delete-orphan")


class PlanLine(Base):
    __tablename__ = "plan_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"))
    slot: Mapped[str] = mapped_column(String(20))
    dish_id: Mapped[int] = mapped_column(ForeignKey("dishes.id"))
    forecast: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    suggested: Mapped[int] = mapped_column(Integer)  # forecast + buffer, rounded
    final: Mapped[int] = mapped_column(Integer)  # after manager edits
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    # Economics of the suggested number (see engine/plan.py): the chance it covers demand, and the
    # expected rupees of food left over vs margin lost to running out, at the final number.
    service_level: Mapped[float | None] = mapped_column(Float, nullable=True)
    exp_leftover_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    exp_lost_margin: Mapped[float | None] = mapped_column(Float, nullable=True)
    plan: Mapped[Plan] = relationship(back_populates="lines")
    dish: Mapped[Dish] = relationship()

    @property
    def cooked_kg(self):
        return round(self.final * self.dish.portion_g / 1000.0, 1)

    @property
    def batches(self):
        if not self.dish.batch_kg:
            return None
        return round(self.cooked_kg / self.dish.batch_kg, 1)


class BuyLine(Base):
    __tablename__ = "buy_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"))
    ingredient_id: Mapped[int] = mapped_column(ForeignKey("ingredients.id"))
    need: Mapped[float] = mapped_column(Float)  # purchase units
    in_stock: Mapped[float] = mapped_column(Float)
    to_buy: Mapped[float] = mapped_column(Float)  # rounded to packs
    packs: Mapped[int] = mapped_column(Integer, default=0)
    unit_price: Mapped[float] = mapped_column(Float, default=0.0)
    price_source: Mapped[str] = mapped_column(String(60), default="")
    price_stale: Mapped[bool] = mapped_column(Boolean, default=False)
    cost: Mapped[float] = mapped_column(Float, default=0.0)
    naive_buy: Mapped[float] = mapped_column(Float, default=0.0)  # what the kitchen's usual plan would buy
    plan: Mapped[Plan] = relationship(back_populates="buy_lines")
    ingredient: Mapped[Ingredient] = relationship()


class Outbox(Base):
    """Messages to the manager (WhatsApp) and replies from them."""

    __tablename__ = "outbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    direction: Mapped[str] = mapped_column(String(10), default="out")  # out | in
    channel: Mapped[str] = mapped_column(String(20), default="whatsapp")
    to: Mapped[str] = mapped_column(String(40), default="")
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="logged")  # logged | sent | failed | received
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id"), nullable=True)


class Upload(Base):
    __tablename__ = "uploads"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    filename: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20))  # ok | partial | failed
    rows_ok: Mapped[int] = mapped_column(Integer, default=0)
    rows_failed: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[list] = mapped_column(JSON, default=list)


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    level: Mapped[str] = mapped_column(String(10), default="info")  # info | warn | error
    kind: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(Text)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)
