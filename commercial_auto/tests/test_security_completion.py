"""Completion checks: protected egress on the full sample, local citation hydration, encrypted
storage at rest, cache recovery, endpoint pinning and local account management."""
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from unittest import TestCase, mock, skipUnless
import json
import os
import re

from cryptography.fernet import Fernet
from knight_intake import accounts
from knight_intake.ai import AIClient
from knight_intake.extraction import Extraction
from knight_intake.models import SubmissionFacts
from knight_intake.pipeline import SAMPLE_ARCHIVE, ingest_sample, process
from knight_intake.security import Vault, bootstrap, password_matches
from knight_intake.storage import Store
from test_pipeline import FakeOpenAI, analysis


def sensitive_strings(facts: SubmissionFacts, extraction: Extraction) -> set[str]:
    """Every identifying or free-text value the sample contains (length >= 5, not purely numeric)."""
    found = set()

    def add(value):
        if isinstance(value, (list, tuple)):
            for v in value: add(v)
        elif isinstance(value, dict):
            for v in value.values(): add(v)
        elif value is not None:
            text = str(value).strip()
            if len(text) >= 5 and re.search(r"[A-Za-z0-9]{4}", text) and not re.fullmatch(r"[\d.,\-]+", text):
                found.add(text)

    add([d.filename for d in facts.documents])
    for o in extraction.observations:
        add(o.evidence.excerpt)
        if "!" in o.evidence.location: add(o.evidence.location.split("!")[0])  # custom sheet names
        add(o.value if isinstance(o.value, str) else [v for v in o.value.values() if isinstance(v, str)] if isinstance(o.value, dict) else None)
        add([seg for seg in o.path.split(".") if re.search(r"\d", seg) and re.search(r"[A-Za-z]", seg)])  # IDs used as keys
    add([n.message for n in extraction.notes])
    for c in facts.conflicts:
        add(c.description); add([a.value for a in c.alternatives if isinstance(a.value, str)])
    for d in facts.drivers:
        add([d.name, d.driver_id])
        if d.dob: add([d.dob.isoformat(), d.dob.strftime("%m/%d/%Y"), f"{d.dob.month}/{d.dob.day}/{d.dob.year}"])
    add([[v.vin, v.make] for v in facts.vehicles])
    add([facts.insured_name, facts.fein, facts.mc_number])
    # Enum words, page labels and IFTA quarter labels are intentionally shared metadata, not source content.
    return {s for s in found if s not in {"cargo", "auto_liability", "physical_damage", "tractor"}
            and not re.fullmatch(r"page \d+|\d{4}Q[1-4]", s)}


@skipUnless(SAMPLE_ARCHIVE.exists(), "case-study pack not present in commercial_auto/sample/")
class FullSampleProtectedEgressTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        base = Path(cls.tmp.name)
        before = set(Path(gettempdir()).glob("knight-parse-*"))
        cls.vault = Vault(Fernet.generate_key())
        cls.store = Store(base / "data", vault=cls.vault, audit_anchor=base / "anchor")
        cls.fake = FakeOpenAI(parsed=analysis(ids=("E1", "E2", "E999")))
        cls.ai = AIClient(cls.store.root / "ai_cache", client=cls.fake, model="fake", provider="openai",
                          vault=cls.vault, privacy_enforced=True)
        cls.sid = ingest_sample(cls.store)
        cls.rid = process(cls.store, cls.sid, cls.ai)
        cls.leftover_parse_dirs = set(Path(gettempdir()).glob("knight-parse-*")) - before
        cls.facts = SubmissionFacts.model_validate(cls.store.load(cls.rid, "facts"))
        cls.extraction = Extraction.model_validate(cls.store.load(cls.rid, "extraction"))
        cls.secrets = sensitive_strings(cls.facts, cls.extraction)

    @classmethod
    def tearDownClass(cls):
        cls.store.db.close(); cls.tmp.cleanup()

    def test_secure_run_keeps_the_deterministic_outcome(self):
        run = self.store.latest_run(self.sid)
        self.assertEqual((run["status"], run["outcome"], run["route"]), ("complete", "refer", "Small Fleet"))
        self.assertEqual(sum(not c.resolved for c in self.facts.conflicts), 5)
        self.assertGreater(len(self.secrets), 200)  # the probe really collected the sample's sensitive content

    def test_provider_request_contains_no_source_identifiers_or_text(self):
        self.assertEqual(len(self.fake.calls), 1)
        sent = json.dumps(self.fake.calls[0]["input"])
        leaked = sorted(s for s in self.secrets if s in sent)
        self.assertEqual(leaked, [])
        self.assertEqual(re.findall(r"\b(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9-]{7,}\b", sent), [])  # no ID-like tokens
        self.assertIn("pseudonymized-v1", sent)

    def test_cited_evidence_is_hydrated_locally_not_sent(self):
        sent = self.store.load(self.rid, "ai_input")
        sources = self.store.load(self.rid, "ai_sources")
        self.assertEqual(set(sources), set(sent["catalogue"]))
        self.assertEqual(sent["catalogue"]["E1"]["excerpt"], "Source excerpt retained locally; not sent to AI")
        self.assertNotEqual(sources["E1"]["excerpt"], sent["catalogue"]["E1"]["excerpt"])
        self.assertIn(sources["E1"]["document"], {d.filename for d in self.facts.documents})
        result = self.store.load(self.rid, "ai_analysis")
        self.assertEqual(result["status"], "live")
        self.assertEqual(result["output"]["concerns"][0]["evidence_ids"], ["E1", "E2", "E999"])
        self.assertTrue(result["output"]["concerns"][0]["supported"])
        self.assertIn("E999", result["dropped_evidence_ids"])

    def test_sensitive_content_is_ciphertext_at_rest(self):
        markers = [d.name for d in self.facts.drivers] + [v.vin for v in self.facts.vehicles if v.vin] + [self.facts.insured_name]
        for path in self.store.root.rglob("*"):
            if path.is_file():
                raw = path.read_bytes()
                for marker in markers:
                    self.assertNotIn(marker.encode(), raw, f"{marker!r} in {path.relative_to(self.store.root)}")
        self.assertTrue(any((self.store.root / "ocr_cache").iterdir()))
        self.assertTrue(self.store.verify_audit())

    def test_parser_temporary_inputs_are_removed(self):
        self.assertEqual(self.leftover_parse_dirs, set())

    def test_unreadable_ocr_cache_is_regenerated_not_fatal(self):
        cache = next((self.store.root / "ocr_cache").glob("*.json"))
        cache.write_bytes(b"KNIGHT-ENC-1\ncorrupted")
        rid = process(self.store, self.sid, None, trigger="cache recovery check")
        run = self.store.latest_run(self.sid)
        self.assertEqual((run["id"], run["outcome"]), (rid, "refer"))
        self.assertEqual(json.loads(self.vault.read(cache, "cache:" + cache.name))["document_sha256"], cache.stem)


