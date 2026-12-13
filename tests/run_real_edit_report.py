"""One owned cloud edit-script job exercising the shipped helper and report receipt."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

from shared import db, edit_runtime, media, workspace_projection
from shared.objects import ObjectStore
from shared.settings import DATA
from run_real_material_shoot import create_case, cleanup, wait_job
from run_real_v3_stage_matrix import finish_turn, wait_cleanup


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if os.getenv('XIAOBAI_RUN_REAL_EDIT_REPORT') != '1':
        raise RuntimeError('Real sandbox report acceptance requires targeted enablement')
    case = None; report = {'case': 'real_edit_report_bundle', 'passed': False}
    try:
        with tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='report-acceptance-') as folder:
            source = Path(folder) / 'independent-scene.mp4'
            subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
                '-i', 'color=c=orange:s=96x64:d=0.3', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(source)],
                capture_output=True, timeout=20, check=True)
            reference = ObjectStore().put(source); expected = source.stat().st_size
        case = create_case([])
        report['conversation_id'] = case['cid']
        logical = 'inputs/independent-scene.mp4'; manifest = {logical: reference}
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s AND lease=%s AND is_deleted=0',
                        (db.encode(manifest), case['cid'], case['lease']))
            workspace_projection.replace(cur, case['cid'], manifest)
        script = ("import edit_kit\n"
                  "source=edit_kit.require_input(suffix='independent-scene.mp4')\n"
                  "info=edit_kit.probe(source)\n"
                  "edit_kit.progress(0.5,'checking original input')\n"
                  "edit_kit.report({'input_bytes':info['size_bytes'],'width':info['width'],'height':info['height']})\n")
        submitted = media.submit(case['cid'], case['lease'], case['tid'], 'edit_script', '',
            {'language': 'python', 'code': script, 'title': '授权输入报告验收', 'output_target': 'report',
             'timeout_sec': 60, 'input_mode': 'selected', 'upload_ids': [], 'workspace_paths': [logical], 'expected_artifacts': []})
        report['job_id'] = submitted['job_id']
        # Persist the original identity before waiting; failure never submits it again.
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
        finish_turn(case, case['tid'])
        result = wait_job(submitted['job_id'], 240)
        if result['status'] != 'completed': raise RuntimeError('Original sandbox report job failed')
        actual = result['result'].get('execution_report')
        if actual != {'input_bytes': expected, 'width': 96, 'height': 64}:
            raise AssertionError('Sandbox report differs from actual input bytes/dimensions')
        wait_cleanup(submitted['job_id'], timeout=120)
        with db.tx() as cur:
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 2', (case['cid'],))
            if len(cur.fetchall()) != 1: raise AssertionError('Unexpected extra media job')
            cur.execute('SELECT pk_id FROM provider_attempts WHERE conversation_id=%s LIMIT 1', (case['cid'],))
            if cur.fetchone(): raise AssertionError('Unexpected generation provider request')
            cur.execute("SELECT kind FROM conversation_events WHERE conversation_id=%s AND kind='job.completed' LIMIT 2", (case['cid'],))
            if len(cur.fetchall()) != 1: raise AssertionError('Completion must be emitted once')
        report.update(passed=True, execution_report=actual, runner=edit_runtime.bundle()[1])
    except Exception as error:
        report.update(error_type=type(error).__name__, error=str(error)[:1000])
        raise
    finally:
        try:
            report['cleanup_complete'] = cleanup(case)
            if not report['cleanup_complete']:
                raise RuntimeError('Fixture cleanup deferred; original task retained for reconciliation')
        except Exception as error:
            report.update(passed=False, cleanup_complete=False, cleanup_error=type(error).__name__)
            raise
        finally:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
            print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == '__main__': main()
