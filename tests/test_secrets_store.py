import pytest
from keyring.errors import KeyringError, PasswordDeleteError

from butwhygarmin import garmin_sync, secrets_store


class _FakeKeyring:
    def __init__(self, initial=None):
        self.store = dict(initial or {})

    def get_password(self, service, name):
        return self.store.get((service, name))

    def set_password(self, service, name, value):
        self.store[(service, name)] = value

    def delete_password(self, service, name):
        if (service, name) not in self.store:
            raise PasswordDeleteError("not found")
        del self.store[(service, name)]


def _patch_keyring(monkeypatch, initial=None):
    fake = _FakeKeyring(initial)
    monkeypatch.setattr(secrets_store.keyring, "get_password", fake.get_password)
    monkeypatch.setattr(secrets_store.keyring, "set_password", fake.set_password)
    monkeypatch.setattr(secrets_store.keyring, "delete_password", fake.delete_password)
    return fake


def test_env_takes_precedence_over_keychain(monkeypatch):
    _patch_keyring(monkeypatch, {("ButWhyGarmin", "GEMINI_API_KEY"): "from-keychain"})
    monkeypatch.setenv("GEMINI_API_KEY", "from-env")

    assert secrets_store.get_secret("GEMINI_API_KEY") == "from-env"
    assert secrets_store.secret_source("GEMINI_API_KEY") == "env"


def test_falls_back_to_keychain_when_env_unset_or_empty(monkeypatch):
    _patch_keyring(monkeypatch, {("ButWhyGarmin", "GEMINI_API_KEY"): "from-keychain"})
    monkeypatch.setenv("GEMINI_API_KEY", "")

    assert secrets_store.get_secret("GEMINI_API_KEY") == "from-keychain"
    assert secrets_store.secret_source("GEMINI_API_KEY") == "keychain"


def test_handles_unavailable_keyring_gracefully(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)

    def _boom(service, name):
        raise KeyringError("no backend")

    monkeypatch.setattr(secrets_store.keyring, "get_password", _boom)

    assert secrets_store.get_secret("TELEGRAM_BOT_TOKEN") is None
    assert "unavailable" in secrets_store.secret_source("TELEGRAM_BOT_TOKEN")


def test_set_and_delete_secret(monkeypatch):
    _patch_keyring(monkeypatch)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)

    secrets_store.set_secret("TELEGRAM_BOT_TOKEN", "tok-123")
    assert secrets_store.get_secret("TELEGRAM_BOT_TOKEN") == "tok-123"
    assert secrets_store.delete_secret("TELEGRAM_BOT_TOKEN") is True
    assert secrets_store.delete_secret("TELEGRAM_BOT_TOKEN") is False
    assert secrets_store.get_secret("TELEGRAM_BOT_TOKEN") is None


def test_set_secret_rejects_empty(monkeypatch):
    _patch_keyring(monkeypatch)
    with pytest.raises(ValueError):
        secrets_store.set_secret("GEMINI_API_KEY", "")


def test_garmin_get_client_resumes_without_password(monkeypatch, tmp_path):
    _patch_keyring(monkeypatch)
    monkeypatch.delenv("GARMIN_EMAIL", raising=False)
    monkeypatch.delenv("GARMIN_PASSWORD", raising=False)
    monkeypatch.setenv("GARMIN_TOKEN_STORE", str(tmp_path))

    seen = {}

    class _FakeGarmin:
        def __init__(self, email=None, password=None, prompt_mfa=None):
            seen["email"] = email
            seen["password"] = password

        def login(self, tokenstore):
            seen["tokenstore"] = tokenstore
            return (None, None)

    monkeypatch.setattr(garmin_sync, "Garmin", _FakeGarmin)

    client = garmin_sync.get_client()
    assert isinstance(client, _FakeGarmin)
    assert seen == {"email": None, "password": None, "tokenstore": str(tmp_path)}


def test_garmin_get_client_helpful_error_when_tokens_and_creds_missing(monkeypatch, tmp_path):
    _patch_keyring(monkeypatch)
    monkeypatch.delenv("GARMIN_EMAIL", raising=False)
    monkeypatch.delenv("GARMIN_PASSWORD", raising=False)
    monkeypatch.setenv("GARMIN_TOKEN_STORE", str(tmp_path))

    class _FailingGarmin:
        def __init__(self, email=None, password=None, prompt_mfa=None):
            pass

        def login(self, tokenstore):
            raise garmin_sync.GarminConnectAuthenticationError("Username and password are required")

    monkeypatch.setattr(garmin_sync, "Garmin", _FailingGarmin)

    with pytest.raises(garmin_sync.GarminSyncError, match="secrets_store.py garmin-login"):
        garmin_sync.get_client()
