20 simulated shoppers x 40 trips per layout; each trip's list is ordered using only the trips before it.

### A. Numbered aisles, walked 1 to 12 (synthetic)

| Method | Pairs in right order | Walk-backs per list | Extra steps per list |
|---|---|---|---|
| unordered | 50.3% | 2.49 | 29.2 |
| static | 79.1% | 0.82 | 16.8 |
| running avg | 92.7% | 0.66 | 4.3 |
| adaptive (fade 1.0) | 98.2% | 0.16 | 1.1 |
| adaptive (fade 0.9) | 97.7% | 0.22 | 1.3 |
| adaptive (fade 0.7) | 95.9% | 0.34 | 2.4 |

(664 lists tested)

### B. Numbered aisles, walked 12 down to 1 (synthetic)

| Method | Pairs in right order | Walk-backs per list | Extra steps per list |
|---|---|---|---|
| unordered | 49.9% | 2.48 | 27.9 |
| static | 23.9% | 4.13 | 22.2 |
| running avg | 29.8% | 3.73 | 20.5 |
| adaptive (fade 1.0) | 95.0% | 0.38 | 2.4 |
| adaptive (fade 0.9) | 94.8% | 0.40 | 2.5 |
| adaptive (fade 0.7) | 93.1% | 0.52 | 3.6 |

(669 lists tested)

### C. Named sections only, not in category order (synthetic)

| Method | Pairs in right order | Walk-backs per list | Extra steps per list |
|---|---|---|---|
| unordered | 49.4% | 2.30 | 15.3 |
| static | 44.7% | 2.32 | 18.2 |
| running avg | 95.4% | 0.51 | 1.5 |
| adaptive (fade 1.0) | 98.9% | 0.08 | 0.4 |
| adaptive (fade 0.9) | 98.7% | 0.10 | 0.5 |
| adaptive (fade 0.7) | 96.7% | 0.25 | 1.2 |

(660 lists tested)

### D. Store rearranged after trip 20 (synthetic)

| Method | Pairs in right order | Walk-backs per list | Extra steps per list |
|---|---|---|---|
| unordered | 51.1% | 2.44 | 29.6 |
| static | 51.6% | 2.57 | 19.9 |
| running avg | 50.1% | 2.39 | 19.0 |
| adaptive (fade 1.0) | 58.0% | 2.13 | 13.9 |
| adaptive (fade 0.9) | 79.7% | 1.14 | 8.7 |
| adaptive (fade 0.7) | 85.4% | 0.91 | 6.8 |

(664 lists tested)

