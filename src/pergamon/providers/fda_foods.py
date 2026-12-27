"""Kinds of food in FDA recalls, by the words that a label or a company name holds.

FDA gives a recall no code for the kind of food or of company. So a kind is a list of words, and
each row says whether the company's name or only the product held one of them.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import JsonValue

FoodType = Literal[
    "bakery", "dairy", "ice_cream", "produce", "seafood", "candy", "snacks", "nuts", "spices",
    "prepared_meals", "beverages", "pasta_and_grains", "sauces", "supplements", "infant_food",
    "pet_food",
]  # fmt: skip

# Words of a product, words of a company name, and words of a product that rule it out.
_TYPES: dict[str, tuple[str, str, str]] = {
    "bakery": (
        "bread breads bun buns bagel bagels cake cakes cupcake cupcakes cheesecake cookie cookies "
        "pastry pastries pie pies muffin muffins croissant croissants donut donuts doughnut "
        "doughnuts brownie brownies biscuit biscuits danish tart tarts scone scones baguette "
        "tortilla tortillas dough focaccia brioche strudel",
        "bakery bakeries baker bakers baking bakehouse bakeshop patisserie donut donuts bagel "
        "bagels bread breads cookie cookies pastry pastries tortilleria panaderia",
        "ice cream",
    ),
    "dairy": (
        "milk cheese cheeses yogurt yoghurt butter cream queso kefir cheddar mozzarella ricotta",
        "dairy dairies creamery creameries cheese milk",
        "ice cream;peanut butter;almond butter;nut butter;cashew butter;coconut milk;almond milk;"
        "milk chocolate",
    ),
    "ice_cream": (
        "gelato sorbet sherbet popsicle popsicles",
        "gelato creamery icecream",
        "",
    ),
    "produce": (
        "lettuce spinach salad salads onion onions tomato tomatoes cucumber cucumbers pepper "
        "peppers mushroom mushrooms sprouts cantaloupe melon melons apple apples peach peaches "
        "mango mangoes avocado avocados berries strawberries blueberries carrot carrots broccoli "
        "kale celery cilantro basil papaya papayas potatoes cabbage",
        "produce farms farm growers orchards mushroom mushrooms sprouts",
        "",
    ),
    "seafood": (
        "fish salmon tuna shrimp oyster oysters clam clams mussel mussels crab lobster scallop "
        "scallops herring mackerel trout cod tilapia squid caviar roe catfish",
        "seafood seafoods fish fisheries fishery oyster oysters shellfish smokehouse",
        "",
    ),
    "candy": (
        "candy candies chocolate chocolates truffle truffles fudge caramel caramels gummies gummy "
        "toffee lollipop lollipops marshmallow",
        "candy candies chocolate chocolates chocolatier confections confectionery confectioners",
        "ice cream",
    ),
    "snacks": (
        "chips crackers cracker pretzel pretzels popcorn granola snack snacks puffs crisps jerky",
        "snack snacks popcorn pretzel pretzels chips",
        "",
    ),
    "nuts": (
        "almond almonds pistachio pistachios cashew cashews walnut walnuts pecan pecans peanut "
        "peanuts hazelnut hazelnuts macadamia seeds tahini",
        "nut nuts pistachio pistachios peanut peanuts pecan pecans almond almonds",
        "",
    ),
    "spices": (
        "spice spices seasoning seasonings cinnamon turmeric paprika cumin oregano curry masala",
        "spice spices seasoning seasonings",
        "",
    ),
    "prepared_meals": (
        "sandwich sandwiches wrap wraps burrito burritos pizza pizzas soup soups entree entrees "
        "meal meals sushi hummus dumpling dumplings lasagna",
        "deli catering kitchen kitchens meals sushi pizza",
        "",
    ),
    "beverages": (
        "juice juices water tea teas coffee soda beverage beverages drink drinks smoothie "
        "smoothies kombucha lemonade cider",
        "beverage beverages juice juices tea coffee bottling water",
        "",
    ),
    "pasta_and_grains": (
        "pasta noodle noodles rice flour cereal oats oatmeal quinoa cornmeal grits ravioli",
        "pasta noodle noodles milling mills rice",
        "",
    ),
    "sauces": (
        "sauce sauces dressing dressings salsa dip dips ketchup mustard mayonnaise vinegar pesto "
        "marinade gravy",
        "sauce sauces salsa dressings condiments",
        "",
    ),
    "supplements": (
        "supplement supplements capsule capsules tablet tablets vitamin vitamins probiotic "
        "protein kratom herbal",
        "nutrition nutraceuticals nutraceutical supplements vitamins labs herbs",
        "",
    ),
    "infant_food": ("infant infants baby toddler toddlers", "infant baby", ""),
    "pet_food": ("dog dogs cat cats pet pets kibble", "pet pets", ""),
}  # fmt: skip
# Two words that belong together.
_PHRASES = {"ice_cream": ("ice cream",)}
_NAME, _PRODUCT = "company name", "product"


def condition(food_type: str) -> str:
    """The kind of food as a condition in the query language of openFDA."""
    product, name, never = _TYPES[food_type]
    words = [*product.split(), *(f'"{phrase}"' for phrase in _PHRASES.get(food_type, ()))]
    asked = f"product_description:({' OR '.join(words)})"
    if never:
        # A bakery's ice cream cake still counts, because its name is asked for apart.
        rest = " OR ".join(f'"{phrase}"' for phrase in never.split(";"))
        asked = f"({asked} AND NOT product_description:({rest}))"
    return f"({asked} OR recalling_firm:({' OR '.join(name.split())}))"


def matched_by(food_type: str, row: dict[str, JsonValue]) -> str:
    """Whether the name of the company says what it makes, or only this product does."""
    words = _TYPES[food_type][1].split()
    name = str(row.get("recalling_firm") or "").casefold()
    return _NAME if {*re.findall(r"[a-z]+", name)} & {*words} else _PRODUCT


def companies(rows: list[JsonValue]) -> list[JsonValue]:
    """One line for each company, because one recall has a row for every product."""
    out: dict[tuple[str, str], dict[str, JsonValue]] = {}
    events: dict[tuple[str, str], set[str]] = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("recalling_firm"):
            continue
        key = str(row["recalling_firm"]), str(row.get("city") or "")
        one = out.setdefault(
            key,
            {
                "company": key[0],
                "city": row.get("city"),
                "state": row.get("state"),
                "recalls": 0,
                "newest_report_date": row.get("report_date"),
                "newest_reason": row.get("reason_for_recall"),
            },
        )
        if match := row.get("food_type_match"):
            one["food_type_match"] = match
        events.setdefault(key, set()).add(str(row.get("event_id") or row.get("recall_number")))
        one["recalls"] = len(events[key])
    return [*out.values()]
