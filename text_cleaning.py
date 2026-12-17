"""Cleaning up text typed by me or downloaded from the map.

Item names (services.py) and store names from OpenStreetMap
(store_finder.py) are cleaned the same way, so this lives in its own
small file that both can import.
"""

import unicodedata

# Invisible "format" characters that are allowed to stay in a name,
# because emoji need them:
ZERO_WIDTH_JOINER = "\u200d"  # glues emoji together, e.g. 👨 + 🍳 -> 👨‍🍳
EMOJI_TAG_CHARACTERS = range(0xE0020, 0xE0080)  # used by flags like 🏴󠁧󠁢󠁳󠁣󠁴󠁿


def tidy_text(raw_text):
    """Trim, collapse spaces and remove invisible characters. May return "".

    Shared by item names and store details, so both are cleaned the same way.
    """
    if raw_text is None:
        return ""
    # NFC joins accents to their letters, so "é" typed two different ways
    # is stored the same way.
    text = unicodedata.normalize("NFC", str(raw_text))
    text = _remove_invisible_characters(text)
    return " ".join(text.split())


def _remove_invisible_characters(name):
    """Remove characters you can't see, so "Milk" + an invisible character
    doesn't become a second, identical-looking "Milk".

    - Control characters (tabs, newlines, NUL...) become spaces.
    - Invisible "format" characters (zero-width space, soft hyphen...) are
      dropped, EXCEPT the ones emoji are built from.
    """
    kept = []
    for position, char in enumerate(name):
        kind = unicodedata.category(char)
        if kind == "Cc":
            kept.append(" ")
        elif kind == "Cf":
            if char == ZERO_WIDTH_JOINER and _is_between_symbols(name, position):
                kept.append(char)
            elif ord(char) in EMOJI_TAG_CHARACTERS:
                kept.append(char)
            # Any other invisible character is dropped.
        else:
            kept.append(char)
    return "".join(kept)


def _is_between_symbols(name, position):
    """True if the characters on both sides are emoji-like (not letters,
    digits or spaces). A joiner is only meaningful between emoji parts.
    """
    if position == 0 or position == len(name) - 1:
        return False
    before, after = name[position - 1], name[position + 1]
    return not (before.isalnum() or before.isspace() or after.isalnum() or after.isspace())
