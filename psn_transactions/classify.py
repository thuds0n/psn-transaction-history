"""Pure transaction-item classification rules."""

import re
from typing import Any


# A billing term such as "1 Month", "12-Month" or "1 Year" in a product name.
RECURRING_TERM_PATTERN = re.compile(r"\b\d+[- ]?(?:month|year)s?\b", re.IGNORECASE)

ADD_ON_DISPLAY_TYPES = frozenset(
    {
        "ADD_ON",
        "ADD_ON_PACK",
        "AVATAR",
        "CHARACTER",
        "COSTUME",
        "EPISODE",
        "LEVEL",
        "MAP",
        "SEASON_PASS",
        "SOUNDTRACK",
        "THEME",
        "UPGRADE",
        "VIRTUAL_CURRENCY",
    }
)
_ADD_ON_SECONDARY_TYPES = {"ADDON", "ADD_ON", "ADD_ON_CONTENT", "DLC"}
_PRE_ORDER_SKU_TYPES = {"PRE_ORDER", "PRE_ORDER_VOUCHER"}
_ADD_ON_NAME_KEYWORDS = ("season pass", "skin", "costume", "add-on", "addon", "dlc")
_FULL_GAME_DISPLAY_TYPES = {"FULL_GAME", "PREMIUM_EDITION"}


