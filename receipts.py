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

# Lines containing any of these words aren't products.
NOT_PRODUCT_WORDS = {
    "total", "subtotal", "sub", "tax", "balance", "change", "cash", "visa", "mastercard",
    "amex", "debit", "credit", "card", "tend", "tender", "payment", "paid", "due", "auth",
    "approval", "approved", "account", "acct", "ref", "trans", "transaction", "terminal",
    "savings", "saved", "discount", "coupon", "points", "rewards", "member", "items",
    "thank", "thanks", "receipt", "cashier", "store", "tel", "phone", "www", "survey",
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
    "tomato": "tomatoes", "pot": "potatoes", "potato": "potatoes", "appl": "apples",
    "apple": "apples", "oj": "orange juice", "pb": "peanut butter", "pnt": "peanut",
    "jce": "juice", "jc": "juice", "crl": "cereal", "cer": "cereal", "pst": "pasta",
    "spag": "spaghetti", "ric": "rice", "cof": "coffee", "cofe": "coffee", "tp": "toilet paper",
    "ppr": "paper", "twl": "towels", "dtrg": "detergent", "lndry": "laundry", "sp": "soap",
    "veg": "vegetable", "frz": "frozen", "chp": "chips", "crk": "crackers", "spnch": "spinach",
    "lett": "lettuce", "onn": "onions", "onion": "onions", "grlc": "garlic", "avo": "avocados",
    "strwb": "strawberries", "strw": "strawberries", "blub": "blueberries",
}

# Sizes and packaging words: they describe the product, not which product.
SIZE_WORDS = {
    "gal", "gallon", "hg", "qt", "pt", "oz", "fl", "lb", "lbs", "ct", "pk", "pack", "dz",
    "doz", "dozen", "ea", "each", "kg", "g", "ml", "l", "btl", "bottle", "can", "bag", "box",
}

PRICE_AT_END = re.compile(r"(-?\$?\d{1,4}[.,]\d{2})\s*[A-Z*]{0,2}\s*$")
DATE_PATTERNS = [
    # 12/16/2026, 12-16-26, 1/5/26 (US order: month first)
    (re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4}|\d{2})\b"), "mdy"),
    # 2026-12-16
    (re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), "ymd"),
]
MAX_LINE_LENGTH = 120


def words_of(text):
    """Lower-case words (letters, including accented ones) in text."""
    return re.findall(r"[^\W\d_]+", text.casefold())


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
    text = PRICE_AT_END.sub("", text)
    text = re.sub(r"\b\d{5,}\b", " ", text)          # item codes / barcodes
    text = re.sub(r"(\s+[FNTXB])+\s*$", "", text)   # tax flags printed before the price
    text = re.sub(r"^\s*\d+\s*(@|x)\s*", " ", text, flags=re.IGNORECASE)  # "2 @", "3 x"
    text = re.sub(r"\s+", " ", text).strip(" -*#:")
    return text[:MAX_LINE_LENGTH]


def product_lines(text):
    """Receipt lines that look like products, cleaned, in receipt order."""
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not PRICE_AT_END.search(line):
            continue
        if PRICE_AT_END.search(line).group(1).startswith("-"):
            continue  # a refund or discount line
        if NOT_PRODUCT_WORDS & set(words_of(line)):
            continue
        product = clean_product_text(line)
        if len(words_of(product)) == 0:
            continue
        lines.append(product)
    return lines


def plain_words(product_text):
    """Expanded, meaningful words of a product line: "BNLS CHKN BRST 2LB"
    -> ["boneless", "chicken", "breast"]."""
    words = []
    for word in words_of(product_text):
        expanded = ABBREVIATIONS.get(word, word)
        for part in expanded.split():
            if part not in SIZE_WORDS and len(part) > 1:
                words.append(part)
    return words


def _singular(word):
    """A rough singular, so "eggs" matches "egg" and "tomatoes" "tomato"."""
    for ending, replacement in (("ies", "y"), ("oes", "o"), ("es", "e"), ("s", "")):
        if word.endswith(ending) and len(word) > len(ending) + 2:
            return word[: -len(ending)] + replacement
    return word


def alias_key(product_text):
    """The form a receipt wording is remembered under (see ReceiptAlias):
    lower case, single spaces, no digits, so "GV 2% MLK GAL" and
    "gv  2%  mlk gal" are the same."""
    return " ".join(words_of(product_text))[:MAX_LINE_LENGTH]


def match_score(product_text, item_name):
    """How well a receipt line fits an item name, from 0.0 to 1.0.

    The share of the item name's words found on the line (ignoring plural
    endings). "Milk" vs "GV 2% MLK GAL" -> 1.0; "Peanut butter" vs
    "PNT BTR" -> 1.0; "Bread" vs "BNLS CHKN" -> 0.0.
    """
    line_words = {_singular(word) for word in plain_words(product_text)}
    name_words = [_singular(word) for word in words_of(item_name)]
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
    best, best_key = None, None
    for item in items:
        score = match_score(product_text, item.display_name)
        if score < MATCH_THRESHOLD:
            continue
        key = (score, item.is_staple, len(words_of(item.display_name)), _reverse_alpha(item.display_name))
        if best_key is None or key > best_key:
            best, best_key = item, key
    return best


def _reverse_alpha(name):
    """Sort key that makes "A" bigger than "B", so max() picks A-Z first."""
    return tuple(-ord(character) for character in name.casefold())


def guessed_name(product_text):
    """A tidy generic name for a line nothing matched: "ORG GRK YOG" ->
    "Organic greek yogurt". I can still change it before saving."""
    words = plain_words(product_text)
    if not words:
        return ""
    name = " ".join(words)
    return name[0].upper() + name[1:]


def receipt_fingerprint(purchased_on, store_id, raw_lines):
    """A short summary of a receipt, the same for the same receipt however
    the lines were ordered or spaced (see ReceiptImport.fingerprint)."""
    keys = sorted(alias_key(line) for line in raw_lines)
    summary = f"{purchased_on.isoformat()}|{store_id}|" + "\n".join(keys)
    return hashlib.sha256(summary.encode("utf-8")).hexdigest()
