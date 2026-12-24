"""PlayStation Store metadata lookup and locale-scoped cache management."""

import json
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, NotRequired, TypedDict

import requests
from rich.console import Console
from rich.progress import Progress, BarColumn, SpinnerColumn, TextColumn, TaskProgressColumn
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from psn_transactions import config as cfg
from psn_transactions.classify import normalise_token as _normalise_token
from psn_transactions.classify import sku_base as _sku_base
from psn_transactions.errors import PSNTransactionsError
from psn_transactions.paths import app_dir
from psn_transactions.storage import (
    atomic_write_json,
    secure_private_directory,
    secure_private_file,
)

SKU_CACHE_FILE = app_dir() / "sku_cache.json"
_CHIHIRO_TEMPLATE = "https://store.playstation.com/store/api/chihiro/00_09_000/container/{country}/{lang}/999/{sku}"
CACHE_SCHEMA_VERSION = 2
STORE_METADATA_SCHEMA_VERSION = 2
CACHE_SOURCE = "playstation-store-chihiro"
NOT_FOUND_CACHE_TTL = timedelta(days=7)
NO_METADATA_CACHE_TTL = timedelta(days=1)
# Store metadata (prices aside) changes rarely, but parent links, names and
# classifications do get corrected, so successful lookups are refreshed monthly.
SUCCESS_CACHE_TTL = timedelta(days=30)
STORE_TIMEOUT_SECONDS = 10
# Cached records holding Store metadata. A delisted product returned metadata
# once but is now a 404; what the Store said while it was on sale is kept.
_METADATA_STATUSES = {"success", "delisted"}
# Descriptive fields the Store sometimes stops returning for a listed product.
_DESCRIPTIVE_FIELDS = (
    "content_type",
    "top_category",
    "platform",
    "publisher",
    "release_date",
)


class CacheMode(str, Enum):
    USE = "use"
    REFRESH = "refresh"
    ONLY = "only"


class EnrichmentResult(TypedDict):
    status: str
    metadata: dict
    cached: bool
    detail: NotRequired[str]
    network_requested: NotRequired[bool]
    metadata_current: NotRequired[bool]
    expired: NotRequired[bool]


def _chihiro_url(sku_base: str) -> str:
    locale = cfg.get_locale()
    country, lang = cfg.locale_parts(locale)
    return _CHIHIRO_TEMPLATE.format(country=country, lang=lang, sku=sku_base)

console = Console()


# ---------------------------------------------------------------------------
# SKU lookup
# ---------------------------------------------------------------------------

def _empty_cache() -> dict:
    return {
        "schema_version": CACHE_SCHEMA_VERSION,
        "source": CACHE_SOURCE,
        "entries": {},
    }


def _cache_key(sku: str, locale: str | None = None) -> str:
    resolved_locale = locale or cfg.get_locale()
    return f"{resolved_locale}|{_sku_base(sku)}"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_cache_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_cache_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _metadata_is_useful(metadata: dict) -> bool:
    return any(
        metadata.get(field)
        for field in (
            "content_type",
            "top_category",
            "platform",
            "publisher",
            "release_date",
            "store_display_classification",
            "product_type",
            "primary_classification",
            "secondary_classification",
            "tertiary_classification",
            "parent_products",
        )
    )


def _migrate_legacy_cache(cache: dict) -> dict:
    migrated = _empty_cache()
    fetched_at = _format_cache_time(_utc_now())
    entries = migrated["entries"]
    for sku, metadata in cache.items():
        if not isinstance(sku, str) or not isinstance(metadata, dict):
            raise PSNTransactionsError(
                f"SKU cache at {SKU_CACHE_FILE} must contain an object of SKU records."
            )
        if "error" in metadata or not _metadata_is_useful(metadata):
            continue
        entries[_cache_key(sku)] = {
            "status": "success",
            "fetched_at": fetched_at,
            "metadata": metadata,
            "metadata_schema_version": 1,
        }
    return migrated


