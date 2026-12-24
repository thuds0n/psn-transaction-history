"""CSV schemas, transaction flattening and export orchestration."""

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from rich.console import Console

from psn_transactions import classify, config as cfg, overrides as manual
from psn_transactions import payments as external, relationships
from psn_transactions import enrich as store
from psn_transactions.errors import PSNTransactionsError
from psn_transactions.storage import atomic_write_csv


CORE_CSV_FIELDS = [
    "date", "transaction_id", "order_item_id", "product",
    "paid", "paid_minor", "original", "original_minor", "discount",
    "discount_minor", "tax", "tax_minor", "sku",
]

ENRICHED_CSV_FIELDS = [
    "date", "transaction_id", "order_item_id", "product", "category",
    "content_type", "top_category", "platform", "publisher", "release_date",
    "product_key", "add_on_subtype", "add_on_subtype_source",
    "add_on_subtype_evidence", "relationship_type", "base_game_key",
    "base_game_title", "relationship_status", "relationship_source",
    "relationship_evidence", "base_game_ownership", "base_game_match",
    "base_game_order_item_id", "game", "inclusion_reason",
    "enrichment_status", "enrichment_detail", "classification_source",
    "classification_evidence",
    "paid", "paid_minor", "original", "original_minor", "discount",
    "discount_minor", "tax", "tax_minor", "external_paid",
    "external_paid_minor", "external_source", "external_paid_date",
    "total_cost", "total_cost_minor", "purchase_method", "is_ps_plus",
    "is_pre_order", "sku",
]

PAYMENT_DETAIL_FIELDS = ["payment", "card_last4"]

_TRANSACTION_TEXT_FIELDS = (
    "date",
    "id",
    "transactionType",
    "invoiceType",
    "displayOfTransactionValue",
)
_PURCHASE_TEXT_FIELDS = (
    "displayOfOriginalPrice",
    "displayOfDiscount",
    "displayOfTax",
)
_PRODUCT_TEXT_FIELDS = (
    "orderItemId",
    "skuId",
    "productName",
    "skuType",
    "totalFormatted",
    "displayOfPrice",
    "originalPriceFormatted",
    "discountFormatted",
    "taxFormatted",
)
_PRODUCT_NUMBER_FIELDS = ("total", "originalPrice", "discount", "tax")

console = Console()


def _value_type(value: object) -> str:
    if value is None:
        return "null"
    return type(value).__name__


def _raise_schema_error(
    input_path: Path,
    field_path: str,
    expected: str,
    value: object,
) -> None:
    raise PSNTransactionsError(
        f"Transaction JSON at {input_path} has invalid {field_path}: "
        f"expected {expected}, found {_value_type(value)}."
    )


def _validate_optional_text_fields(
    value: dict,
    fields: tuple[str, ...],
    *,
    input_path: Path,
    field_path: str,
) -> None:
    for field in fields:
        field_value = value.get(field)
        if field_value is not None and not isinstance(field_value, str):
            _raise_schema_error(
                input_path,
                f"{field_path}.{field}",
                "a string or null",
                field_value,
            )


