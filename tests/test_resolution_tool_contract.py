"""Tool/CLI resolution contract; no SQL, model, provider or media execution."""
from contextlib import redirect_stderr
from copy import deepcopy
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'dsh-worker'))
sys.path.insert(0, str(ROOT / 'experiments/video-agent'))

from core import cli
from shared.errors import from_exception
from tools import BY_NAME, Tools, validate


class ResolutionToolContract(unittest.TestCase):
    def cli_value(self, name, value=None):
        command = ['cli', 'plan-init'] if name == 'plan_init' else ['cli', 'post-assemble', '--run-id', 'owned-fixture']
        if value is not None:
            command += ['--resolution', value]
        target = 'init_run_plan' if name == 'plan_init' else 'post_assemble'
        with patch.object(sys, 'argv', command), patch.object(cli, target, return_value={}) as action, \
                patch.object(cli, '_emit'), patch.object(cli, '_emit_plan'):
            cli.main()
        return action.call_args.kwargs['resolution' if name == 'plan_init' else 'profile_resolution']

    def test_declared_values_are_accepted_unchanged_by_actual_cli_parser(self):
        for name in ('plan_init', 'post_assemble'):
            schema = BY_NAME[name]
            self.assertEqual(schema['properties']['resolution']['enum'], ['480p', '720p', '1080p'])
            self.assertNotIn('resolution', schema['required'])
            for value in schema['properties']['resolution']['enum']:
                with self.subTest(tool=name, resolution=value):
                    args = {'resolution': value, **({'run_id': 'owned-fixture'} if name == 'post_assemble' else {})}
                    original = deepcopy(args)
                    validate(name, args)
                    self.assertEqual(args, original)
                    self.assertEqual(self.cli_value(name, value), value)

    def test_omission_keeps_distinct_original_cli_defaults(self):
        for name in ('plan_init', 'post_assemble'):
            args = {'run_id': 'owned-fixture'} if name == 'post_assemble' else {}
            validate(name, args)
            self.assertNotIn('resolution', args)
        self.assertEqual(self.cli_value('plan_init'), cli.DEFAULT_VIDEO_RESOLUTION)
        self.assertIsNone(self.cli_value('post_assemble'))

    def test_invalid_tool_values_stop_before_sql_or_cli_without_normalization(self):
        # Different plausible formats, types and unsupported sizes all fail before
        # the first runtime SQL fence; no particular live prompt is special-cased.
        for name in ('plan_init', 'post_assemble'):
            for value in ('1920x1080', '4K', '2160p', '720P', ' 720p ', '', 720, None, True):
                with self.subTest(tool=name, resolution=value):
                    args = {'resolution': value, **({'run_id': 'owned-fixture'} if name == 'post_assemble' else {})}
                    original = deepcopy(args)
                    with patch('tools.db.tx', side_effect=AssertionError('invalid input reached SQL')), \
                            patch('tools.run_cli', side_effect=AssertionError('invalid input reached CLI')):
                        with self.assertRaisesRegex(ValueError, 'resolution') as caught:
                            Tools.__new__(Tools)._call(name, args)
                    failure = from_exception(caught.exception)
                    self.assertEqual((failure.code, failure.phase, failure.side_effect_state),
                                     ('invalid_input', 'input_validation', 'none'))
                    self.assertEqual(args, original)

    def test_cli_rejects_unsupported_value_before_dispatch(self):
        for name, command, target in (
                ('plan_init', ['plan-init'], 'init_run_plan'),
                ('post_assemble', ['post-assemble', '--run-id', 'owned-fixture'], 'post_assemble')):
            with self.subTest(tool=name), patch.object(sys, 'argv', ['cli', *command, '--resolution', '2160p']), \
                    patch.object(cli, target) as action, redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    cli.main()
                self.assertEqual(caught.exception.code, 2)
                action.assert_not_called()


if __name__ == '__main__':
    unittest.main()
