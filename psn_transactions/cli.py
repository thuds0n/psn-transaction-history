import typer
from typing import Optional

from psn_transactions import config as cfg
from psn_transactions.errors import PSNTransactionsError

app = typer.Typer(help="Fetch and export your PlayStation Network transaction history.")


@app.command()
def login(
    force: bool = typer.Option(False, "--force", help="Re-authenticate even if session exists."),
    debug: bool = typer.Option(
        False,
        "--debug",
        help="Report key session cookies after login (values are always redacted).",
    ),
    locale: str = typer.Option(
        None,
        "--locale",
        help=(
            "PlayStation Store region, e.g. en-au, en-us, en-gb. "
            f"Saved to config and reused by fetch/enrich. "
            f"Supported: {', '.join(cfg.SUPPORTED_LOCALES)}"
        ),
    ),
    manual_confirmation: bool = typer.Option(
        False,
        "--manual-confirmation",
        help="Wait for ENTER instead of detecting sign-in automatically.",
    ),
) -> None:
    """Open a browser and save your PSN session for future commands."""
    from psn_transactions.auth import login as _login
    try:
        _login(
            force=force,
            debug=debug,
            locale=locale,
            manual_confirmation=manual_confirmation,
        )
    except PSNTransactionsError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(code=1)


@app.command()
def fetch(
    output: str = typer.Option(
        "psn_transactions_raw.json",
        "--output",
        help="Path to save the raw transaction snapshot.",
    ),
    limit: Optional[int] = typer.Option(
        None, "--limit",
        help="Max pages to fetch (1 page ≈ 100 transactions). Useful for testing.",
    ),
    start_date: Optional[str] = typer.Option(
        None,
        "--start",
        help="Earliest transaction date to fetch (YYYY-MM-DD, inclusive).",
    ),
    end_date: Optional[str] = typer.Option(
        None,
        "--end",
        help="Latest transaction date to fetch (YYYY-MM-DD, inclusive).",
    ),
    timezone_name: Optional[str] = typer.Option(
        None,
        "--timezone",
        help="IANA timezone for date bounds, e.g. Australia/Sydney (default: local timezone).",
    ),
    transport: str = typer.Option(
        "http",
        "--transport",
        help="Fetch transport: http (default) or browser fallback.",
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Replace the output file even if that loses transactions it already holds.",
    ),
) -> None:
    """Fetch transaction history from PSN and save a raw JSON snapshot."""
    from psn_transactions.fetch import fetch_all
    try:
        fetch_all(
            output_path=output,
            limit=limit,
            start_date=start_date,
            end_date=end_date,
            timezone_name=timezone_name,
            transport=transport,
            overwrite=overwrite,
        )
    except (FileNotFoundError, PSNTransactionsError) as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(code=1)


def _export_csv(
    input_path: str,
    output_path: str,
    *,
    include_payment_details: bool,
) -> None:
    from psn_transactions.export import export_csv

    try:
        export_csv(
            json_path=input_path,
            csv_path=output_path,
            include_payment_details=include_payment_details,
        )
    except PSNTransactionsError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(code=1)


def _enrich_csv(
    input_path: str,
    output_path: str,
    *,
    paid_only: bool,
    include_base_games: bool,
    refresh: bool,
    cache_only: bool,
    summary: bool,
    include_payment_details: bool,
) -> None:
    from psn_transactions.export import enrich_csv

    try:
        enrich_csv(
            json_path=input_path,
            csv_path=output_path,
            paid_only=paid_only,
            include_base_games=include_base_games,
            refresh=refresh,
            cache_only=cache_only,
            summary=summary,
            include_payment_details=include_payment_details,
        )
    except PSNTransactionsError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(code=1)