def _load_cache() -> dict:
    if not SKU_CACHE_FILE.exists():
        return _empty_cache()

    secure_private_file(SKU_CACHE_FILE, "SKU cache")
    try:
        cache = json.loads(SKU_CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PSNTransactionsError(
            f"Could not read SKU cache from {SKU_CACHE_FILE}: {exc}"
        ) from exc

    if not isinstance(cache, dict):
        raise PSNTransactionsError(
            f"SKU cache at {SKU_CACHE_FILE} must contain an object of SKU records."
        )

    if "schema_version" not in cache:
        return _migrate_legacy_cache(cache)

    if (
        cache.get("schema_version") != CACHE_SCHEMA_VERSION
        or cache.get("source") != CACHE_SOURCE
        or not isinstance(cache.get("entries"), dict)
        or any(
            not isinstance(key, str) or not isinstance(record, dict)
            for key, record in cache["entries"].items()
        )
    ):
        raise PSNTransactionsError(
            f"SKU cache at {SKU_CACHE_FILE} uses an unsupported schema. "
            "Remove it and rerun `psn-transactions enrich`."
        )
    return cache


def _save_cache(cache: dict) -> None:
    secure_private_directory(SKU_CACHE_FILE.parent, "SKU cache")
    atomic_write_json(SKU_CACHE_FILE, cache, description="SKU cache")
    secure_private_file(SKU_CACHE_FILE, "SKU cache")


def _cached_result(
    sku: str,
    cache: dict,
    now: datetime | None = None,
    *,
    allow_stale_metadata: bool = False,
) -> EnrichmentResult | None:
    record = cache["entries"].get(_cache_key(sku))
    if not isinstance(record, dict):
        return None

    status = record.get("status")
    metadata = record.get("metadata")
    if status not in {*_METADATA_STATUSES, "not_found", "no_metadata"} or not isinstance(
        metadata, dict
    ):
        cache["entries"].pop(_cache_key(sku), None)
        return None
    if status in _METADATA_STATUSES and not _metadata_is_useful(metadata):
        cache["entries"].pop(_cache_key(sku), None)
        return None
    metadata_current = (
        record.get("metadata_schema_version") == STORE_METADATA_SCHEMA_VERSION
    )
    if status in _METADATA_STATUSES and not metadata_current and not allow_stale_metadata:
        return None

    fetched_at = _parse_cache_time(record.get("fetched_at"))
    age = (now or _utc_now()) - fetched_at if fetched_at else None
    ttl = {
        "not_found": NOT_FOUND_CACHE_TTL,
        "no_metadata": NO_METADATA_CACHE_TTL,
    }.get(status)
    if ttl is not None and (age is None or age > ttl):
        cache["entries"].pop(_cache_key(sku), None)
        return None

    detail = record.get("detail")
    if not isinstance(detail, str):
        detail = {
            "not_found": "HTTP 404",
            "no_metadata": "Cached response contained no supported metadata",
        }.get(status, "")
    result: EnrichmentResult = {
        "status": status,
        "metadata": metadata,
        "cached": True,
        "detail": detail,
    }
    if status in _METADATA_STATUSES and not metadata_current:
        result["metadata_current"] = False
    if status in _METADATA_STATUSES and (age is None or age > SUCCESS_CACHE_TTL):
        result["expired"] = True
    return result


def _normalise_content_type(attrs: dict) -> str:
    for key in ("game_content_type", "game_contentType"):
        value = attrs.get(key)
        if isinstance(value, str) and value.strip():
            return _normalise_token(value)

    content_types = attrs.get("gameContentTypesList")
    if isinstance(content_types, list):
        for item in content_types:
            if isinstance(item, dict):
                value = item.get("key") or item.get("name")
            else:
                value = item
            if isinstance(value, str) and value.strip():
                return _normalise_token(value)

    value = attrs.get("content_type")
    if isinstance(value, str) and value.strip() and not value.strip().isdigit():
        return _normalise_token(value)
    return ""


def _normalise_text_list(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "; ".join(
            item.strip() for item in value if isinstance(item, str) and item.strip()
        )
    return ""


_CLASSIFICATION_FIELDS = (
    "store_display_classification",
    "product_type",
    "primary_classification",
    "secondary_classification",
    "tertiary_classification",
)


def _normalise_classification(metadata: dict, field: str) -> str:
    value = metadata.get(field)
    if isinstance(value, dict):
        value = value.get("values")
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list):
        values = [item for item in value if isinstance(item, str)]
    else:
        values = []
    return "; ".join(
        token for item in values if (token := _normalise_token(item))
    )


def _normalise_parent_products(data: dict) -> list[dict[str, str]]:
    products = []
    for parent in data.get("parent_links") or []:
        product_id = parent.get("id") or ""
        if not product_id:
            continue
        products.append(
            {
                "product_id": product_id.strip(),
                "name": (parent.get("name") or "").strip(),
                "title_name": (parent.get("title_name") or "").strip(),
                "content_type": _normalise_token(
                    parent.get("game_contentType") or ""
                ),
                "top_category": (parent.get("top_category") or "").strip(),
            }
        )
    return products


def _store_response_error(data: dict) -> str | None:
    """Return a privacy-safe structural error for fields consumed by enrichment."""
    attributes = data.get("attributes")
    if attributes is not None and not isinstance(attributes, dict):
        return f"attributes must be an object or null, found {type(attributes).__name__}"
    attrs = attributes if isinstance(attributes, dict) else data

    for field in ("game_content_type", "gameContentType"):
        value = attrs.get(field)
        if value is not None and not isinstance(value, str):
            return f"{field} must be a string or null, found {type(value).__name__}"

    content_type = attrs.get("content_type")
    if content_type is not None and (
        isinstance(content_type, bool)
        or not isinstance(content_type, (str, int))
    ):
        return (
            "content_type must be a string, integer or null, "
            f"found {type(content_type).__name__}"
        )

    content_types = attrs.get("gameContentTypesList")
    if content_types is not None:
        if not isinstance(content_types, list):
            return (
                "gameContentTypesList must be a list or null, "
                f"found {type(content_types).__name__}"
            )
        for index, item in enumerate(content_types):
            if isinstance(item, str):
                continue
            if not isinstance(item, dict):
                return (
                    f"gameContentTypesList[{index}] must be an object or string, "
                    f"found {type(item).__name__}"
                )
            for field in ("key", "name"):
                value = item.get(field)
                if value is not None and not isinstance(value, str):
                    return (
                        f"gameContentTypesList[{index}].{field} must be a string "
                        f"or null, found {type(value).__name__}"
                    )

    for field in ("top_category", "playable_platform", "provider_name", "release_date"):
        value = attrs.get(field)
        if value is None or isinstance(value, str):
            continue
        if not isinstance(value, list):
            return (
                f"{field} must be a string, list or null, "
                f"found {type(value).__name__}"
            )
        if any(not isinstance(item, str) for item in value):
            return f"{field} list entries must all be strings"

    for field in ("id", "name"):
        value = data.get(field)
        if value is not None and not isinstance(value, str):
            return f"{field} must be a string or null, found {type(value).__name__}"

    metadata = data.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        return f"metadata must be an object or null, found {type(metadata).__name__}"
    if isinstance(metadata, dict):
        for field in _CLASSIFICATION_FIELDS:
            value = metadata.get(field)
            if value is None:
                continue
            if isinstance(value, dict):
                value = value.get("values")
            if isinstance(value, str):
                continue
            if not isinstance(value, list):
                return (
                    f"metadata.{field}.values must be a list or string, "
                    f"found {type(value).__name__}"
                )
            if any(not isinstance(item, str) for item in value):
                return f"metadata.{field}.values entries must all be strings"

    parent_links = data.get("parent_links")
    if parent_links is not None:
        if not isinstance(parent_links, list):
            return (
                "parent_links must be a list or null, "
                f"found {type(parent_links).__name__}"
            )
        for index, parent in enumerate(parent_links):
            if not isinstance(parent, dict):
                return (
                    f"parent_links[{index}] must be an object, "
                    f"found {type(parent).__name__}"
                )
            for field in (
                "id",
                "name",
                "title_name",
                "game_contentType",
                "top_category",
            ):
                value = parent.get(field)
                if value is not None and not isinstance(value, str):
                    return (
                        f"parent_links[{index}].{field} must be a string or null, "
                        f"found {type(value).__name__}"
                    )
    return None


def _normalise_store_metadata(data: dict) -> dict:
    attributes = data.get("attributes")
    attrs = attributes if isinstance(attributes, dict) else data
    raw_metadata = data.get("metadata")
    classifications = raw_metadata if isinstance(raw_metadata, dict) else {}
    return {
        "store_product_id": _normalise_text_list(data.get("id")),
        "store_product_name": _normalise_text_list(data.get("name")),
        "content_type": _normalise_content_type(attrs),
        "top_category": _normalise_text_list(attrs.get("top_category")),
        "platform": _normalise_text_list(attrs.get("playable_platform")),
        "publisher": _normalise_text_list(attrs.get("provider_name")),
        "release_date": _normalise_text_list(attrs.get("release_date")),
        **{
            field: _normalise_classification(classifications, field)
            for field in _CLASSIFICATION_FIELDS
        },
        "parent_products": _normalise_parent_products(data),
    }


def _store_session() -> requests.Session:
    retry = Retry(
        total=3,
        connect=2,
        read=2,
        status=3,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods={"GET"},
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session = requests.Session()
    session.mount("https://", adapter)
    return session


def _record_cache_result(
    sku: str,
    cache: dict,
    status: str,
    metadata: dict,
    detail: str = "",
) -> None:
    record = {
        "status": status,
        "fetched_at": _format_cache_time(_utc_now()),
        "metadata": metadata,
        "metadata_schema_version": STORE_METADATA_SCHEMA_VERSION,
    }
    if detail:
        record["detail"] = detail
    cache["entries"][_cache_key(sku)] = record


def _record_lookup_result(sku: str, cache: dict, result: EnrichmentResult) -> None:
    if result.get("status") in {"success", "not_found", "no_metadata"}:
        _record_cache_result(
            sku,
            cache,
            result["status"],
            result.get("metadata") or {},
            result.get("detail") or "",
        )


def _keep_cached_metadata(
    sku: str,
    cache: dict,
    result: EnrichmentResult,
    cached: EnrichmentResult | None,
) -> EnrichmentResult:
    """Prefer metadata already held over a lookup that returned none.

    A successful lookup replaces the record, but descriptive fields it leaves
    blank keep their cached values.

    A 404 marks the cached record as delisted and restarts its refresh period.
    Temporary failures and empty responses leave the record untouched, so the
    next run looks it up again.
    """
    status = result.get("status")
    if status == "success" and cached is not None:
        previous = cached.get("metadata") or {}
        kept_fields = {
            field: previous[field]
            for field in _DESCRIPTIVE_FIELDS
            if previous.get(field) and not result["metadata"].get(field)
        }
        return {**result, "metadata": {**result["metadata"], **kept_fields}}
    if (
        status not in {"temporary_failure", "not_found", "no_metadata"}
        or cached is None
        or cached.get("status") not in _METADATA_STATUSES
        or not _metadata_is_useful(cached.get("metadata") or {})
    ):
        return result

    kept: EnrichmentResult = {
        "status": "stale_cache",
        "metadata": cached["metadata"],
        "cached": True,
        "network_requested": True,
    }
    if status == "not_found":
        kept["status"] = "delisted"
        kept["detail"] = "No longer in the Store (HTTP 404); using cached metadata"
        cache["entries"][_cache_key(sku)].update(
            status="delisted",
            fetched_at=_format_cache_time(_utc_now()),
            detail=kept["detail"],
        )
    else:
        failure_detail = result.get("detail") or "a temporary Store error"
        kept["detail"] = f"Refresh failed with {failure_detail}; using cached metadata"
    return kept


def _fetch_sku(
    sku: str,
    session: requests.Session | None = None,
) -> EnrichmentResult:
    if not sku:
        return {"status": "missing_sku", "metadata": {}, "cached": False}

    url = _chihiro_url(_sku_base(sku))
    client = session or requests
    try:
        response = client.get(
            url,
            timeout=STORE_TIMEOUT_SECONDS,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        if response.status_code == 404:
            return {
                "status": "not_found",
                "metadata": {},
                "cached": False,
                "detail": "HTTP 404",
            }
        if response.status_code == 204:
            return {
                "status": "no_metadata",
                "metadata": {},
                "cached": False,
                "detail": "HTTP 204",
            }
        if response.status_code != 200:
            return {
                "status": "temporary_failure",
                "metadata": {},
                "cached": False,
                "detail": f"HTTP {response.status_code}",
            }

        try:
            data = response.json()
        except ValueError as exc:
            return {
                "status": "temporary_failure",
                "metadata": {},
                "cached": False,
                "detail": f"invalid JSON: {exc}",
            }
        if not isinstance(data, dict):
            return {
                "status": "temporary_failure",
                "metadata": {},
                "cached": False,
                "detail": "unexpected response shape",
            }

        response_error = _store_response_error(data)
        if response_error:
            return {
                "status": "temporary_failure",
                "metadata": {},
                "cached": False,
                "detail": f"Malformed Store response: {response_error}",
            }

        metadata = _normalise_store_metadata(data)
        status = "success" if _metadata_is_useful(metadata) else "no_metadata"
        result = {"status": status, "metadata": metadata, "cached": False}
        if status == "no_metadata":
            result["detail"] = "Store response contained no supported metadata"
        return result
    except requests.RequestException as exc:
        return {
            "status": "temporary_failure",
            "metadata": {},
            "cached": False,
            "detail": str(exc),
        }


def _lookup_sku(
    sku: str,
    cache: dict,
    session: requests.Session | None = None,
) -> EnrichmentResult:
    if not sku:
        return {"status": "missing_sku", "metadata": {}, "cached": False}
    cached = _cached_result(sku, cache)
    if cached is not None and not cached.get("expired"):
        return cached

    result = _fetch_sku(sku, session=session)
    _record_lookup_result(sku, cache, result)
    return result


def _group_skus(skus: set[str]) -> list[tuple[str, list[str]]]:
    grouped: dict[str, list[str]] = {}
    for sku in sorted(skus):
        grouped.setdefault(_cache_key(sku), []).append(sku)
    return [(variants[0], variants) for variants in grouped.values()]


def _enrich_skus(
    skus: set[str],
    cache: dict,
    *,
    cache_mode: CacheMode = CacheMode.USE,
) -> dict[str, EnrichmentResult]:
    results: dict[str, EnrichmentResult] = {}
    pending: list[tuple[str, list[str], EnrichmentResult | None]] = []
    grouped_skus = _group_skus(skus)

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("SKU enrichment", total=len(skus))
        for representative, variants in grouped_skus:
            cached = _cached_result(
                representative,
                cache,
                allow_stale_metadata=True,
            )
            # Cache-only mode still uses metadata that is merely past its
            # refresh age: it is complete, just due for a recheck.
            if (
                cached is not None
                and cached.get("metadata_current", True)
                and (
                    not cached.get("expired")
                    or cache_mode is CacheMode.ONLY
                )
                and cache_mode is not CacheMode.REFRESH
            ):
                cached = {k: v for k, v in cached.items() if k != "expired"}
                for sku in variants:
                    results[sku] = cached
                progress.advance(task, len(variants))
                continue
            if cache_mode is CacheMode.ONLY:
                result: EnrichmentResult = {
                    "status": "cache_miss",
                    "metadata": {},
                    "cached": False,
                    "detail": "No reusable cached metadata",
                }
                for sku in variants:
                    results[sku] = result
                progress.advance(task, len(variants))
            else:
                pending.append((representative, variants, cached))

        completed_requests = 0

        def record_completed(
            representative: str,
            variants: list[str],
            result: EnrichmentResult,
            stale_candidate: EnrichmentResult | None,
        ) -> None:
            nonlocal completed_requests
            result = {**result, "network_requested": True}
            result = _keep_cached_metadata(
                representative, cache, result, stale_candidate
            )
            _record_lookup_result(representative, cache, result)
            for sku in variants:
                results[sku] = result
            completed_requests += 1
            progress.advance(task, len(variants))
            if completed_requests % 20 == 0:
                _save_cache(cache)

        if pending:
            try:
                with _store_session() as session:
                    for representative, variants, stale_candidate in pending:
                        record_completed(
                            representative,
                            variants,
                            _fetch_sku(representative, session=session),
                            stale_candidate,
                        )
            except KeyboardInterrupt as exc:
                _save_cache(cache)
                raise PSNTransactionsError(
                    "Enrichment interrupted; completed lookup results were saved to the cache."
                ) from exc

    return results


# Public names used by the export coordinator. Underscored aliases remain for
# focused cache and Store-client tests.
cache_key = _cache_key
cached_result = _cached_result
metadata_is_useful = _metadata_is_useful
load_cache = _load_cache
save_cache = _save_cache
enrich_skus = _enrich_skus
