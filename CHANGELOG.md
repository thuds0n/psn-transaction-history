# Changelog

All notable changes to this project are recorded here. Versions follow
[Semantic Versioning](https://semver.org/); while the version is below 1.0,
a minor bump may add or change CSV columns.

## [0.3.0] - 2026-12-30

### Added

- `fetch --overwrite` replaces a snapshot even if that loses transactions.
- `psn-transactions vouchers` lists redeemed vouchers in a private file,
  `~/.psn-transactions/external_payments.csv`, for recording what you paid a
  retailer. Sony records every voucher at zero cost.
- Enriched columns `external_paid`, `external_paid_minor`, `external_source`,
  `external_paid_date`, `total_cost`, `total_cost_minor` and `purchase_method`,
  placed after `tax_minor`. `paid` is still only what Sony recorded.
- `enrich --paid-only` includes items paid for outside the Store, with an
  `inclusion_reason` of `external_payment`.
- `is_pre_order` enriched column, placed after `is_ps_plus`.
- `delisted` enrichment status: the Store now returns HTTP 404 for a product,
  and the metadata cached while it was listed was used.

### Changed

- Pre-orders are now classified by what they are, normally `Full Game`, and
  tagged in `is_pre_order`. The `Pre-order` category is gone and is no longer
  accepted in the overrides file.
- `fetch` no longer replaces a snapshot when the new result is missing
  transactions the file already holds, for example with `--limit` or `--start`.
  It stops with an error unless `--overwrite` is given.
- PS Plus memberships bought through a promotion or redeemed from a voucher are
  now classified as `Subscription` instead of `Promotion` or `Voucher`.

### Fixed

- SKU endings such as `-EV02` (voucher), `-EP02` (pre-order) and `-E00A` are now
  removed before Store lookups, so those products are found. Their
  `product_key` changes to match; keys in an existing overrides file are
  converted when read, and two rows for what is now one product are reported.
- A Store lookup that returns HTTP 404, an empty response or only part of the
  earlier details no longer erases useful cached metadata.
- `enrich --paid-only` without `--include-base-games` gave some add-ons their
  own name as `game` when the base game was claimed at zero cost. `game` now
  matches the other modes.
- Virtual currency the Store lists as add-on content is now classified as
  `In-Game Currency` instead of `DLC / Add-on`.

## [0.2.2] - 2026-11-20

### Fixed

- In-game memberships sold as add-ons with a billing term in the name, such
  as "1 Month", are now classified as `Subscription` instead of
  `DLC / Add-on`, without needing a manual override. The
  `classification_evidence` names the matched term.

### Changed

- Successful Store lookups in the SKU cache now expire after 30 days and are
  looked up again on the next `enrich` run, so Store corrections (names,
  classifications, parent links) are picked up without `--refresh`. If that
  lookup fails temporarily, the cached metadata is kept and the row is marked
  `stale_cache`. `--cache-only` still uses expired entries.

## [0.2.1] - 2026-11-20

### Fixed

- A manual `base_game_key` or `base_game_title` on a subscription was kept in
  the base-game columns but never linked, leaving a half-linked row with no
  warning. It is now ignored explicitly: `enrich` prints how many subscription
  products were affected, and their `relationship_evidence` explains that
  subscriptions never link to a base game and that `game` should be used.

## [0.2.0] - 2026-11-19

### Added

- Enriched CSV relationship columns, placed after `product_key`:
  `add_on_subtype`, `add_on_subtype_source`, `add_on_subtype_evidence`,
  `relationship_type`, `base_game_key`, `base_game_title`,
  `relationship_status`, `relationship_source`, `relationship_evidence`,
  `base_game_ownership`, `base_game_match` and `base_game_order_item_id`.
  Add-ons are linked to the purchase that owns their base game.
- `product_key`: a locale-scoped, normalised Store product key for durable joins.
- `game`: the game a purchase counts towards, for per-game totals. Blank for
  subscriptions, promotions and wallet top-ups.
- `inclusion_reason`: with `--paid-only`, `paid` or `base_game_reference`.
- `enrich --include-base-games` adds the earliest zero-cost purchase of each
  base game that a paid add-on belongs to.
- `curate` command and the private
  `~/.psn-transactions/relationship_overrides.csv` file for manual category,
  base-game and `game` decisions. It lists conflicts, unresolved add-ons,
  possible duplicate games and unclassified products, with candidate base
  games for each.

### Changed

- Enriched CSV column order: the new columns sit between `product_key` and
  `enrichment_status`. Consumers that read columns by position, not by
  header, need updating.
- Successful SKU cache records written before relationship metadata existed
  are refreshed automatically on the next `enrich` run.

## [0.1.0] - 2026-08-05

Baseline: login, HTTP and browser fetch, date ranges, CSV export and
Store-enriched export.

[0.3.0]: https://github.com/thuds0n/psn-transaction-history/compare/v0.2.2...v0.3.0
[0.2.2]: https://github.com/thuds0n/psn-transaction-history/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/thuds0n/psn-transaction-history/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/thuds0n/psn-transaction-history/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/thuds0n/psn-transaction-history/releases/tag/v0.1.0
