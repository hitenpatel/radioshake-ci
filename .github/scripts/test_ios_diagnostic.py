import base64
import contextlib
import hashlib
import tempfile
from unittest import mock
import io
import json
import subprocess
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import ios_diagnostic as d

REF = 'feat/example'
SHA = 'a' * 40
UUID = '12345678-1234-4234-8234-123456789abc'
SELECTOR = 'RadioShakeTests/ExampleTests'

def case(name='testOne', cls='ExampleTests', result='passed', module='RadioShakeTests'):
    return f"Test Case '-[{module}.{cls} {name}]' {result} (0.001 seconds).\n"

def suite(cls='ExampleTests', result='passed', count=1, failures=0):
    return (f"Test Suite '{cls}' {result} at 2026-11-07 07:54:30.810.\n"
            f"\t Executed {count} tests, with {failures} failures (0 unexpected) in 0.001 (0.002) seconds\n")

class DiagnosticTests(unittest.TestCase):
    def test_selected_manifest_validates_before_reporting_native_result(self):
        from test_ios_appearance_boundary import ObserverTests, UDID
        observer=ObserverTests(); self.addCleanup(observer.doCleanups)
        selector='RadioShakeUITests/ThemeUITests/test_system_coldUnforcedLaunch_onDarkDevice'
        for rc in (0,65):
            root,env,_,_,_,_=observer.exercise(duration=3,code=rc)
            (root/'tests.xcresult').mkdir(); (root/'attachments-export.log').write_text('export')
            (root/'runtime.json').write_text(json.dumps({'destination_udid':UDID}))
            (root/'stages.json').write_text(json.dumps(dict(clone=0,toolchain=0,gradle=0,generate=0,simulator=0,test=rc,attachments=0)))
            result='passed' if rc==0 else 'failed'
            (root/'test.log').write_text(case('test_system_coldUnforcedLaunch_onDarkDevice',cls='ThemeUITests',result=result,module='RadioShakeUITests')+suite('ThemeUITests',result=result,failures=int(rc!=0)))
            with mock.patch.dict(os.environ,{**env,'EVIDENCE':str(root)}), mock.patch.object(sys,'argv',['ios_diagnostic.py','manifest']), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(d.main(),int(rc!=0))
            self.assertIn('DIAGNOSTIC_'+result.upper(),output.getvalue())
            attachment=root/'attachments/4.txt'; original=attachment.read_bytes()
            record=json.loads(original); del record['effectiveExists']; attachment.write_text(json.dumps(record))
            with mock.patch.dict(os.environ,{**env,'EVIDENCE':str(root)}), mock.patch.object(sys,'argv',['ios_diagnostic.py','manifest']), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(d.main(),1)
            self.assertIn('DIAGNOSTIC_ERROR',output.getvalue())
            self.assertNotIn('DIAGNOSTIC_PASSED',output.getvalue())
            attachment.write_bytes(original)
            sample_path=root/'appearance-boundary/host-samples.jsonl'; sample_bytes=sample_path.read_bytes()
            status_path=root/'appearance-boundary/status.json'; status_bytes=status_path.read_bytes()
            samples=[json.loads(line) for line in sample_bytes.decode().splitlines()]
            samples[0]['end']['wall']+=3; samples[0]['end']['monotonic']+=3; samples[0]['durationOverrun']=True
            sample_path.write_text(''.join(json.dumps(sample)+'\n' for sample in samples))
            sidecar=json.loads(status_bytes); sidecar['files']['host-samples.jsonl']=hashlib.sha256(sample_path.read_bytes()).hexdigest()
            status_path.write_text(json.dumps(sidecar))
            with mock.patch.dict(os.environ,{**env,'EVIDENCE':str(root)}), mock.patch.object(sys,'argv',['ios_diagnostic.py','manifest']), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(d.main(),1)
            self.assertIn('DIAGNOSTIC_ERROR',output.getvalue())
            self.assertEqual(json.loads((root/'manifest.json').read_text())['execution']['xcode_exit'],rc)
            sample_path.write_bytes(sample_bytes); status_path.write_bytes(status_bytes)
            (root/'appearance-boundary/status.json').unlink()
            with mock.patch.dict(os.environ,{**env,'EVIDENCE':str(root)}), mock.patch.object(sys,'argv',['ios_diagnostic.py','manifest']), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(d.main(),1)
            self.assertIn('DIAGNOSTIC_ERROR',output.getvalue())
            self.assertNotIn('DIAGNOSTIC_PASSED',output.getvalue())
            self.assertTrue((root/'manifest.json').is_file())

    def inputs(self, **kw):
        args = dict(ref=REF, sha=SHA, selector=SELECTOR, request_id=UUID, device='iPhone 17')
        args.update(kw)
        return d.validate_inputs(**args)

    def test_strict_inputs(self):
        self.assertEqual(self.inputs()['sha'], SHA)
        self.assertEqual(self.inputs(selector='RadioShakeUITests/ExampleTests')['selector'], 'RadioShakeUITests/ExampleTests')
        for field, values in {'ref': ['', '-x', 'a..b', 'a\nb', 'a;ls', 'a.lock', 'a'*201], 'sha': ['', 'a'*39, 'A'*40], 'selector': ['', 'RadioShakeTests/A/test()', 'RadioShakeTests/A/test/extra', 'RadioShakeTests/A/test --flag', 'RadioShakeTests/A*', 'RadioShakeTests/A\n', 'RadioShakeTests/A,Other/B', '--help'], 'request_id': ['', UUID.upper(), '12345678-1234-1234-8234-123456789abc'], 'device': ['', 'iPhone 18']}.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.inputs(**{field:value})

    def test_exact_method_selection_and_raw_terminal_counts(self):
        for target in ('RadioShakeTests', 'RadioShakeUITests'):
            selector = target + '/ExampleTests/testOne'
            self.assertEqual(self.inputs(selector=selector)['selector'], selector)
            self.assertEqual(d.summarize_execution(selector, 0, case(module=target)+suite(), True)['outcome'], 'passed')
            for log in (case('testTwo',module=target)+suite(), case(module=target)+case('testTwo',module=target)+suite(count=2), case(module=target)+case(module=target)+suite(), case(module=target)+case(module='').replace('[.', '[')+suite(count=2), case(module=target,cls='Other')+suite(), case(module='Other')+suite(), '', case(module=target,result='skipped')+suite(), case(module=target)+'Test Case malformed\n'+suite(), case(module=target)+suite(count=2)):
                self.assertEqual(d.summarize_execution(selector, 0, log, True)['outcome'], 'incomplete')
            result = d.summarize_execution(selector, 0, case(module=target)+case('testTwo',module=target)+suite(count=2), True)
            self.assertEqual(result['passed'], 2)
            self.assertEqual(d.summarize_execution(selector, 1, case(module=target,result='failed')+suite(result='failed',failures=1), True)['outcome'], 'failed')

    def test_result_requires_complete_matching_non_skipped_cases(self):
        for log, rc, present in [('',0,True), (suite(),0,True), (case(result='skipped')+suite(),0,True), (case(cls='OtherTests')+suite('OtherTests'),0,True), (case()+suite(),1,True), (case()+suite(),0,False), (case()+case(cls='OtherTests')+suite(),0,True)]:
            self.assertNotEqual(d.summarize_execution(SELECTOR,rc,log,present)['outcome'],'passed')
        result=d.summarize_execution(SELECTOR,0,case()+suite(),True)
        self.assertEqual((result['outcome'],result['passed'],result['failed'],result['skipped']),('passed',1,0,0))

    def test_requires_matching_suite_execution_summary(self):
        log = case()+suite()
        self.assertEqual(d.summarize_execution(SELECTOR,0,log,True)['outcome'], 'passed')
        mismatch = log.replace('Executed 1 tests', 'Executed 2 tests')
        self.assertNotEqual(d.summarize_execution(SELECTOR,0,mismatch,True)['outcome'], 'passed')

    def test_multiple_issues_from_one_failed_ui_test_count_as_one_case(self):
        selector = 'RadioShakeUITests/ExampleTests/testOne'
        issue = 'Fixture.swift:12: error: -[RadioShakeUITests.ExampleTests testOne] : snapshot failed\n'
        log = (issue + issue.replace('Fixture.swift', 'Cleanup.swift')
               + case(module='RadioShakeUITests', result='failed')
               + suite(result='failed', failures=2).replace('1 tests,', '1 test,'))
        result = d.summarize_execution(selector, 65, log, True)
        self.assertEqual((result['outcome'], result['failed']), ('failed', 1))
        for broken in (log.replace(issue, ''), log.replace('testOne', 'testTwo', 1),
                       log.replace('2 failures', '3 failures'), log.replace('1 test,', '2 tests,'),
                       log.replace("'ExampleTests' failed", "'ExampleTests' passed")):
            self.assertEqual(d.summarize_execution(selector, 65, broken, True)['outcome'], 'incomplete')
        self.assertEqual(d.summarize_execution(selector, 0, log, True)['outcome'], 'incomplete')
        self.assertEqual(d.summarize_execution(selector, 65, log, False)['outcome'], 'incomplete')

    def test_duplicate_issue_output_does_not_override_a_matching_case_count(self):
        issue = 'Fixture.swift:12: error: -[RadioShakeTests.ExampleTests testOne] : failed\n'
        log = issue * 2 + case(result='failed') + suite(result='failed', failures=1)
        self.assertEqual(d.summarize_execution(SELECTOR, 65, log, True)['outcome'], 'failed')

    def test_class_summary_reconciles_issues_for_each_failed_case(self):
        issue = 'Fixture.swift:12: error: -[RadioShakeTests.ExampleTests testOne] : failed\n'
        log = (issue + issue.replace(':12:', ':13:') + case(result='failed')
               + case('testTwo') + issue.replace('testOne', 'testThree')
               + case('testThree', result='failed') + suite(result='failed', count=3, failures=3))
        result = d.summarize_execution(SELECTOR, 65, log, True)
        self.assertEqual((result['outcome'], result['passed'], result['failed']), ('failed', 1, 2))
        wrong = log.replace('testThree] :', 'testOne] :')
        self.assertEqual(d.summarize_execution(SELECTOR, 65, wrong, True)['outcome'], 'incomplete')

    def test_native_skipped_summary_matches_terminal_counts(self):
        summary = "\t Executed 2 tests, with 1 test skipped and 0 failures (0 unexpected) in 0.001 (0.002) seconds\n"
        suite_line = "Test Suite 'ExampleTests' passed at 2026-11-07 07:54:30.810.\n"
        mixed = case() + case('testTwo', result='skipped') + suite_line + summary
        result = d.summarize_execution(SELECTOR, 0, mixed, True)
        self.assertEqual((result['outcome'], result['passed'], result['skipped']), ('passed', 1, 1))
        all_skipped = case(result='skipped') + suite_line + summary.replace('2 tests', '1 test')
        self.assertNotEqual(d.summarize_execution(SELECTOR, 0, all_skipped, True)['outcome'], 'passed')
        mismatch = mixed.replace('1 test skipped', '2 tests skipped')
        self.assertNotEqual(d.summarize_execution(SELECTOR, 0, mismatch, True)['outcome'], 'passed')

    def test_manifest_hashes_nested_manifest_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); nested=root/'tests.xcresult'/'Data'/'manifest.json'; nested.parent.mkdir(parents=True)
            nested.write_text('nested evidence')
            (root/'attachments').mkdir(); (root/'attachments-export.log').write_text('')
            (root/'stages.json').write_text(json.dumps({'test': 0, 'attachments': 0}))
            (root/'runtime.json').write_text('{}')
            (root/'test.log').write_text(case()+suite())
            env={'EVIDENCE':tmp, 'REF':REF, 'SHA':SHA, 'SELECTOR':SELECTOR, 'REQUEST_ID':UUID, 'DEVICE':'iPhone 17'}
            with mock.patch.dict(os.environ,env), mock.patch.object(sys,'argv',['ios_diagnostic.py','manifest']), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(d.main(),0)
            hashes=json.loads((root/'manifest.json').read_text())['file_hashes']
            self.assertEqual(hashes['tests.xcresult/Data/manifest.json'], hashlib.sha256(b'nested evidence').hexdigest())
            self.assertNotIn('manifest.json',hashes)

    def test_terminal_counts_and_duplicates(self):
        log="Test Case '-[RadioShakeTests.ExampleTests testOne]' started.\n"+case()+case('testTwo',result='failed')+suite(result='failed', count=2, failures=1)
        r=d.summarize_execution(SELECTOR,1,log,True)
        self.assertEqual((r['passed'],r['failed'],r['outcome']),(1,1,'failed'))
        self.assertNotEqual(d.summarize_execution(SELECTOR,0,case()+case()+suite(),True)['outcome'],'passed')
        self.assertEqual(d.summarize_execution('RadioShakeUITests/ExampleTests',0,case(module='RadioShakeUITests')+suite(),True)['outcome'],'passed')

    def test_manifest_contains_association_and_counts(self):
        execution=d.summarize_execution(SELECTOR,0,case()+suite(),True)
        m=d.make_manifest(self.inputs(),{'source_sha':SHA}, {'test':0},execution)
        self.assertEqual(m['schema_version'],1)
        self.assertEqual(m['inputs']['request_id'],UUID)
        self.assertEqual(m['execution'],execution)

    def test_scan_rejects_raw_and_base64_token_and_missing_decompressor(self):
        with tempfile.TemporaryDirectory() as tmp:
            evidence=Path(tmp)/'file'
            with mock.patch.object(d.shutil, 'which', return_value='/fake/zstd'):
                evidence.write_bytes(base64.b64encode(b'secret-token'))
                self.assertFalse(d.scan(tmp,'secret-token'))
                evidence.write_bytes(b'safe')
                self.assertTrue(d.scan(tmp,'secret-token'))
            with mock.patch.object(d.shutil, 'which', return_value=None):
                self.assertFalse(d.scan(tmp,'secret-token'))

    def test_scan_checks_decompressed_bundle_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/'blob').write_bytes(b'\x28\xb5\x2f\xfdcompressed')
            with mock.patch.object(d.shutil, 'which', return_value='/fake/zstd'), mock.patch.object(d.subprocess, 'run') as run:
                run.return_value.returncode = 0
                run.return_value.stdout = b'contains secret-token'
                self.assertFalse(d.scan(tmp, 'secret-token'))
                run.return_value.stdout = b'safe'
                self.assertTrue(d.scan(tmp, 'secret-token'))
                run.return_value.returncode = 1
                self.assertFalse(d.scan(tmp, 'secret-token'))

    def test_public_output_never_contains_tool_output(self):
        canary='private/Filename.swift\nerror: secret TOKEN_ABC https://private.example source text'
        output=io.StringIO()
        with contextlib.redirect_stdout(output):
            d.print_summary(d.summarize_execution(SELECTOR,1,canary,False))
        self.assertNotIn(canary,output.getvalue())
        for s in ('Filename.swift','TOKEN_ABC','private.example','source text'):
            self.assertNotIn(s,output.getvalue())

