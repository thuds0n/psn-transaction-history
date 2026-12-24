# PSN Transaction History

Export your complete PlayStation Network transaction history.

Sony hides transaction history behind infinite scroll and bot protection. This tool signs in through a real browser, securely saves the resulting session, calls the internal PSN GraphQL API directly over HTTP, and enriches results with content-type metadata from the PS Store API. A browser-based fetch transport remains available as a fallback.

Works with all major PSN regions (default US).

## Install

Create a project-local virtual environment so `python` and installed commands consistently use the required Python version:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

System Chrome or Edge is used for login. If neither is installed, add
Playwright's Chromium fallback with `python -m playwright install chromium`;
passkeys and biometric login are unavailable in that fallback browser.

Run `source .venv/bin/activate` again when returning to the project in a new terminal. The `.venv/` directory is ignored by Git.

## Usage

### 1. Log in (once)

```bash
psn-transactions login
```

A browser window opens (system Chrome with passkey support if available; Chromium as fallback). Sign in to PlayStation Store and complete any 2FA. The command detects successful sign-in automatically, validates the session with Sony, and saves it to `~/.psn-transactions/auth.json` with owner-only permissions. Keep the browser window open until the command finishes.

```bash
psn-transactions login --force              # re-authenticate
psn-transactions login --debug              # report session-cookie presence; values stay redacted
psn-transactions login --locale en-au       # set region (default: en-us)
psn-transactions login --manual-confirmation # press ENTER after signing in instead
```

Automatic detection waits for up to five minutes. Use `--manual-confirmation`
if Sony's login flow is not detected automatically.

Supported locales: `en-us` `en-gb` `en-au` `en-ca` `de-de` `fr-fr` `es-es` `it-it` `nl-nl` `pt-pt` `ja-jp` `ko-kr` `pt-br` `es-mx`

The locale is saved to `~/.psn-transactions/config.json` and reused automatically by `fetch` and `enrich`.

### 2. Fetch transaction history

```bash
psn-transactions fetch
```

Downloads all transactions to the raw snapshot `psn_transactions_raw.json`.
The completed snapshot replaces any existing file atomically, so a failed fetch
leaves the previous snapshot intact. A fetch that would lose transactions the
file already holds, such as one limited by page or date, stops without changing
it; choose another `--output`, or add `--overwrite` to replace it anyway. For
testing, limit to one page (100 transactions):

```bash
psn-transactions fetch --limit 1 --output test_transactions.json
psn-transactions fetch --output my_transactions.json
```

Fetching uses direct HTTP by default, reusing the same securely saved session
without launching a browser. The Playwright browser transport remains available
as a fallback:

```bash
psn-transactions fetch --transport http     # explicit default
psn-transactions fetch --transport browser  # fallback
```

Use the browser transport if Sony rejects the direct request. Interactive login
still uses system Chrome so passkeys, biometric authentication, and 2FA remain
available.

To fetch an inclusive date range, provide a start date, an end date, or both:

```bash
psn-transactions fetch --start 2025-01-01 --output from_2025.json
psn-transactions fetch --end 2025-12-31 --output to_2025.json
psn-transactions fetch --start 2025-01-01 --end 2025-12-31 --output 2025.json
```

Date bounds use your computer's local timezone by default. The detected IANA
timezone is shown when fetching, and daylight-saving changes are handled before
the boundaries are converted to UTC for PSN. Override the timezone when needed:

```bash
psn-transactions fetch --start 2025-01-01 --timezone Australia/Sydney --output from_2025.json
psn-transactions fetch --start 2025-01-01 --timezone Europe/London --output from_2025.json
psn-transactions fetch --start 2025-01-01 --timezone UTC --output from_2025.json
```

For repeatable scripts, specify `--timezone` explicitly so results do not depend
on the timezone configured on the machine running the command.

### 3. Export to CSV

```bash
psn-transactions export
psn-transactions export --output my_transactions.csv
psn-transactions export --include-payment-details
```

