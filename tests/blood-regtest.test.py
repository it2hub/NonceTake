"""Behavior checks for the independent Blood/Core acceptance controller."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


SPEC = importlib.util.spec_from_file_location(
    'blood_regtest', Path(__file__).resolve().parents[1] / 'scripts' / 'blood-regtest.py')
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)


class BloodAcceptanceTests(unittest.TestCase):
    def test_gateway_header_validation_when_truncated_or_wrong_architecture_returns_error(self):
        for malformed in [b'MZ', b'MZ' + bytes(64), b'\x7fELF', b'\x7fELF' + bytes(60)]:
            with self.subTest(header=malformed[:8]), self.assertRaises(ValueError):
                acceptance.gateway_target(malformed)

        pe = bytearray(256)
        pe[:2] = b'MZ'
        pe[0x3c:0x40] = (128).to_bytes(4, 'little')
        pe[128:132] = b'PE\0\0'
        pe[132:134] = (0x014c).to_bytes(2, 'little')
        with self.assertRaisesRegex(ValueError, 'Windows/amd64'):
            acceptance.gateway_target(pe)

    def test_gateway_identity_when_valid_windows_and_linux_binaries_are_supplied_accepts_only_supported_targets(self):
        pe = bytearray(256)
        pe[:2] = b'MZ'
        pe[0x3c:0x40] = (128).to_bytes(4, 'little')
        pe[128:132] = b'PE\0\0'
        pe[132:134] = (0x8664).to_bytes(2, 'little')
        self.assertEqual(acceptance.gateway_target(pe), 'Windows/amd64')

        elf = bytearray(64)
        elf[:4] = b'\x7fELF'
        elf[4:6] = bytes([2, 1])
        elf[16:18] = (3).to_bytes(2, 'little')
        elf[18:20] = (62).to_bytes(2, 'little')
        elf[24:32] = (0x400000).to_bytes(8, 'little')
        self.assertEqual(acceptance.gateway_target(elf), 'Linux/x86_64')

        for malformed in [bytes(64), elf[:63], elf[:24] + bytes(40)]:
            with self.subTest(header=malformed[:8]), self.assertRaises(ValueError):
                acceptance.gateway_target(malformed)

    def test_work_targets_when_regtest_network_is_easier_preserves_candidate_acceptance(self):
        strict, accepted = acceptance.work_targets(0.00001, 0x207fffff)
        self.assertLess(strict, accepted)
        self.assertEqual(accepted, acceptance.compact_target(0x207fffff))
        # A digest above the share target may still be a valid block candidate.
        candidate_digest = strict + 1
        self.assertGreater(candidate_digest, strict)
        self.assertLessEqual(candidate_digest, accepted)
        self.assertGreater(accepted + 1, accepted)

    def test_work_targets_when_share_is_easier_uses_share_target_for_rejection(self):
        strict, accepted = acceptance.work_targets(0.5, 0x1d00ffff)
        self.assertEqual(strict, acceptance.DIFF_ONE)
        self.assertEqual(accepted, acceptance.DIFF_ONE * 2)
        for difficulty in [0, -1, float('nan'), float('inf')]:
            with self.subTest(difficulty=difficulty), self.assertRaises(ValueError):
                acceptance.work_targets(difficulty, 0x207fffff)

    def test_expected_cases_when_all_widths_selected_requires_new_runtime_scenarios(self):
        cases = acceptance.expected_cases(range(1, 9))
        self.assertEqual(len(cases), 22)
        self.assertEqual(len(cases), len(set(cases)))
        for name in ['stratum-coalesced-frames', 'core-longpoll-without-p2p',
                     'candidate-statistics-restart']:
            self.assertIn(name, cases)

    def test_pipeline_when_every_response_arrives_in_reverse_order_accepts_exact_ids(self):
        responses = [{'id': value, 'result': {'unknown': False}, 'error': None}
                     for value in [3, 2, 1]]
        acceptance.validate_pipeline(responses, [1, 2, 3], 'unknown')

    def test_pipeline_when_response_missing_duplicated_or_rejected_fails(self):
        good = {'id': 1, 'result': {'unknown': False}, 'error': None}
        for responses in [[], [good, good], [{**good, 'id': True}],
                          [{**good, 'error': [20, 'bad', None]}],
                          [{**good, 'result': {'unknown': True}}]]:
            with self.subTest(responses=responses), self.assertRaises(AssertionError):
                acceptance.validate_pipeline(responses, [1], 'unknown')

    def test_statistics_when_restarted_snapshot_matches_one_block_preserves_counts(self):
        block = {'hash': 'ab' * 32, 'worker': 'miner.worker', 'height': 102,
                 'coinbaseSatoshis': 5000000000}
        info = {'acceptedBlocks': 1, 'rejectedBlocks': 0, 'resetEpoch': 1}
        rows = [{'hash': block['hash'], 'worker': block['worker'], 'height': 102,
                 'reward': 5000000000, 'status': 'accepted'}]
        acceptance.validate_persistent_snapshot(info, rows, block)
        for broken in [{**info, 'acceptedBlocks': 2}, {**info, 'acceptedBlocks': True},
                       {**info, 'rejectedBlocks': 1}, {**info, 'resetEpoch': 2}]:
            with self.subTest(info=broken), self.assertRaises(AssertionError):
                acceptance.validate_persistent_snapshot(broken, rows, block)
        for broken in [[], rows + rows, [{**rows[0], 'worker': 'other.worker'}],
                       [{**rows[0], 'reward': 1}], [{**rows[0], 'status': 'rejected'}]]:
            with self.subTest(rows=broken), self.assertRaises(AssertionError):
                acceptance.validate_persistent_snapshot(info, broken, block)

    def test_target_when_valid_regtest_bits_returns_exact_integer(self):
        self.assertEqual(acceptance.compact_target(0x207fffff), 0x7fffff << 232)
        self.assertEqual(acceptance.compact_target(0x01120000), 0x12)

    def test_target_when_zero_negative_or_overflow_rejects_input(self):
        for bits in [0, 0x20800001, 0x23000001, -1, 2 ** 32]:
            with self.subTest(bits=bits), self.assertRaises((ValueError, AssertionError)):
                acceptance.compact_target(bits)

    def test_previous_hash_when_asymmetric_stratum_words_returns_wire_bytes(self):
        wire = bytes(range(32))
        encoded = b''.join(wire[index:index + 4][::-1] for index in range(0, 32, 4)).hex()
        self.assertEqual(acceptance.previous_wire(encoded), wire)
        for text in ['', '00' * 31, 'gg' * 32, '00 ' * 32]:
            with self.subTest(text=text), self.assertRaises((ValueError, AssertionError)):
                acceptance.previous_wire(text)

    def test_manifest_when_blood_or_lock_changes_changes_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'backend' / 'blood').mkdir(parents=True)
            (root / 'backend' / 'blood' / 'main.blood').write_text('namespace noncetake', encoding='utf8')
            (root / 'backend' / 'blood' / 'package.blood').write_text('Package {}', encoding='utf8')
            (root / 'backend' / 'blood' / 'package.lock').write_text('Lock {}', encoding='utf8')
            first = acceptance.capture_sources(root)
            (root / 'backend' / 'blood' / 'package.lock').write_text('Lock { changed: true }', encoding='utf8')
            second = acceptance.capture_sources(root)
            self.assertNotEqual(first['sha256'], second['sha256'])
            self.assertIn('backend/blood/main.blood', first['files'])
            self.assertIn('backend/blood/package.lock', first['files'])

    def test_configure_when_narrow_mask_requested_rejects_response_superset(self):
        options = {'version-rolling.mask': '00002000', 'version-rolling.min-bit-count': 1}
        receipt = {'id': 1, 'error': None, 'result': {
            'version-rolling': True, 'version-rolling.mask': '00002000'}}
        self.assertEqual(acceptance.validate_configure(['version-rolling'], options, receipt), 0x2000)
        for mask in ['1fffe000', '00000000', '2000', 'zzzzzzzz']:
            broken = {**receipt, 'result': {**receipt['result'], 'version-rolling.mask': mask}}
            with self.subTest(mask=mask), self.assertRaises(AssertionError):
                acceptance.validate_configure(['version-rolling'], options, broken)

    def test_configure_when_unknown_extension_requested_rejects_unsolicited_enable(self):
        extension = 'unsupported-blood-acceptance'
        receipt = {'id': 1, 'error': None, 'result': {extension: False}}
        self.assertEqual(acceptance.validate_configure([extension], {}, receipt), 0)
        for result in [{extension: True}, {}, {extension: False, 'version-rolling': True}]:
            with self.subTest(result=result), self.assertRaises(AssertionError):
                acceptance.validate_configure([extension], {}, {**receipt, 'result': result})

    def test_finalize_when_case_missing_or_cleanup_incomplete_fails_closed(self):
        report = {'expectedCases': ['a', 'b'], 'cases': [
            {'id': 'a', 'status': 'passed'}, {'id': 'b', 'status': 'passed'}],
            'cleanupCompleted': True, 'sourcesUnchanged': True, 'gatewayUnchanged': True}
        self.assertEqual(acceptance.acceptance_status(report), 'passed')
        for key, value in [('cleanupCompleted', False), ('sourcesUnchanged', False),
                           ('gatewayUnchanged', False), ('cases', report['cases'][:1]),
                           ('error', 'failure after final assertion'),
                           ('cases', [{'id': 'a', 'status': 'passed'},
                                      {'id': 'b', 'status': 'skipped'}])]:
            with self.subTest(key=key, value=value):
                self.assertEqual(acceptance.acceptance_status({**report, key: value}), 'failed')

    def test_report_when_serialized_preserves_newlines_and_unicode(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / 'report.json'
            record = {'message': 'line1' + chr(10) + 'line2', 'value': chr(0x77ff)}
            acceptance.save_json(target, record)
            self.assertEqual(json.loads(target.read_text(encoding='utf8')), record)
            self.assertFalse(target.with_suffix('.json.tmp').exists())


if __name__ == '__main__':
    unittest.main()
