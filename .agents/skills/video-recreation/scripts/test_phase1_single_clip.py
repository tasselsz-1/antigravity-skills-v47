"""Offline regression tests for cloud_pipeline.py's phase-1 single-clip mode.

Run from any directory:
    python -m unittest discover -s <WORKSPACE_ROOT>/.agents/skills/video-recreation/scripts \
        -p test_phase1_single_clip.py -v

All media files are synthetic. ffmpeg, ffprobe, TransNetV2 and storyboard
rendering are mocked; no executable, model download or network is required.
The real clip selection, master creation, JSON serialization and phase-1
orchestration are exercised.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, redirect_stdout
import importlib
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.request


SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def load_pipeline():
    # Import the real sibling module, not a copied implementation.
    with mock.patch.object(socket, 'create_connection', side_effect=AssertionError('Network access forbidden')):
        with mock.patch.object(urllib.request, 'urlopen', side_effect=AssertionError('Network access forbidden')):
            return importlib.import_module('cloud_pipeline')


cp = load_pipeline()


class _Shot(dict):
    """Synthetic detector row with named and positional time coordinates."""

    def __init__(self, start, end):
        super().__init__(
            start_sec=start, end_sec=end,
            start=start, end=end,
            start_time=start, end_time=end,
            start_frame=round(start * 25), end_frame=round(end * 25),
        )

    def __getitem__(self, key):
        if isinstance(key, int):
            return (dict.__getitem__(self, 'start_sec'), dict.__getitem__(self, 'end_sec'))[key]
        return super().__getitem__(key)

    def __iter__(self):
        return iter((dict.__getitem__(self, 'start_sec'), dict.__getitem__(self, 'end_sec')))


class _DetectionRows(list):
    """Offline detector payload usable by list and metadata-envelope callers."""

    def __init__(self):
        super().__init__([_Shot(0.0, 180.0), _Shot(180.0, 360.0)])
        self.metadata = {
            'shots': self, 'scenes': self, 'segments': self,
            'fps': 25.0, 'duration_sec': 360.0,
            'shot_count': 2, 'total_frames': 9000,
        }

    def __getitem__(self, key):
        if isinstance(key, str):
            return self.metadata[key]
        return super().__getitem__(key)

    def get(self, key, default=None):
        return self.metadata.get(key, default)


class Phase1SingleClipTests(unittest.TestCase):
    EPISODE = '第01集'

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.root = (Path(self.temp) / 'project').resolve()
        self.raw = (self.root / '原视频' / 'source.ts').resolve()
        self.intermediate = (self.root / '中间文件' / '原片分析' / self.EPISODE).resolve()
        self.raw.parent.mkdir(parents=True)
        self.intermediate.mkdir(parents=True)
        self.raw.write_bytes(b'original-video-placeholder')
        self.clip = (self.intermediate / '单集切片_待切镜.mp4').resolve()
        self.commands = []
        self.fake_audio_codec = 'aac'

        index_dir = self.root / '中间文件' / '索引与制作记录'
        index_dir.mkdir(parents=True)
        (index_dir / '分集索引.json').write_text(
            json.dumps({'episodes': {self.EPISODE: {
                'source_video': str(self.raw),
                'start_sec': 720.0, 'end_sec': 1080.0,
                'source_range_sec': '720.0-1080.0s',
            }}}, ensure_ascii=False), encoding='utf-8',
        )
        self.stack.enter_context(mock.patch.object(
            socket, 'create_connection', side_effect=AssertionError('Network access forbidden')))
        self.stack.enter_context(mock.patch.object(
            socket.socket, 'connect', side_effect=AssertionError('Network access forbidden')))
        self.stack.enter_context(mock.patch.object(
            urllib.request, 'urlopen', side_effect=AssertionError('Network access forbidden')))
        # Pre-warm platform.uname() before patching subprocess.run (Windows calls `ver` via shell).
        cp.platform.uname()
        # Every subprocess must go through the fake, including unexpected ones.
        self.run_mock = self.stack.enter_context(mock.patch.object(
            cp.subprocess, 'run', side_effect=self.fake_subprocess))
        self.stack.enter_context(mock.patch.object(
            cp, 'resolve_ws_path', side_effect=lambda value: Path(value).resolve()))
        self.stack.enter_context(mock.patch.object(
            cp, '_resolve_episode_time_range', return_value=(720.0, 1080.0)))
        self.stdout = self.stack.enter_context(redirect_stdout(io.StringIO()))

    def fake_subprocess(self, command, *args, **kwargs):
        self.assertIsInstance(command, (list, tuple), 'Do not execute shell strings')
        command = [str(value) for value in command]
        self.commands.append(command)
        executable = Path(command[0]).name.lower()
        if executable in ('ffprobe', 'ffprobe.exe'):
            path = Path(command[-1]).resolve()
            duration = 1800.0 if path == self.raw else 360.0
            entries = command[command.index('-show_entries') + 1] if '-show_entries' in command else ''
            if entries == 'format=duration':
                stdout = str(duration) + '\n'
            elif entries == 'stream=codec_name':
                stdout = (self.fake_audio_codec + '\n') if self.fake_audio_codec else ''
            else:
                stdout = json.dumps({
                    'format': {'duration': str(duration)},
                    'streams': [{
                        'codec_type': 'video', 'codec_name': 'h264',
                        'width': 640, 'height': 360, 'r_frame_rate': '25/1',
                        'avg_frame_rate': '25/1', 'duration': str(duration),
                        'nb_frames': str(int(duration * 25)),
                    }],
                })
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr='')
        if executable in ('ffmpeg', 'ffmpeg.exe'):
            output = command[-1]
            self.assertFalse(output.startswith('-'), 'ffmpeg output must be a file')
            if output not in ('-', 'pipe:1'):
                path = Path(output.replace('%06d', '000001').replace('%05d', '00001').replace('%04d', '0001'))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'fake-media\x00' * 2048)
            return subprocess.CompletedProcess(command, 0, stdout='', stderr='')
        if executable in ('nvidia-smi', 'nvidia-smi.exe'):
            return subprocess.CompletedProcess(command, 0, stdout='Tesla T4\n', stderr='')
        raise AssertionError('Unexpected external command: {!r}'.format(command))

    def write_clip(self, start=720.0, end=1080.0, cfr=False):
        self.clip.write_bytes(b'clip-placeholder' * 2048)
        Path(str(self.clip) + '.clip_meta.json').write_text(json.dumps({
            'schema_version': 1, 'episode': self.EPISODE,
            'source_video': str(self.raw), 'clip_path': str(self.clip),
            'source_start_sec': start, 'source_end_sec': end,
            'duration_sec': end - start, 'clip_is_cfr': cfr,
            'stream_copy': not cfr,
        }), encoding='utf-8')
        return self.clip

    @staticmethod
    def option(command, name):
        return command[command.index(name) + 1]

    def ffmpeg_commands(self):
        return [command for command in self.commands
                if Path(command[0]).name.lower() in ('ffmpeg', 'ffmpeg.exe')]

    def prepare(self, reencode=False, audio_codec='aac'):
        self.fake_audio_codec = audio_codec
        args = argparse.Namespace(
            project_root=str(self.root), episode=self.EPISODE,
            source_video=str(self.raw), start_sec=720.0, end_sec=1080.0,
            skip_intro_sec=0.0, skip_outro_sec=0.0,
            output=str(self.clip), reencode_cfr=reencode, force=False,
        )
        cp.cmd_prepare_clip(args)
        self.assertTrue(self.clip.is_file())
        sidecar = Path(str(self.clip) + '.clip_meta.json')
        self.assertTrue(sidecar.is_file())
        return json.loads(sidecar.read_text(encoding='utf-8'))

    def test_fast_duration_uses_container_probe_without_frame_counting(self):
        self.run_mock.return_value = None
        self.run_mock.side_effect = lambda *a, **k: subprocess.CompletedProcess(
            a[0], 0, stdout=' 360.125\n', stderr='')
        with mock.patch.object(cp, 'probe_video') as fallback:
            self.assertEqual(cp._probe_video_duration_fast(self.raw), 360.125)
        fallback.assert_not_called()
        command = self.run_mock.call_args.args[0]
        self.assertNotIn('-count_frames', command)
        self.assertEqual(self.option(command, '-show_entries'), 'format=duration')
        self.assertEqual(self.run_mock.call_args.kwargs['timeout'], 15.0)
        self.assertTrue(self.run_mock.call_args.kwargs['check'])

    def test_fast_duration_empty_invalid_and_failed_probe_fall_back(self):
        failures = [
            '', 'not-a-duration', 'nan', 'inf', '0', '-1',
            OSError('ffprobe is unavailable'),
            subprocess.CalledProcessError(1, ['ffprobe']),
            subprocess.TimeoutExpired(['ffprobe'], 15.0),
        ]
        for failure in failures:
            with self.subTest(failure=repr(failure)):
                self.run_mock.reset_mock()
                if isinstance(failure, BaseException):
                    self.run_mock.side_effect = failure
                else:
                    self.run_mock.side_effect = None
                    self.run_mock.return_value = subprocess.CompletedProcess(
                        ['ffprobe'], 0, stdout=failure, stderr='')
                with mock.patch.object(cp, 'probe_video', return_value={'duration_sec': 359.75}) as fallback:
                    self.assertEqual(cp._probe_video_duration_fast(self.raw), 359.75)
                fallback.assert_called_once_with(self.raw)
                self.assertNotIn('-count_frames', self.run_mock.call_args.args[0])

    def test_fast_duration_rejects_invalid_fallback(self):
        self.run_mock.side_effect = OSError('missing ffprobe')
        for value in (None, 0, -1, float('nan'), float('inf')):
            with self.subTest(value=value):
                with mock.patch.object(cp, 'probe_video', return_value={'duration_sec': value}):
                    with self.assertRaises(ValueError):
                        cp._probe_video_duration_fast(self.raw)

    def test_prepare_ts_stream_copy_aac_adds_adtstoasc_and_writes_sidecar(self):
        with mock.patch.object(cp, '_run_transnetv2_shot_detection') as detector:
            metadata = self.prepare(audio_codec='aac')
        detector.assert_not_called()
        commands = self.ffmpeg_commands()
        self.assertEqual(len(commands), 1)
        command = commands[0]
        self.assertEqual(self.option(command, '-ss'), '720.000')
        self.assertEqual(self.option(command, '-t'), '360.000')
        self.assertEqual(self.option(command, '-c'), 'copy')
        self.assertEqual(self.option(command, '-bsf:a'), 'aac_adtstoasc')
        self.assertEqual(self.option(command, '-avoid_negative_ts'), 'make_zero')
        self.assertEqual(metadata['source_start_sec'], 720.0)
        self.assertEqual(metadata['source_end_sec'], 1080.0)
        self.assertIs(metadata['clip_is_cfr'], False)
        self.assertIs(metadata['stream_copy'], True)
        self.assertFalse(list(self.root.rglob('phase1_colab_done.json')))
        self.assertFalse(list(self.root.rglob('物理切点清单.json')))

    def test_prepare_ts_stream_copy_mp2_skips_aac_adtstoasc(self):
        metadata = self.prepare(audio_codec='mp2')
        command, = self.ffmpeg_commands()
        self.assertEqual(self.option(command, '-c'), 'copy')
        self.assertNotIn('-bsf:a', command)
        self.assertNotIn('aac_adtstoasc', command)
        self.assertEqual(self.option(command, '-avoid_negative_ts'), 'make_zero')
        self.assertIs(metadata['stream_copy'], True)

    def test_prepare_reencode_produces_25fps_cfr_metadata(self):
        metadata = self.prepare(reencode=True)
        command, = self.ffmpeg_commands()
        self.assertEqual(self.option(command, '-ss'), '720.000')
        self.assertEqual(self.option(command, '-t'), '360.000')
        self.assertEqual(self.option(command, '-vf'), 'fps=25')
        self.assertEqual(self.option(command, '-vsync'), 'cfr')
        self.assertEqual(self.option(command, '-c:v'), 'libx264')
        self.assertNotIn('copy', command)
        self.assertIs(metadata['clip_is_cfr'], True)
        self.assertIs(metadata['stream_copy'], False)

    def run_phase1(self, **overrides):
        def storyboard(json_path, output_dir, *args, **kwargs):
            self.assertTrue(Path(json_path).is_file())
            output_dir = Path(output_dir)
            output_dir.mkdir(parents=True, exist_ok=True)
            sheet = output_dir / 'storyboard_001.jpg'
            sheet.write_bytes(b'storyboard-placeholder' * 128)
            return {
                'status': 'OK', 'sheet_count': 1, 'shot_count': 2,
                'sheets': [str(sheet)], 'sheet_paths': [str(sheet)],
                'output_dir': str(output_dir), 'storyboard_dir': str(output_dir),
            }

        params = dict(
            project_dir=self.root, ep=self.EPISODE,
            start_sec=720.0, end_sec=1080.0,
            skip_intro_sec=0.0, skip_outro_sec=0.0,
            force_resplit=True,
        )
        params.update(overrides)
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(cp, 'is_colab_runtime', return_value=True))
            detector = stack.enter_context(mock.patch.object(
                cp, '_run_transnetv2_shot_detection', return_value=_DetectionRows()))
            sheets = stack.enter_context(mock.patch.object(
                cp, 'build_episode_storyboard_sheets', side_effect=storyboard))
            result = cp.run_phase1(**params)
        detector.assert_called_once()
        sheets.assert_called_once()
        self.assertIsInstance(result, dict)
        return result

    def physical_intervals(self):
        files = list(self.root.rglob('物理切点清单.json'))
        self.assertEqual(len(files), 1, 'Exactly one physical-shot manifest must be published')
        data = json.loads(files[0].read_text(encoding='utf-8-sig'))
        intervals = []

        def visit(value):
            if isinstance(value, dict):
                for start_key, end_key in (
                    ('start_sec', 'end_sec'), ('start', 'end'),
                    ('start_time', 'end_time'),
                ):
                    if start_key in value and end_key in value:
                        try:
                            intervals.append((float(value[start_key]), float(value[end_key])))
                        except (TypeError, ValueError):
                            pass
                        break
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)

        visit(data)
        self.assertTrue(intervals, 'Manifest must contain numeric physical-shot intervals')
        return files[0], intervals

    def assert_handshake(self, result):
        self.assertIn('done_marker', result)
        marker = Path(result['done_marker'])
        self.assertEqual(marker.name, 'phase1_colab_done.json')
        self.assertTrue(marker.is_file())
        payload = json.loads(marker.read_text(encoding='utf-8-sig'))
        self.assertIsInstance(payload, dict)
        self.assertEqual(payload.get('status'), 'PHASE1_COLAB_CPU_DONE')
        self.assertIs(payload.get('colab_cpu_verified'), True)
        self.assertIs(payload.get('colab_runtime_verified'), True)
        self.assertEqual(payload.get('episode'), self.EPISODE)
        self.assertEqual(payload.get('detector_engine'), 'TransNetV2')
        self.assertEqual(payload.get('shots_count'), 2)
        self.assertTrue(str(payload.get('utc_timestamp') or '').strip())

    def assert_master_seek(self, input_path, expected):
        target_resolved = Path(input_path).resolve()
        master_commands = [command for command in self.ffmpeg_commands()
                           if '-i' in command
                           and Path(self.option(command, '-i')).resolve() == target_resolved
                           and '-ss' in command]
        self.assertTrue(master_commands, 'The selected input must be used to create the CFR master')
        for command in master_commands:
            self.assertEqual(self.option(command, '-ss'), expected)
        return master_commands

    def test_explicit_clip_seeks_zero_and_publishes_absolute_timestamps(self):
        self.write_clip()
        result = self.run_phase1(source_clip=self.clip)
        self.assertIs(result['source_clip_mode'], True)
        self.assertEqual(result['clip_offset_sec'], 720.0)
        self.assertEqual(Path(result['source_clip_path']).resolve(), self.clip)
        self.assert_master_seek(self.clip, '0.000')
        for command in self.ffmpeg_commands():
            if '-ss' in command:
                self.assertNotEqual(self.option(command, '-ss'), '720.000')
        _, intervals = self.physical_intervals()
        self.assertEqual(min(start for start, _ in intervals), 720.0)
        self.assertEqual(max(end for _, end in intervals), 1080.0)
        self.assertTrue(all(720.0 <= start < end <= 1080.0 for start, end in intervals))
        self.assert_handshake(result)

    def test_matching_sidecar_is_automatically_selected(self):
        self.write_clip()
        result = self.run_phase1()  # Deliberately omit source_clip.
        self.assertIs(result['source_clip_mode'], True)
        self.assertEqual(result['clip_offset_sec'], 720.0)
        self.assertEqual(Path(result['source_clip_path']).resolve(), self.clip)
        self.assert_master_seek(self.clip, '0.000')
        _, intervals = self.physical_intervals()
        self.assertEqual(min(start for start, _ in intervals), 720.0)
        self.assertEqual(max(end for _, end in intervals), 1080.0)

    def test_mismatching_sidecar_is_ignored_and_original_is_used(self):
        self.write_clip(start=360.0, end=720.0)
        result = self.run_phase1()
        self.assertIs(result['source_clip_mode'], False)
        self.assertIsNone(result['source_clip_path'])
        self.assertIsNone(result['clip_offset_sec'])
        self.assert_master_seek(self.raw, '720.000')
        self.assertFalse(any('-i' in command and Path(self.option(command, '-i')).resolve() == self.clip
                             for command in self.ffmpeg_commands()))

    def test_explicit_zero_offset_is_not_replaced_by_sidecar_offset(self):
        self.write_clip(start=720.0, end=1080.0)
        result = self.run_phase1(source_clip=self.clip, clip_offset_sec=0.0)
        self.assertIs(result['source_clip_mode'], True)
        self.assertIsNotNone(result['clip_offset_sec'])
        self.assertEqual(result['clip_offset_sec'], 0.0)
        self.assert_master_seek(self.clip, '0.000')
        _, intervals = self.physical_intervals()
        self.assertEqual(min(start for start, _ in intervals), 0.0)
        self.assertEqual(max(end for _, end in intervals), 360.0)

    def test_classic_full_video_mode_keeps_absolute_start_seek(self):
        self.assertFalse(self.clip.exists())
        result = self.run_phase1()
        self.assertIs(result['source_clip_mode'], False)
        self.assertIsNone(result['source_clip_path'])
        self.assertIsNone(result['clip_offset_sec'])
        self.assert_master_seek(self.raw, '720.000')
        _, intervals = self.physical_intervals()
        self.assertEqual(min(start for start, _ in intervals), 720.0)
        self.assertEqual(max(end for _, end in intervals), 1080.0)
        self.assert_handshake(result)

    def test_zero_offset_configuration_without_or_fallback(self):
        self.write_clip()
        pipe = argparse.Namespace(intermediate_dir=self.intermediate, source_video=self.raw)
        cp._configure_episode_clip(pipe, 720.0, 1080.0, self.clip, 0.0)
        self.assertIs(pipe.source_clip_mode, True)
        self.assertEqual(pipe.clip_offset_sec, 0.0)
        self.assertEqual(pipe._clip_cache_signature['offset_sec'], 0.0)
        self.assertEqual(pipe.source_range, '0.0-360.0s')


if __name__ == '__main__':
    unittest.main(verbosity=2)