This reads `psn_transactions_raw.json` and writes `psn_transactions.csv`
without making Store requests. The completed CSV replaces any existing file
atomically. Payment method and card-last-four data are excluded by default;
add `--include-payment-details` only when those sensitive fields are needed.
The raw JSON snapshot is unchanged and continues to contain the response
returned by PSN.

### 4. Enrich and export to CSV

```bash
psn-transactions enrich
psn-transactions enrich --paid-only
psn-transactions enrich --paid-only --summary
psn-transactions enrich --output my_transactions_enriched.csv
psn-transactions enrich --include-payment-details
```

This reads `psn_transactions_raw.json`, looks up current PS Store metadata,
classifies purchases and writes `psn_transactions_enriched.csv`. It does not
modify the raw snapshot.

Use `--paid-only` to include only product items whose item-level total is
positive, or that you recorded paying for outside the Store (see step 6). Other
zero-cost items, negative totals such as refunds, items without a
usable numeric total and transactions without product rows are skipped before
Store lookups. The command prints a count for each group so excluded data is not
silent.

A paid add-on's base game may only ever have been claimed at zero cost, for
example through PlayStation Plus. Its ownership is still reported as `free`,
but the zero-cost row itself is excluded. Add `--include-base-games` to include
the earliest zero-cost purchase of each such base game, with an
`inclusion_reason` of `base_game_reference`, so every linked base game has a
row in the output:

```bash
psn-transactions enrich --paid-only --include-base-games
```

Store cache behaviour can be selected explicitly:

```bash
psn-transactions enrich --refresh
psn-transactions enrich --cache-only
```

`--refresh` repeats Store lookups instead of reusing cached results.
`--cache-only` makes no Store requests and marks uncached products as
`cache_miss`. The two options cannot be used together.

During `--refresh`, a temporary Store failure does not discard useful cached
metadata. The row uses that metadata with an enrichment status of
`stale_cache` and a detail describing the refresh failure. A product that has
since been removed from the Store (HTTP 404) also keeps its cached metadata, with
a status of `delisted`.

Normal runs show progress, important failures and the saved output path without
printing purchase names or identifiers. Add `--summary` for detailed aggregate
counts covering transactions, product rows, output rows, unique SKUs,
normalised lookup keys, cache hits, network requests, lookup statuses and
classification sources, relationship statuses and add-on subtypes. No separate
summary file is created.

Export validates the PSN structures it consumes, including product lists,
line-item identifiers, SKUs, product names and numeric item totals. Structural
schema drift stops the export with an anonymous field path rather than silently
creating blank columns. Optional missing item data remains exportable and is
described in `enrichment_detail` where applicable. Store responses receive the
same structural checks; malformed responses are reported as temporary lookup
failures without including response bodies.

### 5. Curate relationships manually

Some products cannot be resolved from Store data: add-ons without a Store
parent, products with several parents, and delisted products the Store no
longer describes. Record decisions for them in a private overrides file:

```bash
psn-transactions curate
psn-transactions curate --input my_transactions_enriched.csv
```

`curate` reads the enriched CSV and adds each product that still needs a
decision to `~/.psn-transactions/relationship_overrides.csv`, which is created
with owner-only permissions. The command can be repeated after each export:
your decisions and any extra columns are never changed, and the reference
columns of products still needing a decision are refreshed. Undecided products
are listed first, grouped by reason: conflicts (several Store parents), then
unresolved add-ons (no Store parent), then possible duplicate games, then
unclassified products.

Open the file in a spreadsheet and fill in any of the decision columns:

| Column | Meaning |
|---|---|
| `category` | Replacement category, such as `Full Game` or `DLC / Add-on` |
| `base_game_key` | The base game's `product_key`, copied from the enriched CSV, or `none` for no base game |
| `base_game_title` | The base game's title, when it has no `product_key` (for example, a disc purchase) |
| `game` | The game this purchase counts towards, to merge copies or editions bought separately |
| `notes` | Your evidence; shown as `relationship_evidence` |