def _validate_transactions_schema(
    transactions: list[dict],
    input_path: Path,
) -> None:
    """Validate structures used by CSV export without requiring optional data."""
    for transaction_index, transaction in enumerate(transactions):
        transaction_path = f"transaction[{transaction_index}]"
        _validate_optional_text_fields(
            transaction,
            _TRANSACTION_TEXT_FIELDS,
            input_path=input_path,
            field_path=transaction_path,
        )

        date_value = transaction.get("date")
        if date_value:
            try:
                datetime.fromisoformat(date_value.replace("Z", "+00:00"))
            except ValueError:
                raise PSNTransactionsError(
                    f"Transaction JSON at {input_path} has invalid "
                    f"{transaction_path}.date: expected an ISO 8601 timestamp."
                ) from None

        charge_details = transaction.get("chargeDetails")
        if charge_details is not None:
            if not isinstance(charge_details, list):
                _raise_schema_error(
                    input_path,
                    f"{transaction_path}.chargeDetails",
                    "a list or null",
                    charge_details,
                )
            for charge_index, charge in enumerate(charge_details):
                charge_path = f"{transaction_path}.chargeDetails[{charge_index}]"
                if not isinstance(charge, dict):
                    _raise_schema_error(
                        input_path,
                        charge_path,
                        "an object",
                        charge,
                    )
                _validate_optional_text_fields(
                    charge,
                    ("paymentMethod", "paymentDescriptionDisplay"),
                    input_path=input_path,
                    field_path=charge_path,
                )

        purchase_details = transaction.get("purchaseDetails")
        if purchase_details is None:
            continue
        if not isinstance(purchase_details, dict):
            _raise_schema_error(
                input_path,
                f"{transaction_path}.purchaseDetails",
                "an object or null",
                purchase_details,
            )
        _validate_optional_text_fields(
            purchase_details,
            _PURCHASE_TEXT_FIELDS,
            input_path=input_path,
            field_path=f"{transaction_path}.purchaseDetails",
        )

        products = purchase_details.get("productPurchases")
        if products is None:
            continue
        if not isinstance(products, list):
            _raise_schema_error(
                input_path,
                f"{transaction_path}.purchaseDetails.productPurchases",
                "a list or null",
                products,
            )
        for product_index, product in enumerate(products):
            product_path = (
                f"{transaction_path}.purchaseDetails."
                f"productPurchases[{product_index}]"
            )
            if not isinstance(product, dict):
                _raise_schema_error(input_path, product_path, "an object", product)
            _validate_optional_text_fields(
                product,
                _PRODUCT_TEXT_FIELDS,
                input_path=input_path,
                field_path=product_path,
            )
            for field in _PRODUCT_NUMBER_FIELDS:
                field_value = product.get(field)
                if field_value is not None and (
                    isinstance(field_value, bool)
                    or not isinstance(field_value, (int, float))
                ):
                    _raise_schema_error(
                        input_path,
                        f"{product_path}.{field}",
                        "a number or null",
                        field_value,
                    )


def _product_missing_detail(product: dict) -> str:
    missing_fields = [
        field
        for field in ("orderItemId", "productName", "total")
        if product.get(field) is None or product.get(field) == ""
    ]
    if not missing_fields:
        return ""
    label = "field" if len(missing_fields) == 1 else "fields"
    return f"Transaction item missing optional {label}: {', '.join(missing_fields)}"


def _combine_details(*details: str) -> str:
    return "; ".join(detail for detail in details if detail)


def _result_from_cache(sku: str, cache: dict) -> dict | None:
    if "entries" in cache:
        return store.cached_result(sku, cache)

    # Keep direct callers using the original in-memory cache shape working.
    metadata = cache.get(sku)
    if isinstance(metadata, dict) and store.metadata_is_useful(metadata):
        return {"status": "success", "metadata": metadata, "cached": True}
    return None


def _cost_fields(
    product: dict, method: str, payment: dict | None, locale: str
) -> dict[str, object]:
    """Return outside payment and total cost, leaving Sony's figures alone.

    A voucher with no recorded amount has an unknown cost, so its total is
    left blank instead of being reported as free.
    """
    fields: dict[str, object] = {
        "external_paid": "",
        "external_paid_minor": "",
        "external_source": "",
        "external_paid_date": "",
        "total_cost": "",
        "total_cost_minor": "",
        "purchase_method": method,
    }
    paid = product.get("total")
    if payment is not None:
        fields.update(
            external_paid=external.format_minor(payment["minor"], locale),
            external_paid_minor=payment["minor"],
            external_source=payment["source"],
            external_paid_date=payment["paid_date"],
        )
        total = (paid or 0) + payment["minor"]
    elif paid is None or (method == "voucher" and paid == 0):
        return fields
    else:
        total = paid
    fields.update(
        total_cost=external.format_minor(total, locale), total_cost_minor=total
    )
    return fields


