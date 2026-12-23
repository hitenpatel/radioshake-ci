import base64
import hashlib
import io
import json
import tarfile
import unittest
import zipfile
import warnings
from pathlib import Path
import tempfile
import subprocess
from unittest.mock import patch
import contextlib

import ios_ci_diagnostic as d

RID = '12345678-1234-4234-8234-123456789abc'
SHA = 'a' * 40
CI = '602eda30c1330ee9c89ace87e4772c3d9b8fbf1c'
REQ = dict(ref='feature/test', sha=SHA, selector='RadioShakeTests/Example', request_id=RID, device='iPhone 17', workflow_sha=CI)


def run(**overrides):
    value = dict(id=123, run_attempt=1, display_title='ios-diagnostic '+RID,
                 event='workflow_dispatch', path=d.WORKFLOW, head_sha=CI,
                 status='completed', conclusion='success', html_url='https://github.com/hitenpatel/radioshake-ci/actions/runs/123')
    value.update(overrides)
    return value


def zipdata(names):
    b = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)
        with zipfile.ZipFile(b, 'w') as z:
            for name in names: z.writestr(name, b'ciphertext')
    return b.getvalue()


class DiagnosticTest(unittest.TestCase):
    def test_symlink_entrypoint_can_import_sibling_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            link=Path(tmp)/'ios-ci-diagnostic'; link.symlink_to(Path(d.__file__).resolve())
            result=subprocess.run([str(link),'--help'],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)

    def test_new_export_evidence_precedes_every_native_outcome(self):
        new_sha='b'*40
        req=dict(REQ,workflow_sha=new_sha)
        for outcome, result_present in (('passed',True),('failed',True),('incomplete',True),('incomplete',False)):
            for value in (None, True, '0', 7, 0):
                with self.subTest(outcome=outcome,present=result_present,value=value), tempfile.TemporaryDirectory() as tmp:
                    root=Path(tmp); (root/'test.log').write_bytes(b'generic')
                    if result_present:
                        (root/'tests.xcresult').mkdir(); (root/'attachments').mkdir()
                        (root/'attachments-export.log').write_bytes(b'private export')
                    files={str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()}
                    failed=outcome != 'passed'; rc=65 if failed else 0
                    manifest=dict(schema_version=1,inputs={k:req[k] for k in ('ref','sha','selector','request_id','device')},runtime=dict(source_sha=SHA,workflow_repository=d.REPO,workflow_path=d.WORKFLOW,workflow_commit=new_sha,run_id='123',run_attempt='1',job='diagnostic',configuration='Debug',optimization='native Debug -Onone',destination_udid='ABC',runtime='com.apple.CoreSimulator.SimRuntime.iOS-26-5',arch='arm64'),stages=dict(clone=0,toolchain=0,gradle=0,generate=0,simulator=0,test=rc,attachments=value),execution=dict(outcome=outcome,xcode_exit=rc,xcresult_present=result_present,passed=int(not failed),failed=int(outcome=='failed'),skipped=0),file_hashes=files)
                    (root/'manifest.json').write_text(json.dumps(manifest))
                    r=run(head_sha=new_sha,conclusion='failure' if failed else 'success')
                    valid=(type(value) is int and value==0) if result_present else value is None
                    if valid:
                        self.assertEqual(d.verify_manifest(root,req,r),int(failed))
                        with self.assertRaises(d.DiagnosticError): d.verify_manifest(root,dict(req,intel=True),r)
                    else:
                        with self.assertRaises(d.DiagnosticError): d.verify_manifest(root,req,r)
                    if valid:
                        missing=dict(manifest); missing['stages']=dict(manifest['stages']); del missing['stages']['attachments']
                        (root/'manifest.json').write_text(json.dumps(missing))
                        with self.assertRaises(d.DiagnosticError): d.verify_manifest(root,req,r)
                        (root/'manifest.json').write_text(json.dumps(manifest))
                    if result_present and valid:
                        for missing in ('attachments-export.log','attachments'):
                            item=root/missing; item.rename(root/(missing+'.hidden'))
                            with self.assertRaises(d.DiagnosticError): d.verify_manifest(root,req,r)
                            (root/(missing+'.hidden')).rename(item)
                        manifest['file_hashes'].pop('attachments-export.log'); (root/'manifest.json').write_text(json.dumps(manifest))
                        with self.assertRaises(d.DiagnosticError): d.verify_manifest(root,req,r)

    def test_legacy_stage_shape_only_for_deployed_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); (root/'tests.xcresult').mkdir(); (root/'test.log').write_bytes(b'generic')
            manifest=dict(schema_version=1,inputs={k:REQ[k] for k in ('ref','sha','selector','request_id','device')},runtime=dict(source_sha=SHA,workflow_repository=d.REPO,workflow_path=d.WORKFLOW,workflow_commit=CI,run_id='123',run_attempt='1',job='diagnostic',configuration='Debug',optimization='native Debug -Onone',destination_udid='ABC',runtime='com.apple.CoreSimulator.SimRuntime.iOS-26-5',arch='arm64'),stages=dict(clone=0,toolchain=0,gradle=0,generate=0,simulator=0,test=0),execution=dict(outcome='passed',xcode_exit=0,xcresult_present=True,passed=1,failed=0,skipped=0),file_hashes={'test.log':hashlib.sha256(b'generic').hexdigest()})
            (root/'manifest.json').write_text(json.dumps(manifest)); self.assertEqual(d.verify_manifest(root,REQ,run()),0)
            sha='b'*40; manifest['runtime']['workflow_commit']=sha; (root/'manifest.json').write_text(json.dumps(manifest))
            with self.assertRaises(d.DiagnosticError): d.verify_manifest(root,dict(REQ,workflow_sha=sha),run(head_sha=sha))

    def test_request_association_rejects_duplicates_wrong_fields_and_main_race(self):
        self.assertEqual(d.select_run([run(), run(id=124, display_title='other')], REQ)['id'], 123)
        for changes in ({'event':'push'}, {'path':'wrong'}, {'head_sha':'c'*40}, {'display_title':'ios-diagnostic different'}):
            with self.subTest(changes=changes), self.assertRaises(d.DiagnosticError):
                d.select_run([run(**changes)], REQ)
        with self.assertRaises(d.DiagnosticError): d.select_run([run(), run(id=124)], REQ)

    def test_artifact_requires_unique_unexpired_matching_identity(self):
        good = dict(id=5, name='ios-diagnostic-encrypted-'+RID, expired=False)
        self.assertEqual(d.select_artifact([good], RID)['id'], 5)
        for items in ([], [dict(good, expired=True)], [dict(good, name='other')], [good,good]):
            with self.assertRaises(d.DiagnosticError): d.select_artifact(items, RID)

    def test_zip_requires_exact_regular_members(self):
        self.assertEqual(set(d.unpack_zip(zipdata(['key.enc','bundle.tgz.enc']))), {'key.enc','bundle.tgz.enc'})
        for names in (['../key.enc','bundle.tgz.enc'], ['key.enc'], ['key.enc','bundle.tgz.enc','extra'], ['key.enc','key.enc','bundle.tgz.enc']):
            with self.assertRaises(d.DiagnosticError): d.unpack_zip(zipdata(names))

    def test_tar_rejects_traversal_absolute_and_links(self):
        for name, kind in [('../escape',tarfile.REGTYPE),('/escape',tarfile.REGTYPE),('link',tarfile.SYMTYPE),('attachments/../../escape',tarfile.REGTYPE),('attachments/link',tarfile.SYMTYPE),('attachments/hardlink',tarfile.LNKTYPE)]:
            b=io.BytesIO()
            with tarfile.open(fileobj=b,mode='w:gz') as t:
                item=tarfile.TarInfo(name); item.type=kind; item.linkname='../escape'; t.addfile(item)
            with tempfile.TemporaryDirectory() as tmp, self.assertRaises(d.DiagnosticError): d.extract_tar(b.getvalue(),Path(tmp))

    def test_manifest_rejects_source_and_hash_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp); (p/'test.log').write_bytes(b'generic')
            manifest=dict(schema_version=1, inputs={k:REQ[k] for k in ('ref','sha','selector','request_id','device')}, runtime=dict(source_sha=SHA, workflow_repository=d.REPO, workflow_path=d.WORKFLOW, workflow_commit=CI, run_id='123', run_attempt='1', job='diagnostic', configuration='Debug', optimization='native Debug -Onone', destination_udid='ABC', runtime='com.apple.CoreSimulator.SimRuntime.iOS-26-5', arch='arm64'), stages={k:0 for k in ('clone','toolchain','gradle','generate','simulator','test')}, execution=dict(outcome='passed', xcode_exit=0, xcresult_present=True, passed=1, failed=0, skipped=0), file_hashes={'test.log':hashlib.sha256(b'generic').hexdigest()})
            (p/'tests.xcresult').mkdir()
            (p/'manifest.json').write_text(json.dumps(manifest))
            self.assertEqual(d.verify_manifest(p,REQ,run()),0)
            for arch, opt_in in [('x86_64',False), ('arm64',True), ('x86_64','true'), ('arm64',None)]:
                manifest['runtime']['arch']=arch
                (p/'manifest.json').write_text(json.dumps(manifest))
                with self.subTest(arch=arch,opt_in=opt_in), self.assertRaises(d.DiagnosticError):
                    d.verify_manifest(p,dict(REQ,intel=opt_in),run())
            manifest['runtime']['arch']='x86_64'
            (p/'manifest.json').write_text(json.dumps(manifest))
            self.assertEqual(d.verify_manifest(p,dict(REQ,intel=True),run()),0)
            manifest['runtime']['arch']='arm64'
            manifest['runtime']['source_sha']='c'*40; (p/'manifest.json').write_text(json.dumps(manifest))
            with self.assertRaises(d.DiagnosticError): d.verify_manifest(p,REQ,run())
            manifest['runtime']['source_sha']=SHA; manifest['file_hashes']['test.log']='0'*64; (p/'manifest.json').write_text(json.dumps(manifest))
            with self.assertRaises(d.DiagnosticError): d.verify_manifest(p,REQ,run())