`product_key`, `product`, `current_category`, `reason` and `candidates` are for
reference. `candidates` lists possible base games with a note on each: the
Store parents of a conflict, and owned games or bundles with the same title ID
(such as `CUSA01234`). Same-title-ID matches are suggestions only; check them
before copying a key into `base_game_key`. A possible duplicate is an owned
game whose name matches another once edition wording such as "Remastered" or
"Director's Cut" is ignored; give both the same `game` to total them together.
Run `enrich` again to apply the decisions. Manual decisions always take
precedence over Store evidence and have a `classification_source` or
`relationship_source` of `manual` and a `relationship_status` of `manual`.
A title-only decision links to an owned game or bundle only when its product
name matches that title exactly. Invalid rows stop the export with the row
number, and the command reports how many decisions matched an output row.

Subscriptions never link to a base game, so a `base_game_key` or
`base_game_title` on one is ignored: `enrich` prints a warning and the row's
`relationship_evidence` says so. Use `game` to count a subscription towards a
game instead.

### 6. Record what vouchers cost

Sony records a redeemed voucher at zero cost, whatever you paid a retailer for
it. Record the real amounts in a private file:

```bash
psn-transactions vouchers
psn-transactions vouchers --input my_transactions_raw.json
```

`vouchers` reads the raw JSON and adds each redeemed voucher to
`~/.psn-transactions/external_payments.csv`, which is created with owner-only
permissions. It can be repeated after each fetch; existing rows are never
changed, and rows without an amount are listed first. Fill in:

| Column | Meaning |
|---|---|
| `amount` | What you paid, as a plain number in your Store currency such as `48.00`, or `0` if it cost nothing |
| `paid_date` | Optional date you paid, as YYYY-MM-DD |
| `source` | Optional retailer, or what the voucher came with |
| `notes` | Optional; not exported |

`order_item_id` identifies the purchase, so keep that column as text in a
spreadsheet. Run `enrich` again to apply the amounts. Voucher codes are never
written to this file. An amount can also be given for any other item in your
history by adding a row with its `order_item_id`; it is added to what Sony
recorded. Invalid rows stop the export with the row number.

## CSV columns

| Column | Description |
|---|---|
| `date` | Transaction date (YYYY-MM-DD HH:MM) |
| `transaction_id` | PSN transaction ID |
| `order_item_id` | Stable PSN line-item identifier when the row represents a product |
| `product` | Product name |
| `paid` | Amount paid |
| `original` | Original price before discounts |
| `discount` | Discount applied |
| `tax` | Tax component |
| `sku` | PlayStation SKU identifier |

Product rows also include integer minor-unit values in `paid_minor`,
`original_minor`, `discount_minor`, and `tax_minor`. These avoid parsing
locale-formatted currency strings in downstream tools.

When `--include-payment-details` is explicitly supplied, two additional
columns are appended:

| Column | Description |
|---|---|
| `payment` | Payment method |
| `card_last4` | Last four digits of the payment card |

### Enriched columns

Running `psn-transactions enrich` looks up each unique SKU against the PS Store
API and reports how many records came from the cache, succeeded, were not found,
lacked useful metadata, or failed temporarily. The following columns are
present only in the enriched CSV:

Store lookups run serially through one reusable connection session. Requests
honour Store rate-limit responses and retry temporary connection and server
failures with backoff. Cache updates are checkpointed every 20 completed
lookups. Pressing Control-C saves completed results before the command exits.