def flatten_transactions(
    txs: list,
    cache: dict,
    enriched: bool,
    enrichment_results: dict[str, dict] | None = None,
    include_payment_details: bool = False,
    overrides: dict[str, dict[str, str]] | None = None,
    payments: dict[str, dict] | None = None,
) -> list[dict]:
    rows = []
    locale = cfg.get_locale() if enriched else ""
    for transaction in txs:
        date_iso = transaction.get("date", "")
        date_str = (
            datetime.fromisoformat(date_iso.replace("Z", "+00:00")).strftime(
                "%Y-%m-%d %H:%M"
            )
            if date_iso
            else ""
        )
        tx_id = transaction.get("id", "")
        tx_type = transaction.get("transactionType") or transaction.get(
            "invoiceType", ""
        )

        charge_details = transaction.get("chargeDetails") or []
        charge = charge_details[0] if charge_details else {}
        payment = charge.get("paymentMethod", "")
        card_last4 = (
            charge.get("paymentDescriptionDisplay", "").replace("*", "").strip()
        )

        purchase_details = transaction.get("purchaseDetails") or {}
        products = purchase_details.get("productPurchases") or []

        if not products:
            rows.append(
                {
                    "date": date_str,
                    "transaction_id": tx_id,
                    "order_item_id": "",
                    "product": tx_type or "",
                    "category": (
                        classify.transaction_category(tx_type) if enriched else ""
                    ),
                    "content_type": "",
                    "top_category": "",
                    "platform": "",
                    "publisher": "",
                    "release_date": "",
                    "product_key": "",
                    "add_on_subtype": "",
                    "add_on_subtype_source": "",
                    "add_on_subtype_evidence": "",
                    "relationship_type": "",
                    "base_game_key": "",
                    "base_game_title": "",
                    "relationship_status": "not_applicable" if enriched else "",
                    "relationship_source": "",
                    "relationship_evidence": "",
                    "base_game_ownership": "",
                    "base_game_match": "",
                    "base_game_order_item_id": "",
                    "game": "",
                    "inclusion_reason": "",
                    "enrichment_status": "not_applicable" if enriched else "",
                    "enrichment_detail": "",
                    "classification_source": "transaction" if enriched else "",
                    "classification_evidence": (
                        f"transaction_type={classify.normalise_token(tx_type)}"
                        if enriched and tx_type
                        else ""
                    ),
                    "paid": transaction.get("displayOfTransactionValue", ""),
                    "paid_minor": "",
                    "original": purchase_details.get("displayOfOriginalPrice", ""),
                    "original_minor": "",
                    "discount": purchase_details.get("displayOfDiscount", ""),
                    "discount_minor": "",
                    "tax": purchase_details.get("displayOfTax", ""),
                    "tax_minor": "",
                    "external_paid": "",
                    "external_paid_minor": "",
                    "external_source": "",
                    "external_paid_date": "",
                    "total_cost": "",
                    "total_cost_minor": "",
                    "purchase_method": "",
                    "is_ps_plus": "",
                    "is_pre_order": "",
                    "sku": "",
                    "payment": payment,
                    "card_last4": card_last4,
                }
            )
            continue

        for product in products:
            sku = product.get("skuId", "")
            name = product.get("productName", "")
            result = None
            if enriched:
                result = (enrichment_results or {}).get(sku) or _result_from_cache(
                    sku, cache
                )
            if result is None:
                result = {
                    "status": "not_requested" if sku else "missing_sku",
                    "metadata": {},
                    "cached": False,
                    "detail": "Transaction item has no SKU" if not sku else "",
                }
            info = result.get("metadata") or {}
            enrichment_detail = _combine_details(
                result.get("detail", ""),
                _product_missing_detail(product) if enriched else "",
            )

            if enriched:
                (
                    category,
                    is_ps_plus,
                    classification_source,
                    classification_evidence,
                ) = classify.classify_detailed(
                    name,
                    sku,
                    product.get("total"),
                    product.get("originalPrice"),
                    info,
                    sku_type=product.get("skuType") or "",
                    tx_type=tx_type,
                )
            else:
                category, is_ps_plus, classification_source = "", "", ""
                classification_evidence = ""

            relationship_values = {}
            payment_record = (payments or {}).get(product.get("orderItemId") or "")
            if enriched:
                if (
                    category == "Voucher"
                    and is_ps_plus is not True
                    and payment_record is not None
                    and payment_record["minor"] > 0
                ):
                    # Something bought elsewhere is a purchase to identify, not
                    # a giveaway, so it is listed for curation.
                    category = "Other"
                    classification_source = "unknown"
                    classification_evidence = "voucher with an outside payment"
                override = (overrides or {}).get(
                    relationships.product_key(locale, sku)
                )
                (
                    category,
                    classification_source,
                    classification_evidence,
                ) = manual.apply_classification_override(
                    override,
                    category,
                    classification_source,
                    classification_evidence,
                )
                relationship_values = relationships.relationship_fields(
                    locale=locale,
                    sku=sku,
                    category=category,
                    info=info,
                    enrichment_status=result.get("status", ""),
                )
                manual.apply_relationship_override(
                    relationship_values, override, category
                )

            rows.append(
                {
                    "date": date_str,
                    "transaction_id": tx_id,
                    "order_item_id": product.get("orderItemId", ""),
                    "product": name,
                    "category": category,
                    "content_type": info.get("content_type", ""),
                    "top_category": info.get("top_category", ""),
                    "platform": info.get("platform", ""),
                    "publisher": info.get("publisher", ""),
                    "release_date": info.get("release_date", ""),
                    **relationship_values,
                    "base_game_ownership": "",
                    "base_game_match": "",
                    "base_game_order_item_id": "",
                    "game": "",
                    "inclusion_reason": "",
                    "enrichment_status": result.get("status", "") if enriched else "",
                    "enrichment_detail": enrichment_detail if enriched else "",
                    "classification_source": classification_source,
                    "classification_evidence": classification_evidence,
                    "paid": product.get("totalFormatted")
                    or product.get("displayOfPrice", ""),
                    "paid_minor": product.get("total", ""),
                    "original": product.get("originalPriceFormatted", ""),
                    "original_minor": product.get("originalPrice", ""),
                    "discount": product.get("discountFormatted", ""),
                    "discount_minor": product.get("discount", ""),
                    "tax": product.get("taxFormatted", ""),
                    "tax_minor": product.get("tax", ""),
                    **_cost_fields(
                        product,
                        classify.purchase_method(
                            tx_type or "", product.get("skuType") or ""
                        ),
                        payment_record,
                        locale,
                    ),
                    "is_ps_plus": "" if is_ps_plus is None else is_ps_plus,
                    "is_pre_order": (
                        classify.is_pre_order(product.get("skuType") or "") or ""
                    ),
                    "sku": sku,
                    "payment": payment,
                    "card_last4": card_last4,
                }
            )

    rows.sort(key=lambda row: row["date"], reverse=True)
    fields = list(ENRICHED_CSV_FIELDS if enriched else CORE_CSV_FIELDS)
    if include_payment_details:
        fields.extend(PAYMENT_DETAIL_FIELDS)
    return [{field: row[field] for field in fields} for row in rows]