@app.command()
def export(
    input: str = typer.Option(
        "psn_transactions_raw.json",
        "--input",
        help="Path to raw JSON from fetch.",
    ),
    output: str = typer.Option(
        "psn_transactions.csv",
        "--output",
        "--csv",
        help="Path for the output CSV.",
    ),
    include_payment_details: bool = typer.Option(
        False,
        "--include-payment-details",
        help="Include payment method and card-last-four columns in the CSV.",
    ),
) -> None:
    """Export raw transaction JSON to CSV without Store lookups."""
    _export_csv(
        input,
        output,
        include_payment_details=include_payment_details,
    )


@app.command()
def enrich(
    input: str = typer.Option(
        "psn_transactions_raw.json",
        "--input",
        help="Path to raw JSON from fetch.",
    ),
    output: str = typer.Option(
        "psn_transactions_enriched.csv",
        "--output",
        "--csv",
        help="Path for the enriched output CSV.",
    ),
    paid_only: bool = typer.Option(
        False,
        "--paid-only",
        help="Include only items with a positive total or a recorded outside payment.",
    ),
    include_base_games: bool = typer.Option(
        False,
        "--include-base-games",
        help=(
            "With --paid-only, also include zero-cost purchases of base games "
            "that paid add-ons belong to."
        ),
    ),
    refresh: bool = typer.Option(
        False,
        "--refresh",
        help="Repeat Store lookups instead of reusing cached results.",
    ),
    cache_only: bool = typer.Option(
        False,
        "--cache-only",
        help="Use cached Store metadata without making network requests.",
    ),
    summary: bool = typer.Option(
        False,
        "--summary",
        help="Print detailed privacy-safe processing and classification counts.",
    ),
    include_payment_details: bool = typer.Option(
        False,
        "--include-payment-details",
        help="Include payment method and card-last-four columns in the CSV.",
    ),
) -> None:
    """Export to CSV with current PS Store metadata and classification."""
    if refresh and cache_only:
        typer.secho(
            "--refresh and --cache-only cannot be used together.",
            err=True,
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=1)
    if include_base_games and not paid_only:
        typer.secho(
            "--include-base-games requires --paid-only; without it every "
            "purchase is already included.",
            err=True,
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=1)
    _enrich_csv(
        input,
        output,
        paid_only=paid_only,
        include_base_games=include_base_games,
        refresh=refresh,
        cache_only=cache_only,
        summary=summary,
        include_payment_details=include_payment_details,
    )


@app.command()
def curate(
    input: str = typer.Option(
        "psn_transactions_enriched.csv",
        "--input",
        help="Enriched CSV from the enrich command.",
    ),
) -> None:
    """Add products needing a manual decision to the private overrides file."""
    from pathlib import Path

    from psn_transactions import overrides

    try:
        added, already_listed = overrides.seed_overrides(Path(input))
    except PSNTransactionsError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(code=1)
    typer.echo(
        f"Added {added} products needing a decision to {overrides.OVERRIDES_FILE}; "
        f"{already_listed} were already listed and refreshed."
    )
    typer.echo(
        "Fill in category, base_game_key (a product_key from candidates or the "
        "enriched CSV, or none), base_game_title or game, then run enrich again."
    )


@app.command()
def vouchers(
    input: str = typer.Option(
        "psn_transactions_raw.json",
        "--input",
        help="Path to raw JSON from fetch.",
    ),
) -> None:
    """List redeemed vouchers in a private file for recording what they cost."""
    from psn_transactions import payments
    from psn_transactions.export import load_transactions

    try:
        added, unpriced = payments.seed_payments(
            load_transactions(input), cfg.get_locale()
        )
    except PSNTransactionsError as exc:
        typer.secho(str(exc), err=True, fg=typer.colors.RED)
        raise typer.Exit(code=1)
    typer.echo(
        f"Added {added} vouchers to {payments.PAYMENTS_FILE}; "
        f"{unpriced} have no amount."
    )
    typer.echo(
        "Fill in amount with what you paid, or 0 if it cost nothing, then run "
        "enrich again."
    )


if __name__ == "__main__":
    app()
