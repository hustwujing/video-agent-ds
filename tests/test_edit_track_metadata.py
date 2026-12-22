"""Exercise the shipped helper on the saved file, without a cloud sandbox."""
import importlib.util
import tempfile
from pathlib import Path
import unittest

from real_video_edit import command


def helper():
    path = Path(__file__).resolve().parents[1] / 'edit-worker' / 'edit_kit.py'
    spec = importlib.util.spec_from_file_location('probe_helper',path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TrackMetadata(unittest.TestCase):
    def test_segment_filters_use_paired_cuts_and_keep_exact_audio_order(self):
        from real_video_edit import samples, verify
        kit = helper()
        self.assertIn('segment_filters',kit.api_reference()['functions'])
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'source.mp4'
            source.write_bytes(samples()['source.mp4'])
            for index, (cuts, rate) in enumerate((
                    ([(4,6),(0,2)],None), ([(4,5),(5,6),(0,2)],12), ([(0,1.5)],24),
                    ([(4,6),(0,2)],12), ([(4,6),(0,2)],24))):
                graph = kit.segment_filters(cuts,output_fps=rate)
                if rate:
                    self.assertLess(graph.index('fps='),graph.index('trim='))
                graph += ';[cutv]scale=320:180,drawbox=x=8:y=8:w=24:h=16:color=white:t=fill[v]'
                path = Path(folder) / f'edited-{index}.mp4'
                kit.run_ffmpeg(['-i',source,'-filter_complex_threads','1','-filter_complex',graph,
                                '-map','[v]','-map','[cuta]','-c:v','libx264','-threads','1','-bf','0',
                                '-pix_fmt','yuv420p','-c:a','aac',path],timeout=15)
                info = kit.probe(path,count_frames=True)
                duration = sum(end-start for start,end in cuts)
                self.assertEqual(info['decoded_video_frames'],(rate or 12)*duration)
                self.assertEqual(info['fps'],rate or 12)
                self.assertEqual(info['video_duration_seconds'],duration)
                self.assertEqual(info['audio_duration_seconds'],duration)
                if len(cuts)>1 and rate in (None,12):
                    self.assertEqual(verify(path.read_bytes())['audio_order_hz'],[880,440])
                if index == 0:
                    import numpy as np
                    decoded = command(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-map', '0:v:0',
                                       '-frames:v', '49', '-threads', '1', '-pix_fmt', 'rgb24',
                                       '-f', 'rawvideo', 'pipe:1'], path.read_bytes())
                    for frame in np.frombuffer(decoded, dtype=np.uint8).reshape(48, 180, 320, 3):
                        stats = kit.measure_mask(frame.min(axis=2) >= 200, box=(8, 8, 32, 24))
                        self.assertEqual(stats, dict(inside=384, missing_inside=0, outside=0, adjacent=0))

    def test_segment_filters_reject_unbounded_or_invalid_intervals(self):
        kit = helper()
        for rate in ('12;movie',True,0,-1,0.00001,241,float('nan'),float('inf'),10**400):
            with self.assertRaises(ValueError):
                kit.segment_filters([(0,1)],output_fps=rate)
        for cases in ([],[(0,1)]*9,iter([(0,1)]),[('0;movie',1)],[(1,0)],[(2,2)],[(0,1e-9)],
                      [(0,float('nan'))],[(0,float('inf'))],[(0,10**400)],[(False,1)],[(0,1,2)]):
            with self.assertRaises(ValueError):
                kit.segment_filters(cases)

    def test_container_duration_cannot_hide_short_audio_or_delay(self):
        kit = helper()
        with tempfile.TemporaryDirectory() as folder:
            for name, offset, length in [('full',0,4),('short',0,3.989),('late',.125,3.875),('silent',0,None)]:
                path = Path(folder) / (name+'.mp4')
                args = ['ffmpeg','-v','error','-f','lavfi','-i','color=s=64x64:r=12:d=4']
                if length:
                    args += ['-itsoffset',str(offset),'-f','lavfi','-i',
                             f'sine=sample_rate=48000:duration={length}','-c:a','aac']
                command(args+['-c:v','libx264','-threads','1','-bf','0',str(path)])
                info = kit.probe(path)
                self.assertIsNone(info['decoded_video_frames'])
                scanned = kit.probe(path, count_frames=True)
                self.assertEqual(scanned['decoded_video_frames'],48)
                self.assertEqual(scanned['pixel_format'],'yuv420p')
                self.assertEqual(scanned['audio_sample_rate'],48000 if length else None)
                self.assertEqual(scanned['audio_duration_seconds'],info['audio_duration_seconds'])
                self.assertEqual(info['video_duration_seconds'],4)
                self.assertEqual(info['video_start_seconds'],0)
                if name == 'late':
                    self.assertGreater(info['audio_start_seconds'],0)
                else:
                    self.assertEqual(info['duration_sec'],4)
                    self.assertEqual(info['audio_start_seconds'],0 if length else None)
                    self.assertEqual(info['audio_duration_seconds'],length)

    def test_missing_or_invalid_duration_is_unmeasured(self):
        kit = helper()
        for value in (None, 'N/A', '', '-10', 'inf', 'nan', []):
            self.assertIsNone(kit._track_seconds({'duration':value},'duration'))
            self.assertIsNone(kit._positive_int(value))
        for value in (True,0,'1'*100,'1.5','8,',{}):
            self.assertIsNone(kit._positive_int(value))
        self.assertIn('count_frames',kit.api_reference()['functions']['probe']['signature'])
        self.assertEqual(kit._track_seconds({'start_time':'-0.010'},'start_time'),-.01)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'broken.mp4'
            path.write_bytes(b'invalid fixture')
            with self.assertRaisesRegex(RuntimeError,'ffprobe exited with code'):
                kit.probe(path)