| Column | Description |
|---|---|
| `category` | Classified purchase type (see below) |
| `content_type` | Normalised content type from the PS Store API |
| `top_category` | Raw top-level Store category |
| `platform` | Playable platform or platforms reported by the Store |
| `publisher` | Provider or publisher reported by the Store |
| `release_date` | Release date reported by the Store |
| `product_key` | Locale-scoped, normalised Store product key for durable joins |
| `add_on_subtype` | Store-reported subtype such as `season_pass`, `level`, `costume`, `virtual_currency`, or `unspecified_add_on` |
| `add_on_subtype_source` | Source of the subtype evidence; currently `store_api` when present |
| `add_on_subtype_evidence` | Exact Store classification used for the subtype |
| `relationship_type` | `add_on_of` for add-on dependencies, `store_parent` for other Store parent links, or `edition_of` for a manual non-add-on link |
| `base_game_key` | Locale-scoped parent product key when one parent is usable |
| `base_game_title` | Store-reported parent title; never inferred from product-name similarity |
| `relationship_status` | Whether the relationship is verified, only a candidate, conflicting, unresolved, or not applicable |
| `relationship_source` | Source of relationship evidence: `store_api` or `manual` |
| `relationship_evidence` | Explicit Store fields and parent product IDs supporting the status |
| `base_game_ownership` | For add-ons with a base game: `paid`, `free`, or `not_in_history` |
| `base_game_match` | `product` when the base game itself was purchased, `edition` when an owned edition or bundle names it as its parent, or `title` for a manual title-only decision |
| `base_game_order_item_id` | `order_item_id` of the purchase that owns the base game; with `--paid-only` alone, a zero-cost owner is not itself in the output |
| `game` | The game a purchase counts towards: a manual `game` decision, else the base game an add-on links to, else the product name without ™/® symbols or "PS4 & PS5" tags. Blank for subscriptions, promotions and wallet top-ups |
| `inclusion_reason` | With `--paid-only`: `paid`, `external_payment` for an item paid for only outside the Store, or `base_game_reference` for a zero-cost base game added by `--include-base-games` |
| `enrichment_status` | Whether Store metadata succeeded, was unavailable, or failed |
| `enrichment_detail` | Concise lookup outcome or failure detail, without response bodies |
| `classification_source` | Evidence used: `store_api` (content type, top category, or Store display, secondary and product-type classifications), `transaction`, `product_name`, `heuristic`, `manual`, or `unknown` |
| `classification_evidence` | Specific rule or metadata value used for classification |
| `external_paid`, `external_paid_minor` | What you recorded paying outside the Store; blank when nothing is recorded |
| `external_source`, `external_paid_date` | The retailer and payment date you recorded |
| `total_cost`, `total_cost_minor` | `paid` plus `external_paid`. Blank for a voucher with no recorded amount, because its cost is unknown |
| `purchase_method` | `store`, `subscription_renewal`, `voucher` or `points`; blank when the transaction type is not recognised |
| `is_ps_plus` | `True` only when the product name supplies PS Plus evidence; otherwise empty |
| `is_pre_order` | `True` when the transaction marks the item as a pre-order; otherwise empty. `category` still says what the product is |

**Category values:**

| Category | Condition |
|---|---|
| PS Plus Pack | PS Plus name evidence together with a pack or bundle name |
| PS Plus Monthly | PS Plus name evidence together with a zero item total and positive original item price |
| PS Plus Item | Other explicitly named PS Plus item |
| Full Game | Store content type or top category identifies a game, or the item is a pre-order with no Store metadata or add-on wording in its name |
| DLC / Add-on | Store metadata identifies add-on content, or a limited name fallback matches |
| Bundle | Store metadata identifies a bundle |
| In-Game Currency | Store metadata identifies virtual currency |
| Subscription | Store or transaction metadata identifies a subscription, or the name of an add-on or promotional PS Plus membership includes a billing term such as "12 Month" |
| Promotion | Transaction metadata identifies a promotion other than a PS Plus membership |
| Voucher | Transaction metadata identifies a voucher |
| Other | No supported evidence identified the content type |

Rows without a product list, such as wallet top-ups and refunds, use transaction
metadata and have an enrichment status of `not_applicable`.

**Relationship status values:**

