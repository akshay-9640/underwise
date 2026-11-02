"""Time-based UI controls, driven through Streamlit's headless AppTest with backdated session state."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock
import json
import os
import time

from streamlit.testing.v1 import AppTest

from knight_intake.security import Vault
from knight_intake.storage import Store

APP = str(Path(__file__).resolve().parents[1] / "app.py")


class SessionAndGrantExpiryTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.env = mock.patch.dict(os.environ, {"KNIGHT_PRIVATE_DIR": str(base / "profile"),
                                              "KNIGHT_SECURE_DATA_DIR": str(base / "data"), "AI_PROVIDER": "offline"})
        cls.env.start()
        cls.private, cls.data = base / "profile", (base / "data").resolve()

    @classmethod
    def tearDownClass(cls):
        cls.env.stop(); cls.tmp.cleanup()

    def audit_actions(self):
        anchor = self.private / ("audit-" + sha256(str(self.data).encode()).hexdigest()[:16] + ".anchor")
        store = Store(self.data, vault=Vault((self.private / "data.key").read_bytes().strip()), audit_anchor=anchor)
        try:
            return [json.loads(store.vault.decrypt(r["body"].encode(), "audit:" + str(r["seq"])))["action"]
                    for r in store.db.execute("SELECT seq, body FROM security_audit ORDER BY seq")]
        finally:
            store.db.close()

    def run_app(self, **state):
        at = AppTest.from_file(APP, default_timeout=60)
        for key, value in state.items():
            at.session_state[key] = value
        return at.run()

    def test_unauthenticated_and_idle_sessions_see_only_sign_in(self):
        at = self.run_app()
        self.assertEqual([b.label for b in at.button], ["Sign in"])
        now = time.time()
        at = self.run_app(auth_user="reviewer", auth_started=now - 600, auth_last=now - 901)  # 15 minutes idle
        self.assertEqual([b.label for b in at.button], ["Sign in"])
        at = self.run_app(auth_user="reviewer", auth_started=now - 3601, auth_last=now - 5)  # one-hour absolute limit
        self.assertEqual([b.label for b in at.button], ["Sign in"])
        self.assertEqual(self.audit_actions().count("session_expired"), 2)
        at = self.run_app(auth_user="reviewer", auth_started=now - 60, auth_last=now - 5)  # active session
        self.assertIn("Sign out", [b.label for b in at.button])

    def test_expired_source_grant_returns_to_redacted_view_and_is_audited(self):
        now = time.time()
        at = self.run_app(auth_user="reviewer", auth_started=now - 60, auth_last=now - 5, reveal_until=now - 1)
        self.assertNotIn("reveal_until", at.session_state)
        self.assertIn("Unlock source review for five minutes", [b.label for b in at.button])
        self.assertIn("sensitive_view_expired", self.audit_actions())
        at = self.run_app(auth_user="viewer", auth_started=now - 60, auth_last=now - 5, reveal_until=now + 300)
        self.assertNotIn("Return to redacted view", [b.label for b in at.button])  # a viewer cannot hold a grant
