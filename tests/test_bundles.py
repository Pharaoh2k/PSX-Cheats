from pathlib import Path
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from bundle_format import build, filename_metadata, safe_path, sha256, thumbnail, zip_bytes
from build_bundles import load_hen
from publish_bundles import check_json_trainers, checked_assets, verify_repository, main as publish


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.output = self.root / 'dist'
        self.name = 'Example_CUSA12345_01.00_Author.ShnExt'
        self.data = b'unchanged trainer container bytes'
        self.sources = [{'id': 'shnext', 'repo': 'Pharaoh2k/PSX-Cheats', 'commit': 'a' * 40}]

    def tearDown(self):
        self.temporary.cleanup()

    def fixture(self, trainers=None, covers=None, overrides=None):
        return build(self.output, trainers or {'shnext': {self.name: self.data}}, covers or [], self.sources, overrides)

    def test_deterministic_payload_and_catalogue(self):
        manifest, catalogue, report = self.fixture()
        first = (self.output / 'manifest.json').read_bytes()
        self.fixture()
        self.assertEqual(first, (self.output / 'manifest.json').read_bytes())
        with zipfile.ZipFile(self.output / manifest['packs'][0]['file']) as archive:
            self.assertEqual(self.data, archive.read(self.name))
        self.assertEqual(['CUSA12345'], report['missingCoverTitleIds'])
        self.assertEqual('Author', catalogue['entries'][0]['author'])
        altered = self.fixture({'shnext': {self.name: self.data + b'x'}})[0]
        self.assertNotEqual(manifest['releaseTag'], altered['releaseTag'])

    def test_exact_duplicates_merge_but_versions_survive(self):
        files = {self.name: self.data, 'Other_CUSA12345_01.00_Author.ShnExt': self.data,
                 'Other_CUSA12345_02.00_Author.ShnExt': self.data}
        _, catalogue, report = self.fixture({'shnext': files})
        self.assertEqual(2, len(catalogue['entries']))
        self.assertEqual(1, len(report['aliases']))

    def test_conflicting_names_keep_both_payloads(self):
        _, catalogue, _ = self.fixture({'hen': {self.name: self.data}, 'shnext': {self.name: self.data + b'x'}})
        paths = [row['path'] for row in catalogue['entries']]
        self.assertEqual(2, len(set(paths)))
        self.assertIn('_shnext/' + self.name, paths)

    def test_unsafe_names_and_case_aliases_rejected(self):
        for name in ('../file', '/file', 'a//b', 'a\\b', 'C:/b', 'a\0b'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'Unsafe'):
                safe_path(name)
        with self.assertRaisesRegex(ValueError, 'Case-colliding'):
            zip_bytes({'A.json': b'{}', 'a.json': b'{}'})

    def test_override_hash_guards_metadata(self):
        override = {'shnext/' + self.name: {'sha256': sha256(self.data), 'game': 'Verified name'}}
        self.assertEqual('Verified name', self.fixture(overrides=override)[1]['entries'][0]['game'])
        override['shnext/' + self.name]['sha256'] = '0' * 64
        self.assertEqual('Example', self.fixture(overrides=override)[1]['entries'][0]['game'])

    def json_fixture(self):
        name = 'json/CUSA12345_01.00.json'
        data = (b'{"master":{"memory":[{"offset":"10","on":"01"}]},"mods":[{"memory":['
                b'{"offset":"20","on":"01","off":"00"},{"offset":"30","on":"01","off":"00"}]}]}')
        record = {'sha256': sha256(data), 'jsonReaderVersion': 2, 'supported': True, 'modCount': 2, 'entryCount': 3}
        return name, data, record

    def test_json_requires_complete_matching_record_and_validates_unrecorded_json(self):
        name, data, record = self.json_fixture()
        for change in ({'supported': 1}, {'jsonReaderVersion': 1}, {'jsonReaderVersion': 2.0},
                       {'modCount': 1}, {'entryCount': 2}, {'entryCount': 4}, {'entryCount': 0}, {'entryCount': 3.0}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'JSON validation'):
                self.fixture({'hen': {name: data}}, overrides={'hen/' + name: {**record, **change}})
        for key in ('jsonReaderVersion', 'supported', 'modCount', 'entryCount'):
            incomplete = {field: value for field, value in record.items() if field != key}
            with self.subTest(missing=key), self.assertRaisesRegex(ValueError, 'JSON validation'):
                self.fixture({'hen': {name: data}}, overrides={'hen/' + name: incomplete})
        self.assertFalse((self.output / 'manifest.json').exists())
        # Unrecorded or updated upstream JSON validates directly against v2 rules.
        for overrides in ({}, {'hen/' + name: {**record, 'sha256': '0' * 64}}):
            with self.subTest(overrides=bool(overrides)):
                _, catalogue, report = self.fixture({'hen': {name: data}}, overrides=overrides)
                self.assertEqual(1, len(catalogue['entries']))
                self.assertEqual([], report['excluded'])

    def test_json_empty_mod_cannot_be_counted_as_valid(self):
        name, _, record = self.json_fixture()
        data = b'{"mods":[{"memory":[]},{"memory":[{},{},{}]}]}'
        with self.assertRaisesRegex(ValueError, 'JSON validation'):
            self.fixture({'hen': {name: data}}, overrides={'hen/' + name: {**record, 'sha256': sha256(data)}})
        _, catalogue, report = self.fixture({'hen': {name: data}})
        self.assertEqual([], catalogue['entries'])
        self.assertEqual(1, len(report['excluded']))

    def test_json_whole_mod_omission_preserves_usable_mods_and_source_bytes(self):
        name, _, record = self.json_fixture()
        data = (b'{"master":{"memory":[{"offset":"10","on":"01"}]},"mods":[{"memory":[]},'
                b'{"memory":[{"offset":"20","on":"01","off":"00"}]},{"memory":[{},{}]}]}')
        record.update(sha256=sha256(data), modCount=4, entryCount=4, unavailableMods=[0, 2])
        manifest, _, report = self.fixture({'hen': {name: data}}, overrides={'hen/' + name: record})
        self.assertEqual((1, 2), (report['partialTrainerCount'], report['unavailableModCount']))
        self.assertEqual([], report['excluded'])
        with zipfile.ZipFile(self.output / manifest['packs'][0]['file']) as archive:
            self.assertEqual(data, archive.read(name))
        # Also works without a pre-existing metadata.json record.
        _, _, dynamic_report = self.fixture({'hen': {name: data}})
        self.assertEqual((1, 2), (dynamic_report['partialTrainerCount'], dynamic_report['unavailableModCount']))
        for unavailable in ([0, 0], [-1, 0], [0, 3], [0, True], [0, 1.0], [0, 1, 2], [2], None):
            with self.subTest(unavailable=unavailable), self.assertRaisesRegex(ValueError, 'JSON validation'):
                self.fixture({'hen': {name: data}}, overrides={'hen/' + name: {**record, 'unavailableMods': unavailable}})

    def test_json_cannot_skip_a_malformed_master(self):
        name, _, record = self.json_fixture()
        data = b'{"master":{"memory":[]},"mods":[{"memory":[{"offset":"20","on":"01","off":"00"}]},{"memory":[{"offset":"30","on":"01","off":"00"}]}]}'
        record.update(sha256=sha256(data), modCount=3, entryCount=2, unavailableMods=[0])
        with self.assertRaisesRegex(ValueError, 'JSON validation'):
            self.fixture({'hen': {name: data}}, overrides={'hen/' + name: record})
        _, catalogue, report = self.fixture({'hen': {name: data}})
        self.assertEqual([], catalogue['entries'])
        self.assertIn('Invalid master code.', report['excluded'][0]['reason'])

    def test_json_alias_validates_directly_and_rejects_bad_matching_record(self):
        name, data, record = self.json_fixture()
        alias = 'json/CUSA12345_01.00_alt.JSON'
        _, catalogue, report = self.fixture({'hen': {name: data, alias: data}}, overrides={'hen/' + name: record})
        self.assertEqual(1, len(catalogue['entries']))
        self.assertEqual(1, len(report['aliases']))
        with self.assertRaisesRegex(ValueError, 'JSON validation'):
            self.fixture({'hen': {name: data, alias: data}},
                         overrides={'hen/' + name: record, 'hen/' + alias: {**record, 'entryCount': 1}})

    def test_json_known_unsupported_exclusion_expires_on_change(self):
        name, data, record = self.json_fixture()
        records = {'hen/' + name: {'sha256': record['sha256'], 'supported': False, 'jsonReaderVersion': 2, 'reason': 'No usable mods'}}
        _, catalogue, report = self.fixture({'hen': {name: data}}, overrides=records)
        self.assertEqual([], catalogue['entries'])
        self.assertEqual('No usable mods', report['excluded'][0]['reason'])
        # Changed bytes expire the old exclusion and revalidate directly.
        _, changed_catalogue, changed_report = self.fixture({'hen': {name: data + b' '}}, overrides=records)
        self.assertEqual(1, len(changed_catalogue['entries']))
        self.assertEqual([], changed_report['excluded'])
        records['hen/' + name]['jsonReaderVersion'] = 1
        with self.assertRaisesRegex(ValueError, 'JSON validation'):
            self.fixture({'hen': {name: data}}, overrides=records)

    def test_publish_rechecks_json_in_prebuilt_packs(self):
        name, data, record = self.json_fixture()
        records = {'hen/' + name: record}
        manifest, _, report = self.fixture({'hen': {name: data}}, overrides=records)
        self.assertEqual([], report['excluded'])
        with zipfile.ZipFile(self.output / manifest['packs'][0]['file']) as archive:
            self.assertEqual(data, archive.read(name))
        with patch('publish_bundles.load_metadata', return_value=records):
            checked_assets(self.output)
            record['entryCount'] -= 1
            with self.assertRaisesRegex(ValueError, 'JSON validation'):
                checked_assets(self.output)

    def test_json_source_keys_and_whole_mod_exclusions(self):
        name, _, record = self.json_fixture()
        data = (b'\xef\xbb\xbf{"Master":{"MEMORY":[{"offset":"10","on":"01"}]},'
                b'"Mods":[null,{},{"memory":1},{"Memory":[{"offset":"20","on":"01","off":"00"}]}]}')
        record.update(sha256=sha256(data), modCount=5, entryCount=2, unavailableMods=[0, 1, 2])
        records = {'hen/' + name: record}
        self.fixture({'hen': {name: data}}, overrides=records)
        with patch('publish_bundles.load_metadata', return_value=records):
            checked_assets(self.output)
        for missing in range(3):
            record['unavailableMods'] = [i for i in range(3) if i != missing]
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, 'JSON validation'):
                self.fixture({'hen': {name: data}}, overrides=records)

    def test_json_release_requires_standard_json(self):
        name, data, record = self.json_fixture()
        for prefix in (b'/*comment*/', b'"key":NaN,', b'"mods":[],', b'"name":"\xff",',
                       b'"name":"\\uD800",', b'"extra":{"Foo":1,"foo":2},'):
            raw = b'{' + prefix + data[1:]
            record.update(sha256=sha256(raw))
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                self.fixture({'hen': {name: raw}}, overrides={'hen/' + name: record})
            with self.subTest(unrecorded=prefix):
                _, catalogue, report = self.fixture({'hen': {name: raw}})
                self.assertEqual([], catalogue['entries'])
                self.assertEqual(1, len(report['excluded']))

    def test_json_v2_format_rules_for_unrecorded_upstream_files(self):
        # Toolbox absolute convention (hint: null + offset >= 0x400000), explicit absolute: false,
        # hex separators, logical section metadata, overflow, and restore-value mismatch.
        toolbox_ok = (b'{"name":"Game","id":"CUSA12345","version":"01.00","mods":['
                      b'{"hint":null,"memory":[{"offset":"400010","on":"90-90","off":"01 02"}]}]}')
        toolbox_low = (b'{"name":"Game","id":"CUSA12345","version":"01.00","mods":['
                       b'{"hint":null,"memory":[{"offset":"10","on":"90","off":"01"}]}]}')
        explicit_abs_bad = (b'{"mods":[{"memory":[{"offset":"100","absolute":true,"on":"01","off":"00"}]}]}')
        conflict_abs = (b'{"mods":[{"memory":[{"offset":"400100","section":"0","absolute":true,"on":"01","off":"00"}]}]}')
        overflow = (b'{"mods":[{"memory":[{"offset":"FFFFFFFFFFFFFFFF","on":"01","off":"00"}]}]}')
        logical_ok = (b'{"mods":[{"memory":[{"offset":"10","section":"1","sectionOffset":"20",'
                      b'"sectionName":"data","sectionProtection":"3","logicalOffset":"20","on":"01,02","off":"00,00"}]}]}')
        logical_bad = (b'{"mods":[{"memory":[{"offset":"10","section":"0","sectionOffset":"20",'
                       b'"sectionName":"data","sectionProtection":"3","logicalOffset":"20","on":"01","off":"00"}]}]}')
        restore_mismatch = (b'{"mods":[{"memory":[{"offset":"10","on":"0102","off":"00"}]}]}')
        master_bad_off = (b'{"master":{"memory":[{"offset":"10","on":"01","off":"bad"}]},'
                          b'"mods":[{"memory":[{"offset":"20","on":"01","off":"00"}]}]}')

        for label, payload in (('toolbox_ok', toolbox_ok), ('toolbox_low', toolbox_low), ('logical_ok', logical_ok)):
            with self.subTest(supported=label):
                _, catalogue, report = self.fixture({'hen': {'json/CUSA12345_01.00.json': payload}})
                self.assertEqual(1, len(catalogue['entries']))
                self.assertEqual([], report['excluded'])
                with patch('publish_bundles.load_metadata', return_value={}):
                    checked_assets(self.output)

        for label, payload in (('explicit_abs_bad', explicit_abs_bad), ('conflict_abs', conflict_abs),
                               ('overflow', overflow), ('logical_bad', logical_bad),
                               ('restore_mismatch', restore_mismatch), ('master_bad_off', master_bad_off)):
            with self.subTest(excluded=label):
                _, catalogue, report = self.fixture({'hen': {'json/CUSA12345_01.00.json': payload}})
                self.assertEqual([], catalogue['entries'])
                self.assertEqual(1, len(report['excluded']))
                with patch('publish_bundles.load_metadata', return_value={}):
                    checked_assets(self.output)

    def test_publish_rejects_case_colliding_logical_paths(self):
        name, data, record = self.json_fixture()
        other = name.replace('12345', '12346')
        records = {'hen/' + key: record for key in (name, other)}
        manifest, catalogue, report = self.fixture({'hen': {name: data, other: data}}, overrides=records)
        rows = catalogue['entries']
        rows[1]['path'] = rows[0]['path'].upper()
        with patch('publish_bundles.load_metadata', return_value=records):
            with self.assertRaisesRegex(ValueError, 'Repeated catalogue path'):
                check_json_trainers(self.output, manifest['packs'], rows, report)

    def test_publish_json_catalogue_matches_zip_identity(self):
        name, data, record = self.json_fixture()
        records = {'hen/' + name: record}
        manifest, catalogue, report = self.fixture({'hen': {name: data}}, overrides=records)
        row = catalogue['entries'][0]
        with patch('publish_bundles.load_metadata', return_value=records):
            for rows in ([row, row], [{**row, 'sourceId': 'another'}], [{**row, 'length': 1}],
                         [{**row, 'entry': 'old.shn'}], [{**row, 'path': 'old.shn'}]):
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    check_json_trainers(self.output, manifest['packs'], rows, report)

    def test_publish_rechecks_report_against_current_json_validation(self):
        name, data, record = self.json_fixture()
        alias, excluded = name.replace('.json', '_copy.json'), 'json/empty.json'
        records = {'hen/' + name: record, 'hen/' + alias: record.copy(),
                   'hen/' + excluded: {'sha256': sha256(b'{}'), 'supported': False,
                                       'jsonReaderVersion': 2, 'reason': 'No mods'}}
        self.fixture({'hen': {name: data, alias: data, excluded: b'{}'}}, overrides=records)
        with patch('publish_bundles.load_metadata', return_value=records):
            checked_assets(self.output)
            for key, change in ((excluded, {'supported': True}), (excluded, {'jsonReaderVersion': 1}),
                                (excluded, {'reason': 'Changed'}), (alias, {'entryCount': 1})):
                with self.subTest(key=key, change=change), patch.dict(records['hen/' + key], change), self.assertRaises(ValueError):
                    checked_assets(self.output)
            path = self.output / 'build-report.json'
            report = json.loads(path.read_bytes())
            for count in ('partialTrainerCount', 'unavailableModCount'):
                path.write_text(json.dumps({**report, count: 1}))
                with self.subTest(count=count), self.assertRaises(ValueError):
                    checked_assets(self.output)

    def test_legacy_sony_ids_and_blank_header_fallback(self):
        name = 'json/SCES01762_01.00_956074d6.json'
        data = b'{"id":"SCES01762","name":"Classic game","version":"01.00","mods":[{"memory":[{"offset":"10","on":"01","off":"00"}]}]}'
        record = {'sha256': sha256(data), 'jsonReaderVersion': 2, 'supported': True, 'modCount': 1, 'entryCount': 1}
        row = self.fixture({'hen': {name: data}}, overrides={'hen/' + name: record})[1]['entries'][0]
        self.assertEqual('SCES01762', row['titleId'])
        self.assertEqual('01.00', row['version'])
        override = {'shnext/' + self.name: {'sha256': sha256(self.data), 'titleId': ' ', 'game': '', 'version': '  '}}
        row = self.fixture(overrides=override)[1]['entries'][0]
        self.assertEqual('CUSA12345', row['titleId'])
        self.assertEqual('Example', row['game'])
        self.assertEqual('01.00', row['version'])

    def test_unsupported_payload_exclusion_is_hash_bound_and_reported(self):
        override = {'shnext/' + self.name: {'sha256': sha256(self.data), 'supported': False, 'reason': 'Known unsupported format'}}
        manifest, catalogue, report = self.fixture(overrides=override)
        self.assertEqual([], catalogue['entries'])
        self.assertEqual('Known unsupported format', report['excluded'][0]['reason'])
        self.assertEqual(self.name, report['excluded'][0]['entry'])
        changed = self.fixture({'shnext': {self.name: self.data + b'x'}}, overrides=override)
        self.assertEqual(1, len(changed[1]['entries']))
        self.assertEqual([], changed[2]['excluded'])

    def test_legacy_covers_are_included_under_the_original_serial(self):
        titles = ['SLUS21016', 'SLES53887', 'SLPM86037', 'SCUS94402', 'SLPS66666', 'SCES53135']
        covers = []
        for title in titles:
            path = self.root / (title + '.png')
            Image.new('RGB', (20, 30), (10, 20, 30)).save(path)
            covers.append(path)
        manifest, catalogue, report = self.fixture(covers=covers)
        self.assertEqual(len(titles), report['coverCount'])
        rows = [row for row in catalogue['entries'] if row['kind'] == 'cover']
        self.assertEqual(set(titles), {row['titleId'] for row in rows})
        for row in rows:
            self.assertEqual(row['titleId'] + '.jpg', row['path'])
            pack = next(pack for pack in manifest['packs'] if pack['id'] == row['packId'])
            with zipfile.ZipFile(self.output / pack['file']) as archive:
                self.assertEqual(row['sha256'], sha256(archive.read(row['entry'])))
        checked_assets(self.output)

    def test_unknown_or_malformed_cover_serials_are_rejected(self):
        for title in ['ABCD12345', 'SLUS1234', 'SLUS123456', 'SLUS-12345', 'CUSA12345-extra']:
            with self.subTest(title=title):
                path = self.root / (title + '.png')
                Image.new('RGB', (20, 30)).save(path)
                with self.assertRaisesRegex(ValueError, 'Cover filename must be a title ID'):
                    self.fixture(covers=[path])

    def test_large_cover_is_resized_without_editing_input(self):
        source = self.root / 'CUSA12345.png'
        Image.new('RGBA', (800, 1200), (10, 20, 30, 128)).save(source)
        original = source.read_bytes()
        manifest, catalogue, report = self.fixture(covers=[source])
        self.assertEqual(original, source.read_bytes())
        cover = next(row for row in catalogue['entries'] if row['kind'] == 'cover')
        pack = next(pack for pack in manifest['packs'] if pack['id'] == cover['packId'])
        with zipfile.ZipFile(self.output / pack['file']) as archive, archive.open(cover['entry']) as stream, Image.open(stream) as image:
            self.assertEqual((200, 300), image.size)
            self.assertEqual('RGBA', image.mode)
        self.assertEqual([], report['missingCoverTitleIds'])
        source.write_bytes(b'not an image')
        with self.assertRaises(OSError):
            thumbnail(source)

    def test_opaque_png_and_jpeg_encode_jpeg88_without_editing_sources(self):
        for name, mode in [('CUSA12345.png', 'RGBA'), ('PPSA54321.jpg', 'RGB')]:
            with self.subTest(name=name):
                source = self.root / name
                color = (10, 20, 30, 255) if mode == 'RGBA' else (10, 20, 30)
                Image.new(mode, (256, 200), color).save(source)
                original = source.read_bytes()
                data, extension = thumbnail(source)
                self.assertEqual('.jpg', extension)
                self.assertEqual(original, source.read_bytes())
                target = self.root / 'result.jpg'
                target.write_bytes(data)
                with Image.open(target) as image:
                    self.assertEqual('JPEG', image.format)
                    self.assertEqual((256, 200), image.size)
                _, catalogue, _ = self.fixture(covers=[source])
                row = next(row for row in catalogue['entries'] if row['kind'] == 'cover')
                self.assertEqual(source.stem + '.jpg', row['entry'])
                self.assertEqual(row['entry'], row['path'])

    def test_transparent_palette_png_keeps_alpha_and_extension(self):
        source = self.root / 'CUSA12345.png'
        image = Image.new('P', (16, 16), 1)
        image.putpalette([0, 0, 0, 255, 0, 0] + [0, 0, 0] * 254)
        image.putpixel((0, 0), 0)
        image.save(source, transparency=0)
        original = source.read_bytes()
        data, extension = thumbnail(source)
        self.assertEqual('.png', extension)
        target = self.root / 'transparent.png'
        target.write_bytes(data)
        with Image.open(target) as decoded:
            self.assertEqual(0, decoded.convert('RGBA').getpixel((0, 0))[3])
            self.assertEqual(255, decoded.convert('RGBA').getpixel((1, 1))[3])
        self.assertEqual(original, source.read_bytes())

    def test_asset_corruption_is_rejected_before_publication(self):
        manifest = self.fixture()[0]
        checked_assets(self.output)
        (self.output / manifest['packs'][0]['file']).write_bytes(b'bad')
        with self.assertRaisesRegex(ValueError, 'Asset bytes differ'):
            checked_assets(self.output)

    def test_invalid_json_trainer_is_excluded_and_cannot_be_published(self):
        name = 'json/CUSA12345_01.00.json'
        _, catalogue, report = self.fixture({'hen': {name: b'not json'}})
        self.assertEqual([], catalogue['entries'])
        self.assertEqual(1, len(report['excluded']))
        self.assertEqual(name, report['excluded'][0]['entry'])
        # Even if a prebuilt pack smuggles invalid JSON, publication rejects it.
        valid_name, valid_data, record = self.json_fixture()
        manifest, catalogue, report = self.fixture({'hen': {valid_name: valid_data}}, overrides={'hen/' + valid_name: record})
        bad_bytes = b'not json'
        pack_path = self.output / manifest['packs'][0]['file']
        pack_path.write_bytes(zip_bytes({valid_name: bad_bytes}))
        rows = catalogue['entries']
        rows[0]['length'] = len(bad_bytes)
        rows[0]['sha256'] = sha256(bad_bytes)
        with patch('publish_bundles.load_metadata', return_value={}):
            with self.assertRaisesRegex(ValueError, 'JSON validation'):
                check_json_trainers(self.output, manifest['packs'], rows, report)

    def hen_inputs(self, bad_hash=False):
        folder = self.root / 'hen'
        folder.mkdir()
        commit = 'a' * 40
        blob = hashlib.sha1(b'blob ' + str(len(self.data)).encode() + b'\0' + self.data).hexdigest()
        (folder / 'commit.json').write_text(json.dumps({'sha': commit, 'commit': {'tree': {'sha': 'tree'}}}))
        (folder / 'tree.json').write_text(json.dumps({'sha': 'tree', 'truncated': False, 'tree': [
            {'type': 'blob', 'mode': '100644', 'path': 'cheats/example.shn', 'size': len(self.data), 'sha': '0' * 40 if bad_hash else blob}]}))
        with zipfile.ZipFile(folder / 'archive.zip', 'w') as archive:
            archive.writestr('HEN-Cheats-Collection-' + commit + '/cheats/example.shn', self.data)
        return folder

    def test_hen_tree_blob_identity(self):
        folder = self.hen_inputs()
        self.assertEqual({'example.shn': self.data}, load_hen(folder)[1])
        tree = json.loads((folder / 'tree.json').read_bytes())
        tree['tree'][0]['sha'] = '0' * 40
        (folder / 'tree.json').write_text(json.dumps(tree))
        with self.assertRaisesRegex(ValueError, 'Git blob hash'):
            load_hen(folder)

    def test_publication_rejects_wrong_repository_identity(self):
        with self.assertRaisesRegex(ValueError, 'identity'):
            verify_repository({'full_name': 'another/repository', 'permissions': {'push': True}})

    def test_repository_permission_metadata_does_not_replace_write_authorization(self):
        verify_repository({'full_name': 'Pharaoh2k/PSX-Cheats', 'permissions': {'push': False}})

    def test_publication_accepts_omitted_token_permissions(self):
        for fields in ({}, {'permissions': None}, {'permissions': {}}):
            with self.subTest(fields=fields):
                verify_repository(dict(full_name='Pharaoh2k/PSX-Cheats', **fields))

    def test_publication_accepts_confirmed_push_access(self):
        verify_repository({'full_name': 'Pharaoh2k/PSX-Cheats', 'permissions': {'push': True}})

    def test_server_denied_draft_creation_stops_publication(self):
        self.fixture()
        calls = []
        def command(args, **kwargs):
            words = args[1:]
            calls.append(words)
            if words[:1] == ['api']:
                return subprocess.CompletedProcess(args, 0, json.dumps({'full_name': 'Pharaoh2k/PSX-Cheats', 'permissions': {'push': False}}), '')
            if words[:2] == ['release', 'view']:
                return subprocess.CompletedProcess(args, 1, '', 'release not found')
            if words[:2] == ['release', 'create']:
                return subprocess.CompletedProcess(args, 1, '', 'HTTP 403: Resource not accessible by integration')
            self.fail('Unexpected action after rejected draft creation')
        with patch('publish_bundles.subprocess.run', side_effect=command), patch.object(sys, 'argv', ['publish', '--output', str(self.output)]):
            with self.assertRaisesRegex(RuntimeError, 'HTTP 403'):
                publish()
        self.assertEqual(['api', 'release', 'release'], [call[0] for call in calls])

    def test_publication_is_draft_first_and_commit_last(self):
        manifest, _, _ = self.fixture()
        calls, remote = [], {}
        def command(args, **kwargs):
            words = args[1:]
            calls.append(words)
            if words[:1] == ['api']:
                value = {'full_name': 'Pharaoh2k/PSX-Cheats', 'permissions': {'push': True}}
            elif words[:2] == ['release', 'view']:
                if not remote:
                    return subprocess.CompletedProcess(args, 1, '', 'release not found')
                value = {'isDraft': True, 'assets': [{'name': name, 'size': size} for name, size in remote.items()]}
            elif words[:2] == ['release', 'upload']:
                file = Path(words[3])
                remote[file.name] = file.stat().st_size
                value = None
            else:
                value = None
            return subprocess.CompletedProcess(args, 0, json.dumps(value), '')
        with patch('publish_bundles.subprocess.run', side_effect=command), patch.object(sys, 'argv', ['publish', '--output', str(self.output)]):
            publish()
        create = next(index for index, call in enumerate(calls) if call[:2] == ['release', 'create'])
        uploads = [index for index, call in enumerate(calls) if call[:2] == ['release', 'upload']]
        edit = next(index for index, call in enumerate(calls) if call[:2] == ['release', 'edit'])
        self.assertIn('--draft', calls[create])
        self.assertLess(create, min(uploads))
        self.assertGreater(edit, max(uploads))
        self.assertEqual(len(manifest['packs']) + 3, len(uploads))

    def test_interrupted_upload_never_publishes(self):
        self.fixture()
        calls = []
        def command(args, **kwargs):
            words = args[1:]
            calls.append(words)
            if words[:1] == ['api']:
                return subprocess.CompletedProcess(args, 0, json.dumps({'full_name': 'Pharaoh2k/PSX-Cheats', 'permissions': {'push': True}}), '')
            if words[:2] == ['release', 'view']:
                return subprocess.CompletedProcess(args, 1, '', 'release not found')
            if words[:2] == ['release', 'upload']:
                return subprocess.CompletedProcess(args, 1, '', 'controlled upload interruption')
            return subprocess.CompletedProcess(args, 0, '', '')
        with patch('publish_bundles.subprocess.run', side_effect=command), patch.object(sys, 'argv', ['publish', '--output', str(self.output)]):
            with self.assertRaisesRegex(RuntimeError, 'controlled upload interruption'):
                publish()
        self.assertFalse(any(call[:2] == ['release', 'edit'] for call in calls))

    def test_unchanged_published_catalogue_is_not_overwritten(self):
        self.fixture()
        calls = []
        def command(args, **kwargs):
            words = args[1:]
            calls.append(words)
            if words[:1] == ['api']:
                value = {'full_name': 'Pharaoh2k/PSX-Cheats', 'permissions': {'push': True}}
            elif words[:2] == ['release', 'view']:
                value = {'isDraft': False, 'assets': []}
            elif words[:2] == ['release', 'download']:
                destination = Path(words[words.index('--dir') + 1]) / 'manifest.json'
                destination.write_bytes((self.output / 'manifest.json').read_bytes())
                value = None
            else:
                self.fail('Unexpected mutation for unchanged content: ' + str(words))
            return subprocess.CompletedProcess(args, 0, json.dumps(value), '')
        with patch('publish_bundles.subprocess.run', side_effect=command), patch.object(sys, 'argv', ['publish', '--output', str(self.output)]):
            publish()
        self.assertEqual(3, len(calls))


if __name__ == '__main__':
    unittest.main()
