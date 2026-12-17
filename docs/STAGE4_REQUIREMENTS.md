# Stage 4 requirements (for testers)

Read STAGE1–3_REQUIREMENTS.md first: everything there must still hold, EXCEPT that new items no
longer start as "Other" (they get a guessed category; five older tests were corrected for this).

Stage 4 scope = **Aisle learning**: automatic category classification, aisle picker,
store-specific aisle mappings, chain-level fallback, custom section labels, learned section
order, aisle-based Trip sorting, editing incorrect mappings.

**Still out of scope (do NOT fail Stage 4 for these):** smart nudges / "Probably running low?",
login, deployment, HTTPS.

## Automatic categories
- New items get a category from a Python keyword dictionary (`services.CATEGORY_KEYWORDS`,
  `guess_category`). Categories: Produce, Dairy, Meat, Frozen, Bakery, Pantry, Snacks, Drinks,
  Household, Personal Care, Other.
- Predictable matching: whole words only (no substrings: "Pineapple" must not match via
  "apple" unless "pineapple" itself is a keyword; "Scallion" must not match "lion"); simple
  plurals match ("Bananas", "Cherries", "Tomatoes"); "frozen"/"canned" anywhere decide Frozen /
  Pantry; otherwise the longest keyword wins, then the one nearest the end of the name.
  No match → "Other". Unicode/emoji safe.
- Existing items are never re-categorized. Staples' category can be corrected in Pantry → Edit.

## Locations and mappings
- A location is either a numbered aisle (1–200; the picker grid shows 1–30, larger numbers can
  be typed as "42" or "aisle 42") or a named section (≤ 40 chars, e.g. "Back wall", "Produce").
- AisleMapping = one CONFIRMED location per (physical store, item). Saving again replaces it for
  that store only. Mappings at other stores — even of the same chain — are never changed.
- Section labels reuse the store's existing spelling ignoring case ("back wall" → "Back wall").

## Aisle picker
- After checking off an item (HTMX) at a store where it has no confirmed location, an optional
  "Where is X?" panel appears at the bottom: chain guess (if any), places used at this store,
  aisle grid 1–30, the item's category first then example sections and other categories, a text
  box for anything else, and Skip. Skip / tapping anything else saves nothing.
- It is NOT shown when: no store is chosen; the item already has a confirmed location there;
  the request isn't HTMX (then the 📍 button is the way in).
- 📍 on any to-buy row (when a store is chosen) and on bought rows (when the purchase had a
  store) opens the picker to set, change or Forget a location. A bought item's location is
  saved for the store where it was checked off, even after switching stores.
- Invalid input (blank, too long, aisle 0 / 201, junk numbers) → friendly error, picker stays
  open with the typed text kept, nothing saved.

## Chain-level fallback (estimates)
- No confirmed location here, store has a chain_key, and other stores of that chain have
  confirmed locations → an ESTIMATE, computed on the fly, never saved.
- Disagreement: most stores agreeing wins; then most recently updated; then lowest aisle /
  alphabetical label. Deterministic.
- Confirmed location at this store always overrides the estimate. Independent stores (no chain)
  never get estimates. Estimated rows are labelled "≈ Guess from other <chain>"; the picker shows
  the guess as a one-tap confirm button.

## Trip sorting
- With a store chosen, to-buy items are grouped by location: numbered aisles in numeric order
  (2 before 10), sections by learned walking order, then unknown items grouped by category
  (CATEGORIES order, header says "by category"), then other unlearned labels alphabetically.
  An unplaced item whose category equals a section label joins that section's group.
- Without a store, grouping is by category as before.

## Learned walking order
- When a trip is finished, for each store checked off at: the confirmed locations of bought
  items in check-off order. A section's observed position = 0 if first, else previous place's
  position + 0.5 (aisle n counts as n). Averaged over trips (SectionOrder). Only the first visit
  to a section per trip counts. Undone check-offs and skipped pickers are not observations.
  Finishing twice doesn't learn twice.

## Seed
- FreshWay Maple Ave and Harbor St have different numbered aisles; Corner Garden Grocer uses
  sections with a seeded walking order (Front, Back wall, Checkout area). Re-seeding adds nothing.