class MaskMeasurements(unittest.TestCase):
    def test_non_square_box_counts_edges_corners_holes_and_distant_pixels(self):
        import numpy as np
        kit = helper()
        mask = np.zeros((9, 15), dtype=bool)
        mask[2:6, 3:11] = True
        mask[3, 7] = False
        for x, y in [(2, 1), (6, 1), (11, 2), (2, 5), (7, 6), (14, 8)]:
            mask[y, x] = True
        original = mask.copy()
        expected = dict(inside=31, missing_inside=1, outside=6, adjacent=5)
        self.assertEqual(kit.measure_mask(mask, box=(3, 2, 11, 6)), expected)
        self.assertEqual(kit.measure_mask(mask.T, box=(2, 3, 6, 11)), expected)
        np.testing.assert_array_equal(mask, original)

    def test_border_is_clipped_but_the_requested_box_must_be_valid(self):
        import numpy as np
        kit = helper()
        mask = np.ones((3, 5), dtype=bool)
        self.assertEqual(kit.measure_mask(mask, box=(0, 0, 5, 3)),
                         dict(inside=15, missing_inside=0, adjacent=0, outside=0))
        self.assertEqual(kit.measure_mask(mask, box=(0, 0, 1, 1)),
                         dict(inside=1, missing_inside=0, adjacent=3, outside=14))
        for box in [(-1, 0, 1, 1), (0, 0, 6, 3), (3, 0, 3, 1), (0, 1, 1, 0),
                    (0, 0, 1, 4), (False, 0, 1, 2), (0, 0, 1.5, 2), (0, 1)]:
            with self.subTest(box=box), self.assertRaises(ValueError):
                kit.measure_mask(mask, box=box)

    def test_reject_implicit_thresholds_batches_and_unbounded_views(self):
        import numpy as np
        kit = helper()
        for mask in [None, np.zeros((2, 2), dtype=np.uint8), np.ones((2, 3, 4), dtype=bool),
                     np.broadcast_to(True, (4097, 4096)), np.zeros((0, 2), dtype=bool)]:
            with self.assertRaises(ValueError):
                kit.measure_mask(mask, box=(0, 0, 1, 1))
        api = kit.api_reference()
        self.assertIn('measure_mask', api['functions'])
        self.assertIn('edit_kit.measure_mask(', api['examples']['measure_mask'])
