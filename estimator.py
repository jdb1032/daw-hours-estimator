"""Read-only reconstruction of likely DAW project activity from surviving files."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, time, timedelta
from hashlib import file_digest
import os
import re
import stat
import struct
from pathlib import Path


MEDIA = {'.wav', '.wave', '.aif', '.aiff', '.flac', '.mp3', '.m4a', '.aac'}
WEAK_ROLES = {'render', 'ara', 'asset', 'possible_export', 'copied_export'}
BATCH_SECONDS = 60
MIN_SPAN_SECONDS = 120
BACKUP_ONLY_GAP_SECONDS = 12 * 60
EXPORT_TAIL_SECONDS = 15 * 60
VERSION = '0.2'
PROJECT_SUFFIXES = {'.ptx': 'Pro Tools', '.cwp': 'Cakewalk'}
REPORT_FILENAME = re.compile(r'(?:Pro Tools|Cakewalk) Work Hours Analysis(?: \(\d+\))?\.md', re.IGNORECASE)


class MixedProjectError(ValueError):
    pass


def project_daw(root):
    formats = {PROJECT_SUFFIXES[path.suffix.lower()] for path in root.iterdir()
               if path.suffix.lower() in PROJECT_SUFFIXES and path.is_file()}
    if len(formats) > 1:
        raise MixedProjectError('This folder contains both .cwp and .ptx files. Choose a project type.')
    return next(iter(formats), 'Pro Tools')


@dataclass
class Observation:
    path: str
    role: str
    size: int
    modified: float
    created: float | None
    bwf_origination: str | None = None
    duplicate_of: str | None = None


@dataclass
class Batch:
    start: float
    end: float
    role: str
    paths: list[str] = field(default_factory=list)


def file_role(relative, daw):
    suffix = relative.suffix.lower()
    folders = {part.casefold() for part in relative.parts[:-1]}
    if suffix in {'.wfm', '.tmp', '.lock', '.lnk'} or relative.name.startswith(('.', '~')):
        return 'ignored'
    if daw == 'Cakewalk':
        if suffix == '.cwp':
            return 'session_save'
        if suffix in MEDIA:
            if 'melodyne' in folders or 'audio files' in folders:
                return 'asset'
            return 'audio' if relative.parts[0].casefold() == 'audio' else 'possible_export'
        return 'asset'
    if suffix == '.ptx':
        if 'session file backups' in folders or '.bak.' in relative.name.lower():
            return 'backup'
        return 'session_save'
    if 'ara data' in folders:
        return 'ara'
    if 'rendered files' in folders:
        return 'render'
    if suffix in MEDIA:
        if folders & {'bounced files', 'bounces', 'mixes', 'exports'}:
            return 'bounce'
        if 'audio files' in folders:
            return 'audio'
    return 'asset'


def bwf_origination(path, file_size):
    """Read only a RIFF/BWF header. Origination is wall time with no timezone."""
    with path.open('rb') as stream:
        header = stream.read(12)
        if len(header) != 12 or header[:4] != b'RIFF' or header[8:] != b'WAVE':
            return None
        riff_end = min(file_size, int.from_bytes(header[4:8], 'little') + 8)
        # Bound header work even if an input declares many zero-length chunks.
        for _ in range(256):
            if stream.tell() + 8 > riff_end:
                return None
            chunk, size = struct.unpack('<4sI', stream.read(8))
            next_chunk = stream.tell() + size + size % 2
            if next_chunk > riff_end:
                return None
            if chunk == b'bext' and size >= 338:
                stream.seek(320, os.SEEK_CUR)
                try:
                    return datetime.strptime(stream.read(18).decode('ascii'), '%Y-%m-%d%H:%M:%S').isoformat()
                except ValueError:
                    return None
            stream.seek(next_chunk)
    return None


def scan(root, daw):
    observations = []
    warnings = []

    def record_error(error):
        warnings.append(str(error))

    def is_link(info):
        return stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )

    for directory, folders, files in os.walk(root, onerror=record_error, followlinks=False):
        directory = Path(directory)
        if directory != root and any(
            file_role((directory / name).relative_to(root), PROJECT_SUFFIXES[Path(name).suffix.lower()])
            == 'session_save' for name in files if Path(name).suffix.lower() in PROJECT_SUFFIXES
        ):
            folders.clear()
            warnings.append(f'Skipped nested project folder: {directory.relative_to(root)}')
            continue
        for name in folders[:]:
            try:
                if not is_link((directory / name).lstat()):
                    continue
                warnings.append(f'Skipped linked directory: {(directory / name).relative_to(root)}')
            except OSError as error:
                record_error(error)
            folders.remove(name)

        for name in files:
            if REPORT_FILENAME.fullmatch(name):
                continue
            path = directory / name
            relative = path.relative_to(root)
            try:
                info = path.lstat()
            except OSError as error:
                record_error(error)
                continue
            if is_link(info) or not stat.S_ISREG(info.st_mode):
                warnings.append(f'Skipped linked or nonregular file: {relative}')
                continue
            role = file_role(relative, daw)
            created = getattr(info, 'st_birthtime', None)
            if role == 'possible_export' and created is not None and created - info.st_mtime > 3600:
                role = 'copied_export'
            item = Observation(relative.as_posix(), role, info.st_size, info.st_mtime, created)
            observations.append(item)
            if path.suffix.lower() in {'.wav', '.wave'} and item.role in {
                'audio', 'bounce', 'render', 'possible_export', 'copied_export'
            }:
                try:
                    item.bwf_origination = bwf_origination(path, item.size)
                except (OSError, struct.error) as error:
                    record_error(error)

    # Only same-size project files can be exact duplicates. Prefer the earliest artifact.
    by_size = defaultdict(list)
    for item in observations:
        if item.role in {'session_save', 'backup'}:
            by_size[item.size].append(item)
    for candidates in by_size.values():
        if len(candidates) < 2:
            continue
        seen = {}
        for item in sorted(candidates, key=lambda item: (item.modified, item.role == 'backup', item.path)):
            try:
                with (root / item.path).open('rb') as stream:
                    digest = file_digest(stream, 'sha256').hexdigest()
            except OSError as error:
                record_error(error)
                continue
            item.duplicate_of = seen.get(digest)
            seen.setdefault(digest, item.path)
    return sorted(observations, key=lambda item: (item.modified, item.path)), sorted(warnings)


def detect_copy_batch(observations):
    creation = sorted(item.created for item in observations
                      if item.created is not None and item.created - item.modified > 3600)
    # Find the largest cohort of later creation times in a ten-minute window.
    start = best_start = best_count = 0
    for end, stamp in enumerate(creation):
        while stamp - creation[start] > 600:
            start += 1
        if end - start + 1 > best_count:
            best_start, best_count = start, end - start + 1
    if best_count >= 3 and best_count >= 0.6 * len(observations):
        return {'files': best_count, 'start': creation[best_start], 'end': creation[best_start + best_count - 1]}
    return None


def batch_observations(observations):
    by_role = defaultdict(list)
    for item in observations:
        if item.role == 'ignored' or item.duplicate_of is not None:
            continue
        batches = by_role[item.role]
        if batches and item.modified - batches[-1].start <= BATCH_SECONDS:
            batches[-1].end = item.modified
            batches[-1].paths.append(item.path)
        else:
            batches.append(Batch(item.modified, item.modified, item.role, [item.path]))
    return sorted((batch for batches in by_role.values() for batch in batches), key=lambda batch: batch.start)


def local_time(stamp, zone):
    return datetime.fromtimestamp(stamp, UTC).astimezone(zone)


def rollups(sessions, zone):
    days, weeks = Counter(), Counter()
    for session in sessions:
        cursor = session['start']
        while cursor < session['end']:
            day = local_time(cursor, zone).date()
            midnight = datetime.combine(day + timedelta(days=1), time.min, zone).timestamp()
            end = min(midnight, session['end'])
            year, week, _ = day.isocalendar()
            days[day.isoformat()] += end - cursor
            weeks[f'{year}-W{week:02}'] += end - cursor
            cursor = end
    return dict(days), dict(weeks)


def estimate(batches, gap_minutes, zone, lead_minutes=0, tail_minutes=0):
    gap_seconds = gap_minutes * 60
    anchors = [index for index, batch in enumerate(batches) if batch.role not in WEAK_ROLES]
    clusters = []
    for index in anchors:
        current = batches[index]
        if clusters:
            previous = batches[clusters[-1][-1]]
            limit = gap_seconds
            if current.role == previous.role == 'backup':
                limit = min(limit, BACKUP_ONLY_GAP_SECONDS)
            if current.start - previous.end <= limit:
                clusters[-1].append(index)
                continue
        clusters.append([index])

    # Exports may extend an existing cluster once. They never link core clusters.
    exports = [index for index, batch in enumerate(batches) if batch.role == 'possible_export']
    export_times = [batches[index].start for index in exports]
    for number, cluster in enumerate(clusters):
        end = max(batches[index].end for index in cluster)
        choice = bisect_right(export_times, end)
        if choice == len(exports):
            continue
        index = exports[choice]
        candidate = batches[index]
        if candidate.start - end > min(gap_seconds, EXPORT_TAIL_SECONDS):
            continue
        if number + 1 < len(clusters) and candidate.end >= batches[clusters[number + 1][0]].start:
            continue
        cluster.append(index)

    sessions, isolated = [], []
    cluster_bounds = [(batches[cluster[0]].start, max(batches[index].end for index in cluster))
                      for cluster in clusters]
    weak_indexes = [index for index, batch in enumerate(batches) if batch.role in WEAK_ROLES]
    weak_times = [batches[index].start for index in weak_indexes]
    used_exports = set()
    for number, cluster in enumerate(clusters):
        first, last = batches[cluster[0]], batches[cluster[-1]]
        observed_start, observed_end = cluster_bounds[number]
        if last.role == 'possible_export':
            used_exports.add(cluster[-1])
        if len(cluster) < 2 or last.start - first.start < MIN_SPAN_SECONDS:
            isolated.append({'start': observed_start, 'end': observed_end, 'batches': cluster})
            continue
        start = observed_start - lead_minutes * 60
        end = observed_end + tail_minutes * 60
        if number:
            previous_end = cluster_bounds[number - 1][1]
            start = max(start, (previous_end + observed_start) / 2)
        if number + 1 < len(clusters):
            following_start = cluster_bounds[number + 1][0]
            end = min(end, (observed_end + following_start) / 2)
        roles = Counter(batches[index].role for index in cluster)
        max_gap = max(batches[b].start - batches[a].end for a, b in zip(cluster, cluster[1:]))
        core_roles = {role for role in roles if role != 'possible_export'}
        core_count = len(cluster) - roles.get('possible_export', 0)
        non_backup_count = core_count - roles.get('backup', 0)
        if len(core_roles) >= 2 and core_count >= 4 and non_backup_count >= 2 and max_gap <= 15 * 60:
            grade = 'High'
        elif len(core_roles) >= 2 or (core_count >= 3 and core_roles != {'backup'}):
            grade = 'Medium'
        else:
            grade = 'Low'
        weak_batches = [index for index in weak_indexes[bisect_left(weak_times, observed_start):
                                                      bisect_right(weak_times, observed_end)]
                        if index not in used_exports]
        sessions.append({'start': start, 'end': end, 'observed_start': observed_start,
                         'observed_end': observed_end, 'seconds': end - start,
                         'roles': dict(roles), 'grade': grade,
                         'max_anchor_gap_seconds': max(0, max_gap),
                         'batches': cluster, 'corroborating_batches': weak_batches})

    covered_starts = [start for start, _ in cluster_bounds]
    for index in weak_indexes:
        batch = batches[index]
        if batch.role not in {'possible_export', 'copied_export'}:
            continue
        cluster_index = bisect_right(covered_starts, batch.start) - 1
        if cluster_index < 0 or batch.start > cluster_bounds[cluster_index][1]:
            isolated.append({'start': batch.start, 'end': batch.end, 'batches': [index]})
    isolated.sort(key=lambda item: item['start'])

    # Describe gaps from observed anchors, independent of inferred boundary padding.
    gaps = []
    for (_, end), (start, _) in zip(cluster_bounds, cluster_bounds[1:]):
        if start > end:
            gaps.append({'start': end, 'end': start, 'seconds': start - end,
                         'context_batches': bisect_left(weak_times, start) - bisect_right(weak_times, end)})
    days, weeks = rollups(sessions, zone)
    return {'gap_minutes': gap_minutes, 'total_seconds': sum(days.values()) if sessions else None,
            'sessions': sessions, 'unestimated_activity': isolated, 'gaps': gaps,
            'daily_seconds': days, 'weekly_seconds': weeks}


def analyze(root, zone=None, gap_minutes=30, lead_minutes=0, tail_minutes=0, daw=None):
    daw = daw or project_daw(root)
    observations, warnings = scan(root, daw)
    batches = batch_observations(observations)
    results = {gap: estimate(batches, gap, zone, lead_minutes, tail_minutes)
               for gap in sorted({15, gap_minutes, 45})}
    with_bwf = [item for item in observations if item.bwf_origination]
    matching_bwf = 0
    for item in with_bwf:
        wall_write = local_time(item.modified, zone).replace(tzinfo=None)
        if abs((wall_write - datetime.fromisoformat(item.bwf_origination)).total_seconds()) <= 300:
            matching_bwf += 1
    copy_batch = detect_copy_batch(observations)
    return {
        'version': VERSION, 'project': root.name, 'source': str(root), 'daw': daw,
        'timezone': str(zone) if zone else 'System local',
        'settings': {'lead_minutes': lead_minutes, 'tail_minutes': tail_minutes,
                     'batch_seconds': BATCH_SECONDS, 'min_span_seconds': MIN_SPAN_SECONDS,
                     'backup_only_gap_seconds': BACKUP_ONLY_GAP_SECONDS,
                     'possible_export_tail_seconds': EXPORT_TAIL_SECONDS},
        'coverage': {'files': len(observations), 'roles': dict(Counter(item.role for item in observations)),
                     'possible_copy_batch': copy_batch,
                     'bwf_files': len(with_bwf),
                     'bwf_near_write': matching_bwf,
                     'duplicate_ptx': sum(item.duplicate_of is not None and item.path.lower().endswith('.ptx')
                                          for item in observations),
                     'duplicate_cwp': sum(item.duplicate_of is not None and item.path.lower().endswith('.cwp')
                                          for item in observations)},
        'estimate': results[gap_minutes],
        'sensitivity': [{'gap_minutes': gap, 'total_seconds': result['total_seconds'],
                         'sessions': len(result['sessions'])} for gap, result in results.items()],
        'batches': [asdict(batch) for batch in batches],
        'observations': [asdict(item) for item in observations], 'warnings': warnings,
    }
