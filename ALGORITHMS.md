# How the smart parts work

This app has three pieces of logic worth studying:

1. **Adaptive route ordering:** sorting the Trip list in the order you walk the store.
2. **Predictive restocking:** "Probably running low?".
3. **Receipt processing:** turning a receipt into purchase history.

Each one lives in its own small file with no Flask or database code, so you can read it, run
it and test it on its own:

| Piece | Algorithm | Connected to the app in | Tests | Benchmark |
|---|---|---|---|---|
| Route ordering | `route_order.py` | `services.py`: `walking_route`, `past_routes_at`, `group_by_location` | `tests/test_route_order.py` | `benchmarks/route_benchmark.py` |
| Restocking | `restock.py` | `services.py`: `restock_estimate`, `get_restock_suggestions`, `snooze_suggestion` | `tests/test_restock.py`, `tests/test_nudges.py` | `benchmarks/restock_benchmark.py` |
| Receipts | `receipts.py` (+ `static/js/receipt.js`) | `services.py`: `review_receipt`, `save_receipt`, `most_bought` | `tests/test_receipts.py` | (none) |

Run both benchmarks yourself. They use fixed random seeds, so you get the same numbers as below:

```bash
python benchmarks/route_benchmark.py
python benchmarks/restock_benchmark.py
```

---

## 1. Adaptive route ordering (`route_order.py`)

### The problem

The Trip list should follow your path through the store, so you never walk back for something
you passed. The app has no store maps; all it knows is **the order you checked things off**
on past trips, plus where you said each item is (aisle 7, Back wall...).

### Why the first version was replaced

Stage 4 gave every section an average "position", e.g. "just after aisle 7" = 7.5. A
small trip that went only Bakery → Dairy recorded Bakery at position 0, as if it were the
first thing in the store. A few small trips like that pulled Bakery to the front of
the list for good. An incomplete trip shouldn't be able to say anything about the
sections it never visited.

### The algorithm: pairwise votes

1. **Each trip becomes a list of places** in check-off order, keeping only the **first** visit
   to each place. (Going back to Produce for a forgotten lemon doesn't mean Produce is at the
   end of the store.)
2. **Each trip votes on pairs.** In a trip Produce → Aisle 3 → Back wall, the pairs
   *Produce before Aisle 3*, *Produce before Back wall* and *Aisle 3 before Back wall* each get
   a vote. A small trip only votes on the pairs it actually saw, so it can't move a
   section past places it never visited.
3. **Newer trips count more.** The newest trip's votes weigh 1, the one before 0.9, then 0.81
   and so on (`RECENCY_FADE = 0.9`). Stores get rearranged, and old trips slowly fade.
4. **Find the order that agrees with the most votes.** Doing this perfectly is a known hard
   problem (the *minimum feedback arc set*), so the code uses two simple passes. They don't
   always find the very best order (see "Exact check" below), but they're fast and always give
   the same answer:
   - **Insert:** put places in one at a time, each at the position that breaks the fewest
     votes.
   - **Swap:** swap neighbours while the votes say they're the wrong way round.
5. **Starting guess only breaks ties.** With no trips at all, or between two places never
   seen together, the order is: numbered aisles by number, then sections by the usual category
   order. A real trip always outweighs it.

### Worked example (you can check it by hand)

Three trips at one store, oldest first:

| Trip | Order checked off | Weight |
|---|---|---|
| T1 | Produce → Dairy → Bakery | 0.81 |
| T2 | Bakery → Dairy *(a small trip)* | 0.9 |
| T3 | Produce → Dairy → Bakery | 1.0 |

Votes:

| Pair | Comes from | Total |
|---|---|---|
| Produce before Dairy | T1 + T3 | 0.81 + 1 = **1.81** |
| Produce before Bakery | T1 + T3 | **1.81** |
| Dairy before Bakery | T1 + T3 | **1.81** |
| Bakery before Dairy | T2 | **0.9** |

