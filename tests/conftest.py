import pytest

from psn_transactions import overrides, payments


@pytest.fixture(autouse=True)
def isolated_overrides_file(tmp_path, monkeypatch):
    """Keep tests away from the user's private relationship overrides."""
    path = tmp_path / "private" / "relationship_overrides.csv"
    monkeypatch.setattr(overrides, "OVERRIDES_FILE", path)
    return path


@pytest.fixture(autouse=True)
def isolated_payments_file(tmp_path, monkeypatch):
    """Keep tests away from the user's private external payments."""
    path = tmp_path / "private" / "external_payments.csv"
    monkeypatch.setattr(payments, "PAYMENTS_FILE", path)
    return path
