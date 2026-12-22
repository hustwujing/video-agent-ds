"""Exercise plan selection, review and preview without a CLI, provider or live storage."""
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from shared import workspace
from shared.objects import WORKSPACE
from test_direct_takes import ROOT, fixture, state, update

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'experiments/video-agent'), *sys.path]):
    from core import orchestrator, video_read


URL = 'https://upstream.invalid/result?private=never'


def versions(route):
    data = state()
    data['script_doc'] = {'title': '工作室'}
    group = 'video_shots' if route == 'ark-video' else 'design_image_stage'
    data, files = update(data, *fixture(data, route))
    data[group][0]['status'] = 'pending_repair'
    return update(data, *fixture(data, route, jid='5'*32), files)


class LocalTakes(unittest.TestCase):
    def setUp(self):
        for target in ('subprocess.Popen', 'urllib.request.urlopen', 'shared.business.run_cli'):
            self.enterContext(patch(target, side_effect=AssertionError(target)))

    def test_both_roles_select_platform_original(self):
        for route, target, group, field in (('ark-image', 'd', 'design_image_stage', 'local_path'),
                                            ('ark-video', 's', 'video_shots', 'generated_local_path')):
            data, files = versions(route)
            row = data[group][0]
            take = row['takes'][0]
            row.update(result_url=URL)
            take.update(result_url=URL)
            if group == 'design_image_stage':
                ref = dict(stage_ref='design:d', uploaded_url=URL, cloud_asset_id=URL)
                data['video_shots'][0]['ref_images'] = [ref]
            for choice in ({'take_id':take['take_id']}, {'version':1}, {'take_index':0}):
                args = dict(stage='select_take', payload=dict(target_id=target, **choice))
                workspace.require_take_selection(ROOT, files, data, args)
                orchestrator._apply_patch_stage_in_memory(data, {}, **args)
                self.assertEqual(row[field], take['local_path'])
                self.assertEqual(row['task_id'], take['task_id'])
                self.assertIsNone(row['result_url'])
            if group == 'design_image_stage':
                self.assertEqual(ref, dict(stage_ref='design:d', local_path=take['local_path']))
            else:
                self.assertEqual(workspace.video_names(ROOT, files, data, target), {'runs/run/generated/s_v1.mp4'})

    def test_every_batch_choice_checks_file_and_exact_identity(self):
        data, files = versions('ark-video')
        row = data['video_shots'][0]
        first = row['takes'][0]
        name = first['local_path'].removeprefix(WORKSPACE+'/')
        operations = [dict(stage='select_take', payload=dict(shot_id='s', version=i)) for i in (1, 2)]
        args = dict(stage='batch', payload={'operations':operations})
        workspace.require_take_selection(ROOT, files, data, args)
        for bad in ({}, {name:dict(files[name], size=3)}, {name:dict(files[name], sha256='a'*64)}):
            with self.assertRaises(ValueError):
                workspace.require_take_selection(ROOT, {k:v for k,v in files.items() if k != name}|bad, data, args)
        for change in (dict(task_id='unknown'), dict(asset_id='f'*32), dict(media_job_id='a'*32),
                       dict(local_path=URL), dict(local_path=row['generated_local_path']), dict(version=True)):
            with self.subTest(field=list(change)), patch.dict(first, change), self.assertRaises(ValueError):
                workspace.require_take_selection(ROOT, files, data, args)

    def test_view_does_not_offer_provider_fallback(self):
        for route, group in (('ark-image','design_image_stage'), ('ark-video','video_shots')):
            data, files = versions(route)
            row = data[group][0]
            data.update(updream_project_url=URL, updream_project_id='old-account',
                        post_outputs=[dict(audit_refs=[['example',URL]])])
            row.update(result_url=URL, ref_images=[dict(uploaded_url=URL, cloud_asset_id=URL)])
            for take in row['takes']:
                take.update(result_url=URL, node_id='old-account', ref_images=row['ref_images'])
            second = row['takes'][1]
            before = deepcopy(data)
            view = orchestrator.build_ui_view(data, available=lambda path: path == second['local_path'])
            self.assertEqual(data, before)
            self.assertNotIn('old-account', repr(view))
            self.assertNotIn(URL, repr(view))
            active = next(a for a in view['artifacts'] if a.get('takes'))
            self.assertIsNone(active['takes'][0]['local_path'])
            self.assertEqual(active['takes'][1]['asset_id'], second['asset_id'])
            self.assertEqual(active['local_path'], second['local_path'])

    def test_missing_result_does_not_read_original_clip(self):
        data, files = versions('ark-video')
        row = data['video_shots'][0]
        root = Path(self.enterContext(TemporaryDirectory()))
        source = root/'original.mp4'
        source.write_bytes(b'original')
        name = 'runs/run/generated/s_v2.mp4'
        clip = root/name
        clip.parent.mkdir(parents=True)
        row.update(source_clip_local=str(source), result_url=URL, uploaded_clip_url=URL)
        row['takes'][1]['local_path'] = row['generated_local_path'] = str(clip)
        with self.assertRaises(ValueError):
            workspace.video_names(root, {}, data, 's')
        files['original.mp4'] = {'size': 8, 'sha256': 'a'*64}
        self.assertEqual(workspace.video_names(root, files, data, 's'), {name})
        self.assertEqual(workspace.video_names(root, files, data, 'generated:s'), {name})
        self.assertEqual(workspace.video_names(root, files, data, 'original:s'), {'original.mp4'})
        with patch.dict(row, task_id='other'), self.assertRaises(ValueError):
            workspace.video_names(root, files, data, 's')
        with patch.object(video_read, 'load_run_state', return_value=data):
            for mode in ('auto', 'generated'):
                with self.assertRaises(FileNotFoundError):
                    video_read._resolve_video_target('run','s', mode)
            self.assertEqual(video_read._resolve_video_target('run','s','source')[0], source)
            clip.write_bytes(b'generated')
            path, ctx = video_read._resolve_video_target('run','s')
            self.assertEqual(path, clip)
            self.assertNotIn(URL, repr(ctx))
            row.update(active_take_index=0)
            with self.assertRaises(ValueError):
                workspace.video_names(root, files, data, 's')
            with self.assertRaises(ValueError):
                video_read._resolve_video_target('run','s')

    def test_audit_accepts_local_files_only(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        image = root/'ref.png'
        image.write_bytes(b'reference')
        sources = orchestrator.audit_ref_sources([dict(ref_images=[
            dict(uploaded_url=URL, cloud_asset_id=URL), dict(owner_name='图',local_path=str(image))])])
        self.assertEqual(sources, [('图', str(image))])
        errors = []
        selected = video_read._prepare_audit_images(sources+[('外链', URL)], root, errors)
        self.assertEqual(selected, [('图', image)])
        self.assertEqual(len(errors), 1)
        self.assertNotIn(URL, repr(errors))
        with patch.object(video_read, 'get_upload', return_value=dict(local_path='', uploaded_url=URL)):
            with self.assertRaises(FileNotFoundError):
                video_read._resolve_video_target(None, 'upload:missing')


class PlatformIdentity(unittest.TestCase):
    def test_conversation_instead_of_external_project(self):
        import os
        from shared import script_confirmation

        with TemporaryDirectory() as folder, patch.object(orchestrator, 'RUNS_ROOT', Path(folder)), \
                patch.dict(os.environ, VIDEO_AGENT_UPDREAM_PROJECT_ID='not-used',
                           VIDEO_AGENT_UPDREAM_PROJECT_URL=URL):
            data = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1, conversation_id='c'*32)
            run = data['run_id']
            for row in (data, orchestrator.build_ui_view(data), orchestrator.list_runs()[0]):
                self.assertEqual(row['conversation_id'], 'c'*32)
                self.assertFalse(any(k.startswith('updream_project') for k in row))
            with self.assertRaisesRegex(ValueError, 'Unsupported patch stage'):
                orchestrator.patch_run_stage(run, 'updream_project', {'conversation_id':'a'*32})
            with self.assertRaisesRegex(ValueError, 'Unsupported patch stage'):
                orchestrator.patch_run_stage(run, 'batch', {'operations': [
                    dict(stage='design_outputs', payload=dict(d={'result_url': URL}))]})
            self.assertEqual(orchestrator.load_run_state(run)['conversation_id'], 'c'*32)
            prepared = script_confirmation.prepare(data)
            source = dict(run_id=run, conversation_id='c'*32, hash=prepared['content_hash'],
                          version=prepared['plan_version'])
            script_confirmation.existing_brief(data, source, '保持剧本')
            for change in (dict(run_id='other'), dict(conversation_id='a'*32), dict(hash='x'*64)):
                with self.assertRaises(ValueError):
                    script_confirmation.existing_brief(data, dict(source, **change), '保持剧本')

    def test_group_keeps_five_platform_images_including_large_png(self):
        import subprocess

        with TemporaryDirectory() as folder, patch('urllib.request.urlopen', side_effect=AssertionError):
            root = Path(folder)
            png = subprocess.check_output(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=64x64',
                                           '-frames:v', '1', '-f', 'image2pipe', '-c:v', 'png', '-'], timeout=10)
            refs = []
            labels = ['钟离', '胡桃', '剧场舞台', '魈', '芙宁娜']
            for i, label in enumerate(labels):
                path = root/f'{i}.png'
                path.write_bytes(png + (bytes(4 * 1024 * 1024) if i == 4 else b''))
                refs.append(dict(owner_name=label, local_path=str(path)))
            sources = orchestrator.audit_ref_sources([dict(ref_images=refs)])
            errors = []
            files = video_read._prepare_audit_images(sources, root, errors)
            self.assertEqual(errors, [])
            self.assertEqual([label for label, _ in files], labels)
            self.assertEqual(files[-1][1].suffix, '.jpg')
            self.assertLess(files[-1][1].stat().st_size, 4 * 1024 * 1024)

    def test_review_inline_bytes_are_local_even_if_reference_missing(self):
        import base64
        import subprocess

        with TemporaryDirectory() as folder, patch.object(orchestrator, 'RUNS_ROOT', Path(folder)), \
                patch('urllib.request.urlopen', side_effect=AssertionError):
            root = Path(folder)
            data = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1)
            shot = data['video_shots'][0]
            clip = root/'clip.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=160x120:d=2:r=24',
                            '-an','-c:v','libx264','-preset','ultrafast',str(clip)], check=True, timeout=15)
            hero, stage = root/'hero.png', root/'stage.png'
            for path, color in ((hero, 'red'), (stage, 'blue')):
                subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'color={color}:s=64x64',
                                '-frames:v', '1', str(path)], check=True, timeout=10)
            for missing, enabled in ((False, True), (True, True), (False, False)):
                shot.update(generated_local_path=str(clip), ref_images=[
                    dict(owner_name='胡桃', local_path=None if missing else str(hero), uploaded_url=URL),
                    dict(owner_name='剧场舞台', local_path=str(stage))])
                orchestrator.save_run_state(data)
                with patch.object(video_read, '_shared_vision', return_value='{"verdict":"pass"}') as gateway:
                    report = video_read.read_video(shot['shot_id'], data['run_id'],
                                                   include_refs=enabled, provider=video_read.VIDEO_ENGINE)
                self.assertEqual(report['engine'], video_read.VIDEO_ENGINE)
                parts = gateway.call_args.args[0][0]['content']
                self.assertNotIn(URL, repr(parts))
                videos = [p['video_url']['url'] for p in parts if p['type'] == 'video_url']
                self.assertEqual(videos, ['data:video/mp4;base64,'+base64.b64encode(clip.read_bytes()).decode()])
                images = [base64.b64decode(p['image_url']['url'].split(',',1)[1])
                          for p in parts if p['type'] == 'image_url']
                expected = [stage.read_bytes()] if missing else [hero.read_bytes(), stage.read_bytes()]
                self.assertEqual(images, expected if enabled else [])
                self.assertIsNone(report['audio_and_lipsync']['matches_expected_dialogue'])
