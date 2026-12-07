"""
secrets_store.py

Secure secret resolution backed by the OS credential store (macOS Keychain,
Windows Credential Locker, or Linux SecretService via `keyring`), with
environment-variable precedence for headless servers, containers, and CI.

Secrets managed here:
  - TELEGRAM_BOT_TOKEN
  - GEMINI_API_KEY
  - GARMIN_EMAIL      (optional once Garmin session tokens are cached)
  - GARMIN_PASSWORD   (optional -- never needed on disk after first login)

CLI usage:
    python secrets_store.py setup           # guided interactive setup
    python secrets_store.py status          # check where each secret comes from
    python secrets_store.py garmin-login    # log into Garmin without saving password
    python secrets_store.py set <KEY>       # store/rotate a single secret in Keychain
    python secrets_store.py delete <KEY>    # remove a single secret from Keychain
    python secrets_store.py clear           # remove all stored secrets from Keychain
"""

import argparse
import getpass
import logging
import os
import sys
from pathlib import Path

import keyring
from dotenv import load_dotenv
from keyring.errors import KeyringError, PasswordDeleteError

logger = logging.getLogger(__name__)

DEFAULT_SERVICE_NAME = "ButWhyGarmin"

SECRET_KEYS: tuple[str, ...] = (
    "TELEGRAM_BOT_TOKEN",
    "GEMINI_API_KEY",
    "GARMIN_EMAIL",
    "GARMIN_PASSWORD",
)

# Keys whose input should be visible (not masked) when prompted interactively.
_VISIBLE_KEYS = {"GARMIN_EMAIL"}


def _service_name() -> str:
    return os.getenv("KEYRING_SERVICE") or DEFAULT_SERVICE_NAME


def get_secret(name: str) -> str | None:
    """
    Resolve a secret by name.

    Lookup order:
      1. Non-empty environment variable (keeps systemd/Docker/CI/op-run working).
      2. OS Keychain via `keyring` (macOS Keychain / SecretService / Windows Locker).

    Returns None if unset everywhere or if the keyring backend is unavailable.
    """
    env_val = os.getenv(name)
    if env_val:
        return env_val

    try:
        stored = keyring.get_password(_service_name(), name)
    except KeyringError as exc:
        logger.debug("Keyring unavailable while reading %s: %s", name, exc)
        return None
    return stored or None


def secret_source(name: str) -> str:
    """Return where a secret is currently sourced from without exposing its value."""
    if os.getenv(name):
        return "env"
    try:
        if keyring.get_password(_service_name(), name):
            return "keychain"
    except KeyringError:
        return "not set (keyring unavailable)"
    return "not set"


def set_secret(name: str, value: str) -> None:
    """Store a secret in the OS Keychain."""
    if not value:
        raise ValueError(f"Refusing to store empty secret for {name}.")
    keyring.set_password(_service_name(), name, value)


def delete_secret(name: str) -> bool:
    """Delete a secret from the OS Keychain. Returns True if a value was removed."""
    try:
        keyring.delete_password(_service_name(), name)
        return True
    except PasswordDeleteError:
        return False


def _token_store_path() -> Path:
    return Path(os.path.expanduser(os.getenv("GARMIN_TOKEN_STORE", "~/.garminconnect")))


def has_garmin_tokens(token_store: Path | None = None) -> bool:
    """True if a Garmin token file or non-empty token directory exists."""
    path = token_store or _token_store_path()
    if path.is_file():
        return path.stat().st_size > 0
    if path.is_dir():
        return any(p.is_file() and p.stat().st_size > 0 for p in path.iterdir())
    return False


def interactive_garmin_login(save_to_keychain: bool = False) -> None:
    """
    Prompt interactively for Garmin Connect credentials (with hidden password
    input) and authenticate so garminconnect caches OAuth session tokens in
    GARMIN_TOKEN_STORE (written with owner-only 0600 permissions).

    By default, the Garmin password is NOT stored anywhere -- not in .env and
    not in Keychain.
    """
    from garminconnect import Garmin

    token_store = str(_token_store_path())
    email = input("Garmin Connect email: ").strip()
    if not email:
        raise SystemExit("Aborted: email cannot be empty.")

    password = getpass.getpass("Garmin Connect password (hidden): ")
    if not password:
        raise SystemExit("Aborted: password cannot be empty.")

    def _prompt_mfa() -> str:
        return input("Garmin Connect MFA code: ").strip()

    client = Garmin(email=email, password=password, prompt_mfa=_prompt_mfa)
    client.login(token_store)

    print(f"Garmin Connect login succeeded. Session tokens cached at {token_store}.")
    if save_to_keychain:
        set_secret("GARMIN_EMAIL", email)
        set_secret("GARMIN_PASSWORD", password)
        print("GARMIN_EMAIL and GARMIN_PASSWORD also saved to OS Keychain.")
    else:
        print("Your Garmin password was NOT saved to disk or Keychain.")