| Status | Meaning |
|---|---|
| `verified` | Store metadata explicitly identifies add-on content and supplies exactly one parent product |
| `manual` | A decision in the private relationship overrides file supplies the base game |
| `candidate` | The Store supplies one parent link, but does not explicitly identify the child as add-on content |
| `conflict` | The Store supplies multiple possible parents, so no base game is selected |
| `unresolved` | The row is classified as DLC/add-on content but has no explicit Store parent relationship |
| `not_applicable` | No supported add-on or Store-parent relationship applies, including subscription renewals |

`parent_links` is not treated as a universal DLC-to-base-game field. Bundles,
editions and standalone expansions can also expose Store parents. A relationship
is therefore `verified` only when the child has explicit Store add-on evidence
and exactly one Store parent. Product-name guesses never populate base-game
fields, and ambiguous parent links remain visible for manual curation.

Each linked add-on is matched to the purchase row that owns its base game,
preferring a paid purchase over a zero-cost one, the exact base product over an
edition or bundle, and then the earliest purchase. `not_in_history` means the
Store names a base game that this purchase history does not contain, for
example one bought on disc.

**Enrichment status values:**

| Status | Meaning |
|---|---|
| `success` | Useful Store metadata was returned |
| `not_found` | The Store returned HTTP 404 and no earlier metadata is cached |
| `delisted` | The Store now returns HTTP 404, so metadata cached while the product was listed was used |
| `no_metadata` | The Store response was valid but lacked useful metadata |
| `temporary_failure` | A network, rate-limit, server, or response error can be retried later |
| `stale_cache` | A refresh failed temporarily or returned no metadata, so existing useful cached metadata was retained |
| `cache_miss` | Cache-only mode had no reusable metadata for the SKU |
| `missing_sku` | The transaction item has no SKU to look up |
| `not_applicable` | The transaction has no product item to enrich |

SKU lookups are cached atomically in the owner-only file
`~/.psn-transactions/sku_cache.json`. Cache entries are scoped by Store locale
and source schema. A 404 is retried after seven days and a valid response with
no useful metadata is retried after one day. Transient network, rate-limit, and
Store server failures are not cached, so the next `enrich` run can retry them.
Successful results are reused for 30 days, then looked up again on the next
`enrich` run; `--refresh` repeats every lookup immediately. `--cache-only` still
uses successful results older than 30 days. A refresh never discards useful
metadata: after a temporary failure or an empty response the cache record is
unchanged, and after a 404 it is marked `delisted` and checked again after 30
days. When a successful response leaves out the platform, publisher, release date
or content type, the cached values are kept. Changing locale does not reuse metadata from
another regional Store. Successful records written before relationship metadata
was introduced are refreshed automatically; `--cache-only` reports those old
records as cache misses rather than presenting incomplete relationships as
current data. If that automatic refresh fails temporarily, the previous useful
metadata is retained with `stale_cache` in the same way as an explicit refresh.

## Development

The processing code is separated by responsibility:

- `classify.py` contains pure classification rules and evidence generation.
- `relationships.py` contains pure add-on subtype and relationship evidence
  handling, and links add-ons to the purchase that owns their base game.
- `payments.py` loads, validates and seeds amounts paid outside the Store.
- `overrides.py` loads, validates, applies and seeds private manual decisions.
- `enrich.py` contains the serial Store client and locale-scoped cache.
- `export.py` contains CSV schemas, transaction flattening and the explicit
  `export_csv()` and `enrich_csv()` entry points.

Anonymised end-to-end fixtures cover basic export, cache-only enrichment and
paid-only enriched export. They contain synthetic names, identifiers, amounts
and payment details only.

With the virtual environment activated, install the development extras and run the suite:

```bash
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest tests/ -v
```

## Requirements

- Python 3.11+
- System Chrome or Edge for passkey-capable login, or Playwright Chromium as a fallback
- A PlayStation Network account (any region)