class StructureTests(unittest.TestCase):
    def test_workflow_wraps_only_exact_method_without_changing_native_arguments(self):
        import yaml
        workflow=yaml.safe_load((Path(__file__).resolve().parents[1]/'workflows'/'ios-diagnostic-tests.yml').read_text())
        script=next(s['run'] for s in workflow['jobs']['diagnostic']['steps'] if s.get('name')=='Build and test one class')
        function=next(line.strip() for line in script.splitlines() if line.strip().startswith('test_one()'))
        selected='RadioShakeUITests/ThemeUITests/test_system_coldUnforcedLaunch_onDarkDevice'
        udid='12345678-1234-4234-8234-123456789ABC'
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); (root/'src/ios').mkdir(parents=True); (root/'bin').mkdir()
            for executable in ('python3','xcodebuild'):
                stub=root/'bin'/executable
                stub.write_text('#!/bin/sh\ncase "${1:-}" in *ios_hang_watch.py) exit 0;; esac\nprintf "%s\\n" "$0" "$@" > "$CALLS"\nexit 65\n'); stub.chmod(0o755)
            for selector in (selected,'RadioShakeUITests/ThemeUITests/test_other'):
                env={**os.environ,'PATH':str(root/'bin')+os.pathsep+os.environ['PATH'],'GITHUB_WORKSPACE':str(root),'CALLS':str(root/'calls'),'UDID':udid,'EVIDENCE':str(root/'evidence'),'SELECTOR':selector}
                result=subprocess.run(['bash','-u','-c',function+'\ntest_one'],cwd=root,env=env,capture_output=True,text=True)
                self.assertEqual(result.returncode,65,result.stderr)
                args=(root/'calls').read_text().splitlines()
                native=['xcodebuild','test','-project','RadioShake.xcodeproj','-scheme','RadioShake','-configuration','Debug','-destination','id='+udid,'-derivedDataPath','/tmp/ios-diagnostic-derived','-resultBundlePath',str(root/'evidence/tests.xcresult'),'-only-testing:'+selector,'CODE_SIGNING_ALLOWED=NO']
                if selector == selected:
                    self.assertEqual(args,[str(root/'bin/python3'),str(root/'ci/.github/scripts/ios_appearance_boundary.py'),udid,str(root/'evidence'),'--']+native)
                else:
                    self.assertEqual(args,[str(root/'bin/xcodebuild')]+native[1:])

    def test_private_attachment_export_runs_for_present_results(self):
        import yaml
        wf=yaml.safe_load((Path(__file__).resolve().parents[1]/'workflows'/'ios-diagnostic-tests.yml').read_text())
        steps=wf['jobs']['diagnostic']['steps']
        export=next(x for x in steps if x.get('name') == 'Export attachments')
        self.assertEqual(export['if'], 'always()')
        self.assertLess(steps.index(export), next(i for i,x in enumerate(steps) if x.get('name')=='Record manifest'))
        for present, code in ((True,0),(True,17),(False,0)):
            with self.subTest(present=present,code=code), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp); (root/'stages.json').write_text(json.dumps(dict(attachments=None)))
                if present: (root/'tests.xcresult').mkdir()
                stub=root/'xcrun'
                stub.write_text("#!/bin/sh\nprintf 'private-export-canary' >&2\nprintf 'text' > \"$7/manifest.json\"\nprintf 'png' > \"$7/image.png\"\nprintf 'movie' > \"$7/video.mov\"\nexit "+str(code)+"\n")
                stub.chmod(0o755)
                env={**os.environ,'PATH':tmp+os.pathsep+os.environ['PATH'],'EVIDENCE':tmp}
                proc=subprocess.run(['bash','-c',export['run']],env=env,capture_output=True,text=True)
                self.assertNotIn('private-export-canary',proc.stdout+proc.stderr)
                self.assertEqual(json.loads((root/'stages.json').read_text())['attachments'],code if present else None)
                if present:
                    self.assertEqual((root/'attachments/manifest.json').read_bytes(),b'text')
                    self.assertEqual((root/'attachments/image.png').read_bytes(),b'png')
                    self.assertEqual((root/'attachments/video.mov').read_bytes(),b'movie')
                    self.assertIn('private-export-canary',(root/'attachments-export.log').read_text())
                else: self.assertFalse((root/'attachments-export.log').exists())

    def test_export_failure_never_prints_passed(self):
        for selector, log in ((SELECTOR, case()+suite()),
                              ('RadioShakeUITests/ExampleTests/testOne', case(module='RadioShakeUITests')+suite())):
            with self.subTest(selector=selector), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp); (root/'tests.xcresult').mkdir(); (root/'attachments').mkdir()
                (root/'attachments-export.log').write_text('private-canary')
                (root/'stages.json').write_text(json.dumps(dict(clone=0,toolchain=0,gradle=0,generate=0,simulator=0,test=0,attachments=9)))
                (root/'runtime.json').write_text('{}'); (root/'test.log').write_text(log)
                env={'EVIDENCE':tmp,'REF':REF,'SHA':SHA,'SELECTOR':selector,'REQUEST_ID':UUID,'DEVICE':'iPhone 17'}
                with mock.patch.dict(os.environ,env), mock.patch.object(sys,'argv',['ios_diagnostic.py','manifest']), contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(d.main(),1)
                self.assertIn('DIAGNOSTIC_ERROR',output.getvalue())
                self.assertNotIn('DIAGNOSTIC_PASSED',output.getvalue())
                self.assertNotIn('private-canary',output.getvalue())
                self.assertEqual(json.loads((root/'manifest.json').read_text())['execution']['outcome'],'passed')

    def test_attachment_bytes_and_export_log_are_hashed_and_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); (root/'tests.xcresult').mkdir(); (root/'attachments').mkdir()
            files={'attachments/manifest.json':b'nested manifest','attachments/image.png':b'PNG bytes','attachments/video.mov':b'movie bytes','attachments-export.log':b'private exporter log'}
            for name,data in files.items(): (root/name).write_bytes(data)
            (root/'stages.json').write_text(json.dumps(dict(clone=0,toolchain=0,gradle=0,generate=0,simulator=0,test=0,attachments=0)))
            (root/'runtime.json').write_text('{}'); (root/'test.log').write_text(case()+suite())
            env={'EVIDENCE':tmp,'REF':REF,'SHA':SHA,'SELECTOR':SELECTOR,'REQUEST_ID':UUID,'DEVICE':'iPhone 17'}
            with mock.patch.dict(os.environ,env), mock.patch.object(sys,'argv',['ios_diagnostic.py','manifest']), contextlib.redirect_stdout(io.StringIO()): self.assertEqual(d.main(),0)
            hashes=json.loads((root/'manifest.json').read_text())['file_hashes']
            for name,data in files.items(): self.assertEqual(hashes[name],hashlib.sha256(data).hexdigest())
            with mock.patch.object(d.shutil,'which',return_value='/fake/zstd'):
                self.assertTrue(d.scan(tmp,'secret-token'))
                for name,data in files.items():
                    (root/name).write_bytes(data+b'secret-token')
                    self.assertFalse(d.scan(tmp,'secret-token'),name)
                    (root/name).write_bytes(data)

    def test_simulator_state_and_failures(self):
        import yaml
        p=Path(__file__).resolve().parents[1]/'workflows'/'ios-diagnostic-tests.yml'
        wf=yaml.safe_load(p.read_text())
        run=next(x['run'] for x in wf['jobs']['diagnostic']['steps'] if x.get('name')=='Build and test one class')
        function=run[run.index('simulator() {'):run.index('test_one()')]
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); stub=root/'xcrun'
            function=function.replace('/tmp/ios-diagnostic-devices.json',str(root/'devices.json')).replace('/tmp/ios-diagnostic-types.json',str(root/'types.json')).replace('/tmp/ios-diagnostic-udid',str(root/'udid'))
            stub.write_text("""#!/usr/bin/env python3
import json, os, sys
args=sys.argv[1:]
if args[:3]==['simctl','list','devices']:
 print(json.dumps({'devices':{'com.apple.CoreSimulator.SimRuntime.iOS-26-5':[{'name':'iPhone 17','udid':'AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA','state':os.environ['SIM_STATE']}]}}))
elif args[:2]==['simctl','boot']:
 open(os.environ['CALLS'],'a').write('boot\\n'); sys.exit(int(os.environ['BOOT_RC']))
elif args[:2]==['simctl','bootstatus']:
 open(os.environ['CALLS'],'a').write('bootstatus\\n'); sys.exit(int(os.environ['READY_RC']))
else: sys.exit(3)
""")
            stub.chmod(0o755)
            for state, boot_rc, ready_rc, expected, calls in [('Shutdown',0,0,0,['boot','bootstatus']),('Booted',0,0,0,['bootstatus']),('Shutdown',1,0,1,['boot']),('Booted',0,1,1,['bootstatus'])]:
                calls_file=root/'calls'; calls_file.write_text('')
                env={**os.environ,'PATH':tmp+os.pathsep+os.environ['PATH'],'EVIDENCE':tmp,'DEVICE':'iPhone 17','SIM_STATE':state,'BOOT_RC':str(boot_rc),'READY_RC':str(ready_rc),'CALLS':str(calls_file)}
                p=subprocess.run(['bash','-c',function+'\nsimulator'],env=env,capture_output=True,text=True)
                with self.subTest(state=state,boot_rc=boot_rc,ready_rc=ready_rc):
                    self.assertEqual(p.returncode,expected,p.stderr)
                    self.assertEqual(calls_file.read_text().splitlines(),calls)

    def test_workflow_envelope(self):
        import yaml
        p=Path(__file__).resolve().parents[1]/'workflows'/'ios-diagnostic-tests.yml'
        text=p.read_text(); wf=yaml.safe_load(text); on=wf.get('on',wf.get(True))
        self.assertEqual(list(on),['workflow_dispatch'])
        self.assertEqual(set(on['workflow_dispatch']['inputs']), {'ref','sha','selector','request_id','device','intel'})
        self.assertEqual(text.count('-only-testing:'), 1)
        self.assertEqual(list(wf['jobs']),['diagnostic'])
        self.assertEqual(wf['permissions'],{'contents':'read'})
        self.assertEqual(on['workflow_dispatch']['inputs']['intel']['type'], 'boolean')
        self.assertIs(on['workflow_dispatch']['inputs']['intel']['default'], False)
        self.assertEqual(wf['jobs']['diagnostic']['runs-on'], "${{ inputs.intel && 'macos-26-intel' || 'macos-26' }}")
        self.assertEqual(wf['jobs']['diagnostic']['timeout-minutes'], "${{ inputs.intel && 180 || 90 }}")
        build, = [s for s in wf['jobs']['diagnostic']['steps'] if s.get('name') == 'Build and test one class']
        self.assertEqual(build['timeout-minutes'], "${{ inputs.intel && 160 || 90 }}")
        self.assertIn('persist-credentials: false',text)
        self.assertIn('ref: ${{ github.sha }}',text)
        self.assertNotIn('tee ',text)
        self.assertNotIn('-retry-tests-on-failure',text)
        self.assertNotIn('FORGEJO_STATUS_TOKEN',text)
        self.assertNotIn('APP_STORE_CONNECT',text)
        self.assertIn('bundle.tgz.enc',text)
        self.assertIn('key.enc',text)
        self.assertEqual(wf['concurrency']['cancel-in-progress'], False)
        self.assertEqual(on['workflow_dispatch']['inputs']['device']['options'], ['iPhone 17','iPhone SE (3rd generation)','iPad Pro 13-inch (M5)'])
        steps=wf['jobs']['diagnostic']['steps']
        uploads=[s for s in steps if 'upload-artifact@' in s.get('uses','')]
        self.assertEqual(len(uploads),1)
        self.assertEqual(uploads[0]['with']['retention-days'],1)
        self.assertEqual(set(uploads[0]['with']['path'].split()), {'/tmp/ios-diagnostic-encrypted/bundle.tgz.enc','/tmp/ios-diagnostic-encrypted/key.enc'})
        self.assertIn('if: always()',text)
        self.assertIn('trap ',text)
        self.assertEqual(text.count('xcodebuild test -project'),1)
        self.assertIn('-configuration Debug',text)
        self.assertNotIn('-configuration Release',text)
        self.assertIn('gradle() ( cd src',text)
        self.assertIn('generate() ( cd src/ios',text)
        self.assertIn('test_one() ( cd src/ios',text)
        self.assertIn('merge-base --is-ancestor',text)
        self.assertIn('unset AUTH TOKEN HOST',text)
        for step in wf['jobs']['diagnostic']['steps']:
            self.assertNotIn('${{ inputs.',step.get('run',''))

    def test_hang_watcher_started_stopped_preserves_exit_and_cleans_empty_dir(self):
        import yaml
        workflow=yaml.safe_load((Path(__file__).resolve().parents[1]/'workflows'/'ios-diagnostic-tests.yml').read_text())
        steps=workflow['jobs']['diagnostic']['steps']
        checkout=next(s for s in steps if s.get('name')=='Check out trusted CI scripts')
        self.assertIn('.github/scripts/ios_hang_watch.py', checkout['with']['sparse-checkout'])
        script=next(s['run'] for s in steps if s.get('name')=='Build and test one class')
        function=next(line.strip() for line in script.splitlines() if line.strip().startswith('test_one()'))
        for xcode_rc, write_sample, ignore_stop in ((0, False, False), (65, False, False), (65, True, False), (65, False, True)):
            with self.subTest(xcode_rc=xcode_rc, write_sample=write_sample, ignore_stop=ignore_stop), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp); (root/'src/ios').mkdir(parents=True); (root/'bin').mkdir(); (root/'evidence').mkdir()
                stop_file=root/'hang-watch.stop'
                patched=function.replace('/tmp/ios-hang-watch.stop', str(stop_file))
                watch_stub=root/'bin/python3'
                watch_stub.write_text(
                    '#!/bin/sh\n'
                    'printf "%s\\n" "$@" > "$WATCH_ARGS"\n'
                    'if [ "${WRITE_SAMPLE:-0}" = "1" ]; then printf "{}\\n" > "$EVIDENCE/hang/events.jsonl"; fi\n'
                    'if [ "${IGNORE_STOP:-0}" = "1" ]; then trap "printf killed > \\"$WATCH_DONE\\"" TERM; while :; do sleep 0.05; done; fi\n'
                    'while [ ! -f "$STOP_FILE" ]; do sleep 0.05; done\n'
                    'printf "stopped\\n" > "$WATCH_DONE"\n'
                    'exit 0\n'
                )
                watch_stub.chmod(0o755)
                xcode_stub=root/'bin/xcodebuild'
                xcode_stub.write_text(f'#!/bin/sh\nsleep 0.1\nexit {xcode_rc}\n')
                xcode_stub.chmod(0o755)
                env={
                    **os.environ,
                    'PATH':str(root/'bin')+os.pathsep+os.environ['PATH'],
                    'GITHUB_WORKSPACE':str(root),
                    'UDID':'12345678-1234-4234-8234-123456789ABC',
                    'EVIDENCE':str(root/'evidence'),
                    'SELECTOR':'RadioShakeUITests/ExampleTests/testOne',
                    'WATCH_ARGS':str(root/'watch-args'),
                    'WATCH_DONE':str(root/'watch-done'),
                    'STOP_FILE':str(stop_file),
                    'WRITE_SAMPLE':'1' if write_sample else '0',
                    'IGNORE_STOP':'1' if ignore_stop else '0',
                    'HANG_WATCH_GRACE':'1',
                }
                result=subprocess.run(['bash','-u','-c',patched+'\ntest_one'],cwd=root,env=env,capture_output=True,text=True,timeout=60)
                self.assertEqual(result.returncode, xcode_rc, result.stderr)
                self.assertTrue(stop_file.exists())
                self.assertEqual((root/'watch-done').read_text().strip(), 'killed' if ignore_stop else 'stopped')
                self.assertEqual(
                    (root/'watch-args').read_text().splitlines(),
                    [
                        str(root/'ci/.github/scripts/ios_hang_watch.py'),
                        '--log', str(root/'evidence/test.log'),
                        '--out', str(root/'evidence/hang'),
                        '--stop-file', str(stop_file),
                        '--process-pattern', '/Devices/12345678-1234-4234-8234-123456789ABC/.*/RadioShake\\.app/RadioShake( |$)',
                    ],
                )
                self.assertEqual((root/'evidence/hang').exists(), write_sample)
