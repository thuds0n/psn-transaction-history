"""Private record of what was paid outside the PlayStation Store.

Sony records a redeemed voucher at zero cost whatever a retailer charged for
it. Amounts are kept outside the repository, keyed by order item ID, in a CSV
file that can be edited in a spreadsheet. Sony's own figures never change.
"""

import csv
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from psn_transactions import classify
from psn_transactions.errors import PSNTransactionsError
from psn_transactions.paths import app_dir
from psn_transactions.storage import (
    atomic_write_csv,
    secure_private_directory,
    secure_private_file,
)

PAYMENTS_FILE = app_dir() / "external_payments.csv"
PAYMENT_FIELDS = [
    "order_item_id",
    "product",
    "redeemed",
    "amount",
    "paid_date",
    "source",
    "notes",
]
# Currencies without minor units, by Store locale.
_WHOLE_UNIT_LOCALES = {"ja-jp", "ko-kr"}
_AMOUNT = re.compile(r"[$£€¥₩]?\s*(\d+(?:\.\d+)?)")
_ITEM_ID = re.compile(r"[A-Za-z0-9_-]+")


def _decimals(locale: str) -> int:
    return 0 if locale.lower() in _WHOLE_UNIT_LOCALES else 2


def format_minor(minor: int, locale: str) -> str:
    """Return a plain major-unit amount such as ``48.00``."""
    decimals = _decimals(locale)
    return f"{Decimal(minor).scaleb(-decimals):.{decimals}f}"


def _parse_amount(value: str, locale: str) -> int | None:
    match = _AMOUNT.fullmatch(value)
    if not match:
        return None
    minor = Decimal(match.group(1)).scaleb(_decimals(locale))
    return int(minor) if minor == minor.to_integral_value() else None


def _read_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    try:
        with path.open(newline="", encoding="utf-8-sig") as file:
            reader = csv.DictReader(file)
            fieldnames = list(reader.fieldnames or [])
            rows = list(reader)
    except (OSError, csv.Error, UnicodeDecodeError) as exc:
        raise PSNTransactionsError(
            f"Could not read external payments from {path}: {exc}"
        ) from exc
    if len(set(fieldnames)) != len(fieldnames):
        raise PSNTransactionsError(
            f"External payments at {path} has columns with the same or no name; "
            "give each column its own name."
        )
    missing = {"order_item_id", "amount"} - set(fieldnames)
    if missing:
        raise PSNTransactionsError(
            f"External payments at {path} must have these columns: "
            f"{', '.join(sorted(missing))}."
        )
    if any(None in row for row in rows):
        raise PSNTransactionsError(
            f"External payments at {path} has a row with more values than columns."
        )
    return fieldnames, rows


def load_payments(locale: str, path: Path | None = None) -> dict[str, dict]:
    """Return validated amounts by order item ID; blank amounts are skipped."""
    path = path or PAYMENTS_FILE
    if not path.exists():
        return {}
    _fieldnames, rows = _read_rows(path)

    payments: dict[str, dict] = {}
    seen: set[str] = set()
    for row_number, row in enumerate(rows, start=2):
        def value(field: str) -> str:
            return (row.get(field) or "").strip()

        def invalid(problem: str) -> PSNTransactionsError:
            return PSNTransactionsError(
                f"External payments row {row_number} {problem}."
            )

        item_id, amount, paid_date = (
            value("order_item_id"),
            value("amount"),
            value("paid_date"),
        )
        if not item_id:
            if amount:
                raise invalid("has an amount but no order_item_id")
            continue
        if not _ITEM_ID.fullmatch(item_id):
            raise invalid(
                "has an invalid order_item_id; a spreadsheet may have reformatted "
                "the number, so keep that column as text"
            )
        if item_id in seen:
            raise invalid("repeats an order_item_id")
        seen.add(item_id)
        if not amount:
            continue
        minor = _parse_amount(amount, locale)
        if minor is None:
            raise invalid(
                "has an invalid amount; use a plain number such as 48.00, or 0 "
                "for something that cost nothing"
            )
        if paid_date:
            try:
                valid_date = date.fromisoformat(paid_date).isoformat() == paid_date
            except ValueError:
                valid_date = False
            if not valid_date:
                raise invalid("has an invalid paid_date; use YYYY-MM-DD")
        payments[item_id] = {
            "minor": minor,
            "source": value("source"),
            "paid_date": paid_date,
        }
    return payments


def _products(transactions: list[dict]):
    for transaction in transactions:
        products = (transaction.get("purchaseDetails") or {}).get("productPurchases")
        for product in products or []:
            if product.get("orderItemId"):
                yield transaction, product


def item_ids(transactions: list[dict]) -> set[str]:
    """Return every order item ID in the history."""
    return {product["orderItemId"] for _, product in _products(transactions)}


def voucher_items(transactions: list[dict]) -> list[dict[str, str]]:
    """Return a reference row for each redeemed voucher item, newest first."""
    rows = {
        product["orderItemId"]: {
            "order_item_id": product["orderItemId"],
            "product": product.get("productName") or "",
            "redeemed": (transaction.get("date") or "")[:10],
        }
        for transaction, product in _products(transactions)
        if classify.purchase_method(
            transaction.get("transactionType") or transaction.get("invoiceType") or "",
            product.get("skuType") or "",
        )
        == "voucher"
    }
    return sorted(rows.values(), key=lambda row: row["redeemed"], reverse=True)


def seed_payments(
    transactions: list[dict],
    locale: str,
    path: Path | None = None,
) -> tuple[int, int]:
    """List redeemed vouchers; return how many were added and lack an amount.

    Existing rows and extra columns are never changed. Rows without an amount
    are placed first.
    """
    path = path or PAYMENTS_FILE
    fieldnames = list(PAYMENT_FIELDS)
    rows: list[dict[str, str]] = []
    original: tuple[list[str], list[dict[str, str]]] = ([], [])
    if path.exists():
        existing_fields, rows = _read_rows(path)
        load_payments(locale, path)  # Refuse to extend an invalid file.
        original = (existing_fields, list(rows))
        fieldnames += [field for field in existing_fields if field not in fieldnames]

    listed = {(row.get("order_item_id") or "").strip() for row in rows}
    added = [
        row for row in voucher_items(transactions) if row["order_item_id"] not in listed
    ]
    rows = sorted(added + rows, key=lambda row: bool((row.get("amount") or "").strip()))
    if (fieldnames, rows) != original:
        secure_private_directory(path.parent, "external payments")
        atomic_write_csv(path, rows, fieldnames, description="external payments")
        secure_private_file(path, "external payments")
    unpriced = sum(
        bool((row.get("order_item_id") or "").strip())
        and not (row.get("amount") or "").strip()
        for row in rows
    )
    return len(added), unpriced