Order **Produce, Dairy, Bakery** breaks 0.9 (T2's vote). The other way, **Produce, Bakery,
Dairy**, breaks 1.81. So the answer is Produce, Dairy, Bakery: the small trip lost the vote,
and it never had any say about Produce. Check it in Python:

```python
from route_order import learn_route
learn_route([["Produce", "Dairy", "Bakery"], ["Bakery", "Dairy"], ["Produce", "Dairy", "Bakery"]])
# ['Produce', 'Dairy', 'Bakery']
```

### How the app uses it

`services.past_routes_at(store_id)` reads the store's last 30 **finished** trips from the
database. It uses each item's **confirmed** spot at that store, and leaves out the rest:

- **Undone check-offs** have no purchase.
- **Skipped aisles** have no confirmed spot.
- **Chain guesses** are not confirmed.

`services.walking_route(store)` runs `learn_route` on those trips, with the starting guess.
`group_by_location` then shows the Trip groups in that order.

The order is **worked out again each time the Trip page is drawn**, not saved when a trip
finishes. That has three benefits:

- Finishing a trip twice can't count it twice.
- Undoing a finish needs no clean-up.
- Fixing an item's aisle also fixes what older trips taught.

### Complexity

With *T* trips (at most 30), *k* places per trip and *n* places in the store:

- **Counting votes:** O(*T·k²*) time.
- **Insertion:** O(*n³*). Each of *n* places tries *n* positions, and each costs O(*n*).
- **Each swap pass:** O(*n*) neighbour comparisons. Every swap strictly lowers the broken
  votes, so the passes always stop, but how many passes it takes isn't bounded here; on the
  benchmark it's a handful.
- **Space:** O(*n²*) for the votes.

A real store has roughly 5–40 places, so this is at most a few tens of thousands of steps per
page. It's worked out again on every Trip update, so it gets slow with hundreds of places: the
breaker tester measured about 1 second for the Trip page with 300 places, and 3 seconds with
500.

### Benchmark

`benchmarks/route_benchmark.py` simulates shoppers on **made-up store layouts**:

- Shoppers walk the true route with some noise: neighbouring places get swapped 20% of the
  time, a forgotten item is fetched at the end 15% of the time, and 30% of trips are small
  (1–3 places).
- Each trip's list is ordered using **only the earlier trips**, then compared with the true
  route.
- 20 shoppers × 40 trips per layout, with fixed seeds.

There is no real store geometry in this app, so the "extra steps" figure is measured on a
**made-up one-dimensional path**: each place on the true route is one step further along. It
measures back-and-forth walking on these test layouts, not metres in a real store. No
shortest-path optimisation is claimed.

| Layout (all synthetic) | Unordered | Static sort | Stage 4 average | **Adaptive (0.9)** |
|---|---|---|---|---|
| A. Aisles walked 1→12 | 50.3% | 79.1% | 92.7% | **97.7%** |
| B. Aisles walked 12→1 | 49.9% | 23.9% | 29.8% | **94.8%** |
| C. Named sections only | 49.4% | 44.7% | 95.4% | **98.7%** |
| D. Store rearranged after trip 20 | 51.1% | 51.6% | 50.1% | **79.7%** |

*Share of pairs of places put in the right order (higher is better).*

| Layout | Unordered | Static sort | Stage 4 average | **Adaptive (0.9)** |
|---|---|---|---|---|
| A | 2.49 / 29.2 | 0.82 / 16.8 | 0.66 / 4.3 | **0.22 / 1.3** |
| B | 2.48 / 27.9 | 4.13 / 22.2 | 3.73 / 20.5 | **0.40 / 2.5** |
| C | 2.30 / 15.3 | 2.32 / 18.2 | 0.51 / 1.5 | **0.10 / 0.5** |
| D | 2.44 / 29.6 | 2.57 / 19.9 | 2.39 / 19.0 | **1.14 / 8.7** |

*Walk-backs per list / extra steps per list (lower is better). Full tables:
`benchmarks/route_results.md`.*

**Why fade 0.9.** The benchmark also tried two other fade values:

| Fade | Stable layouts (A–C) | Rearranged store (D) |
|---|---|---|
| 1.0 (no fading) | 0.2–0.5 points better | 58.0%: slow to adapt |
| 0.7 | 1.7–2.0 points worse | 85.4% |
| **0.9** | — | 79.7% |

0.9 gives up very little when the store stays the same and adapts much better when it changes.

**Fair check.** The fade was chosen looking at the first 20 simulated shoppers. The benchmark
also re-runs every layout on 20 fresh shoppers that played no part in choosing it. Adaptive
(0.9) scores 97.8%, 95.0%, 98.9% and 79.6% on layouts A–D there, almost the same as above, so
the choice isn't a lucky fit.

**Exact check.** On 300 random small cases (4–7 places, with deliberately contradictory trips;
not a store layout), the two quick passes were compared with trying every possible order.
They found an order as good as the best one in **230 of 300 cases (77%)**. In the other 70 they
broke on average 0.65 more vote weight than the best order. Real trips at one store mostly
agree with each other, so they're easier than these random cases.

### Limitations

- **Only places with a confirmed spot count.** Items you always skip in the aisle picker don't
  teach anything.
- **Check-off order isn't always walking order.** If you check things off in a batch at the
  checkout, the app learns the order you tapped them.
- **The benchmark layouts are synthetic**, and the noise model is simple. The numbers compare
  the methods with each other; they aren't a promise about a particular store.
- **The quick search isn't exact** (77% exact on hard random cases, above).
- **No real distances.** The app knows *order*, not where things physically are.

---

## 2. Predictive restocking (`restock.py`)

### The algorithm

For each staple:

1. **Take the days you bought it.** Two purchases on one day count as one day.
2. **Work out the gaps** between consecutive days. For example:

   ```
   days: Mar 1, Mar 8, Mar 15, Apr 5, Apr 12
   gaps:     7,     7,     21,     7
   ```

3. **Turn the gaps into one "usual gap".** The app uses the **recent median**: the middle
   value of the last 5 gaps. Here the gaps sorted are 7, 7, 7, 21, so the median is
   (7 + 7) / 2 = **7 days**.
4. **Due** once the days since the last purchase reach the usual gap. The item then shows
   under "Probably running low?". Items already on the trip are left out, and so are items
   you said "Not yet" to (hidden for half their usual gap, at least 2 days).

With fewer than 2 purchase days there is no gap, so there's **no prediction**.

### The four methods compared

| Method | What it is | Above example |
|---|---|---|
| Mean | The plain average | (7+7+21+7)/4 = **10.5** (the holiday stretches it) |
| Median | The middle gap of **all** gaps | **7**, but slow to notice a change of habit |
| Weighted moving average | The last 4 gaps, newest weighted 4, then 3, 2, 1 | (7·1 + 7·2 + 21·3 + 7·4)/10 = **11.2** |
| **Recent median** *(used)* | The median of the last 5 gaps | **7** |

### How it was chosen: a chronological test

`benchmarks/restock_benchmark.py` predicts each purchase from the 3rd one on, using **only
the purchases before it**. It never uses future information. It then measures how many days
the prediction was off; MAE is the mean absolute error, in days.

The test covers 6 **simulated** habits, with 50 items × 31 purchase days (30 gaps) each, which
gives 1,450 predictions per habit.

| Habit (simulated) | Mean | Median | Weighted | **Recent median** |
|---|---|---|---|---|
| Steady weekly (±1 day) | 0.60 | **0.55** | 0.67 | 0.61 |
| Steady monthly (±1 day) | 0.60 | **0.55** | 0.67 | 0.61 |
| Weekly, 1 in 8 gaps a holiday (3×) | 3.31 | **2.59** | 3.51 | 2.79 |
| Habit change: every 14 days, then every 7 | 2.94 | 3.68 | **1.19** | 1.43 |
| Weekly with next-day top-ups | 1.59 | **1.47** | 1.80 | 1.50 |
| Irregular, 3–14 days | **3.20** | 3.30 | 3.42 | 3.53 |
| **Average of the six** | 2.039 | 2.025 | 1.874 | **1.747** |
| *Fair check: fresh items (seeds 50–99)* | 1.986 | 1.997 | 1.856 | **1.707** |

*MAE in days, lower is better.*

Notes on the results:

- **No single method wins everywhere.** The median is best when odd gaps happen, but it's the
  worst after a change of habit. The weighted average is best after a change of habit, but a
  holiday throws it off.
- **The recent median has the lowest average error**, and still does on 50 fresh simulated
  items per habit that played no part in choosing it (the "Fair check" row; the benchmark
  computes both averages itself). It's never more than 0.33 days behind
  the best method on any habit. It's also as simple to explain as the median, so it's the
  default (`DEFAULT_METHOD` in `restock.py`).
- **Weekly and monthly give the same numbers.** The ±1-day jitter is identical, and the error
  doesn't depend on the gap's size.
- **Holidays themselves can't be predicted.** Those errors are part of every method's score
  there.
- **A fifth method was also tried:** a weighted median, which averaged 1.83. It wasn't better,
  so it was left out of the app. It's kept in the benchmark file.

**Your real purchase history** (`--database backups/grocery-before-mvp-2026-12-17.db`, opened
read-only) gave **no predictions**: each item had at most 1 purchase day. The real-data part of
the evaluation becomes possible once you have a few weeks of shopping recorded; run the
benchmark again with `--database instance/grocery.db`.

### Edge cases handled

| Case | What happens |
|---|---|
| 0 or 1 purchase days | No prediction |
| Several purchases on one day | Count as one day |
| A one-off holiday gap | Ignored by the median, unless it's most of the last 5 gaps |
| Next-day top-up purchases | A gap of 1 among the last 5 doesn't change the median |
| Change of habit | Followed after about 3 purchases at the new rhythm |
| Undone check-offs | Excluded: undo deletes the purchase |
| Item already on the trip | Not suggested |
| "Not yet" | Hidden for half the usual gap |
| A purchase dated in the future (wrong clock) | Never due |
| One-off items | Not predicted, unless you buy them on 4+ days in 120 (see receipts below) |

### Complexity

With *P* purchases in total:

- **Reading them:** O(*P*).
- **Sorting each item's days:** O(*p log p*).
- **The usual gap:** O(*p*) to list the gaps, then the median of at most 5 of them.
- **Space:** O(*P*).

### Limitations

- **These are estimates, not measurements of your cupboard.** Gifts, waste and bulk buys are
  invisible to the app.
- **A receipt you never scan, or an item you never check off, looks like a longer gap.**
- **"Days" are UTC calendar days**, so late-evening purchases can fall on the next day.
- **The benchmark habits are simulated.** Your real data may behave differently; re-run the
  benchmark on it later. Same-day repeats aren't simulated, because they're merged into one
  day before any method sees them.

---

## 3. Receipt processing (`receipts.py`, `static/js/receipt.js`)

### Where everything happens

1. **On the phone:**
   - Tesseract.js (version 7.0.0, pinned) reads the photo inside the browser.
   - **The photo is never uploaded.** The text appears in a box you can check.
   - The reader's code comes from a CDN (jsDelivr), pinned to exact versions; only its main
     file can be checked with an integrity hash. A browser rule (`Content-Security-Policy:
     connect-src`) lets the page send data only to the app itself and to that CDN, so even
     changed reader code couldn't send the photo anywhere else.
   - The reading engine and English data are about 7 MB. They download once, on the first
     scan.
2. **Review (server, nothing saved yet):** `services.review_receipt` turns the text into rows.
3. **Save (only what you confirmed):** `services.save_receipt`.

### Reading the text: an example you can follow

```
GV 2% MLK GAL     007874235186 F   3.48 N
```

| Step | Rule | Result |
|---|---|---|
| Is it a product? | Ends in a price; no word like TOTAL, TAX, VISA, CHANGE, COUPON | yes |
| Remove the price and tax letter | `3.48 N` | `GV 2% MLK GAL 007874235186 F` |
| Remove codes and tax flags | 5+ digit numbers, and a single letter right after one | `GV 2% MLK GAL` *(saved as the line's wording)* |
| Words, abbreviations, sizes | MLK→milk; GAL is a size word, so it's dropped | `gv milk` |
| Match | Share of the item name's words found: "Milk" = 1/1 | **Milk** (needs ≥ 0.6) |

### Other steps

- **The date:** the first sensible date found. MM/DD/YYYY, MM/DD/YY and YYYY-MM-DD are
  recognised. A real calendar date is required, and it can't be in the future or more than a
  year old. If none is found, today is filled in for you to change.
- **Matching order:**
  1. A wording you **confirmed before** (`ReceiptAlias`) wins.
  2. Otherwise the best word match, with ties going to a staple, then to the longer name, then
     A–Z.
  3. With no good match, a tidy generic guess is offered ("ORG GRK YOG" → "Organic greek
     yogurt"). If some words were recognised abbreviations, only those are used, because the
     rest are usually brands: "GV 2% MLK GAL" → "Milk", not "Gv milk".
- **Generic names:**
  - The purchase is saved against the **generic item** (Milk). Your optional brand or size goes
    in `ReceiptLine.detail`, and the receipt's wording in `ReceiptLine.raw_text`: the line as
    read, without its price, codes and tax letters.
  - So Great Value milk and Horizon milk both count towards Milk's rhythm and aisle, and its
    history isn't split.
  - To keep a real difference, type a different name ("Oat milk").

### How it feeds purchase history, without double counting

- **A new item** from a receipt starts as a one-off.
- **Each ticked line becomes one `PurchaseHistory` row** on the receipt's date, with its store.
  Nothing new is recorded when:
  - that item **already has a purchase that day**, for example because you checked it off on
    a trip;
  - or it appears twice on one receipt.
- **"That day" across time zones.** The receipt shows your local date, but check-offs are saved
  in UTC, and the app doesn't know your time zone. So a check-off counts as "that day" if it was
  that date anywhere on Earth: from 14 hours before the date starts in UTC to 12 hours after it
  ends. An 8 pm check-off in New York (1 am UTC the next day) then matches its receipt.
- **Either order works.** Receipt first, then checking the item off on a trip that day, links
  the check-off to the receipt's purchase instead of adding a second one. Undoing a check-off
  that a saved receipt confirms keeps the purchase.
- **A wrong receipt can be undone.** Saving shows an **Undo** button, which removes the receipt
  and the purchases it added; purchases that were already there stay.
- **The same receipt twice is refused.** A fingerprint of its date, store and lines is unique
  in the database, and it ignores line order and spacing.
- **Receipt purchases are ordinary purchases**, so restocking uses them straight away.
- **Frequent items:** an item bought on **4 or more days in the last 120** is "frequent". It's
  suggested in "Probably running low?" even if it isn't a staple. "Your most bought" lists it
  with a "+ Pantry" button.
- **Adding due items to new trips automatically** is a Pantry checkbox, **off by default**.

### Complexity

With *L* receipt lines, *I* items and *w* words per line:

- **Matching:** O(*L·I·w*). Wording look-ups use a unique index.
- **Duplicate checks:** one query per line, using the purchase index on (item, time), plus
  one for the fingerprint.

### Limitations

- **Crumpled, faded or angled receipts read badly** with the free in-browser reader, so the
  review step is required.
- **The abbreviation table is small and US-centric.** Unknown words are left as they are;
  correcting them teaches the app that exact wording, but no general rule.
- **Only English is read**, and only US-style dates (month first).
- **"Already bought that day" is per item and day.** Buying milk on a trip and again at
  another store the same day is recorded once. Because of the time-zone window, milk checked
  off late one evening and scanned on a receipt dated the next day also counts once.
- **Only the first 80 product lines** of a receipt are shown; the review says how many were
  left out.
- **The automatic browser test uses a clean, made-up receipt image.** It shows the whole path
  works, not how well real receipts are read.
