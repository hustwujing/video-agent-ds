"""Actual isolated ASR subprocess/FFmpeg tests; fake native module cases are labelled."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared import local_asr
from shared.db import LeaseLost
from shared.errors import Cancelled

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'experiments/video-agent'))
from core.video_read import _sanitize_whisper_segments, transcribe_audio_local

FAKE_NATIVE = '''
import os, time
from types import SimpleNamespace
class WhisperModel:
 def __init__(self,*a,**k):
  assert k['local_files_only'] is True
  assert k['device'] == 'cpu' and k['compute_type'] == 'int8'
  if os.getenv('ASR_TEST_PID'): open(os.environ['ASR_TEST_PID'],'w').write(str(os.getpid()))
  mode=os.getenv('ASR_TEST_MODE')
  if mode=='sleep': time.sleep(60)
  if mode=='memory': self.memory=bytearray(10*1024**3)
 def transcribe(self,*a,**k):
  assert k['vad_filter'] is True and k['condition_on_previous_text'] is False
  mode=os.getenv('ASR_TEST_MODE')
  text='x'*70000 if mode=='output' else 'hello world'
  duration=float('nan') if mode=='nan' else 2.0
  return iter([SimpleNamespace(start=0.,end=2.,text=text)]),SimpleNamespace(duration=duration,language='en')
'''


class LocalAsr(unittest.TestCase):
    def setUp(self):
        base=ROOT/'.data/source-migration/tmp';base.mkdir(parents=True,exist_ok=True)
        self.directory=Path(self.enterContext(tempfile.TemporaryDirectory(dir=base)))
        self.model=self.directory/'model';self.model.mkdir()
        for name in ('model.bin','config.json','tokenizer.json','preprocessor_config.json','vocabulary.json'):
            (self.model/name).write_text('{}')
        self.source=self.directory/'source.wav';self.source.write_bytes(b'fixture-audio')
        fake=self.directory/'fake';fake.mkdir();(fake/'faster_whisper.py').write_text(FAKE_NATIVE)
        self.enterContext(patch.dict(os.environ,{'PYTHONPATH':str(fake)+os.pathsep+str(ROOT),
            'TMPDIR':str(self.directory),'ASR_TEST_MODE':'normal','XIAOBAI_ASR_OUTPUT_BYTES':'65536'}))
        self.enterContext(patch.object(local_asr,'locations',return_value=(Path(sys.executable),self.model)))
        self.events=[]
        self.enterContext(patch.object(local_asr.obs,'event',side_effect=lambda name,**fields:self.events.append((name,fields))))

    def test_fake_native_success_and_temp_cleanup(self):
        with patch('shared.db.tx',side_effect=AssertionError('ASR must not access SQL')):
            result=local_asr.transcribe(self.source,duration=2,timeout=5)
        self.assertTrue(result['ok'],result)
        self.assertEqual(result['text'],'hello world')
        self.assertFalse(list(self.directory.glob('local-asr-*')))
        self.assertNotIn('hello world',json.dumps(self.events))

    def test_timeout_kills_child_and_cleans_temp(self):
        os.environ['ASR_TEST_MODE']='sleep'
        result=local_asr.transcribe(self.source,duration=2,timeout=.3)
        self.assertEqual(result['error']['code'],'asr_timeout')
        self.assertLess(result['elapsed_sec'],3)
        self.assertFalse(list(self.directory.glob('local-asr-*')))

    def test_cancel_and_lease_loss_propagate(self):
        for exception in (Cancelled,LeaseLost):
            os.environ['ASR_TEST_MODE']='sleep'
            pid=self.directory/'pid';pid.unlink(missing_ok=True)
            os.environ['ASR_TEST_PID']=str(pid)
            def check():
                if pid.exists(): raise exception()
            with self.assertRaises(exception):
                local_asr.transcribe(self.source,duration=2,timeout=5,check=check)
            self.assertFalse(list(self.directory.glob('local-asr-*')))

    def test_memory_output_and_nan_are_explicit_failures(self):
        for mode in ('memory','output','nan'):
            os.environ['ASR_TEST_MODE']=mode
            result=local_asr.transcribe(self.source,duration=2,timeout=5)
            self.assertFalse(result['ok'],mode)
            self.assertEqual(result['error']['side_effect_state'],'none')
            self.assertFalse(result['error']['retryable'])
            self.assertTrue(self.events[-1][1]['reason'])

    def test_finite_inputs_rejected_before_spawn(self):
        with patch.object(local_asr.process,'run',side_effect=AssertionError('must not spawn')):
            for duration,timeout in [(float('nan'),2),(float('inf'),2),(2,float('nan')),(2,float('inf'))]:
                self.assertFalse(local_asr.transcribe(self.source,duration=duration,timeout=timeout)['ok'])

    def test_missing_model_is_not_silent_audio(self):
        (self.model/'model.bin').unlink()
        result=local_asr.transcribe(self.source,duration=2)
        self.assertEqual(result['error']['code'],'asr_unavailable')

    def test_segment_sanitization_keeps_valid_speech(self):
        rows=[{'start':0,'end':1,'text':'real speech'},
              {'start':float('nan'),'end':2,'text':'bad'},
              *({'start':i,'end':i+1,'text':'loop'} for i in range(1,5))]
        clean,text=_sanitize_whisper_segments(rows,max_duration_sec=6)
        self.assertEqual(text,'real speech');self.assertEqual(len(clean),1)

    def test_public_entry_uses_config_and_preserves_shorter_caller_budget(self):
        calls=[]
        def run(*args, **kwargs):
            calls.append(kwargs['timeout'])
            raise subprocess.TimeoutExpired(args[0],kwargs['timeout'])
        with patch.object(local_asr.process,'run',side_effect=run), patch.dict(os.environ,{
                'XIAOBAI_ASR_TIMEOUT_SECONDS':'90'}):
            for requested in (None,12,120):
                result=transcribe_audio_local(self.source,max_duration_sec=2,timeout_sec=requested)
                self.assertEqual(result['error']['code'],'asr_timeout')
        self.assertEqual(calls,[90,12,90])

    def test_parent_exit_terminates_child(self):
        request=self.directory/'request.json';output=self.directory/'output.json';pid=self.directory/'orphan-pid'
        request.write_text(json.dumps({'path':str(self.source),'model':str(self.model),'language':None,
            'parent_pid':0,'max_duration':10,'memory_bytes':4*1024**3,'cpu_threads':1,
            'output_bytes':65536,'segment_limit':10}))
        code='''import json,os,subprocess,sys,time
from pathlib import Path
p=Path(sys.argv[1]);r=json.loads(p.read_text());r['parent_pid']=os.getpid();p.write_text(json.dumps(r))
subprocess.Popen([sys.executable,sys.argv[2],str(p),sys.argv[3]],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
end=time.monotonic()+5
while not Path(sys.argv[4]).exists() and time.monotonic()<end:time.sleep(.01)
os._exit(0 if Path(sys.argv[4]).exists() else 1)
'''
        env={**os.environ,'ASR_TEST_MODE':'sleep','ASR_TEST_PID':str(pid)}
        subprocess.run([sys.executable,'-c',code,str(request),str(ROOT/'shared/local_asr_process.py'),str(output),str(pid)],env=env,check=True,timeout=10)
        process=int(pid.read_text());deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            status=Path(f'/proc/{process}/stat')
            if not status.exists() or status.read_text().split()[2]=='Z':break
            time.sleep(.02)
        else:
            os.kill(process,signal.SIGKILL);self.fail('ASR survived parent exit')
        self.assertFalse(output.exists())

    def test_landlock_model_read_only_and_sibling_denied(self):
        data=self.directory/'data';model=data/'models/asr-whisper-large-v3-turbo';model.mkdir(parents=True)
        (model/'model.bin').write_text('original');other=data/'models/private';other.mkdir();(other/'secret').write_text('private')
        work=self.directory/'work';work.mkdir()
        code='''import importlib.util,sys
from pathlib import Path
spec=importlib.util.spec_from_file_location('owner_exec',sys.argv[1]);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
m.restrict(Path(sys.argv[2]));assert Path(sys.argv[3]).read_text()=='original'
for path,mode in [(sys.argv[3],'w'),(sys.argv[4],'r')]:
 try:open(path,mode)
 except PermissionError:pass
 else:raise AssertionError('model grant escaped read-only exact root')
'''
        subprocess.run(['/usr/bin/python3','-c',code,str(ROOT/'experiments/video-agent/core/owner_exec.py'),str(work),str(model/'model.bin'),str(other/'secret')],
                       env={**os.environ,'XIAOBAI_DATA':str(data),'XIAOBAI_MEDIA_JOB_ID':''},check=True,timeout=10)


@unittest.skipUnless(os.getenv('ASR_REAL_TEST') == '1', 'requires explicitly staged fixed model/runtime')
class RealLocalAsr(unittest.TestCase):
    def setUp(self):
        self.root=ROOT/'.data/source-migration'
        self.runtime=self.root/'asr-deployment-test/bin/asr/bin/python'
        self.model=self.root/'asr-deployment-test/models/asr-whisper-large-v3-turbo'
        self.enterContext(patch.object(local_asr,'locations',return_value=(self.runtime,self.model)))
        self.enterContext(patch.dict(os.environ,{'XIAOBAI_ASR_MEMORY_BYTES':str(8*1024**3),
                                               'TMPDIR':str(self.root/'tmp')}))
        self.source=self.root/'asr-speech.wav'

    def test_real_fixed_model_speech_and_budget(self):
        result=local_asr.transcribe(self.source,duration=7,language='en',timeout=90)
        self.assertTrue(result['ok'],result)
        self.assertIn('fox',result['text'].lower())
        self.assertIn('speech',result['text'].lower())
        self.assertEqual(result['engine'],'faster-whisper/large-v3-turbo')
        self.assertLess(result['peak_rss_bytes'],8*1024**3)
        (self.root/'asr-real-result-final.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))

    def test_real_inference_inside_owner_landlock(self):
        with tempfile.TemporaryDirectory(dir=self.root/'tmp') as temporary:
            work=Path(temporary)
            import shutil
            shutil.copyfile(self.source,work/'speech.wav')
            code='''import importlib.util,json,sys
from pathlib import Path
spec=importlib.util.spec_from_file_location('owner_exec',sys.argv[1]);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
m.restrict(Path(sys.argv[2]))
from shared.local_asr import transcribe
r=transcribe(Path(sys.argv[2])/'speech.wav',language='en',duration=7,timeout=90)
assert r['ok'],r
assert 'fox' in r['text'].lower(),r
'''
            subprocess.run([str(ROOT/'.venv/bin/python'),'-c',code,
                str(ROOT/'experiments/video-agent/core/owner_exec.py'),str(work)],check=True,timeout=100,
                env={**os.environ,'XIAOBAI_DATA':str(self.root/'asr-deployment-test'),
                     'XIAOBAI_MEDIA_JOB_ID':'','TMPDIR':str(work),'PYTHONPATH':str(ROOT)})

    def test_real_parent_exit_terminates_loading_model(self):
        with tempfile.TemporaryDirectory(dir=self.root/'tmp') as temporary:
            request=Path(temporary)/'request.json';output=Path(temporary)/'result.json';pid=Path(temporary)/'pid'
            request.write_text(json.dumps({'path':str(self.source),'model':str(self.model),'language':'en',
                'parent_pid':0,'max_duration':600,'memory_bytes':8*1024**3,'cpu_threads':1,
                'output_bytes':1048576,'segment_limit':2000}))
            code='''import json,os,subprocess,sys,time
from pathlib import Path
p=Path(sys.argv[1]);r=json.loads(p.read_text());r['parent_pid']=os.getpid();p.write_text(json.dumps(r))
child=subprocess.Popen([sys.argv[2],sys.argv[3],str(p),sys.argv[4]],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
Path(sys.argv[5]).write_text(str(child.pid));time.sleep(2);assert child.poll() is None
os._exit(0)
'''
            subprocess.run([sys.executable,'-c',code,str(request),str(self.runtime),
                str(ROOT/'shared/local_asr_process.py'),str(output),str(pid)],check=True,timeout=10,
                env={**os.environ,'HF_HUB_OFFLINE':'1','OPENBLAS_NUM_THREADS':'1'})
            child=int(pid.read_text());deadline=time.monotonic()+3
            while time.monotonic()<deadline:
                status=Path(f'/proc/{child}/stat')
                if not status.exists() or status.read_text().split()[2]=='Z':break
                time.sleep(.02)
            else:
                os.kill(child,signal.SIGKILL);self.fail('native ASR survived parent exit')
            self.assertFalse(output.exists())

    def test_real_native_timeout_cancel_and_memory(self):
        self.assertEqual(local_asr.transcribe(self.source,duration=7,timeout=.2)['error']['code'],'asr_timeout')
        since=time.monotonic()
        def check():
            if time.monotonic()-since>.1:raise Cancelled()
        with self.assertRaises(Cancelled):local_asr.transcribe(self.source,duration=7,timeout=90,check=check)
        with patch.dict(os.environ,{'XIAOBAI_ASR_MEMORY_BYTES':str(512*1024**2)}):
            self.assertFalse(local_asr.transcribe(self.source,duration=7,timeout=20)['ok'])

    def test_real_child_output_limit(self):
        with tempfile.TemporaryDirectory(dir=self.root/'tmp') as folder:
            request=Path(folder)/'request.json';output=Path(folder)/'result.json'
            request.write_text(json.dumps({'path':str(self.source),'model':str(self.model),'language':'en',
                'parent_pid':os.getpid(),'max_duration':600,'memory_bytes':8*1024**3,'cpu_threads':1,
                'output_bytes':200,'segment_limit':2000}))
            result=subprocess.run([str(self.runtime),str(ROOT/'shared/local_asr_process.py'),str(request),str(output)],
                                  capture_output=True,timeout=90,env={**os.environ,'HF_HUB_OFFLINE':'1','OPENBLAS_NUM_THREADS':'1'})
            self.assertTrue(result.returncode!=0 or not json.loads(output.read_bytes())['ok'])
            self.assertTrue(not output.exists() or output.stat().st_size<=200)


@unittest.skipUnless(os.getenv('ASR_CHINESE_REAL_TEST') == '1', 'requires known private Chinese media fixture')
class ChineseLocalAsr(unittest.TestCase):
    setUp = RealLocalAsr.setUp

    def check_sample(self, name, duration):
        folder = self.root / 'asr-chinese-samples'
        source = folder / (name + '.wav')
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        expected = {
            'chinese-short': '01e7758f37ca01846ebce66710d78a621687f777e9ef62fd4b25a60001eb3e95',
            'chinese-long': 'aa0414f71634f9abd1fcf687aba74f850268f62fb7549d868f067cebab461c3a',
        }[name]
        self.assertEqual(digest, expected)
        outputs = self.root / 'asr-chinese-results'
        outputs.mkdir(mode=0o700, parents=True, exist_ok=True)
        measured = Path(tempfile.mkdtemp(prefix=name+'-', dir=outputs))
        target = measured / 'process-result.json'
        with DirectToolEvidence(self._testMethodName, {'execution_id': measured.name}) as evidence:
            result = evidence.call('transcribe_audio_local',
                lambda: transcribe_audio_local(source, max_duration_sec=duration),
                lambda value: {'result_category': 'completed' if value['ok'] else 'failed',
                    'result_count': len(value.get('segments', []))})
            # Preserve previous inference evidence; this is a new measured run.
            raw = json.dumps(result,ensure_ascii=False,separators=(',', ':')).encode()
            self.assertLessEqual(len(raw),8*1024**2,'ASR evidence exceeds report byte budget')
            with os.fdopen(os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'wb') as stream:
                stream.write(raw)
            print(json.dumps({'event':'asr.case_evidence','case':self._testMethodName,
                'execution_id':measured.name,'input_sha256':digest,'path':str(target),
                'actual_bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}),flush=True)
            self.assertTrue(result['ok'],result.get('error'))
            self.assertEqual(result['language'],'zh')
            self.assertLess(result['elapsed_sec'],90)
            self.assertLess(result['peak_rss_bytes'],8*1024**3)
            early=''.join(row['text'] for row in result['segments'] if row['start'] < 20)
            self.assertIn('你太没素质了',early)
            self.assertIn('让一追三',early)

            def route():
                self.assertEqual([row['name'] for row in evidence.calls], ['transcribe_audio_local'])
                self.assertEqual(result['engine'], 'faster-whisper/large-v3-turbo')
                return {'matched_count': len(evidence.calls), 'expected_count': 1}

            def duplicates():
                self.assertEqual(len(evidence.calls), 1)
                return {'submit_count': len(evidence.calls), 'expected_count': 1}

            def identity():
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), expected)
                self.assertTrue(self.runtime.is_file())
                self.assertTrue(self.model.is_dir())
                return {'matched_count': 3, 'expected_count': 3}

            evidence.assertion('dedicated_tools_first', route)
            evidence.assertion('no_duplicate_side_effects', duplicates)
            evidence.assertion('original_identity_preserved', identity)
        # Coverage assertions do not prove exact transcription or timestamp quality.
        print(json.dumps({'case': self._testMethodName, 'quality_status': 'needs_review',
            'scope': 'phrase_coverage_only_not_independent_manual_gold',
            'elapsed_ms': round(result['elapsed_sec'] * 1000),
            'peak_rss_bytes': result['peak_rss_bytes'], 'segments': len(result['segments'])}))
        return result

    def test_short_chinese_actual_speech(self):
        result=self.check_sample('chinese-short',12.096)
        self.assertIn('住一半',result['text'])

    def test_long_chinese_first_middle_and_tail_are_not_omitted(self):
        result=self.check_sample('chinese-long',109.876)
        self.assertGreater(len(result['text']),450)
        self.assertIn('海水过滤器',result['text'])
        tail=''.join(row['text'] for row in result['segments'] if row['start'] >= 105)
        self.assertIn('疯狂回家',tail)
        self.assertIn('启动',tail)
        self.assertGreater(result['segments'][-1]['end'],108)


if __name__=='__main__':unittest.main(verbosity=2)
