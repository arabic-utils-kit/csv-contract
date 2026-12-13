import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).with_name('csv_contract.py')


class ContractCLI(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.schema = {'version': 1, 'fields': [
            {'name': 'id', 'type': 'integer'},
            {'name': 'name', 'type': 'text', 'required': True},
            {'name': 'amount', 'type': 'decimal', 'minimum': '0'},
            {'name': 'paid', 'type': 'boolean'},
            {'name': 'when', 'type': 'date'},
        ], 'primary_key': ['id']}
        self.header = 'id,name,amount,paid,when\n'

    def write(self, name, data):
        path = self.root / name
        path.write_bytes(data.encode('utf-8') if isinstance(data, str) else data)
        return path

    def invoke(self, *args, schema=None, code=0):
        schema = json.dumps(self.schema) if schema is None else schema
        cmd = [sys.executable, str(SCRIPT), args[0], str(self.write('schema.json', schema)), *map(str, args[1:])]
        run = subprocess.run(cmd, text=True, capture_output=True, timeout=10)
        self.assertEqual(run.returncode, code, (run.stdout, run.stderr))
        return json.loads(run.stdout) if run.stdout else run.stderr

    def check(self, text, *, code=0, options=()):
        return self.invoke('check', self.write('input.csv', text), *options, code=code)

    def test_bom_quoted_utf8_multiline_and_reordered_header(self):
        report = self.check('\ufeffname,id,when,paid,amount\r\n"باب, أزرق\r\nثانٍ",01,2024-02-29,true,+1.00\r\n')
        self.assertEqual(report, dict(rows=1, errors=0, omitted_issues=0, issues=[]))

    def test_error_cap_still_counts_each_failure(self):
        report = self.check(self.header + '1,secret,-1,yes,2026-02-29\n2,,,,\n', code=1,
                            options=('--max-errors', '1'))
        self.assertEqual((report['errors'], report['omitted_issues']), (4, 3))
        self.assertEqual(report['issues'], [dict(code='minimum', line=2, column='amount')])
        self.assertNotIn('secret', json.dumps(report))

    def test_duplicate_key_uses_typed_value_and_physical_line(self):
        report = self.check(self.header + '001,"خط\nline 2",,,\n+1,same key,,,\n', code=1)
        self.assertEqual(report['issues'], [dict(code='duplicate_key', line=4, first_line=2)])

    def test_missing_key_and_ragged_row(self):
        report = self.check(self.header + ',name,,,\n2,too,short\n', code=1)
        self.assertEqual([i['code'] for i in report['issues']], ['required', 'row_width'])

    def test_missing_unexpected_and_duplicate_headers(self):
        report = self.check(self.header.replace('amount', 'secret_header'), code=1)
        self.assertEqual([i['code'] for i in report['issues']], ['missing_column', 'unexpected_column'])
        self.assertNotIn('secret_header', json.dumps(report))
        self.assertEqual(self.check('id,id\n', code=1)['issues'][0]['code'], 'duplicate_header')

    def test_malformed_quoting_and_empty_input(self):
        self.assertEqual(self.check(self.header + '1,"unclosed\n', code=1)['issues'][0]['code'],
                         'csv_syntax_or_field_limit')
        self.assertEqual(self.check('', code=1)['issues'][0]['code'], 'missing_header')

    def test_delimiter_nulls_extras_and_composite_key(self):
        self.schema.update(delimiter=';', primary_key=['id', 'when'], nulls=['NA', ''], allow_extra=True)
        report = self.check('id;name;amount;paid;when;extra\n1;A;NA;;2026-12-13;a\n'
                            '1;A;3;;2026-12-14;b\n1;A;;;NA;c\n', code=1)
        self.assertEqual(report['issues'], [dict(code='required', line=4, column='when')])

    def test_duplicate_contract_members_invalid_bounds_and_utf8(self):
        path = self.write('input.csv', self.header)
        cases = ['{"version":1,"version":1}', '{"version":true}', '{broken']
        for value in cases:
            with self.subTest(value=value):
                self.assertIn('csv-contract:', self.invoke('check', path, code=2, schema=value))
        self.schema['fields'][2]['maximum'] = '-1'
        self.assertIn('bounds', self.invoke('check', path, code=2))
        del self.schema['fields'][2]['maximum']
        self.assertIn('UTF-8', self.check(b'\xff\xfe', code=2))

    def test_enum_applies_after_type_conversion(self):
        self.schema['fields'][2]['enum'] = ['1.000', '2']
        report = self.check(self.header + '1,A,01.0,,\n2,A,4,,\n', code=1)
        self.assertEqual(report['issues'], [dict(code='enum', line=3, column='amount')])

    def test_diff_counts_preview_exit_and_exact_numeric_canonicalization(self):
        before = self.write('a.csv', self.header + '1,A,1.000000000000000000000000001,,\n2,B,1.3,,\n3,C,-0,,\n')
        after = self.write('b.csv', self.header + '3,C,0.0,,\n1,A,1.000000000000000000000000002,,\n4,D,1,,\n')
        data = self.invoke('diff', before, after, '--diff-samples', '2', '--fail-on-drift', code=1)
        self.assertEqual(data['diff'], dict(added=1, removed=1, changed=1, unchanged=1))
        self.assertEqual(data['omitted_examples'], 1)
        self.assertEqual(data['examples'][1], dict(kind='changed', before_line=2, after_line=3))
        self.assertEqual(self.invoke('diff', before, before, '--fail-on-drift')['diff']['unchanged'], 3)

    def test_diff_with_invalid_input_has_no_comparison(self):
        before = self.write('a.csv', self.header + '1,A,,,\n')
        after = self.write('b.csv', self.header + '1,A,,,\n+1,B,,,\n')
        self.assertIsNone(self.invoke('diff', before, after, code=1)['diff'])
        self.schema['primary_key'] = []
        self.assertIn('primary_key', self.invoke('diff', before, before, code=2))

    def test_seeded_diff_against_in_memory_reference(self):
        rng = random.Random(7)
        old = {i: rng.randrange(4) for i in rng.sample(range(2000), 900)}
        new = {i: rng.randrange(4) for i in rng.sample(range(2000), 1000)}
        def make(name, values):
            return self.write(name, self.header + ''.join(f'{k},test,{v}.000,,\n' for k, v in values.items()))
        common = old.keys() & new.keys()
        result = self.invoke('diff', make('a.csv', old), make('b.csv', new))['diff']
        self.assertEqual(result, dict(added=len(new.keys()-old.keys()), removed=len(old.keys()-new.keys()),
                                      changed=sum(old[k] != new[k] for k in common),
                                      unchanged=sum(old[k] == new[k] for k in common)))


if __name__ == '__main__':
    unittest.main()
