"""Meal planner: saved dishes and the week plan built from them.

A dish is a recipe the household keeps: ingredients with a free-text amount
for cooking and, for shopping, a link to a Picnic product plus how many packs
of it one batch of the dish uses. The inventory counts whole packs, so packs
are the unit the plan and the stock can be compared in.

A plan entry is one thing eaten at one meal of one day by some persons. It
copies the dish's name as its title (and may have no dish at all: leftovers,
eating out), so the plan survives a dish being renamed or deleted.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.person import Person

#: The meals of a day, in display order.
SLOTS = ("frueh", "mittag", "abend")

meal_plan_entry_persons = Table(
    "meal_plan_entry_persons",
    Base.metadata,
    Column(
        "entry_id",
        Integer,
        ForeignKey("meal_plan_entries.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "person_id",
        Integer,
        ForeignKey("persons.id", ondelete="CASCADE"),
        primary_key=True,
    ),
)


class Dish(Base):
    __tablename__ = "dishes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    instructions: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: Portions one batch yields; ingredient amounts and packs refer to it.
    servings: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    #: Created by the planning assistant for a proposal nobody has accepted
    #: yet. Hidden from the dish list; deleted with its last proposal.
    draft: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    ingredients: Mapped[list[DishIngredient]] = relationship(
        back_populates="dish",
        cascade="all, delete-orphan",
        order_by="DishIngredient.position",
        lazy="selectin",
    )


class DishIngredient(Base):
    __tablename__ = "dish_ingredients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dish_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("dishes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    name: Mapped[str] = mapped_column(String, nullable=False)
    #: For the cook, free text: "250 g", "2 EL".
    amount: Mapped[str] = mapped_column(String, nullable=False, default="")
    #: Kept in the house anyway (salt, oil): never on the shopping list.
    staple: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    picnic_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    #: Copied so the dish reads without the Picnic catalog cache.
    picnic_name: Mapped[str | None] = mapped_column(String, nullable=True)
    #: Packs of the Picnic product one batch uses; fractions add up over a plan.
    packs: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    #: Who linked the Picnic product: "new" (nobody yet, open for the
    #: groomer), "auto" (the groomer, sure), "unsure" (the groomer, please
    #: check), "manual" (a person), "none" (no product wanted or found:
    #: don't try again).
    link_state: Mapped[str] = mapped_column(
        String, nullable=False, default="new", server_default="new"
    )

    dish: Mapped[Dish] = relationship(back_populates="ingredients")


class MealPlanEntry(Base):
    __tablename__ = "meal_plan_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    slot: Mapped[str] = mapped_column(String, nullable=False)
    #: Order within one day+slot cell.
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    dish_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("dishes.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    note: Mapped[str] = mapped_column(String, nullable=False, default="")
    #: Portions cooked; None = one per person eating.
    servings: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Suggested by the planning assistant, not accepted yet. Shown dashed,
    #: left out of the shopping need unless asked for.
    proposed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    #: Set once the groomer has looked for a dish for this entry.
    groomed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    dish: Mapped[Dish | None] = relationship(lazy="selectin")
    persons: Mapped[list[Person]] = relationship(
        secondary=meal_plan_entry_persons, lazy="selectin", order_by=Person.name
    )