class FakeAPI:
    def __init__(self, selected=None, jobs=None, artifacts=None, archive=None):
        self.selected=selected or run(conclusion='failure')
        self.jobs=jobs if jobs is not None else [dict(name='diagnostic',status='completed',conclusion='failure')]
        self.artifacts=artifacts if artifacts is not None else [dict(id=5,name='ios-diagnostic-encrypted-'+RID,expired=False)]
        self.data=archive; self.deleted=[]
    def json(self,method,url,data=None):
        if method=='DELETE': self.deleted.append(url); return {}
        if '/jobs?' in url: return {'jobs':self.jobs}
        if '/artifacts?' in url: return {'artifacts':self.artifacts}
        return {'workflow_runs':[self.selected]}
    def archive(self, artifact_id): return self.data

class FetchTest(unittest.TestCase):
    def test_selected_fetch_accepts_bound_evidence_and_rejects_modified_evidence_without_delete(self):
        from test_ios_appearance_boundary import ObserverTests, UDID
        observer=ObserverTests(); self.addCleanup(observer.doCleanups)
        selector='RadioShakeUITests/ThemeUITests/test_system_coldUnforcedLaunch_onDarkDevice'
        workflow_sha='b'*40; req=dict(REQ,selector=selector,workflow_sha=workflow_sha)
        for native_code in (0,65):
            evidence,_,_,_,_,_=observer.exercise(duration=3,code=native_code)
            sidecar=evidence/'appearance-boundary/status.json'; status=json.loads(sidecar.read_text())
            status['inputs']={k:req[k] for k in ('ref','sha','selector','request_id','device')}
            help_path=evidence/'appearance-boundary/simctl-help.json'; help_record=json.loads(help_path.read_text())
            help_record['stdout']+=' private-canary'; help_path.write_text(json.dumps(help_record))
            status['files']['simctl-help.json']=hashlib.sha256(help_path.read_bytes()).hexdigest()
            sidecar.write_text(json.dumps(status))
            with tarfile.open(fileobj=io.BytesIO(self.fixture('passed' if native_code==0 else 'failed')),mode='r:gz') as original:
                manifest=json.load(original.extractfile('manifest.json'))
            manifest['inputs']['selector']=selector
            manifest['runtime'].update(destination_udid=UDID,workflow_commit=workflow_sha)
            manifest['stages']['attachments']=0
            files={'test.log':b'generic','attachments-export.log':b'export'}
            files.update({str(p.relative_to(evidence)):p.read_bytes() for p in (evidence/'appearance-boundary').iterdir()})
            files.update({str(p.relative_to(evidence)):p.read_bytes() for p in (evidence/'attachments').iterdir()})
            for corrupt in (None,'samples','context','flags','timing'):
                contents=dict(files)
                if corrupt=='samples': contents['appearance-boundary/host-samples.jsonl']+=b'private-canary'
                if corrupt=='timing':
                    sample_path='appearance-boundary/host-samples.jsonl'; status_path='appearance-boundary/status.json'
                    samples=[json.loads(line) for line in contents[sample_path].decode().splitlines()]
                    samples[0]['end']['wall']+=3; samples[0]['end']['monotonic']+=3; samples[0]['durationOverrun']=True
                    contents[sample_path]=''.join(json.dumps(sample)+'\n' for sample in samples).encode()
                    updated_status=json.loads(contents[status_path]); updated_status['files']['host-samples.jsonl']=hashlib.sha256(contents[sample_path]).hexdigest()
                    contents[status_path]=json.dumps(updated_status).encode()
                if corrupt in ('context','flags'):
                    record=json.loads(contents['attachments/4.txt'])
                    if corrupt=='flags': del record['effectiveExists']
                    else:
                        context=json.loads(base64.b64decode(record['boundary'].split('appearanceContext=')[1]))
                        context['defaults']['unrelated']='private-canary'
                        record['boundary']='appearanceContext='+base64.b64encode(json.dumps(context).encode()).decode()
                    contents['attachments/4.txt']=json.dumps(record).encode()
                manifest['file_hashes']={name:hashlib.sha256(data).hexdigest() for name,data in contents.items()}
                buf=io.BytesIO()
                with tarfile.open(fileobj=buf,mode='w:gz') as archive:
                    for directory in ('tests.xcresult','attachments','appearance-boundary'):
                        item=tarfile.TarInfo(directory); item.type=tarfile.DIRTYPE; archive.addfile(item)
                    for name,data in dict(contents,**{'manifest.json':json.dumps(manifest).encode()}).items():
                        item=tarfile.TarInfo(name); item.size=len(data); archive.addfile(item,io.BytesIO(data))
                conclusion='success' if native_code==0 else 'failure'
                api=FakeAPI(selected=run(head_sha=workflow_sha,conclusion=conclusion),jobs=[dict(name='diagnostic',status='completed',conclusion=conclusion)],archive=zipdata(['key.enc','bundle.tgz.enc']))
                with self.subTest(native_code=native_code,corrupt=corrupt), tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',return_value=buf.getvalue()), contextlib.redirect_stdout(io.StringIO()) as out:
                    if corrupt is not None:
                        with self.assertRaises(d.DiagnosticError): d.execute_fetch(req,api,Path(tmp),1)
                        self.assertEqual(api.deleted,[])
                    else:
                        self.assertEqual(d.execute_fetch(req,api,Path(tmp),1),int(native_code != 0))
                        self.assertEqual(api.deleted,[d.API+'/actions/artifacts/5'])
                    self.assertNotIn('private-canary',out.getvalue())

    def test_generic_fetch_matches_baseline_pass_and_failure(self):
        class RecordingAPI(FakeAPI):
            def __init__(self, **kwargs):
                super().__init__(**kwargs); self.calls=[]
            def json(self, method, url, data=None):
                self.calls.append((method,url,data)); return super().json(method,url,data)
            def archive(self, artifact_id):
                self.calls.append(('ARCHIVE',artifact_id,None)); return super().archive(artifact_id)
        for outcome, rc, digest in (
            ('passed',0,'642817df5ef14ac11f0dff673d00a77ac1ea8035364163a5a7301359a6a34fe5'),
            ('failed',1,'eea9be94df86098f9656e433f7e1c0beffcb6707fd564aa9d3f880bdca039575')):
            conclusion='success' if outcome=='passed' else 'failure'
            api=RecordingAPI(selected=run(conclusion=conclusion),jobs=[dict(name='diagnostic',status='completed',conclusion=conclusion)],archive=zipdata(['key.enc','bundle.tgz.enc']))
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',return_value=self.fixture(outcome)), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(d.execute_fetch(REQ,api,Path(tmp),1),rc)
                evidence=next(Path(tmp).glob('attempt-*/evidence'))
                self.assertEqual(hashlib.sha256((evidence/'manifest.json').read_bytes()).hexdigest(),digest)
                self.assertEqual(output.getvalue().replace(str(evidence),'<EVIDENCE>'),
                                 'DIAGNOSTIC_'+outcome.upper().replace('FAILED','FAIL').replace('PASSED','PASS')+'\nrun=https://github.com/hitenpatel/radioshake-ci/actions/runs/123\nevidence=<EVIDENCE>\n')
                self.assertEqual(api.calls,[
                    ('GET',d.API+'/actions/workflows/ios-diagnostic-tests.yml/runs?event=workflow_dispatch&per_page=100&page=1',None),
                    ('GET',d.API+'/actions/runs/123/attempts/1/jobs?per_page=100&page=1',None),
                    ('GET',d.API+'/actions/runs/123/artifacts?per_page=100&page=1',None),
                    ('ARCHIVE',5,None),('DELETE',d.API+'/actions/artifacts/5',None)])

    def test_selected_method_missing_sidecar_retains_remote_evidence(self):
        selector = 'RadioShakeUITests/ThemeUITests/test_system_coldUnforcedLaunch_onDarkDevice'
        workflow_sha = 'b' * 40
        req = dict(REQ, selector=selector, workflow_sha=workflow_sha)
        with tarfile.open(fileobj=io.BytesIO(self.fixture('passed')), mode='r:gz') as original:
            manifest = json.load(original.extractfile('manifest.json'))
        manifest['inputs']['selector'] = selector
        manifest['runtime'].update(destination_udid='12345678-1234-4234-8234-123456789ABC', workflow_commit=workflow_sha)
        manifest['stages']['attachments'] = 0
        manifest['file_hashes']['attachments-export.log'] = hashlib.sha256(b'export').hexdigest()
        bundle = io.BytesIO()
        with tarfile.open(fileobj=bundle, mode='w:gz') as archive:
            for name, data in [('manifest.json', json.dumps(manifest).encode()), ('test.log', b'generic'), ('attachments-export.log', b'export')]:
                item = tarfile.TarInfo(name); item.size = len(data); archive.addfile(item, io.BytesIO(data))
            for name in ('tests.xcresult', 'attachments'):
                item = tarfile.TarInfo(name); item.type = tarfile.DIRTYPE; archive.addfile(item)
        api = FakeAPI(selected=run(head_sha=workflow_sha), jobs=[dict(name='diagnostic', status='completed', conclusion='success')],
                      archive=zipdata(['key.enc', 'bundle.tgz.enc']))
        with tempfile.TemporaryDirectory() as tmp, patch.object(d, 'decrypt', return_value=bundle.getvalue()), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(d.DiagnosticError):
                d.execute_fetch(req, api, Path(tmp), 1)
            self.assertEqual(api.deleted, [])
            self.assertNotIn('DIAGNOSTIC_PASS', output.getvalue())

    def fixture(self, outcome='failed'):
        manifest=dict(schema_version=1,inputs={k:REQ[k] for k in ('ref','sha','selector','request_id','device')}, runtime=dict(source_sha=SHA,workflow_repository=d.REPO,workflow_path=d.WORKFLOW,workflow_commit=CI,run_id='123',run_attempt='1',job='diagnostic',configuration='Debug',optimization='native Debug -Onone',destination_udid='ABC',runtime='com.apple.CoreSimulator.SimRuntime.iOS-26-5',arch='arm64'),stages=dict(clone=0,toolchain=0,gradle=0,generate=0,simulator=0,test=65),execution=dict(outcome=outcome,xcode_exit=65,xcresult_present=True,passed=0,failed=1,skipped=0),file_hashes={'test.log':hashlib.sha256(b'generic').hexdigest()})
        if outcome == 'passed':
            manifest['stages']['test']=0
            manifest['execution'].update(xcode_exit=0,passed=1,failed=0)
        b=io.BytesIO()
        with tarfile.open(fileobj=b,mode='w:gz') as t:
            for name,data in [('manifest.json',json.dumps(manifest).encode()),('test.log',b'generic')]:
                info=tarfile.TarInfo(name); info.size=len(data); t.addfile(info,io.BytesIO(data))
            info=tarfile.TarInfo('tests.xcresult'); info.type=tarfile.DIRTYPE; t.addfile(info)
        return b.getvalue()

    def test_failed_terminal_run_retrieves_evidence_and_deletes_only_matching_artifact(self):
        api=FakeAPI(archive=zipdata(['key.enc','bundle.tgz.enc']))
        with tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',return_value=self.fixture()), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(d.execute_fetch(REQ,api,Path(tmp),1),1)
            self.assertEqual(len(list(Path(tmp).glob('attempt-*/evidence/manifest.json'))),1)
            self.assertIn('DIAGNOSTIC_FAIL',output.getvalue())
            self.assertEqual(api.deleted,[d.API+'/actions/artifacts/5'])

    def test_legacy_pass_fetches_evidence_and_deletes_matching_artifact(self):
        api=FakeAPI(selected=run(), jobs=[dict(name='diagnostic',status='completed',conclusion='success')], archive=zipdata(['key.enc','bundle.tgz.enc']))
        with tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',return_value=self.fixture('passed')), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(d.execute_fetch(REQ,api,Path(tmp),1),0)
            self.assertEqual(len(list(Path(tmp).glob('attempt-*/evidence/manifest.json'))),1)
            self.assertIn('DIAGNOSTIC_PASS',output.getvalue())
            self.assertEqual(api.deleted,[d.API+'/actions/artifacts/5'])

    def test_new_export_failure_preserves_artifact_and_private_evidence(self):
        for intel in (True, False):
            with self.subTest(intel=intel): self.check_export(intel)

    def check_export(self, intel):
        sha='b'*40; req=dict(REQ,workflow_sha=sha,selector='RadioShakeUITests/Example/testOne')
        req['intel']=intel
        for native, export in (('passed',0),('passed',9),('failed',0),('failed',9)):
            with self.subTest(native=native,export=export), tempfile.TemporaryDirectory() as tmp:
                failure=native=='failed'; rc=65 if failure else 0
                entries={'test.log':b'private native', 'attachments-export.log':b'private exporter canary', 'attachments/manifest.json':b'private manifest', 'attachments/image.png':b'png bytes'}
                manifest=dict(schema_version=1,inputs={k:req[k] for k in ('ref','sha','selector','request_id','device')},runtime=dict(source_sha=SHA,workflow_repository=d.REPO,workflow_path=d.WORKFLOW,workflow_commit=sha,run_id='123',run_attempt='1',job='diagnostic',configuration='Debug',optimization='native Debug -Onone',destination_udid='ABC',runtime='com.apple.CoreSimulator.SimRuntime.iOS-26-5',arch='arm64'),stages=dict(clone=0,toolchain=0,gradle=0,generate=0,simulator=0,test=rc,attachments=export),execution=dict(outcome=native,xcode_exit=rc,xcresult_present=True,passed=int(not failure),failed=int(failure),skipped=0),file_hashes={k:hashlib.sha256(v).hexdigest() for k,v in entries.items()})
                if intel: manifest['runtime']['arch']='x86_64'
                entries['manifest.json']=json.dumps(manifest).encode(); buf=io.BytesIO()
                with tarfile.open(fileobj=buf,mode='w:gz') as t:
                    for directory in ('tests.xcresult','attachments'):
                        info=tarfile.TarInfo(directory); info.type=tarfile.DIRTYPE; t.addfile(info)
                    for name,data in entries.items():
                        info=tarfile.TarInfo(name); info.size=len(data); t.addfile(info,io.BytesIO(data))
                conclusion='failure' if failure or export else 'success'
                api=FakeAPI(selected=run(head_sha=sha,conclusion=conclusion),jobs=[dict(name='diagnostic',status='completed',conclusion=conclusion)],archive=zipdata(['key.enc','bundle.tgz.enc']))
                root=Path(tmp); work=root/RID; work.mkdir(); descriptor=work/'request.json'; descriptor.write_text(json.dumps(req))
                with patch.object(d,'ROOT',root), patch.object(d,'token_from_config',return_value='fake'), patch.object(d,'Transport',return_value=api), patch.object(d,'decrypt',return_value=buf.getvalue()), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                    result=d.main(['fetch',str(descriptor)])
                self.assertEqual(result,2 if export else int(failure))
                self.assertEqual(bool(api.deleted),not bool(export))
                self.assertEqual(len(list(work.glob('attempt-*/evidence/attachments/image.png'))),1)
                self.assertNotIn('private',out.getvalue()+err.getvalue())
                if export:
                    self.assertIn('DIAGNOSTIC_ERROR',err.getvalue()); self.assertNotIn('DIAGNOSTIC_PASS',out.getvalue())

    def archive_writing_decrypt(self, bundle):
        def fake(files, work, runner=None):
            (work/'key.enc').write_bytes(b'k'); (work/'bundle.tgz.enc').write_bytes(b'enc'); (work/'bundle.tgz').write_bytes(bundle)
            return bundle
        return fake

    def test_verified_fetch_drops_archive_copies_and_keeps_evidence(self):
        for native in ('passed','failed'):
            with self.subTest(native=native), tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
                conclusion='success' if native=='passed' else 'failure'
                api=FakeAPI(selected=run(conclusion=conclusion), jobs=[dict(name='diagnostic',status='completed',conclusion=conclusion)], archive=zipdata(['key.enc','bundle.tgz.enc']))
                with patch.object(d,'decrypt',side_effect=self.archive_writing_decrypt(self.fixture(native))):
                    d.execute_fetch(REQ,api,Path(tmp),1)
                attempt,=Path(tmp).glob('attempt-*')
                self.assertTrue((attempt/'evidence/manifest.json').is_file())
                for name in ('bundle.tgz','bundle.tgz.enc','key.enc'):
                    self.assertFalse((attempt/name).exists(), name)

    def test_unverified_evidence_keeps_archive_copies(self):
        api=FakeAPI(archive=zipdata(['key.enc','bundle.tgz.enc']))
        with tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',side_effect=self.archive_writing_decrypt(self.fixture())), patch.object(d,'verify_manifest',side_effect=d.DiagnosticError()):
            with self.assertRaises(d.DiagnosticError): d.execute_fetch(REQ,api,Path(tmp),1)
            attempt,=Path(tmp).glob('attempt-*')
            for name in ('bundle.tgz','bundle.tgz.enc','key.enc'):
                self.assertTrue((attempt/name).exists(), name)
            self.assertEqual(api.deleted,[])

    def counting_api(self, artifact_id=5):
        api=FakeAPI(artifacts=[dict(id=artifact_id,name='ios-diagnostic-encrypted-'+RID,expired=False)], archive=zipdata(['key.enc','bundle.tgz.enc']))
        api.downloads=0
        original=api.archive
        def archive(artifact_id):
            api.downloads+=1
            return original(artifact_id)
        api.archive=archive
        return api

    def test_repeated_fetch_of_unverified_artifact_reuses_attempt_without_download(self):
        api=self.counting_api()
        with tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',side_effect=self.archive_writing_decrypt(self.fixture())), patch.object(d,'verify_manifest',side_effect=d.DiagnosticError()) as verify:
            for _ in range(3):
                with self.assertRaises(d.DiagnosticError): d.execute_fetch(REQ,api,Path(tmp),1)
            self.assertEqual(api.downloads,1)
            self.assertEqual(len(list(Path(tmp).glob('attempt-*'))),1)
            self.assertEqual(verify.call_count,3)
            self.assertEqual(api.deleted,[])

    def test_reused_attempt_that_now_verifies_completes_and_cleans_up(self):
        api=self.counting_api()
        with tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',side_effect=self.archive_writing_decrypt(self.fixture())), contextlib.redirect_stdout(io.StringIO()) as out:
            with patch.object(d,'verify_manifest',side_effect=d.DiagnosticError()):
                with self.assertRaises(d.DiagnosticError): d.execute_fetch(REQ,api,Path(tmp),1)
            self.assertEqual(d.execute_fetch(REQ,api,Path(tmp),1),1)
            self.assertEqual(api.downloads,1)
            attempt,=Path(tmp).glob('attempt-*')
            self.assertFalse((attempt/'bundle.tgz.enc').exists())
            self.assertIn('DIAGNOSTIC_FAIL',out.getvalue())
            self.assertEqual(api.deleted,[d.API+'/actions/artifacts/5'])

    def test_attempt_for_other_artifact_or_incomplete_extraction_is_not_reused(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',side_effect=self.archive_writing_decrypt(self.fixture())), patch.object(d,'verify_manifest',side_effect=d.DiagnosticError()):
            other=Path(tmp)/'attempt-other'; (other/'evidence').mkdir(parents=True); (other/'artifact.json').write_text(json.dumps({'id':9}))
            partial=Path(tmp)/'attempt-partial'; (partial/'evidence').mkdir(parents=True)
            api=self.counting_api(5)
            with self.assertRaises(d.DiagnosticError): d.execute_fetch(REQ,api,Path(tmp),1)
            self.assertEqual(api.downloads,1)
            self.assertEqual(len(list(Path(tmp).glob('attempt-*'))),3)

    def test_wrong_job_and_decrypt_failure_preserve_remote_artifact(self):
        for api in (FakeAPI(jobs=[dict(name='wrong',status='completed',conclusion='failure')]), FakeAPI(archive=zipdata(['key.enc','bundle.tgz.enc']))):
            with tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',side_effect=ValueError('private canary')), self.assertRaises(d.DiagnosticError):
                d.execute_fetch(REQ,api,Path(tmp),1)
            self.assertEqual(api.deleted,[])

    def test_fetch_can_resume_after_partial_evidence(self):
        api=FakeAPI(archive=zipdata(['key.enc','bundle.tgz.enc']))
        with tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',return_value=self.fixture()), contextlib.redirect_stdout(io.StringIO()):
            (Path(tmp)/'evidence').mkdir()
            self.assertEqual(d.execute_fetch(REQ,api,Path(tmp),1),1)

    def test_decrypt_failure_does_not_leave_plain_key(self):
        def runner(args):
            if 'pkeyutl' in args:
                Path(args[args.index('-out')+1]).write_text('private-canary')
                return b''
            raise RuntimeError('private-canary')
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(d.DiagnosticError): d.decrypt({'key.enc':b'x','bundle.tgz.enc':b'y'},Path(tmp),runner)
            self.assertFalse((Path(tmp)/'key').exists())

    def test_failed_build_with_verified_source_retains_evidence_and_returns_failure(self):
        b=io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(self.fixture()),mode='r:gz') as original:
            manifest=json.load(original.extractfile('manifest.json'))
        manifest['stages'].update(gradle=1,generate=None,simulator=None,test=None)
        manifest['execution']=dict(outcome='incomplete',xcode_exit=None,xcresult_present=False,passed=0,failed=0,skipped=0)
        manifest['runtime'].update(destination_udid=None,runtime=None)
        with tarfile.open(fileobj=b,mode='w:gz') as t:
            for name,data in [('manifest.json',json.dumps(manifest).encode()),('test.log',b'generic')]:
                info=tarfile.TarInfo(name); info.size=len(data); t.addfile(info,io.BytesIO(data))
        api=FakeAPI(archive=zipdata(['key.enc','bundle.tgz.enc']))
        with tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',return_value=b.getvalue()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(d.execute_fetch(REQ,api,Path(tmp),1),1)

    def native_failure_bundle(self, *, result_present=False, stage_exit=65, xcode_exit=65, log=True, outcome='incomplete', bad_hash=False, omit_exit=False):
        with tarfile.open(fileobj=io.BytesIO(self.fixture()),mode='r:gz') as original:
            manifest=json.load(original.extractfile('manifest.json'))
        manifest['stages']['test']=stage_exit
        manifest['execution']=dict(outcome=outcome,xcode_exit=xcode_exit,xcresult_present=result_present,passed=0,failed=0,skipped=0)
        manifest['file_hashes']={'test.log':('0'*64 if bad_hash else hashlib.sha256(b'generic').hexdigest())} if log else {}
        if omit_exit: del manifest['execution']['xcode_exit']
        b=io.BytesIO()
        with tarfile.open(fileobj=b,mode='w:gz') as t:
            members=[('manifest.json',json.dumps(manifest).encode())]
            if log: members.append(('test.log',b'generic'))
            for name,data in members:
                info=tarfile.TarInfo(name); info.size=len(data); t.addfile(info,io.BytesIO(data))
            if result_present:
                info=tarfile.TarInfo('tests.xcresult'); info.type=tarfile.DIRTYPE; t.addfile(info)
        return b.getvalue()

    def test_native_compilation_failure_returns_one_and_reports_retained_evidence(self):
        for present in (False, True):
            with self.subTest(result_present=present):
                api=FakeAPI(archive=zipdata(['key.enc','bundle.tgz.enc']))
                with tempfile.TemporaryDirectory() as tmp, patch.object(d,'decrypt',return_value=self.native_failure_bundle(result_present=present)), contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(d.execute_fetch(REQ,api,Path(tmp),1),1)
                    evidence=list(Path(tmp).glob('attempt-*/evidence'))
                    self.assertEqual(len(evidence),1)
                    self.assertIn('evidence='+str(evidence[0]),output.getvalue())
                    self.assertTrue((evidence[0]/'test.log').is_file())
                    self.assertEqual(api.deleted,[d.API+'/actions/artifacts/5'])

    def test_native_incomplete_with_missing_or_inconsistent_evidence_is_unverifiable(self):
        cases=[dict(stage_exit=0,xcode_exit=0),dict(log=False),dict(stage_exit=65,xcode_exit=1),dict(stage_exit=65,xcode_exit='65'),dict(stage_exit=65,xcode_exit=None),dict(stage_exit=True,xcode_exit=True),dict(bad_hash=True),dict(omit_exit=True)]
        for case in cases:
            with self.subTest(case=case):
                api=FakeAPI(archive=zipdata(['key.enc','bundle.tgz.enc']))
                with tempfile.TemporaryDirectory() as tmp:
                    root=Path(tmp); work=root/RID; work.mkdir()
                    descriptor=work/'request.json'; descriptor.write_text(json.dumps(REQ))
                    with patch.object(d,'ROOT',root), patch.object(d,'token_from_config',return_value='fake'), patch.object(d,'Transport',return_value=api), patch.object(d,'decrypt',return_value=self.native_failure_bundle(**case)), contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(d.main(['fetch',str(descriptor)]),2)
                    self.assertEqual(api.deleted,[])
                    self.assertNotIn('DIAGNOSTIC_PASS',output.getvalue())

    def test_duplicate_request_on_later_page_is_rejected(self):
        class Pages(FakeAPI):
            def json(self,method,url,data=None):
                if '/runs?' in url:
                    if 'page=2' in url: return {'total_count':101,'workflow_runs':[run(id=124)]}
                    return {'total_count':101,'workflow_runs':[run()]+[run(id=i+1000,display_title='other') for i in range(99)]}
                return super().json(method,url,data)
        runs=d.list_runs(Pages())
        self.assertEqual(len(runs),101)
        with self.assertRaises(d.DiagnosticError): d.select_run(runs,REQ)

    def test_cancelled_or_incomplete_never_deletes_artifact(self):
        for value in (run(conclusion='cancelled'),run(status='in_progress',conclusion=None)):
            api=FakeAPI(selected=value)
            with tempfile.TemporaryDirectory() as tmp, self.assertRaises(d.DiagnosticError):
                d.execute_fetch(REQ,api,Path(tmp),0,clock=lambda:1)
            self.assertEqual(api.deleted,[])

    def test_run_saves_private_descriptor_before_single_dispatch(self):
        self.check_dispatch([])
        self.check_dispatch(['--intel'])

    def check_dispatch(self, flags):
        class API:
            def __init__(self): self.requests=[]
            def json(self,method,url,data=None):
                if method=='GET': return {'sha':CI}
                self.requests.append((method,url,data))
                self.assert_descriptor_exists()
            def assert_descriptor_exists(self):
                paths=list(root.glob('*/request.json')); assert len(paths)==1
                assert paths[0].stat().st_mode & 0o777 == 0o600
        api=API()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            def fake_process(args,**kwargs): return (SHA+'\trefs/heads/feature/test\n').encode()
            with patch.object(d,'ROOT',root), patch.object(d,'process',fake_process), patch.object(d,'token_from_config',return_value='secret-canary'), patch.object(d,'Transport',return_value=api), patch.object(d,'execute_fetch',return_value=0), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(d.main(['run','feature/test',SHA,'RadioShakeTests/Example', *flags]),0)
            self.assertEqual(len(api.requests),1)
            payload=api.requests[0][2]
            descriptor=json.loads(next(root.glob('*/request.json')).read_text())
            self.assertEqual(api.requests[0][:2],('POST',d.API+'/actions/workflows/ios-diagnostic-tests.yml/dispatches'))
            if flags:
                self.assertIs(descriptor['intel'], True)
                self.assertIs(payload['inputs'].pop('intel'), True)
            else:
                self.assertNotIn('intel',descriptor)
            self.assertEqual(payload,{'ref':'main','inputs':{'ref':'feature/test','sha':SHA,'selector':'RadioShakeTests/Example','request_id':descriptor['request_id'],'device':'iPhone 17'}})
            self.assertNotIn('secret-canary',output.getvalue())

    def test_raw_transport_errors_are_not_printed(self):
        with patch.object(d,'process',side_effect=RuntimeError('private-canary')), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(d.main(['run','feature/test',SHA,'RadioShakeTests/Example']),2)
            self.assertNotIn('private-canary',out.getvalue()+err.getvalue())

    def test_redirect_download_does_not_forward_authorization(self):
        calls=[]
        class Headers(dict): pass
        class Response:
            status=200; headers={}
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self): return b'archive'
        class Opener:
            def open(self,request,timeout):
                calls.append(request)
                if len(calls)==1:
                    raise d.urllib.error.HTTPError(request.full_url,302,'canary',Headers(Location='https://storage.example/archive'),None)
                return Response()
        transport=d.Transport('secret-canary'); transport.opener=Opener()
        self.assertEqual(transport.archive(5),b'archive')
        self.assertEqual(calls[0].get_header('Authorization'),'Bearer secret-canary')
        self.assertIsNone(calls[1].get_header('Authorization'))

if __name__ == '__main__': unittest.main()
