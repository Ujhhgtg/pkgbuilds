import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from gi.repository import Gio, GLib

SECRET_SERVICE = "org.freedesktop.secrets"
SERVICE_PATH = "/org/freedesktop/secrets"
SERVICE_INTERFACE = "org.freedesktop.Secret.Service"
ITEM_INTERFACE = "org.freedesktop.Secret.Item"
PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
ACTIVE = {"service": "gemini", "username": "antigravity"}
SAVED = "antigravity-extras-accounts"
EMAIL_FIELD = "antigravity-extras-email"
SERVER = "/opt/Antigravity/resources/bin/language_server"
TOKEN_FILE = ".gemini/jetski-standalone-oauth-token"


class AccountError(ValueError):
    pass


class Keyring:
    def __init__(self, bus):
        self.bus = bus

    def call(self, path, interface, method, signature=None, arguments=()):
        parameters = GLib.Variant(signature, arguments) if signature else None
        return self.bus.call_sync(SECRET_SERVICE, path, interface, method, parameters,
                                  None, Gio.DBusCallFlags.NONE, 4000, None).unpack()

    def search(self, attributes):
        unlocked, locked = self.call(SERVICE_PATH, SERVICE_INTERFACE, "SearchItems", "(a{ss})", (attributes,))
        if locked:
            raise AccountError("Unlock your system keyring, then try again.")
        return unlocked

    def active(self):
        items = self.search(ACTIVE)
        if len(items) > 1:
            raise AccountError("More than one Antigravity credential matches the active account.")
        return items[0] if items else None

    def attributes(self, item):
        return self.call(item, PROPERTIES_INTERFACE, "Get", "(ss)", (ITEM_INTERFACE, "Attributes"))[0]

    def update(self, item, attributes):
        self.call(item, PROPERTIES_INTERFACE, "Set", "(ssv)",
                  (ITEM_INTERFACE, "Attributes", GLib.Variant("a{ss}", attributes)))

    def saved(self):
        accounts = []
        for item in self.search({"service": SAVED}):
            attributes = self.attributes(item)
            label = attributes.get(EMAIL_FIELD, "")
            identifier = attributes.get("username", "")
            if re.fullmatch(r"[a-f0-9]{32}", identifier) and valid_email(label):
                accounts.append({"id": identifier, "email": label})
        return sorted(accounts, key=lambda account: account["email"].casefold())

    def item(self, identifier, *, require_email=True):
        if not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{32}", identifier):
            raise AccountError("Invalid saved account.")
        items = self.search({"service": SAVED, "username": identifier})
        if len(items) != 1 or (require_email and not valid_email(self.attributes(items[0]).get(EMAIL_FIELD))):
            raise AccountError("The saved account is unavailable.")
        return items[0]

    def delete(self, item):
        prompt, = self.call(item, ITEM_INTERFACE, "Delete")
        if prompt != "/":
            raise AccountError("The system keyring requires confirmation to remove this account.")

    def switch(self, identifier, email, signed_in):
        target = self.item(identifier)
        target_email = self.attributes(target)[EMAIL_FIELD]
        credential = self.lookup({"service": SAVED, "username": identifier})
        active = self.active()
        previous = None
        if active:
            attributes = self.attributes(active)
            enrolled_email = attributes.get(EMAIL_FIELD, "")
            if signed_in and valid_email(enrolled_email) and valid_email(email) and enrolled_email.casefold() != email.casefold():
                raise AccountError("The signed-in account changed. Reopen Switch Accounts and try again.")
            email = email if valid_email(email) else enrolled_email
            if signed_in and valid_email(email) and target_email.casefold() == email.casefold():
                raise AccountError("This account is already signed in.")
            existing = next((account for account in self.saved()
                             if valid_email(email) and account["email"].casefold() == email.casefold()), None)
            if existing and existing["id"] == identifier:
                # A signed-out retry may select the same email with a newer saved token.
                # Preserve the old token for rollback without replacing that saved token.
                existing, email = None, None
            previous = existing["id"] if existing else uuid4().hex
            self.save(existing["email"] if existing else email, self.lookup(ACTIVE), previous)
            if attributes != ACTIVE:
                self.update(active, ACTIVE)
        self.store("Antigravity", ACTIVE, credential)
        return previous

    def restore(self, previous):
        if previous is not None:
            self.item(previous, require_email=False)
            credential = self.lookup({"service": SAVED, "username": previous})
            self.store("Antigravity", ACTIVE, credential)
            self.commit(previous)
        elif active := self.active():
            self.delete(active)

    def commit(self, previous):
        if previous is not None:
            item = self.item(previous, require_email=False)
            # Unidentified sessions are temporary rollback snapshots, not saved accounts.
            if not valid_email(self.attributes(item).get(EMAIL_FIELD)):
                self.delete(item)

    def lookup(self, attributes):
        try:
            result = subprocess.run(["/usr/bin/secret-tool", "lookup", *attribute_args(attributes)],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4, check=True)
            credential = result.stdout.removesuffix(b"\n")
            if 0 < len(credential) < 65536:
                return credential
        except (OSError, subprocess.SubprocessError):
            pass
        raise AccountError("Could not read the Antigravity credential from your system keyring.")

    def save(self, email, credential, identifier=None):
        self.store("Antigravity saved account",
                   {"service": SAVED, "username": identifier or uuid4().hex,
                    EMAIL_FIELD: email if valid_email(email) else ""}, credential)

    def store(self, label, attributes, credential):
        try:
            subprocess.run(
                ["/usr/bin/secret-tool", "store", f"--label={label}", *attribute_args(attributes)],
                input=credential, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4, check=True,
            )
        except (OSError, subprocess.SubprocessError):
            raise AccountError("Could not save the account in your system keyring.") from None