def paid_only_transactions(
    txs: list[dict], external_item_ids: set[str] | None = None
) -> tuple[list[dict], Counter]:
    """Return copies containing paid product rows and counts for skipped data.

    Items in ``external_item_ids`` were paid for outside the Store, so they
    are included although Sony records no payment.
    """
    filtered = []
    counts = Counter()
    for transaction in txs:
        purchase_details = transaction.get("purchaseDetails") or {}
        products = purchase_details.get("productPurchases") or []
        if not products:
            counts["non_product"] += 1
            continue

        paid_products = []
        for product in products:
            total = product.get("total")
            if classify.is_positive_number(total):
                paid_products.append(product)
                counts["included"] += 1
            elif product.get("orderItemId") in (external_item_ids or set()):
                paid_products.append(product)
                counts["external"] += 1
            elif classify.is_zero_number(total):
                counts["zero_cost"] += 1
            elif classify.is_negative_number(total):
                counts["negative_total"] += 1
            else:
                counts["unknown_price"] += 1

        if paid_products:
            filtered.append(
                {
                    **transaction,
                    "purchaseDetails": {
                        **purchase_details,
                        "productPurchases": paid_products,
                    },
                }
            )
    return filtered, counts


def base_game_reference_transactions(
    txs: list[dict],
    base_game_keys: set[str],
    locale: str,
) -> list[dict]:
    """Return copies holding the earliest zero-cost purchase of each base game."""
    earliest: dict[str, tuple[str, int, int]] = {}
    for tx_index, transaction in enumerate(txs):
        products = (transaction.get("purchaseDetails") or {}).get(
            "productPurchases"
        ) or []
        for product_index, product in enumerate(products):
            if not classify.is_zero_number(product.get("total")):
                continue
            key = relationships.product_key(locale, product.get("skuId") or "")
            if key not in base_game_keys:
                continue
            candidate = (transaction.get("date") or "", tx_index, product_index)
            if key not in earliest or candidate < earliest[key]:
                earliest[key] = candidate

    selected: dict[int, list[int]] = {}
    for _date, tx_index, product_index in earliest.values():
        selected.setdefault(tx_index, []).append(product_index)

    references = []
    for tx_index, product_indexes in sorted(selected.items()):
        transaction = txs[tx_index]
        purchase_details = transaction.get("purchaseDetails") or {}
        products = purchase_details.get("productPurchases") or []
        references.append(
            {
                **transaction,
                "purchaseDetails": {
                    **purchase_details,
                    "productPurchases": [
                        products[index] for index in sorted(product_indexes)
                    ],
                },
            }
        )
    return references


