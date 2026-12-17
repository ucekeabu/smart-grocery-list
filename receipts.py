"""Reading receipt text: find the product lines and the date, and guess
which of my items each line is.

Pure Python, no database and no Flask (tests: tests/test_receipts.py).
The phone turns the photo into text (Tesseract.js, see
static/js/receipt.js); this file only ever sees that text, and
services.py saves what I confirm.

Receipts are messy: shouty abbreviations ("BNLS CHKN BRST"), prices,
codes, totals, card numbers. So the rules are simple and forgiving:
1. A product line is a line that ends in a price (4.99), and isn't a
   total, tax, payment or change line.
2. Clean the words: drop codes, quantities and sizes, and expand common
   abbreviations with a small table (MLK -> milk).
3. Match against my items by shared words. Anything unsure is left for me
   to fill in on the review screen; nothing is saved until I confirm.
"""

import hashlib
import re
from datetime import date

from text_cleaning import singular, words

# Lines containing any of these words aren't products. Words that are also
# in product names ("SUB ROLLS", "MEMBER'S MARK", "STORE BRAND", "GIFT CARD")
# are deliberately left out: payment lines are still caught by the others.
NOT_PRODUCT_WORDS = {
    "total", "subtotal", "tax", "balance", "change", "cash", "visa", "mastercard",
    "amex", "debit", "credit", "tend", "tender", "payment", "paid", "due", "auth",
    "approval", "approved", "account", "acct", "ref", "trans", "transaction", "terminal",
    "savings", "saved", "discount", "coupon", "points", "rewards", "items",
    "thank", "thanks", "receipt", "cashier", "tel", "phone", "www", "survey",
}

# Common receipt shorthand -> plain words. Deliberately small: anything not
# here is left as it is, and I can correct the match on the review screen.
ABBREVIATIONS = {
    "mlk": "milk", "mk": "milk", "whl": "whole", "chkn": "chicken", "chk": "chicken",
    "brst": "breast", "bnls": "boneless", "sknls": "skinless", "grd": "ground", "bf": "beef",
    "org": "organic", "orgnc": "organic", "brd": "bread", "wht": "white", "wwht": "wheat",
    "ww": "wheat", "egg": "eggs", "lg": "large", "ban": "bananas", "bnna": "bananas",
    "banana": "bananas", "yog": "yogurt", "ygrt": "yogurt", "grk": "greek", "chs": "cheese",
    "chz": "cheese", "ched": "cheddar", "mozz": "mozzarella", "btr": "butter", "tom": "tomatoes",
    "tomato": "tomatoes", "potato": "potatoes", "appl": "apples",
    "apple": "apples", "oj": "orange juice", "pb": "peanut butter", "pnt": "peanut",
    "jce": "juice", "jc": "juice", "crl": "cereal", "cer": "cereal", "pst": "pasta",
    "spag": "spaghetti", "ric": "rice", "cof": "coffee", "cofe": "coffee", "tp": "toilet paper",
    "ppr": "paper", "twl": "towels", "dtrg": "detergent", "lndry": "laundry", "sp": "soap",
    "veg": "vegetable", "frz": "frozen", "chp": "chips", "crk": "crackers", "spnch": "spinach",
    "lett": "lettuce", "onn": "onions", "onion": "onions", "grlc": "garlic", "avo": "avocados",
    "strwb": "strawberries", "strw": "strawberries", "blub": "blueberries",
    "spkl": "sparkling", "wtr": "water", "sod": "soda",
}

# Sizes and packaging words: they describe the product, not which product.
SIZE_WORDS = {
    "gal", "gallon", "hg", "qt", "pt", "oz", "fl", "lb", "lbs", "ct", "pk", "pack", "dz",
    "doz", "dozen", "ea", "each", "kg", "g", "ml", "l", "btl", "bottle", "can", "bag", "box",
}

# A price at the end of a line, maybe followed by a tax letter: "3.48 N".
# (?<![\d.,]) = not part of a longer number, so the "16.26" in a date
# like 12.16.26 isn't mistaken for a price. Lines have their spaces
# collapsed first (see product_lines), which also keeps this fast.
PRICE_AT_END = re.compile(r"(?<![\d.,])(-?\$?\d{1,4}[.,]\d{2})\s?[A-Z*]{0,2}\s?$")
DATE_PATTERNS = [
    # 12/16/2026, 12-16-26, 1/5/26 (US order: month first)
    (re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4}|\d{2})\b"), "mdy"),
    # 2026-12-16
    (re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), "ymd"),
]
MAX_LINE_LENGTH = 120



def find_date(text, today):
    """The first sensible purchase date on the receipt, or None.

    "Sensible" = a real calendar date, not in the future and not more
    than a year old: OCR misreads (13/45/2026) and old dates are ignored.
    """
    for pattern, order in DATE_PATTERNS:
        for match in pattern.finditer(text):
            first, second, third = (int(part) for part in match.groups())
            if order == "mdy":
                year = third + 2000 if third < 100 else third
                month, day = first, second
            else:
                year, month, day = first, second, third
            try:
                found = date(year, month, day)
            except ValueError:
                continue
            if found <= today and (today - found).days <= 366:
                return found
    return None


