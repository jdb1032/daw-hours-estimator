"""Command-line entry point for the Pro Tools and Cakewalk work estimator."""

import argparse
import json
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from estimator import MixedProjectError, analyze, local_time


def duration(seconds):
    minutes, remainder = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02}:{remainder:02}'


def markdown(report, zone):
    result = report['estimate']
    coverage = report['coverage']
    sensitivity = report['sensitivity']
    durations = [row['total_seconds'] for row in sensitivity if row['total_seconds'] is not None]

    def timestamp(value):
        return local_time(value, zone).strftime('%Y-%m-%d %H:%M:%S')

    lines = [f"# {report['project']} retrospective activity estimate", '',
             f"Source folder `{report['source']}`. Project type {report['daw']}. Timezone `{report['timezone']}`.", '']
    if result['sessions']:
        lines.append(f"**Estimated time {duration(result['total_seconds'])}** across "
                     f"{len(result['sessions'])} sessions at a {result['gap_minutes']}-minute gap threshold.")
        if min(durations) == max(durations):
            lines.append('The tested gap settings with supported sessions produced the same total.')
        else:
            lines.append(f'Gap sensitivity {duration(min(durations))} to {duration(max(durations))}.')
        lines.append('Durations use hours:minutes:seconds.')
    else:
        lines.append('**Insufficient evidence to estimate a duration.**')
    lines += ['These are modeled intervals. Evidence grades describe the density and variety of supporting artifacts.', '',
              '## Evidence coverage', '',
              f"Scanned {coverage['files']} files including {coverage['roles'].get('backup', 0)} backups. "
              f"Found {coverage['duplicate_ptx'] + coverage['duplicate_cwp']} exact duplicate project files.",
              f"Found {coverage['bwf_files']} valid BWF origination timestamps, including "
              f"{coverage['bwf_near_write']} within five minutes of the matching file's local last-write time."]
    if report['daw'] == 'Cakewalk':
        roles = coverage['roles']
        lines.append(f"Found {roles.get('session_save', 0)} Cakewalk project files, {roles.get('audio', 0)} files "
                     f"inside Audio, and {roles.get('possible_export', 0) + roles.get('copied_export', 0)} "
                     'possible exports. Export detection is based on file location and timestamps.')
    copy = coverage['possible_copy_batch']
    if copy:
        lines.append(f"Possible copy or restore affecting {copy['files']} files created from "
                     f"{timestamp(copy['start'])} to {timestamp(copy['end'])}. The timeline uses last-write times.")
    lines += ['', '## Estimated sessions', '',
              '| Observed from | Observed through | Estimated duration | Evidence grade | Supporting batches |',
              '|---|---|---:|---|---|']
    labels = {'backup': 'backups', 'session_save': 'session saves', 'audio': 'audio', 'bounce': 'exports',
              'possible_export': 'possible exports', 'copied_export': 'possible copied exports'}
    for item in result['sessions']:
        roles = ', '.join(f'{count} {labels[role]}' for role, count in item['roles'].items())
        lines.append(f"| {timestamp(item['observed_start'])} | {timestamp(item['observed_end'])} | "
                     f"{duration(item['seconds'])} | {item['grade']} | {roles} |")
    lines += ['', '## Daily and weekly totals', '', '| Period | Estimated duration |', '|---|---:|']
    for period, seconds in list(result['daily_seconds'].items()) + list(result['weekly_seconds'].items()):
        lines.append(f'| {period} | {duration(seconds)} |')
    lines += ['', '## Activity with unknown duration', '', '| First event | Last event | Evidence |', '|---|---|---|']
    for item in result['unestimated_activity']:
        roles = ', '.join(dict.fromkeys(labels[report['batches'][index]['role']] for index in item['batches']))
        lines.append(f"| {timestamp(item['start'])} | {timestamp(item['end'])} | {roles} |")
    lines += ['', '## Gaps without session anchors', '',
              '| After | Before | Gap | Context-only batches inside gap |', '|---|---|---:|---:|']
    for gap in result['gaps']:
        lines.append(f"| {timestamp(gap['start'])} | {timestamp(gap['end'])} | {duration(gap['seconds'])} | "
                     f"{gap['context_batches']} |")
    lines += ['', '## Gap threshold sensitivity', '', '| Gap threshold | Sessions | Estimated duration |', '|---|---:|---:|']
    for row in sensitivity:
        lines.append(f"| {row['gap_minutes']} min | {row['sessions']} | "
                     f"{duration(row['total_seconds']) if row['sessions'] else 'Unknown'} |")
    if report['warnings']:
        lines += ['', '## Scan warnings', ''] + [f'- {warning}' for warning in report['warnings']]
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path, help='project folder to analyze read-only')
    parser.add_argument('--daw', choices=('Pro Tools', 'Cakewalk'), help='select the project type for a mixed folder')
    parser.add_argument('--gap-minutes', type=int, default=30)
    parser.add_argument('--lead-minutes', type=int, default=0)
    parser.add_argument('--tail-minutes', type=int, default=0)
    parser.add_argument('--timezone', help='IANA timezone if available, otherwise defaults to system local time')
    parser.add_argument('--markdown', type=Path, help='write a Markdown summary outside the project')
    parser.add_argument('--json', type=Path, help='write the full evidence report outside the project')
    args = parser.parse_args()
    root = args.folder.resolve()
    if not root.is_dir():
        parser.error(f'Project folder does not exist or is inaccessible: {root}')
    if args.gap_minutes < 1 or min(args.lead_minutes, args.tail_minutes) < 0:
        parser.error('The gap must be at least one minute and padding must be nonnegative.')
    zone = None
    if args.timezone:
        try:
            zone = ZoneInfo(args.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            parser.error(f'Timezone unavailable: {args.timezone}. Use system local time or install IANA timezone data.')
    outputs = [path.resolve() for path in (args.markdown, args.json) if path is not None]
    if any(path.is_relative_to(root) for path in outputs):
        parser.error('Report paths must be outside the project folder.')
    if len(outputs) != len(set(outputs)):
        parser.error('Use different paths for Markdown and JSON reports.')
    try:
        report = analyze(root, zone, args.gap_minutes, args.lead_minutes, args.tail_minutes, daw=args.daw)
    except MixedProjectError as error:
        parser.error(f'{error} Use --daw.')
    summary = markdown(report, zone)
    print(summary, end='')
    try:
        if args.markdown:
            args.markdown.write_text(summary, encoding='utf-8')
        if args.json:
            args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    except OSError as error:
        parser.exit(1, f'Could not write report: {error}\n')


if __name__ == '__main__':
    main()
