"""Security invariants: denied access, ciphertext, egress minimization and deletion."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import json

from cryptography.fernet import Fernet
from knight_intake.ai import AIClient
from knight_intake.extraction import Extraction
from knight_intake.models import SubmissionFacts, Document, PageText
from knight_intake.pipeline import analysis_payload
from knight_intake.review_service import ReviewService
from knight_intake.rules import evaluate
from knight_intake.security import Vault, Auth, Principal, password_hash, password_matches, cache_write, cache_read
from knight_intake.storage import Store
from test_pipeline import FakeOpenAI
from test_rules import clean_facts


class SecureStorageTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name)
        self.vault=Vault(Fernet.generate_key())
        self.store=Store(self.base/'data',vault=self.vault,audit_anchor=self.base/'anchor')
        self.addCleanup(self.store.db.close)

    def test_sensitive_sqlite_fields_and_original_are_ciphertext(self):
        sentinel='Private Customer A1234567'
        sid=self.store.create_submission('email',sender=sentinel,subject=sentinel,body=sentinel)
        digest,_=self.store.add_attachment(sid,sentinel.encode(),sentinel+'.pdf',sentinel)
        self.store.add_attachment(sid,sentinel.encode(),sentinel+'.pdf',sentinel)
        rid=self.store.create_run(sid,sentinel)
        self.store.stage(rid,'extract','done',sentinel)
        self.store.save(rid,'facts',{'name':sentinel})
        self.store.log(sid,'info',sentinel)
        self.store.add_correction(sid,'name',sentinel,'replacement',sentinel,sentinel,rid)
        self.assertNotIn(sentinel.encode(),(self.store.root/'knight.db').read_bytes())
        self.assertNotIn(sentinel.encode(),self.store.blob_path(digest).read_bytes())
        self.assertEqual(self.store.read_blob(digest),sentinel.encode())
        self.assertEqual(self.store.submission(sid)['body'],sentinel)
        self.assertEqual(self.store.attachments(sid)[0]['filename'],sentinel+'.pdf')
        self.assertEqual(self.store.load(rid,'facts')['name'],sentinel)
        self.assertEqual(self.store.corrections(sid)[0]['old_value'],sentinel)
        self.assertEqual(self.store.runs(sid)[0]['trigger'],sentinel)
        self.assertEqual(self.store.stages(rid)[0]['detail'],sentinel)
        self.assertEqual(self.store.events(sid)[0]['message'],sentinel)

    def test_wrong_key_and_ciphertext_tampering_fail_closed(self):
        digest=self.store.put_blob(b'private original')
        content=bytearray(self.store.blob_path(digest).read_bytes());content[-6]^=1
        self.store.blob_path(digest).write_bytes(content)
        with self.assertRaises(ValueError):self.store.read_blob(digest)
        with self.assertRaises(ValueError):
            Store(self.store.root,vault=Vault(Fernet.generate_key()),audit_anchor=self.base/'anchor')

    def test_materialized_sources_are_private_and_removed_on_error(self):
        sid=self.store.create_submission('test')
        digest,_=self.store.add_attachment(sid,b'private','scan.pdf','upload')
        with self.assertRaises(RuntimeError):
            with self.store.materialized_blobs(self.store.attachments(sid)) as files:
                path=files[digest]
                self.assertEqual(path.read_bytes(),b'private')
                self.assertEqual(path.stat().st_mode & 0o777,0o600)
                raise RuntimeError('parser failed')
        self.assertFalse(path.exists())

    def test_cache_is_encrypted_and_context_bound(self):
        path=self.base/'cache.json'
        cache_write(path,'{"private":"name"}',self.vault)
        self.assertNotIn(b'private',path.read_bytes())
        self.assertEqual(cache_read(path,self.vault),'{"private":"name"}')
        with self.assertRaises(ValueError):self.vault.decrypt(path.read_bytes(),'cache:other.json')

    def test_audit_detects_tampering_and_tail_deletion(self):
        self.store.audit('reviewer','sensitive_view_authorized',detail='needed for source verification')
        self.store.audit('reviewer','export_prepared')
        self.assertTrue(self.store.verify_audit())
        with self.store.db:self.store.db.execute('DELETE FROM security_audit WHERE seq=2')
        self.assertFalse(self.store.verify_audit())
        with self.assertRaises(ValueError):self.store.audit('reviewer','another_action')

    def test_viewer_cannot_mutate_reveal_export_or_delete(self):
        service=ReviewService(self.store,Principal('viewer','viewer'))
        for action in [lambda:service.ingest_sample(None),lambda:service.reveal('need data'),
                       lambda:service.analyze('missing',None),lambda:service.export('missing'),
                       lambda:service.correct('missing','field','value','reason',None,'run'),
                       lambda:service.retention_preview()]:
            with self.assertRaises(PermissionError):action()
        self.assertTrue(self.store.verify_audit())

    def test_retention_holds_revalidation_shared_blobs_and_cache_cleanup(self):
        admin=ReviewService(self.store,Principal('admin','admin'))
        old=self.store.create_submission('test');held=self.store.create_submission('test')
        fresh=self.store.create_submission('test')
        at=datetime(2026,11,1,tzinfo=timezone.utc)
        with self.store.db:
            self.store.db.execute('UPDATE submissions SET created_at=? WHERE id IN (?,?)',((at-timedelta(days=45)).isoformat(),old,held))
            self.store.db.execute('UPDATE submissions SET created_at=? WHERE id=?',(at.isoformat(),fresh))
        shared,_=self.store.add_attachment(old,b'shared','old.pdf','test')
        self.store.add_attachment(fresh,b'shared','new.pdf','test')
        private,_=self.store.add_attachment(old,b'unique','unique.pdf','test')
        admin.legal_hold(held,True)
        plan=admin.retention_preview(at=at)
        self.assertEqual(plan,[old])
        for name in ('ai_cache','ocr_cache'):cache_write(self.store.root/name/'cache.json','old private cache',self.vault)
        with self.assertRaises(ValueError):admin.purge_expired([held],confirmation='DELETE EXPIRED',reason='expired data',at=at)
        with self.assertRaises(ValueError):admin.purge_expired(plan,confirmation='wrong',reason='expired data',at=at)
        self.assertEqual(admin.purge_expired(plan,confirmation='DELETE EXPIRED',reason='expired data',at=at),1)
        self.assertIsNone(self.store.submission(old))
        self.assertIsNotNone(self.store.submission(held))
        self.assertTrue(self.store.blob_path(shared).exists())
        self.assertFalse(self.store.blob_path(private).exists())
        self.assertFalse((self.store.root/'ai_cache').exists())
        self.assertFalse((self.store.root/'ocr_cache').exists())


class AuthenticationAndEgressTests(TestCase):
    def test_passwords_are_salted_and_login_throttled_roles_server_resolved(self):
        first=password_hash('correct-password');second=password_hash('correct-password')
        self.assertNotEqual(first,second)
        self.assertTrue(password_matches('correct-password',first))
        self.assertFalse(password_matches('wrong',first))
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'users.json';path.write_text(json.dumps({'local':{'role':'reviewer','password_hash':first}}))
            auth=Auth(path)
            for i in range(5):self.assertIsNone(auth.authenticate('local','wrong',clock=i))
            self.assertIsNone(auth.authenticate('local','correct-password',clock=20))
            principal=auth.authenticate('local','correct-password',clock=400)
            self.assertEqual(principal.role,'reviewer')
            self.assertFalse(principal.can('export_sensitive'))

    def test_analysis_allowlist_excludes_source_pii_and_free_text(self):
        facts=clean_facts();facts.insured_name='SECRET COMPANY';facts.drivers[0].name='PRIVATE PERSON'
        facts.drivers[0].driver_id='D987654321';facts.fein='98-7654321';facts.mc_number='987654321'
        facts.lapse_explanation='Private address 123 Secret Street'
        facts.vehicles[0].vin='VINPRIVATE12345678'
        facts.documents[0].filename='PRIVATE PERSON licence.pdf'
        payload,cat=analysis_payload(facts,evaluate(facts),[],Extraction())
        text=json.dumps([payload,cat])
        for private in ('SECRET COMPANY','PRIVATE PERSON','D987654321','98-7654321','987654321','123 Secret Street','VINPRIVATE12345678','1990-01-01'):
            self.assertNotIn(private,text)
        self.assertEqual(payload['privacy_profile'],'pseudonymized-v1')
        self.assertEqual(payload['drivers'][0]['driver_ref'],'Driver 01')
        self.assertEqual(payload['guideline_context']['required_ifta_quarters'],4)

    def test_enforced_ai_rejects_raw_input_and_document_fallback(self):
        with TemporaryDirectory() as tmp:
            fake=FakeOpenAI();ai=AIClient(Path(tmp),client=fake,model='test',privacy_enforced=True)
            self.assertEqual(ai.analyze({'private':'information'}, {})['status'],'unavailable')
            doc=Document(document_id='test',filename='private.pdf',media_type='application/pdf',
                         pages=[PageText(location='page 1',text='private source',method='pdf_text',confidence='high')])
            self.assertEqual(ai.extract_document(doc)['status'],'unavailable')
            self.assertEqual(ai.transcribe(b'private scan','test',1)[1],'unavailable')
            self.assertEqual(fake.calls,[])

    def test_encrypted_ai_cache_roundtrip(self):
        with TemporaryDirectory() as tmp:
            vault=Vault(Fernet.generate_key());fake=FakeOpenAI()
            ai=AIClient(Path(tmp),client=fake,model='m',vault=vault)
            self.assertEqual(ai.analyze({}, {})['status'],'live')
            self.assertEqual(ai.analyze({}, {})['status'],'cached')
            self.assertEqual(len(fake.calls),1)
            for path in Path(tmp).glob('*.json'):
                self.assertNotIn(b'broker_followup_draft',path.read_bytes())