def normalise_token(value: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", value.upper()).strip("_")


def sku_base(sku: str) -> str:
    """Return the Store product ID for a SKU, without its variant ending.

    Purchases end in codes such as -E001, -E00A, -EP02 (pre-order) or -EV02
    (voucher), which the Store does not recognise as products.
    """
    return re.sub(r"-[A-Z][A-Z0-9]\d[A-Z0-9]$", "", sku.strip())


def _store_tokens(info: dict, field: str) -> list[str]:
    return [
        token
        for value in str(info.get(field) or "").split(";")
        if (token := normalise_token(value))
    ]


def _store_classification(info: dict) -> tuple[str, str] | None:
    """Classify from the Store's display, secondary and product-type fields."""
    display = _store_tokens(info, "store_display_classification")
    secondary = _store_tokens(info, "secondary_classification")
    product_type = _store_tokens(info, "product_type")

    for token in display:
        if token == "VIRTUAL_CURRENCY":
            return "In-Game Currency", f"store_display_classification={token}"
    for token in secondary:
        if token in _ADD_ON_SECONDARY_TYPES:
            return "DLC / Add-on", f"secondary_classification={token}"
    for token in display:
        if token in ADD_ON_DISPLAY_TYPES:
            return "DLC / Add-on", f"store_display_classification={token}"
    for token in display:
        if token == "GAME_BUNDLE":
            return "Bundle", f"store_display_classification={token}"
    for token in display:
        if token in _FULL_GAME_DISPLAY_TYPES:
            return "Full Game", f"store_display_classification={token}"
    for token in product_type:
        if token == "GAME_BUNDLE":
            return "Bundle", f"product_type={token}"
        if token == "GAME_FULL_GAME":
            return "Full Game", f"product_type={token}"
    return None


def is_positive_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def is_zero_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0


def is_negative_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value < 0


def is_pre_order(sku_type: str) -> bool:
    """Return whether the transaction marks the item as a pre-order."""
    return normalise_token(sku_type) in _PRE_ORDER_SKU_TYPES


_PURCHASE_METHODS = {
    "PRODUCT_PURCHASE": "store",
    "CYCLE_SUBSCRIPTION": "subscription_renewal",
    "VOUCHER_PURCHASE": "voucher",
    "POINT_PAYMENT": "points",
}


def purchase_method(tx_type: str, sku_type: str = "") -> str:
    """Return how a product was obtained, or blank when it is not known."""
    if normalise_token(sku_type) in {"VOUCHER", "PRE_ORDER_VOUCHER"}:
        return "voucher"
    return _PURCHASE_METHODS.get(normalise_token(tx_type), "")


def _add_on_name_keyword(name: str) -> str:
    lowered = name.lower()
    return next((word for word in _ADD_ON_NAME_KEYWORDS if word in lowered), "")


def classify_detailed(
    name: str,
    sku: str,
    item_total: Any,
    item_original: Any,
    info: dict,
    sku_type: str = "",
    tx_type: str = "",
) -> tuple[str, bool | None, str, str]:
    """Return category, PS Plus flag, evidence source and specific evidence."""
    name_upper = name.upper()
    content_type = normalise_token(str(info.get("content_type") or ""))
    top_category = normalise_token(str(info.get("top_category") or ""))
    sku_type_token = normalise_token(sku_type)
    tx_type_token = normalise_token(tx_type)
    is_plus_name = (
        "PLAYSTATION PLUS" in name_upper or "PLAYSTATION®PLUS" in name_upper
    )

    # Virtual currency is sold as add-on content, so this more specific Store
    # classification has to win over the general add-on fields.
    has_currency_display = "VIRTUAL_CURRENCY" in _store_tokens(
        info, "store_display_classification"
    )

    if sku_type_token == "SUBSCRIPTION" or tx_type_token == "CYCLE_SUBSCRIPTION":
        evidence = (
            f"sku_type={sku_type_token}"
            if sku_type_token == "SUBSCRIPTION"
            else f"transaction_type={tx_type_token}"
        )
        return "Subscription", True if is_plus_name else None, "transaction", evidence

    if is_plus_name and any(word in name_upper for word in ("PACK", "BUNDLE")):
        return (
            "PS Plus Pack",
            True,
            "product_name",
            "product name contains PS Plus and pack/bundle",
        )

    if (
        is_plus_name
        and is_zero_number(item_total)
        and is_positive_number(item_original)
    ):
        return (
            "PS Plus Monthly",
            True,
            "product_name",
            "PS Plus name; item total=0; original item price>0",
        )

    if content_type in {"ADDON", "ADD_ON", "ADD_ON_CONTENT", "DLC"}:
        # Some in-game memberships are sold as add-ons with no subscription
        # metadata on the transaction; a billing-term name is the only signal
        # that they recur.
        term = RECURRING_TERM_PATTERN.search(name)
        if term:
            return (
                "Subscription",
                True if is_plus_name else None,
                "product_name",
                f'content_type={content_type}; product name contains "{term.group(0)}"',
            )
        if has_currency_display:
            return (
                "In-Game Currency",
                True if is_plus_name else None,
                "store_api",
                "store_display_classification=VIRTUAL_CURRENCY",
            )
        return (
            "DLC / Add-on",
            True if is_plus_name else None,
            "store_api",
            f"content_type={content_type}",
        )
    if content_type == "BUNDLE":
        return (
            "Bundle",
            True if is_plus_name else None,
            "store_api",
            "content_type=BUNDLE",
        )
    if content_type in {"GAME", "FULL_GAME", "PS5_GAME", "PS4_GAME"}:
        return (
            "Full Game",
            True if is_plus_name else None,
            "store_api",
            f"content_type={content_type}",
        )
    if content_type in {"CURRENCY", "VC", "INGAME_CURRENCY"}:
        return (
            "In-Game Currency",
            True if is_plus_name else None,
            "store_api",
            f"content_type={content_type}",
        )

    if top_category in {"ADD_ON", "ADDONS", "DOWNLOADABLE_CONTENT"}:
        if has_currency_display:
            return (
                "In-Game Currency",
                True if is_plus_name else None,
                "store_api",
                "store_display_classification=VIRTUAL_CURRENCY",
            )
        return (
            "DLC / Add-on",
            True if is_plus_name else None,
            "store_api",
            f"top_category={top_category}",
        )
    if top_category in {"DOWNLOADABLE_GAME", "GAME", "GAMES"}:
        return (
            "Full Game",
            True if is_plus_name else None,
            "store_api",
            f"top_category={top_category}",
        )
    if top_category in {"SUBSCRIPTION", "SUBSCRIPTIONS"}:
        return (
            "Subscription",
            True if is_plus_name else None,
            "store_api",
            f"top_category={top_category}",
        )
    if top_category == "BUNDLE":
        return (
            "Bundle",
            True if is_plus_name else None,
            "store_api",
            "top_category=BUNDLE",
        )

    store_classification = _store_classification(info)
    if store_classification is not None:
        category, evidence = store_classification
        return category, True if is_plus_name else None, "store_api", evidence

    # How a product was bought does not change what it is. Pre-orders whose
    # Store listing is gone are games unless the name says otherwise.
    if is_pre_order(sku_type):
        keyword = _add_on_name_keyword(name)
        if keyword:
            return (
                "DLC / Add-on",
                True if is_plus_name else None,
                "heuristic",
                f'product name contains "{keyword}"',
            )
        return (
            "Full Game",
            True if is_plus_name else None,
            "transaction",
            f"sku_type={sku_type_token}",
        )
    is_voucher = purchase_method(tx_type, sku_type) == "voucher"
    if sku_type_token == "PROMOTION" or is_voucher:
        # A PS Plus membership is still a membership when it is discounted or
        # redeemed from a retail card; these only describe how it was sold.
        term = RECURRING_TERM_PATTERN.search(name) if is_plus_name else None
        if term:
            sold_as = "purchase_method=voucher" if is_voucher else "sku_type=PROMOTION"
            return (
                "Subscription",
                True,
                "product_name",
                f"{sold_as}; product name contains PS Plus and "
                f'"{term.group(0)}"',
            )
    if sku_type_token == "PROMOTION":
        return (
            "Promotion",
            True if is_plus_name else None,
            "transaction",
            "sku_type=PROMOTION",
        )
    if sku_type_token == "VOUCHER" or tx_type_token == "VOUCHER_PURCHASE":
        evidence = (
            "sku_type=VOUCHER"
            if sku_type_token == "VOUCHER"
            else "transaction_type=VOUCHER_PURCHASE"
        )
        return "Voucher", True if is_plus_name else None, "transaction", evidence

    if is_plus_name:
        return (
            "PS Plus Item",
            True,
            "product_name",
            "product name contains PS Plus",
        )

    keyword = _add_on_name_keyword(name)
    if keyword:
        return (
            "DLC / Add-on",
            None,
            "heuristic",
            f'product name contains "{keyword}"',
        )

    return "Other", None, "unknown", "no supported classification evidence"


def classify(
    name: str,
    sku: str,
    item_total: Any,
    item_original: Any,
    info: dict,
) -> tuple[str, bool | None]:
    """Compatibility wrapper returning category and PS Plus evidence."""
    category, is_ps_plus, _source, _evidence = classify_detailed(
        name,
        sku,
        item_total,
        item_original,
        info,
    )
    return category, is_ps_plus


def transaction_category(tx_type: str) -> str:
    token = normalise_token(tx_type)
    if token == "CYCLE_SUBSCRIPTION":
        return "Subscription"
    if token == "DEPOSIT_CHARGE":
        return "Wallet top-up"
    if "REFUND" in token:
        return "Refund"
    if token == "POINT_PAYMENT":
        return "Points payment"
    if token == "VOUCHER_PURCHASE":
        return "Voucher"
    return "Other"


# Compatibility aliases for existing internal callers.
_normalise_token = normalise_token
_is_positive_number = is_positive_number
_is_zero_number = is_zero_number
_is_negative_number = is_negative_number
_classify_detailed = classify_detailed
_transaction_category = transaction_category


def _classify(
    name: str,
    sku: str,
    tx_total: Any,
    tx_original: Any,
    info: dict,
) -> tuple[str, bool | None]:
    return classify(name, sku, tx_total, tx_original, info)