def _prompt_secret(key: str) -> str:
    if key in _VISIBLE_KEYS:
        return input(f"Enter {key}: ").strip()
    return getpass.getpass(f"Enter {key} (hidden): ").strip()


def _backend_name() -> str:
    kr = keyring.get_keyring()
    return getattr(kr, "name", f"{type(kr).__module__}.{type(kr).__name__}")


def _cmd_status() -> int:
    print(f"Keyring service : {_service_name()}")
    print(f"Keyring backend : {_backend_name()}")
    print()
    for key in SECRET_KEYS:
        print(f"  {key:<22} {secret_source(key)}")

    token_path = _token_store_path()
    token_state = f"present ({token_path})" if has_garmin_tokens(token_path) else f"not found ({token_path})"
    print(f"  {'GARMIN_TOKENS':<22} {token_state}")
    return 0


def _cmd_setup() -> int:
    print(f"ButWhyGarmin secure setup (storing secrets in {_backend_name()})")
    print("Press Enter to keep an existing value unchanged.\n")

    for key in ("TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY"):
        current = secret_source(key)
        prompt = f"{key} [currently: {current}] (hidden): "
        value = getpass.getpass(prompt).strip()
        if value:
            set_secret(key, value)
            print(f"  Saved {key} to OS Keychain.")
        elif current == "not set":
            print(f"  Skipped {key} (still not set).")
        else:
            print(f"  Kept existing {key} ({current}).")

    print()
    if has_garmin_tokens():
        answer = input("Garmin session tokens already exist. Re-authenticate anyway? [y/N]: ").strip().lower()
        do_garmin = answer in ("y", "yes")
    else:
        answer = input(
            "Log into Garmin Connect now to cache session tokens (password is NOT saved)? [Y/n]: "
        ).strip().lower()
        do_garmin = answer in ("", "y", "yes")

    if do_garmin:
        interactive_garmin_login(save_to_keychain=False)

    print()
    return _cmd_status()


def _cmd_set(key: str) -> int:
    value = _prompt_secret(key)
    if not value:
        print(f"No value entered; {key} unchanged.")
        return 1
    set_secret(key, value)
    print(f"Saved {key} to OS Keychain ({_service_name()}).")
    return 0


def _cmd_delete(key: str) -> int:
    if delete_secret(key):
        print(f"Removed {key} from OS Keychain.")
    else:
        print(f"{key} was not stored in OS Keychain.")
    return 0


def _cmd_clear() -> int:
    removed = [key for key in SECRET_KEYS if delete_secret(key)]
    if removed:
        print(f"Removed from OS Keychain: {', '.join(removed)}")
    else:
        print("No ButWhyGarmin secrets were stored in OS Keychain.")
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Manage ButWhyGarmin secrets securely in the OS Keychain."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("setup", help="Guided interactive setup for Keychain secrets and Garmin login")
    sub.add_parser("status", help="Show which secrets are configured and their source")

    gl = sub.add_parser(
        "garmin-login",
        help="Authenticate with Garmin Connect and cache session tokens without saving password",
    )
    gl.add_argument(
        "--save-to-keychain",
        action="store_true",
        help="Also store GARMIN_EMAIL and GARMIN_PASSWORD in the OS Keychain",
    )

    p_set = sub.add_parser("set", help="Store or update a single secret in the OS Keychain")
    p_set.add_argument("key", choices=SECRET_KEYS)

    p_del = sub.add_parser("delete", help="Remove a single secret from the OS Keychain")
    p_del.add_argument("key", choices=SECRET_KEYS)

    sub.add_parser("clear", help="Remove all ButWhyGarmin secrets from the OS Keychain")

    args = parser.parse_args(argv)
    if args.command == "setup":
        return _cmd_setup()
    if args.command == "status":
        return _cmd_status()
    if args.command == "garmin-login":
        interactive_garmin_login(save_to_keychain=args.save_to_keychain)
        return 0
    if args.command == "set":
        return _cmd_set(args.key)
    if args.command == "delete":
        return _cmd_delete(args.key)
    if args.command == "clear":
        return _cmd_clear()
    return 1


if __name__ == "__main__":
    sys.exit(main())