def _product_row_count(txs: list[dict]) -> int:
    return sum(
        len((transaction.get("purchaseDetails") or {}).get("productPurchases") or [])
        for transaction in txs
    )


def _print_enrichment_summary(
    *,
    transaction_count: int,
    product_row_count: int,
    rows: list[dict],
    skus: set[str],
    results: dict[str, dict],
) -> None:
    lookup_statuses = {}
    cache_hit_keys = set()
    network_keys = set()
    for sku, result in results.items():
        key = store.cache_key(sku)
        lookup_statuses[key] = result.get("status", "unknown")
        if result.get("cached"):
            cache_hit_keys.add(key)
        if result.get("network_requested") or (
            not result.get("cached") and result.get("status") != "cache_miss"
        ):
            network_keys.add(key)

    status_counts = Counter(lookup_statuses.values())
    source_counts = Counter(
        row.get("classification_source") or "none" for row in rows
    )
    relationship_counts = Counter(
        row.get("relationship_status") or "none" for row in rows
    )
    subtype_counts = Counter(row.get("add_on_subtype") or "none" for row in rows)
    ownership_counts = Counter(
        row.get("base_game_ownership")
        for row in rows
        if row.get("base_game_ownership")
    )
    status_summary = ", ".join(
        f"{status.replace('_', ' ')}: {count}"
        for status, count in sorted(status_counts.items())
    ) or "none"
    source_summary = ", ".join(
        f"{source.replace('_', ' ')}: {count}"
        for source, count in sorted(source_counts.items())
    ) or "none"
    relationship_summary = ", ".join(
        f"{status.replace('_', ' ')}: {count}"
        for status, count in sorted(relationship_counts.items())
    ) or "none"
    subtype_summary = ", ".join(
        f"{subtype.replace('_', ' ')}: {count}"
        for subtype, count in sorted(subtype_counts.items())
    ) or "none"

    console.print(
        "Detailed summary — "
        f"transactions: {transaction_count}; "
        f"product rows: {product_row_count}; "
        f"output rows: {len(rows)}"
    )
    console.print(
        "Store lookups — "
        f"unique SKUs: {len(skus)}; "
        f"normalised keys: {len({store.cache_key(sku) for sku in skus})}; "
        f"cache hits: {len(cache_hit_keys)}; "
        f"network requests: {len(network_keys)}"
    )
    console.print(f"Lookup status — {status_summary}")
    console.print(f"Classification sources — {source_summary}")
    console.print(f"Relationship status — {relationship_summary}")
    console.print(f"Add-on subtypes — {subtype_summary}")
    ownership_summary = ", ".join(
        f"{ownership.replace('_', ' ')}: {count}"
        for ownership, count in sorted(ownership_counts.items())
    ) or "none"
    console.print(f"Linked base-game ownership — {ownership_summary}")


