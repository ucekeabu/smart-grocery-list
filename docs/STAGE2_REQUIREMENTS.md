# Stage 2 requirements (for testers)

Read STAGE1_REQUIREMENTS.md first: everything there must still hold (cumulative).

Stage 2 scope = **Trip mode UI**: mobile-first styling, bottom navigation, fixed input bar,
autocomplete, progress bar, completed-item sorting, sticky group headers, improved HTMX
interactions, loading and empty states, mobile usability.

**Still out of scope (do NOT fail Stage 2 for these):** store name / store switching at the
top of Trip (Stage 3), geolocation, aisle learning / aisle picker / aisle-based sorting
(Stage 4; for now Trip is grouped by *category* in a fixed default order), automatic category
guessing (new items are "Other"), smart nudges, login.

## Trip screen
- Progress bar with text, e.g. "7 of 12 done". It must match the real counts.
- To-buy items grouped by category in the default order Produce, Dairy, Meat, Frozen, Bakery,
  Pantry, Snacks, Drinks, Household, Personal Care, Other. Empty groups hidden. Group headers
  stick to the top while scrolling.
- Large check-off controls. Checked items get strikethrough and move to an "In the cart"
  section at the bottom. Undo available.
- Finish Trip button. Unchecked items can be carried into the next trip.
- Empty and "all done" states.

## Adding items (bottom bar)
- The input bar is fixed near the bottom of the screen, above the bottom navigation, reachable
  with one hand. It must never cover list items (you can scroll every item into view above it).
- Press Enter to add. Staple / "Just this once" toggle, remembered between adds.
- After a successful add the text box clears. After an error the typed text stays.
- Autocomplete from previously entered items (staples AND past one-off items),
  case-insensitive, names that start with the typed text first, then names containing it.
  At most 6 suggestions. Tapping a suggestion adds that item (no retyping, no duplicate).
- Clear feedback after adding (a toast above the bar; success toasts fade out by themselves).
- Server-side validation from Stage 1 still applies to everything, including suggestion taps.

## General UI
- Mobile-first, usable at 390×844, adapts to smaller phones (e.g. 320×568) and desktop.
- Tap targets ≥ 44×44 px. No horizontal scrolling. Respect safe areas. Bottom nav between
  Pantry and Trip. Text + icons, not colour alone. Accessible contrast.
- HTMX updates only the list (no full reloads). A loading indicator appears for slow requests.
- No unnecessary modals or confirmation dialogs. JavaScript kept to an absolute minimum.
- Clean consumer-grocery look: off-white background, one green accent, subtle borders,
  minimal shadows.