def attribute_args(attributes):
    return [value for pair in attributes.items() for value in pair]


def acquire_account():
    with tempfile.TemporaryDirectory(prefix="antigravity-extras-login-") as directory:
        home = Path(directory)
        nonce = uuid4().hex
        environment = {name: value for name, value in os.environ.items()
                       if not name.startswith(("GOOGLE_", "GEMINI_", "AGY_", "CODEIUM_", "JETSKI_", "ANTIGRAVITY_"))}
        environment.update(HOME=directory, XDG_CONFIG_HOME=str(home / "config"),
                           XDG_DATA_HOME=str(home / "data"), XDG_CACHE_HOME=str(home / "cache"),
                           XDG_STATE_HOME=str(home / "state"), DBUS_SESSION_BUS_ADDRESS="disabled:",
                           ANTIGRAVITY_VSCODE_HOST="1")
        args = [SERVER, "--standalone", "--subclient_type", "hub", "--override_ide_name", "antigravity",
                "--override_user_agent_name", "antigravity", "--https_server_port", "0", "--csrf_token", nonce,
                "--app_data_dir", "antigravity-extras-login", "--api_server_url", "https://generativelanguage.googleapis.com",
                "--cloud_code_endpoint", "https://daily-cloudcode-pa.googleapis.com"]
        with (home / "startup.log").open("w+b") as log, ThreadPoolExecutor(max_workers=1) as executor:
            with subprocess.Popen(args, env=environment, stdin=subprocess.PIPE, stdout=log, stderr=log) as server:
                try:
                    port = None
                    for _ in range(50):
                        log.seek(0)
                        listener = re.search(rb"listening on random port at (\d+) for HTTP\b", log.read(131072))
                        if listener:
                            port = int(listener[1])
                            break
                        if server.poll() is not None:
                            break
                        time.sleep(0.1)
                    if not port:
                        raise AccountError("Could not start the separate Google sign-in session.")
                    opener = build_opener(ProxyHandler({}))

                    def request(method, timeout=5):
                        url = f"http://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/{method}"
                        req = Request(url, data=b"{}", headers={"Content-Type": "application/json",
                                      "Connect-Protocol-Version": "1", "x-codeium-csrf-token": nonce})
                        with opener.open(req, timeout=timeout) as response:
                            return json.load(response)

                    login = executor.submit(request, "Login", 180)
                    for _ in range(50):
                        if login.done():
                            break
                        url = request("GetLoginSession").get("authUrl")
                        if url:
                            parsed = urlsplit(url)
                            if parsed.netloc != "accounts.google.com" or parsed.scheme != "https" or not parsed.path.startswith("/o/oauth2/"):
                                raise AccountError("Antigravity returned an unexpected Google sign-in URL.")
                            print(json.dumps({"open": url}), flush=True)
                            break
                        time.sleep(0.1)
                    else:
                        raise AccountError("Google sign-in did not start. Try again.")

                    if not login.result().get("authResult", {}).get("hasValidAuth"):
                        raise AccountError("Google sign-in did not finish. No account was added.")
                    email = request("GetUserStatus", 15).get("userStatus", {}).get("email")
                    token = home / TOKEN_FILE
                    if not valid_email(email) or not token.is_file() or not 0 < token.stat().st_size < 65536:
                        raise AccountError("Could not identify or save the signed-in Google account.")
                    credential = token.read_bytes()
                    if not isinstance(json.loads(credential), dict):
                        raise AccountError("Antigravity returned an unsupported credential format.")
                    return email, credential
                finally:
                    if server.poll() is None:
                        server.terminate()
                        try:
                            server.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            server.kill()


def add(keyring):
    if not Path("/usr/bin/secret-tool").is_file():
        raise AccountError("Install libsecret to add another Google account.")
    saved = keyring.saved()
    email, credential = acquire_account()
    if any(email.casefold() == account["email"].casefold() for account in saved):
        raise AccountError("This Google account is already listed.")
    keyring.save(email, credential)


def valid_email(email):
    return isinstance(email, str) and re.fullmatch(r"[^\s@\x00-\x1f]+@[^\s@\x00-\x1f]+", email) and len(email) <= 254


def handle(keyring, request):
    action = request.get("action")
    if action == "list":
        return keyring.saved()
    if action == "add":
        return add(keyring)
    if action == "remove":
        keyring.delete(keyring.item(request.get("id")))
        return None
    if action not in {"switch", "restore", "commit"}:
        raise AccountError("Unknown account action.")
    if not Path("/usr/bin/secret-tool").is_file():
        raise AccountError("Install libsecret to switch accounts.")
    if (Path.home() / TOKEN_FILE).exists():
        raise AccountError("Switch Accounts requires native Google sign-in stored in the system keyring.")
    if action in {"restore", "commit"}:
        if "id" not in request:
            raise AccountError("Invalid previous account.")
        return getattr(keyring, action)(request.get("id"))
    return keyring.switch(request.get("id"), request.get("email"), request.get("signedIn") is True)


def terminate(_signal, _frame):
    raise SystemExit(1)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    try:
        request = json.load(sys.stdin)
        result = handle(Keyring(Gio.bus_get_sync(Gio.BusType.SESSION)), request)
        print(json.dumps({"result": result}))
    except AccountError as error:
        print(json.dumps({"error": str(error)}))
    except (OSError, subprocess.SubprocessError):
        print(json.dumps({"error": "Google sign-in did not finish. No account was added."}))
    except (GLib.Error, ValueError, TypeError, AttributeError):
        print(json.dumps({"error": "Could not access the system keyring."}))
