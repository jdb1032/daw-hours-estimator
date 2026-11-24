"""Controlled project folders for the retrospective-estimation milestone."""

from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import shutil
import struct
import subprocess
import sys
import unittest

from analyze import duration
from estimator import MixedProjectError, analyze
from gui import analyze_and_save


START = datetime(2025, 12, 14, 9, tzinfo=UTC).timestamp()
FILES = {
    'Session File Backups/Test.bak.001.ptx': 5,
    'Session File Backups/Test.bak.002.ptx': 10,
    'Session File Backups/Test.bak.003.ptx': 15,
    'Audio Files/take.wav': 24,
    'Session File Backups/Test.bak.004.ptx': 30,
    'Session File Backups/Test.bak.005.ptx': 35,
    'Session File Backups/Test.bak.006.ptx': 40,
    'Bounced Files/mix.wav': 49,
    'Bounced Files/mix.mp3': 49,
    'Test.ptx': 52,
}


def set_creation_time(path, stamp):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    set_file_time = kernel.SetFileTime
    set_file_time.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 3
    set_file_time.restype = wintypes.BOOL
    ticks = (int(stamp) + 11_644_473_600) * 10_000_000
    creation = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
    with path.open('r+b') as stream:
        handle = msvcrt.get_osfhandle(stream.fileno())
        if not set_file_time(handle, ctypes.byref(creation), None, None):
            raise ctypes.WinError(ctypes.get_last_error())


def write_artifact(root, relative, stamp, contents=None):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents if contents is not None else relative.encode('ascii'))
    os.utime(path, (stamp, stamp))
    if os.name == 'nt':
        set_creation_time(path, stamp)
    return path