def load_transactions(json_path: str) -> list[dict]:
    input_path = Path(json_path)
    try:
        payload = json.loads(input_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PSNTransactionsError(
            f"Transaction JSON not found at {input_path}. "
            "Run `psn-transactions fetch` first."
        ) from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PSNTransactionsError(
            f"Could not read transaction JSON from {input_path}: {exc}"
        ) from exc

    if not isinstance(payload, list):
        raise PSNTransactionsError(
            f"Transaction JSON at {input_path} must contain a list of transactions."
        )
    if any(not isinstance(transaction, dict) for transaction in payload):
        raise PSNTransactionsError(
            f"Transaction JSON at {input_path} contains a non-object transaction."
        )
    _validate_transactions_schema(payload, input_path)
    return payload


def _write_csv(
    *,
    json_path: str,
    csv_path: str,
    enriched: bool,
    paid_only: bool = False,
    include_base_games: bool = False,
    refresh: bool = False,
    cache_only: bool = False,
    summary: bool = False,
    include_payment_details: bool = False,
) -> None:
    if refresh and cache_only:
        raise PSNTransactionsError("--refresh and --cache-only cannot be used together.")
    if include_base_games and not paid_only:
        raise PSNTransactionsError("--include-base-games requires --paid-only.")
    cache_mode = (
        store.CacheMode.REFRESH
        if refresh
        else store.CacheMode.ONLY
        if cache_only
        else store.CacheMode.USE
    )

    transactions = load_transactions(json_path)
    all_transactions = transactions
    console.print(f"Loaded {len(transactions)} transactions from {json_path}")
    transaction_count = len(transactions)
    try:
        product_row_count = _product_row_count(transactions)
    except (AttributeError, TypeError) as exc:
        raise PSNTransactionsError(
            f"Transaction JSON at {json_path} has an unexpected purchase structure."
        ) from exc

    payments = external.load_payments(cfg.get_locale()) if enriched else {}
    if paid_only:
        try:
            transactions, paid_counts = paid_only_transactions(
                transactions,
                {item_id for item_id, record in payments.items() if record["minor"] > 0},
            )
        except (AttributeError, TypeError) as exc:
            raise PSNTransactionsError(
                f"Transaction JSON at {json_path} has an unexpected purchase structure."
            ) from exc
        console.print(
            "Paid-only filter — "
            f"included: {paid_counts['included']}; "
            f"zero-cost skipped: {paid_counts['zero_cost']}; "
            f"negative-total skipped: {paid_counts['negative_total']}; "
            f"unknown-price skipped: {paid_counts['unknown_price']}; "
            f"non-product transactions skipped: {paid_counts['non_product']}"
        )
        if paid_counts["external"]:
            console.print(
                f"Paid for outside the Store — included: {paid_counts['external']}"
            )

    cache = store.load_cache() if enriched else {}
    overrides = manual.load_overrides() if enriched else {}
    enrichment_results: dict[str, dict] = {}
    skus: set[str] = set()

    if enriched:
        try:
            skus = {
                product["skuId"]
                for transaction in transactions
                for product in (transaction.get("purchaseDetails") or {}).get(
                    "productPurchases", []
                )
                if product.get("skuId")
            }
        except (AttributeError, KeyError, TypeError) as exc:
            raise PSNTransactionsError(
                f"Transaction JSON at {json_path} has an unexpected purchase structure."
            ) from exc

        if skus:
            console.print(f"Enriching {len(skus)} unique SKUs...")
            enrichment_results = store.enrich_skus(
                skus,
                cache,
                cache_mode=cache_mode,
            )

            if not cache_only:
                store.save_cache(cache)
            status_counts = Counter(
                result["status"] for result in enrichment_results.values()
            )
            cache_hits = sum(
                bool(result.get("cached"))
                for result in enrichment_results.values()
            )
            status_summary = ", ".join(
                f"{status.replace('_', ' ')}: {count}"
                for status, count in sorted(status_counts.items())
            )
            console.print(
                f"Enrichment results — cache hits: {cache_hits}; {status_summary}"
            )
            if cache_only:
                console.print("Cache-only mode — no Store requests were made")
            else:
                console.print(
                    f"✓ Cache saved ({len(cache['entries'])} locale-scoped records)"
                )

    try:
        rows = flatten_transactions(
            transactions,
            cache,
            enriched,
            enrichment_results=enrichment_results,
            include_payment_details=include_payment_details,
            overrides=overrides,
            payments=payments,
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise PSNTransactionsError(
            f"Transaction JSON at {json_path} has an unexpected transaction structure."
        ) from exc

    if enriched:
        relationships.link_owned_base_games(rows)
    if enriched and paid_only:
        for row in rows:
            row["inclusion_reason"] = (
                "paid"
                if classify.is_positive_number(row["paid_minor"])
                else "external_payment"
            )
        try:
            reference_transactions = base_game_reference_transactions(
                all_transactions,
                relationships.missing_base_game_keys(rows),
                cfg.get_locale(),
            )
        except (AttributeError, TypeError) as exc:
            raise PSNTransactionsError(
                f"Transaction JSON at {json_path} has an unexpected purchase structure."
            ) from exc
        if include_base_games:
            reference_skus = {
                product["skuId"]
                for transaction in reference_transactions
                for product in transaction["purchaseDetails"]["productPurchases"]
                if product.get("skuId")
            }
            new_skus = reference_skus - set(enrichment_results)
            if new_skus:
                enrichment_results.update(
                    store.enrich_skus(new_skus, cache, cache_mode=cache_mode)
                )
                if not cache_only:
                    store.save_cache(cache)
            skus |= reference_skus
        try:
            reference_rows = flatten_transactions(
                reference_transactions,
                cache,
                enriched,
                enrichment_results=enrichment_results,
                include_payment_details=include_payment_details,
                overrides=overrides,
                payments=payments,
            )
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise PSNTransactionsError(
                f"Transaction JSON at {json_path} has an unexpected transaction structure."
            ) from exc
        for row in reference_rows:
            row["inclusion_reason"] = "base_game_reference"
        # Zero-cost base games decide ownership and game names even when they
        # are left out of the output, so they are only dropped after linking.
        rows = sorted(rows + reference_rows, key=lambda row: row["date"], reverse=True)
        relationships.link_owned_base_games(rows)
        if include_base_games:
            console.print(
                "Referenced base games — zero-cost purchase rows included: "
                f"{len(reference_rows)}"
            )

    if enriched:
        relationships.assign_games(
            rows,
            {key: decision["game"] for key, decision in overrides.items() if decision["game"]},
        )
    if enriched and paid_only and not include_base_games:
        rows = [row for row in rows if row["inclusion_reason"] != "base_game_reference"]
    if enriched:
        unpriced = sum(
            item["order_item_id"] not in payments
            for item in external.voucher_items(all_transactions)
        )
        if unpriced:
            console.print(
                f"Vouchers with no recorded cost: {unpriced}. Run "
                "`psn-transactions vouchers` to list them."
            )
        unknown = set(payments) - external.item_ids(all_transactions)
        if unknown:
            console.print(
                f"[yellow]External payments not matched to any purchase: "
                f"{len(unknown)}. Check order_item_id in "
                f"{external.PAYMENTS_FILE}.[/yellow]"
            )
    if overrides:
        matched = {row["product_key"] for row in rows} & set(overrides)
        console.print(
            f"Manual overrides — applied: {len(matched)}; "
            f"not matched to any output row: {len(overrides) - len(matched)}"
        )
        ignored = {
            row["product_key"]
            for row in rows
            if row.get("relationship_evidence", "").startswith(manual.IGNORED_BASE_GAME)
        }
        if ignored:
            console.print(
                f"[yellow]Manual base games ignored for {len(ignored)} "
                "subscription product(s): subscriptions never link to a base "
                "game. Clear base_game_key or base_game_title and set game "
                "instead; affected rows say so in relationship_evidence.[/yellow]"
            )

    fields = list(ENRICHED_CSV_FIELDS if enriched else CORE_CSV_FIELDS)
    if include_payment_details:
        fields.extend(PAYMENT_DETAIL_FIELDS)
    atomic_write_csv(Path(csv_path), rows, fields)
    console.print(f"✓ Saved [bold]{len(rows)}[/bold] rows to {csv_path}")

    if summary:
        _print_enrichment_summary(
            transaction_count=transaction_count,
            product_row_count=product_row_count,
            rows=rows,
            skus=skus,
            results=enrichment_results,
        )


def export_csv(
    json_path: str = "psn_transactions_raw.json",
    csv_path: str = "psn_transactions.csv",
    *,
    include_payment_details: bool = False,
) -> None:
    """Export raw transaction JSON to the core CSV schema."""
    _write_csv(
        json_path=json_path,
        csv_path=csv_path,
        enriched=False,
        include_payment_details=include_payment_details,
    )


def enrich_csv(
    json_path: str = "psn_transactions_raw.json",
    csv_path: str = "psn_transactions_enriched.csv",
    *,
    paid_only: bool = False,
    include_base_games: bool = False,
    refresh: bool = False,
    cache_only: bool = False,
    summary: bool = False,
    include_payment_details: bool = False,
) -> None:
    """Export transactions with Store metadata and classification."""
    _write_csv(
        json_path=json_path,
        csv_path=csv_path,
        enriched=True,
        paid_only=paid_only,
        include_base_games=include_base_games,
        refresh=refresh,
        cache_only=cache_only,
        summary=summary,
        include_payment_details=include_payment_details,
    )


# Compatibility aliases for existing internal callers.
def _flatten(
    txs: list,
    cache: dict,
    enrich: bool,
    enrichment_results: dict[str, dict] | None = None,
    include_payment_details: bool = False,
) -> list[dict]:
    return flatten_transactions(
        txs,
        cache,
        enriched=enrich,
        enrichment_results=enrichment_results,
        include_payment_details=include_payment_details,
    )


_paid_only_transactions = paid_only_transactions
_load_transactions = load_transactions
