"""Validate tabular exports and compare them by typed primary key, offline."""
import argparse
import csv
from contextlib import closing
from datetime import date
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
from dataclasses import dataclass


class InputError(ValueError):
    """A contract or input cannot be interpreted."""


TYPES = {'text', 'integer', 'decimal', 'date', 'boolean'}
NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)')
INTEGER = re.compile(r'[+-]?[0-9]+')
DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')


def cast(value, kind):
    """Return a typed value suitable for equality or ordering within a column."""
    if kind == 'text':
        return value
    if kind == 'integer' and INTEGER.fullmatch(value):
        return Decimal(value)
    if kind == 'decimal' and NUMBER.fullmatch(value):
        return Decimal(value)
    if kind == 'date' and DATE.fullmatch(value):
        return date.fromisoformat(value)
    if kind == 'boolean' and value in ('true', 'false'):
        return value == 'true'
    raise ValueError('value has the wrong format')


def canonical(value):
    """Canonicalize numbers exactly without relying on the Decimal context."""
    if not isinstance(value, Decimal):
        return value.isoformat() if isinstance(value, date) else value
    if not value:
        return '0'
    result = format(value, 'f')
    return result.rstrip('0').rstrip('.') if '.' in result else result


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InputError('contract contains a duplicate JSON member')
        result[key] = value
    return result


def check_options(item, allowed, label):
    if not isinstance(item, dict) or item.keys() - allowed:
        raise InputError(f'{label} is not an object with recognized options')


@dataclass(frozen=True)
class Field:
    name: str
    kind: str
    required: bool
    choices: tuple | None
    minimum: object
    maximum: object


@dataclass(frozen=True)
class Contract:
    fields: tuple[Field, ...]
    key: tuple[str, ...]
    delimiter: str
    nulls: frozenset
    allow_extra: bool


def load_contract(path):
    schema = json.loads(Path(path).read_text(encoding='utf-8-sig'), object_pairs_hook=object_pairs)
    check_options(schema, {'version', 'fields', 'primary_key', 'delimiter', 'nulls', 'allow_extra'}, 'contract')
    if type(schema.get('version')) is not int or schema['version'] != 1:
        raise InputError('contract version must be integer 1')
    raw_fields = schema.get('fields')
    delim = schema.get('delimiter', ',')
    nulls = schema.get('nulls', [''])
    key = schema.get('primary_key', [])
    extra = schema.get('allow_extra', False)
    if not isinstance(delim, str) or delim not in (',', ';', '\t', '|'):
        raise InputError('unsupported delimiter; choose comma, semicolon, tab or pipe')
    if not isinstance(nulls, list) or any(not isinstance(x, str) for x in nulls):
        raise InputError('nulls must be a list of strings')
    if not isinstance(key, list) or any(not isinstance(x, str) for x in key) or len(set(key)) != len(key):
        raise InputError('primary_key must list distinct field names')
    if type(extra) is not bool or not isinstance(raw_fields, list) or not raw_fields:
        raise InputError('allow_extra must be boolean and fields must be a nonempty list')
    fields = []
    names = set()
    for raw in raw_fields:
        check_options(raw, {'name', 'type', 'required', 'enum', 'minimum', 'maximum'}, 'field')
        name, kind, required = raw.get('name'), raw.get('type'), raw.get('required', False)
        if not isinstance(name, str) or not name.strip() or name in names:
            raise InputError('field names must be nonblank and distinct')
        if not isinstance(kind, str) or kind not in TYPES or type(required) is not bool:
            raise InputError(f'invalid type or required flag for {name!r}')
        names.add(name)
        options = {}
        try:
            for bound in ('minimum', 'maximum'):
                if bound in raw:
                    if kind not in ('integer', 'decimal', 'date') or not isinstance(raw[bound], str):
                        raise ValueError()
                    options[bound] = cast(raw[bound], kind)
            choices = raw.get('enum')
            if 'enum' in raw:
                if not isinstance(choices, list) or not choices or any(not isinstance(x, str) or x in nulls for x in choices):
                    raise ValueError()
                choices = tuple(cast(x, kind) for x in choices)
            low, high = options.get('minimum'), options.get('maximum')
            if low is not None and high is not None and low > high:
                raise ValueError()
        except ValueError as exc:
            raise InputError(f'invalid enum or bounds for {name!r}') from exc
        fields.append(Field(name, kind, required, choices, low, high))
    if set(key) - names:
        raise InputError('primary_key refers to an unknown field')
    return Contract(tuple(fields), tuple(key), delim, frozenset(nulls), extra)


class Report:
    def __init__(self, limit):
        self.limit = limit
        self.rows = 0
        self.errors = 0
        self.issues = []

    def issue(self, code, line, column=None, first_line=None):
        self.errors += 1
        if len(self.issues) < self.limit:
            item = {'code': code, 'line': line}
            if column is not None:
                item['column'] = column
            if first_line is not None:
                item['first_line'] = first_line
            self.issues.append(item)

    def result(self):
        return {'rows': self.rows, 'errors': self.errors, 'issues': self.issues,
                'omitted_issues': self.errors - len(self.issues)}


