"""Publish a complete immutable generation, making it visible only after upload."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile
from bundle_format import (MAX_PACK_BYTES, MAX_TRAINER_BYTES, check_json_exclusion,
                           load_metadata, resolve_json_validation, safe_path, sha256)

REPOSITORY = 'Pharaoh2k/PSX-Cheats'


def check_json_trainers(folder, packs, entries, report):
    # The publish command can receive prebuilt assets from an older build.
    records = load_metadata(Path(__file__).resolve().parents[1])
    expected, aliases, seen = {}, {}, set()

    def unique_key(row):
        key = row['sourceId'] + '/' + safe_path(row['entry'])
        if key in seen:
            raise ValueError('Duplicate JSON source: ' + key)
        seen.add(key)
        return key

    paths = set()
    for row in entries:
        path = safe_path(row['path']).casefold()
        identity = (row['kind'], path)
        if identity in paths:
            raise ValueError('Repeated catalogue path: ' + path)
        paths.add(identity)
        logical = path.endswith('.json')
        archived = row['entry'].lower().endswith('.json')
        if not (logical or archived):
            continue
        identity = (row['packId'], row['entry'])
        if logical != archived or row['kind'] != 'trainer' or identity in expected:
            raise ValueError('Invalid JSON catalogue row: ' + row['entry'])
        unique_key(row)
        expected[identity] = row
    for row in report['excluded']:
        if row['entry'].lower().endswith('.json'):
            key = unique_key(row)
            digest = row.get('sha256')
            reason = row.get('reason')
            if (not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)
                    or not isinstance(reason, str) or not reason.strip()):
                raise ValueError('JSON validation missing for exclusion: ' + key)
            record = records.get(key)
            if isinstance(record, dict) and record.get('sha256') == digest:
                check_json_exclusion(key, digest, reason, record)
    for row in report['aliases']:
        if row['entry'].lower().endswith('.json') or row['canonicalEntry'].lower().endswith('.json'):
            if not row['entry'].lower().endswith('.json'):
                raise ValueError('Invalid JSON alias: ' + row['entry'])
            canonical = row['sourceId'] + '/' + row['canonicalEntry']
            aliases.setdefault(canonical, []).append(unique_key(row))

    partial_trainers = unavailable_mods = 0
    for pack in packs:
        if pack['kind'] != 'trainer':
            continue
        with zipfile.ZipFile(folder / pack['file']) as archive:
            for item in archive.infolist():
                if not item.filename.lower().endswith('.json'):
                    continue
                key = pack['sourceId'] + '/' + item.filename
                row = expected.pop((pack['id'], item.filename), None)
                if (not row or row['sourceId'] != pack['sourceId'] or type(row['length']) is not int
                        or row['length'] != item.file_size or not 0 < item.file_size <= MAX_TRAINER_BYTES):
                    raise ValueError('JSON trainer differs from catalogue: ' + key)
                data = archive.read(item)
                if row['sha256'] != sha256(data):
                    raise ValueError('JSON trainer hash mismatch: ' + key)
                _, validation = resolve_json_validation(key, data, records.get(key))
                if validation['supported'] is not True:
                    raise ValueError('JSON validation failed for ' + key + ': ' + validation['reason'])
                for alias in aliases.pop(key, []):
                    _, alias_validation = resolve_json_validation(alias, data, records.get(alias))
                    if alias_validation['supported'] is not True:
                        raise ValueError('JSON validation failed for ' + alias + ': ' + alias_validation['reason'])
                if validation.get('unavailableMods'):
                    partial_trainers += 1
                    unavailable_mods += len(validation['unavailableMods'])
    if expected or aliases:
        raise ValueError('JSON trainers missing from release packs')
    for field, count in [('partialTrainerCount', partial_trainers), ('unavailableModCount', unavailable_mods)]:
        if type(report.get(field)) is not int or report[field] != count:
            raise ValueError('JSON validation count mismatch: ' + field)


def checked_assets(folder):
    manifest = json.loads((folder / 'manifest.json').read_bytes())
    if manifest.get('schemaVersion') != 1 or not re.fullmatch(r'bundles-[0-9a-f]{24}', manifest.get('releaseTag', '')):
        raise ValueError('Unsupported manifest')
    catalog = manifest['catalogue']
    assets = manifest['packs'] + [catalog]
    names = set()
    for asset in assets:
        name = safe_path(asset['file'])
        if '/' in name or name.casefold() in names or asset['sha256'] not in name or not re.fullmatch('[0-9a-f]{64}', asset['sha256']):
            raise ValueError('Invalid immutable asset name')
        names.add(name.casefold())
        path = folder / name
        if not 0 < asset['length'] <= MAX_PACK_BYTES or path.stat().st_size != asset['length'] or sha256(path.read_bytes()) != asset['sha256']:
            raise ValueError('Asset bytes differ from manifest: ' + name)
    if manifest['releaseTag'] != 'bundles-' + catalog['sha256'][:24]:
        raise ValueError('Release tag does not identify catalogue content')
    rows = json.loads((folder / catalog['file']).read_bytes())
    if rows.get('schemaVersion') != 1:
        raise ValueError('Unsupported catalogue')
    report = json.loads((folder / 'build-report.json').read_bytes())
    if report['releaseTag'] != manifest['releaseTag']:
        raise ValueError('Build report belongs to another generation')
    check_json_trainers(folder, manifest['packs'], rows['entries'], report)
    return manifest, [folder / asset['file'] for asset in assets] + [folder / 'build-report.json', folder / 'manifest.json']


def verify_repository(remote):
    if remote.get('full_name') != REPOSITORY:
        raise ValueError('Repository identity does not match')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parents[1] / 'dist')
    parser.add_argument('--gh', default='gh')
    args = parser.parse_args()
    manifest, assets = checked_assets(args.output)
    tag = manifest['releaseTag']

    def gh(*arguments, allow_missing=False):
        result = subprocess.run([args.gh, *arguments], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}))
        if result.returncode:
            if allow_missing and ('HTTP 404' in result.stderr or 'release not found' in result.stderr.lower()):
                return None
            raise RuntimeError(result.stderr.strip())
        return result.stdout

    remote = json.loads(gh('api', 'repos/' + REPOSITORY, '--jq', '{full_name}'))
    verify_repository(remote)
    existing = gh('release', 'view', tag, '--repo', REPOSITORY, '--json', 'isDraft,assets', allow_missing=True)
    with tempfile.TemporaryDirectory() as temporary:
        temporary = Path(temporary)
        if existing:
            state = json.loads(existing)
            if not state['isDraft']:
                gh('release', 'download', tag, '--repo', REPOSITORY, '--pattern', 'manifest.json', '--dir', str(temporary))
                published = json.loads((temporary / 'manifest.json').read_bytes())
                if published['catalogue']['sha256'] != manifest['catalogue']['sha256']:
                    raise ValueError('Existing generation has different catalogue content')
                print('Unchanged catalogue; existing release retained: ' + tag, flush=True)
                return
        else:
            source = next(item for item in manifest['sources'] if item['id'] == 'shnext')
            if source['repo'] != REPOSITORY or not re.fullmatch('[0-9a-f]{40}', source['commit']):
                raise ValueError('Invalid source commit')
            notes = temporary / 'notes.txt'
            notes.write_text('Trainer bundles and cover snapshot. The manifest identifies every asset by SHA256. Missing covers remain eligible for the app\'s Sony fallback.\n', encoding='utf-8')
            gh('release', 'create', tag, '--repo', REPOSITORY, '--draft', '--target', source['commit'],
               '--title', 'Library bundles ' + tag.removeprefix('bundles-'), '--notes-file', str(notes))
            state = {'assets': []}
        existing_names = {asset['name'] for asset in state['assets']}
        for asset in assets:
            if asset.name in existing_names:
                destination = temporary / asset.name
                gh('release', 'download', tag, '--repo', REPOSITORY, '--pattern', asset.name, '--dir', str(temporary))
                if sha256(destination.read_bytes()) != sha256(asset.read_bytes()):
                    raise ValueError('Existing draft asset differs; no assets were overwritten: ' + asset.name)
            else:
                gh('release', 'upload', tag, str(asset), '--repo', REPOSITORY)
        state = json.loads(gh('release', 'view', tag, '--repo', REPOSITORY, '--json', 'isDraft,assets'))
        sizes = {asset['name']: asset['size'] for asset in state['assets']}
        if any(sizes.get(asset.name) != asset.stat().st_size for asset in assets):
            raise ValueError('Uploaded asset set is incomplete')
        gh('release', 'edit', tag, '--repo', REPOSITORY, '--draft=false', '--latest')
    print('Published complete generation: ' + tag, flush=True)


if __name__ == '__main__':
    main()
