import runpy
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
try:
    BACKEND = runpy.run_path(str(ROOT / "account-keyring.py"))
except ImportError:
    BACKEND = None


@unittest.skipUnless(BACKEND, "requires python-gobject")
class AccountTests(unittest.TestCase):
    def keyring(self, *, active=True, email=None):
        class MemoryKeyring(BACKEND["Keyring"]):
            def __init__(self):
                self.entries = {}

            def search(self, attributes):
                return [item for item, (attrs, _) in self.entries.items()
                        if all(attrs.get(key) == value for key, value in attributes.items())]

            def attributes(self, item):
                return self.entries[item][0].copy()

            def update(self, item, attributes):
                self.entries[item] = attributes.copy(), self.entries[item][1]

            def delete(self, item):
                del self.entries[item]

            def store(self, label, attributes, credential):
                identity = {key: attributes[key] for key in ("service", "username")}
                item = next(iter(self.search(identity)), None) or f"item{len(self.entries)}"
                self.entries[item] = attributes.copy(), credential

            def lookup(self, attributes):
                return self.entries[self.search(attributes)[0]][1]

        keyring = MemoryKeyring()
        keyring.save("new@example.com", b"new-credential", "a" * 32)
        if active:
            attrs = BACKEND["ACTIVE"].copy()
            if email:
                attrs[BACKEND["EMAIL_FIELD"]] = email
            keyring.store("Antigravity", attrs, b"old-credential")
        return keyring

    def test_signed_out_switch_and_rollback_without_previous_account(self):
        keyring = self.keyring(active=False)
        previous = keyring.switch("a" * 32, None, False)
        self.assertIsNone(previous)
        self.assertEqual(keyring.lookup(BACKEND["ACTIVE"]), b"new-credential")
        keyring.restore(previous)
        self.assertIsNone(keyring.active())

    def test_unsaved_current_account_is_saved_automatically(self):
        keyring = self.keyring()
        previous = keyring.switch("a" * 32, "old@example.com", True)
        self.assertEqual({a["email"] for a in keyring.saved()}, {"old@example.com", "new@example.com"})
        keyring.commit(previous)
        keyring.restore(previous)
        self.assertEqual(keyring.lookup(BACKEND["ACTIVE"]), b"old-credential")

    def test_unidentified_session_snapshot_can_be_restored_and_is_then_deleted(self):
        keyring = self.keyring()
        previous = keyring.switch("a" * 32, None, False)
        self.assertEqual(len(keyring.saved()), 1)
        keyring.restore(previous)
        self.assertEqual(keyring.lookup(BACKEND["ACTIVE"]), b"old-credential")
        self.assertEqual(len(keyring.entries), 2)

    def test_success_discards_only_the_unidentified_session_snapshot(self):
        keyring = self.keyring()
        previous = keyring.switch("a" * 32, None, False)
        keyring.commit(previous)
        self.assertEqual(keyring.lookup(BACKEND["ACTIVE"]), b"new-credential")
        self.assertEqual(len(keyring.entries), 2)
        self.assertEqual(len(keyring.saved()), 1)

    def test_stale_signed_in_state_without_an_active_keyring_entry_does_not_block(self):
        keyring = self.keyring(active=False)
        self.assertIsNone(keyring.switch("a" * 32, "old@example.com", True))
        self.assertEqual(keyring.lookup(BACKEND["ACTIVE"]), b"new-credential")

    def test_signed_out_retry_does_not_overwrite_the_selected_saved_token(self):
        keyring = self.keyring(email="new@example.com")
        previous = keyring.switch("a" * 32, None, False)
        self.assertNotEqual(previous, "a" * 32)
        attributes = {"service": BACKEND["SAVED"], "username": "a" * 32}
        self.assertEqual(keyring.lookup(attributes), b"new-credential")
        keyring.restore(previous)
        self.assertEqual(keyring.lookup(BACKEND["ACTIVE"]), b"old-credential")
        self.assertEqual(keyring.lookup(attributes), b"new-credential")


if __name__ == "__main__":
    unittest.main()