def clean_product_text(text):
    """The product part of a line: no price, codes or quantities."""
    text = " ".join(text.split())
    text = PRICE_AT_END.sub("", text)
    # Item codes / barcodes, with the tax letter some stores print right
    # after them ("007874235186 F"). A single letter anywhere else is kept:
    # it may be part of the name ("VITAMIN B").
    text = re.sub(r"\b\d{5,}(\s+[A-Z]\b)?", " ", text)
    text = re.sub(r"^\s*\d+\s*(@|x)\s*", " ", text, flags=re.IGNORECASE)  # "2 @", "3 x"
    text = re.sub(r"\s+", " ", text).strip(" -*#:")
    return text[:MAX_LINE_LENGTH]


def product_lines(text):
    """Receipt lines that look like products, cleaned, in receipt order."""
    lines = []
    for line in text.splitlines():
        # Single spaces: OCR output can have long runs of them.
        line = " ".join(line.split())
        price = PRICE_AT_END.search(line)
        if price is None:
            continue
        if price.group(1).startswith("-"):
            continue  # a refund or discount line
        if NOT_PRODUCT_WORDS & set(words(line)):
            continue
        product = clean_product_text(line)
        if len(words(product)) == 0:
            continue
        lines.append(product)
    return lines


def _expanded_words(product_text):
    """(word, came_from_abbreviation) pairs for a product line, with sizes
    and single letters dropped: "GV 2% MLK GAL" -> [("gv", False), ("milk", True)]."""
    pairs = []
    for word in words(product_text):
        expanded = ABBREVIATIONS.get(word)
        parts = expanded.split() if expanded else [word]
        for part in parts:
            if part not in SIZE_WORDS and len(part) > 1:
                pairs.append((part, expanded is not None))
    return pairs


def plain_words(product_text):
    """Expanded, meaningful words of a product line: "BNLS CHKN BRST 2LB"
    -> ["boneless", "chicken", "breast"]."""
    return [word for word, _ in _expanded_words(product_text)]


def alias_key(product_text):
    """The form a receipt wording is remembered under (see ReceiptAlias):
    lower case, single spaces, no digits, so "GV 2% MLK GAL" and
    "gv  2%  mlk gal" are the same."""
    return " ".join(words(product_text))[:MAX_LINE_LENGTH]


def match_score(product_text, item_name):
    """How well a receipt line fits an item name, from 0.0 to 1.0.

    The share of the item name's words found on the line (ignoring plural
    endings). "Milk" vs "GV 2% MLK GAL" -> 1.0; "Peanut butter" vs
    "PNT BTR" -> 1.0; "Bread" vs "BNLS CHKN" -> 0.0.
    """
    line_words = {singular(word) for word in plain_words(product_text)}
    name_words = [singular(word) for word in words(item_name)]
    if not name_words or not line_words:
        return 0.0
    found = sum(1 for word in name_words if word in line_words)
    return found / len(name_words)


# Below this, the review screen suggests nothing and I type the name.
MATCH_THRESHOLD = 0.6


def best_match(product_text, items):
    """The item (from `items`, each with .display_name and .is_staple) that
    best fits a receipt line, or None if nothing fits well enough.

    Ties go to a staple, then to the longer (more specific) name, then
    alphabetically, so the answer is always the same.
    """
    # Going through the items A-Z and only replacing the best on a strictly
    # better score means that on a full tie, the first name A-Z wins.
    items_a_to_z = sorted(items, key=lambda item: item.display_name.casefold())
    best, best_key = None, None
    for item in items_a_to_z:
        score = match_score(product_text, item.display_name)
        if score < MATCH_THRESHOLD:
            continue
        key = (score, item.is_staple, len(words(item.display_name)))
        if best_key is None or key > best_key:
            best, best_key = item, key
    return best


def guessed_name(product_text):
    """A tidy generic name for a line nothing matched. I can still change it
    before saving.

    If some words were recognised abbreviations, only those are used: the
    rest are usually brand names ("GV 2% MLK GAL" -> "Milk", not "Gv milk"),
    and keeping them would split one product's history across brands.
    Otherwise every word is kept: "ROMA TOMATOES" -> "Roma tomatoes".
    """
    pairs = _expanded_words(product_text)
    recognised = [word for word, from_abbreviation in pairs if from_abbreviation]
    chosen = recognised or [word for word, _ in pairs]
    if not chosen:
        return ""
    name = " ".join(chosen)
    return name[0].upper() + name[1:]


def receipt_fingerprint(purchased_on, store_id, raw_lines):
    """A short summary of a receipt, the same for the same receipt however
    the lines were ordered or spaced (see ReceiptImport.fingerprint)."""
    keys = sorted(alias_key(line) for line in raw_lines)
    summary = f"{purchased_on.isoformat()}|{store_id}|" + "\n".join(keys)
    return hashlib.sha256(summary.encode("utf-8")).hexdigest()