class EstimatorTest(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(TemporaryDirectory())
        self.root = Path(self.folder)

    def test_original_copied_rotated_and_sparse_folders(self):
        original = self.root / 'original'
        rotated = self.root / 'rotated'
        copied = self.root / 'copied'
        sparse = self.root / 'sparse'
        for relative, minute in FILES.items():
            stamp = START + minute * 60
            write_artifact(original, relative, stamp)
            if minute >= 24:
                write_artifact(rotated, relative, stamp)
        write_artifact(sparse, 'Test.ptx', START + 52 * 60)
        shutil.copytree(original, copied)
        if os.name == 'nt':
            for relative in FILES:
                set_creation_time(copied / relative, START + 2 * 86400)

        known_work = 55 * 60
        for case, expected in [(original, 47 * 60), (copied, 47 * 60),
                               (rotated, 28 * 60), (sparse, None)]:
            with self.subTest(case=case.name):
                result = analyze(case, UTC)
                total = result['estimate']['total_seconds']
                self.assertEqual(total, expected)
                if os.name == 'nt':
                    self.assertEqual(bool(result['coverage']['possible_copy_batch']), case == copied)
                if total is None:
                    self.assertEqual(len(result['estimate']['unestimated_activity']), 1)
                    print(f'{case.name}: duration unknown')
                else:
                    self.assertEqual(len(result['estimate']['sessions']), 1)
                    print(f'{case.name}: {duration(total)}, short of known block by {duration(known_work - total)}')
        self.assertEqual(len([b for b in analyze(original, UTC)['batches'] if b['role'] == 'bounce']), 1)

    def test_gap_sensitivity_and_midnight_rollup(self):
        midnight = datetime(2025, 12, 15, tzinfo=UTC).timestamp()
        for minute in [-15, -5, 5, 30]:
            write_artifact(self.root, f'Audio Files/take{minute}.wav', midnight + minute * 60)
        result = analyze(self.root, UTC)
        self.assertEqual([row['total_seconds'] for row in result['sensitivity']], [1200, 2700, 2700])
        self.assertEqual(result['estimate']['daily_seconds'], {'2025-12-14': 900, '2025-12-15': 1800})
        self.assertEqual(result['estimate']['weekly_seconds'], {'2025-W50': 900, '2025-W51': 1800})

    def test_automatic_artifacts_and_identical_backups_cannot_bridge_a_gap(self):
        for minute in [0, 5, 25, 30]:
            write_artifact(self.root, f'Session File Backups/{minute}.ptx', START + minute * 60)
        write_artifact(self.root, 'ARA Data/cache', START + 15 * 60)
        write_artifact(self.root, 'Session File Backups/duplicate.ptx', START + 20 * 60,
                       b'Session File Backups/5.ptx')
        result = analyze(self.root, UTC, lead_minutes=20, tail_minutes=20)
        first, second = result['estimate']['sessions']
        self.assertLessEqual(first['end'], second['start'])
        self.assertEqual(first['grade'], 'Low')
        self.assertEqual(result['coverage']['duplicate_ptx'], 1)
        self.assertEqual(result['estimate']['gaps'][0]['seconds'], 20 * 60)
        self.assertEqual(result['estimate']['gaps'][0]['context_batches'], 1)

    def test_cli_exports_and_protects_project_folder(self):
        root = self.root / 'project'
        raw = bytes(320) + b'2025-12-1409:00:00'
        chunk = struct.pack('<4sI', b'bext', len(raw)) + raw
        wav = struct.pack('<4sI4s', b'RIFF', len(chunk) + 4, b'WAVE') + chunk
        audio = write_artifact(root, 'Audio Files/take.wav', START, wav)
        before = audio.stat()
        destination = self.root / 'report.json'
        cli = [sys.executable, '-B', str(Path(__file__).with_name('analyze.py')), str(root)]
        subprocess.run(cli + ['--json', str(destination)], check=True, capture_output=True)
        report = json.loads(destination.read_text(encoding='utf-8'))
        self.assertEqual(report['coverage']['bwf_files'], 1)
        self.assertIsNone(report['estimate']['total_seconds'])
        rejected = subprocess.run(cli + ['--json', str(root / 'report.json')], capture_output=True)
        self.assertEqual(rejected.returncode, 2)
        self.assertFalse((root / 'report.json').exists())
        self.assertEqual(audio.read_bytes(), wav)
        self.assertEqual(audio.stat().st_mtime_ns, before.st_mtime_ns)

    def test_gui_saves_in_project_and_preserves_earlier_reports(self):
        for relative, minute in FILES.items():
            write_artifact(self.root, relative, START + minute * 60)

        first, first_estimate = analyze_and_save(self.root)
        second, second_estimate = analyze_and_save(self.root)

        self.assertEqual(first, self.root / 'Pro Tools Work Hours Analysis.md')
        self.assertEqual(second, self.root / 'Pro Tools Work Hours Analysis (2).md')
        self.assertEqual(first_estimate['total_seconds'], 47 * 60)
        self.assertEqual(first_estimate, second_estimate)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertIn('Estimated time 0:47:00', second.read_text(encoding='utf-8'))

    def test_cakewalk_exports_extend_but_do_not_link_sessions(self):
        for filename, minute in {
            'Project.CWP': 0, 'Audio/Take 1.wav': 5, 'Audio/Take 2.wav': 5,
            'Mix.wav': 10, 'Final Masters/Preview.mp3': 23, 'Final Masters/Final.wav': 40,
            'Audio/Take 3.wav': 44, 'Final Masters/Cutdown.wav': 50,
            'Nested/Other.cwp': 29, 'Nested/Audio/Other.wav': 30,
        }.items():
            write_artifact(self.root, filename, START + minute * 60)
        result = analyze(self.root, UTC)
        self.assertEqual(result['daw'], 'Cakewalk')
        self.assertEqual([s['seconds'] for s in result['estimate']['sessions']], [600, 360])
        self.assertEqual(result['coverage']['roles']['audio'], 3)
        self.assertEqual(result['coverage']['roles']['possible_export'], 4)
        self.assertEqual(len(result['estimate']['unestimated_activity']), 2)
        self.assertIn('Skipped nested project folder: Nested', result['warnings'])
        report, _ = analyze_and_save(self.root)
        self.assertEqual(report.name, 'Cakewalk Work Hours Analysis.md')
        self.assertEqual(analyze(self.root, UTC), result)

    def test_cakewalk_lone_save_and_mixed_selection(self):
        write_artifact(self.root, 'Project.cwp', START)
        self.assertIsNone(analyze(self.root, UTC)['estimate']['total_seconds'])
        write_artifact(self.root, 'Session.ptx', START)
        with self.assertRaises(MixedProjectError):
            analyze(self.root, UTC)
        for daw in ('Cakewalk', 'Pro Tools'):
            result = analyze(self.root, UTC, daw=daw)
            self.assertEqual(result['coverage']['roles']['session_save'], 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
