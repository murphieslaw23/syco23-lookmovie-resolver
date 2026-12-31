# CINEWIRE — Public Brand System Baseline

## Product identity
- Product name: CINEWIRE
- Claim: Your connection to cinema.
- Descriptor: DISCOVER · CONNECT · WATCH
- Public-facing product identity must not include SYCO23 or SYSTEM CORRUPT.

## Visual direction
Dark cinema, editorial typography, warm ivory and muted copper. Restrained, cinematic and legible. Avoid neon, cyberpunk, terminal aesthetics, glossy startup motifs and excessive grunge.

## Frontend token baseline
| Token | Value | Use |
|---|---|---|
| `--bg` | `#0b0c0f` | Main canvas |
| `--panel` | `#14161b` | Primary surfaces |
| `--panel-2` | `#1a1d23` | Secondary surfaces |
| `--text` | `#f3ece1` | Warm ivory text |
| `--muted` | `#a69c90` | Secondary text |
| `--accent` | `#c18b5a` | Muted copper |
| `--accent-2` | `#996147` | Deep copper |
| `--line` | `#262a33` | Dividers and borders |

Primary and selected controls use a solid copper fill rather than a bright gradient. The interim header wordmark is typographic; do not use an unreviewed graphic mark.

## Implementation notes
- Browser title, description and header now use CINEWIRE.
- Public HTML metadata/markup was checked for legacy SYCO23 branding and returned clean.
- Browser preferences use the `cinewire:` localStorage namespace. Existing `syco23:` values are migrated on first read so saved access tokens and autoplay preference are preserved.
- The initial Picsart identity sheet remains `review_pending`; no derived logo/icon files or graphic mark are approved yet.
- Do not integrate the contact sheet as a logo. Split only after direct visual inspection and QA.

## QA gate
A visual pass requires inspecting the actual PNG and verifying wordmark spelling, icon legibility, favicon scale, glyph meaning, palette, crop boundaries, background/transparency and absence of unrelated brand marks.