class EndpointAndAccountTests(TestCase):
    def test_private_sheet_names_cannot_leak_as_cell_or_page_metadata(self):
        from knight_intake.pipeline import analysis_payload
        from knight_intake.rules import evaluate
        from test_rules import clean_facts, SOURCE
        cases = {
            "D987654321!C34": "C34",
            "PRIVATE page 9876!XFD1048576": "XFD1048576",
            "D987654321!XFE1": "source location retained locally",
            "D987654321!A1048577": "source location retained locally",
            "PRIVATE PERSON page 42": "source location retained locally",
            "page 2, page 3": "page 2, page 3",
        }
        for location, expected in cases.items():
            with self.subTest(location=location):
                facts=clean_facts()
                facts.drivers[0].evidence=[SOURCE.model_copy(update={"location":location})]
                _,catalogue,sources=analysis_payload(facts,evaluate(facts),[],Extraction(),with_sources=True)
                self.assertEqual(catalogue["E1"]["location"],expected)
                self.assertEqual(sources["E1"]["location"],location)
                self.assertNotIn("D987654321",json.dumps(catalogue))
                self.assertNotIn("PRIVATE",json.dumps(catalogue))

    def test_protected_mode_only_uses_official_https_hosts(self):
        cases = [("fireworks", "https://api.fireworks.ai/inference/v1", True), ("fireworks", "http://api.fireworks.ai/inference/v1", False),
                 ("fireworks", "https://evil.example/inference/v1", False), ("fireworks", "https://api.fireworks.ai:8443/inference/v1", False),
                 ("openai", "https://api.openai.com/v1", True), ("openai", "https://api.fireworks.ai/inference/v1", False),
                 ("openai", "https://user:secret@api.openai.com/v1", False)]
        with TemporaryDirectory() as tmp:
            for provider, url, allowed in cases:
                prefix = "FIREWORKS" if provider == "fireworks" else "OPENAI"
                with self.subTest(url=url), mock.patch.dict(os.environ, {prefix + "_BASE_URL": url}):
                    fake = FakeOpenAI()
                    ai = AIClient(Path(tmp), client=fake, model="m", provider=provider, privacy_enforced=True)
                    self.assertEqual(ai.available, allowed)
                    if not allowed:
                        self.assertIn("AI unavailable", ai.describe())
                        self.assertEqual(ai.analyze({"privacy_profile": "pseudonymized-v1"}, {})["status"], "unavailable")
                        self.assertEqual(fake.calls, [])
            with mock.patch.dict(os.environ, {"OPENAI_BASE_URL": "http://localhost:9999/v1"}):
                self.assertTrue(AIClient(Path(tmp), client=FakeOpenAI(), model="m", provider="openai").available)  # tests/dev only

    def test_received_time_is_encrypted(self):
        with TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "d", vault=Vault(Fernet.generate_key()), audit_anchor=Path(tmp) / "a")
            sid = store.create_submission("email", received_at="2026-10-22T09:41:00 Private Header")
            self.assertNotIn(b"Private Header", (store.root / "knight.db").read_bytes())
            self.assertEqual(store.submission(sid)["received_at"], "2026-10-22T09:41:00 Private Header")
            store.db.close()

    def test_bootstrap_profile_and_account_management(self):
        with TemporaryDirectory() as tmp:
            private = Path(tmp) / "profile"
            bootstrap(Path(tmp), private)
            self.assertEqual(private.stat().st_mode & 0o777, 0o700)
            for name in ("data.key", "users.json", "LOCAL_LOGIN.txt"):
                self.assertEqual((private / name).stat().st_mode & 0o777, 0o600)
            self.assertFalse((Path(tmp) / ".secrets").exists())
            answers = iter(["correct horse battery", "correct horse battery"])
            with mock.patch.dict(os.environ, {"KNIGHT_PRIVATE_DIR": str(private)}):
                accounts.main(["set-password", "reviewer"], prompt=lambda _: next(answers))
                users = json.loads((private / "users.json").read_text())
                self.assertTrue(password_matches("correct horse battery", users["reviewer"]["password_hash"]))
                self.assertNotIn("correct horse battery", (private / "users.json").read_text())
                with self.assertRaises(SystemExit):
                    accounts.main(["set-password", "reviewer"], prompt=lambda _: "short")
                with self.assertRaises(SystemExit):
                    accounts.main(["set-role", "akshay", "viewer"])  # last administrator
                accounts.main(["remove-bootstrap-copy"])
                self.assertFalse((private / "LOCAL_LOGIN.txt").exists())