def validate(path, contract, conn, side, limit):
    report = Report(limit)
    columns = tuple(f.name for f in contract.fields)
    slots = tuple(columns.index(name) for name in contract.key)
    with Path(path).open('r', encoding='utf-8-sig', newline='') as handle:
        records = csv.reader(handle, delimiter=contract.delimiter, strict=True)
        try:
            headers = next(records, None)
            if not headers:
                report.issue('missing_header', 1)
                return report
            if len(set(headers)) != len(headers):
                report.issue('duplicate_header', 1)
                return report
            if any(not h.strip() for h in headers):
                report.issue('blank_header', 1)
            for name in columns:
                if name not in headers:
                    report.issue('missing_column', 1, name)
            if not contract.allow_extra:
                # Unrecognized headers may themselves contain private data.
                for header in headers:
                    if header not in columns:
                        report.issue('unexpected_column', 1)
            if report.errors:
                return report
            positions = tuple(headers.index(name) for name in columns)
            while True:
                start = records.line_num + 1
                row = next(records, None)
                if row is None:
                    break
                if not row:
                    continue
                report.rows += 1
                if len(row) != len(headers):
                    report.issue('row_width', start)
                    continue
                parsed = []
                previous = report.errors
                for field, pos in zip(contract.fields, positions):
                    raw = row[pos]
                    value = None
                    if raw in contract.nulls:
                        if field.required or field.name in contract.key:
                            report.issue('required', start, field.name)
                    else:
                        try:
                            value = cast(raw, field.kind)
                        except ValueError:
                            report.issue('type', start, field.name)
                        else:
                            if field.choices is not None and value not in field.choices:
                                report.issue('enum', start, field.name)
                            if field.minimum is not None and value < field.minimum:
                                report.issue('minimum', start, field.name)
                            if field.maximum is not None and value > field.maximum:
                                report.issue('maximum', start, field.name)
                    parsed.append(canonical(value))
                # Only valid rows participate in duplicate detection or drift.
                if report.errors == previous and slots:
                    key_data = encode([parsed[i] for i in slots])
                    fp = hashlib.sha256(encode(parsed).encode('utf-8')).digest()
                    try:
                        conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)', (side, key_data, start, fp))
                    except sqlite3.IntegrityError:
                        first = conn.execute('SELECT line FROM records WHERE side=? AND key=?', (side, key_data)).fetchone()[0]
                        report.issue('duplicate_key', start, first_line=first)
        except csv.Error:
            report.issue('csv_syntax_or_field_limit', max(records.line_num, 1))
    return report


def run(args):
    contract = load_contract(args.schema)
    if args.command == 'diff' and not contract.key:
        raise InputError('diff needs a nonempty primary_key')
    # Empty filename gives SQLite a temporary database, automatically removed on close.
    with closing(sqlite3.connect('')) as db:
        db.execute('CREATE TABLE records (side INTEGER NOT NULL, key TEXT NOT NULL, line INTEGER NOT NULL, fp BLOB NOT NULL, PRIMARY KEY(side, key)) WITHOUT ROWID')
        first = validate(args.first, contract, db, 0, args.max_errors)
        if args.command == 'check':
            return first.result(), int(bool(first.errors))
        second = validate(args.second, contract, db, 1, args.max_errors)
        output = {'before': first.result(), 'after': second.result(), 'diff': None}
        if first.errors or second.errors:
            return output, 1
        row = db.execute('''SELECT count(CASE WHEN b.key IS NULL THEN 1 END),
                                   count(CASE WHEN a.fp != b.fp THEN 1 END),
                                   count(CASE WHEN a.fp = b.fp THEN 1 END)
                            FROM records a LEFT JOIN records b ON b.side=1 AND a.key=b.key
                            WHERE a.side=0''').fetchone()
        removed, changed, unchanged = row
        added = second.rows - changed - unchanged
        output['diff'] = dict(added=added, removed=removed, changed=changed, unchanged=unchanged)
        if args.diff_samples:
            # Return source locations without exposing identifiers or changed values.
            sample = db.execute('''SELECT kind, old_line, new_line FROM (
                  SELECT CASE WHEN b.key IS NULL THEN 'removed' ELSE 'changed' END AS kind,
                         a.line AS old_line, b.line AS new_line
                  FROM records a LEFT JOIN records b ON b.side=1 AND a.key=b.key
                  WHERE a.side=0 AND (b.key IS NULL OR a.fp != b.fp)
                  UNION ALL
                  SELECT 'added', NULL, b.line
                  FROM records b LEFT JOIN records a ON a.side=0 AND a.key=b.key
                  WHERE b.side=1 AND a.key IS NULL)
                  ORDER BY kind, old_line, new_line LIMIT ?''', (args.diff_samples,))
            output['examples'] = [dict(kind=kind, before_line=old, after_line=new) for kind, old, new in sample]
            output['omitted_examples'] = added + removed + changed - len(output['examples'])
        return output, int(args.fail_on_drift and bool(added or removed or changed))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name, help_text in [('check', 'Validate one export'), ('diff', 'Compare two valid exports by key')]:
        action = sub.add_parser(name, help=help_text)
        action.add_argument('schema')
        action.add_argument('first', metavar='CSV' if name == 'check' else 'BEFORE')
        if name == 'diff':
            action.add_argument('second', metavar='AFTER')
            action.add_argument('--fail-on-drift', action='store_true')
            action.add_argument('--diff-samples', type=int, default=0, help='Include up to N source-line references for drift')
        action.add_argument('--max-errors', type=int, default=20, help='Error examples per input, not total errors')
    args = parser.parse_args(argv)
    if not 0 <= args.max_errors <= 1000 or not 0 <= getattr(args, 'diff_samples', 0) <= 1000:
        parser.error('--max-errors and --diff-samples must be between 0 and 1000')
    try:
        output, status = run(args)
        print(json.dumps(output, ensure_ascii=True, indent=2))
        return status
    except UnicodeError:
        print('csv-contract: input is not valid UTF-8', file=sys.stderr)
    except (InputError, OSError, json.JSONDecodeError, sqlite3.Error, RecursionError) as exc:
        print(f'csv-contract: {exc}', file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
