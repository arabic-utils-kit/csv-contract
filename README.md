# CSV Contract

**Catch broken exports before importing them.** Describe the columns you expect, check a CSV against that contract, then compare two valid exports by primary key. Reports point to source lines without printing the row values.

يتحقق من ملفات CSV قبل استيرادها، ويكشف السجلات المضافة والمحذوفة والمتغيّرة من دون رفع البيانات إلى أي خدمة.

## Quick start

Use Python 3.10+ with its standard `sqlite3` module. Run these from the repository root. No installation or network access is needed.

```sh
python csv_contract.py check examples/orders.json examples/before.csv
python csv_contract.py diff examples/orders.json examples/before.csv examples/after.csv --diff-samples 3
python csv_contract.py check examples/orders.json examples/invalid.csv --max-errors 2
```

The comparison reports one added, one removed, one changed and one unchanged order. The invalid example reports a repeated key, impossible date, negative amount and unrecognized status. `--max-errors` caps displayed examples, not the total count. Add `--fail-on-drift` to make any addition, removal or change fail an import gate.

## Write a contract

```json
{
  "version": 1,
  "fields": [
    {"name": "site", "type": "text"},
    {"name": "day", "type": "date"},
    {"name": "units", "type": "integer", "required": true, "minimum": "0"}
  ],
  "primary_key": ["site", "day"],
  "nulls": ["", "NA"],
  "delimiter": ",",
  "allow_extra": false
}
```

- Field names must be distinct. All declared headers must exist, but order does not matter. `allow_extra` accepts undeclared columns and omits them from comparisons; it defaults to `false`. Duplicate or blank headers always fail.
- Field types: `text` is exact; `integer` accepts signed ASCII digits; `decimal` is exact base-10 notation without exponent or thousands separator; `date` uses `YYYY-MM-DD`; `boolean` is the literal `true` or `false`. No implicit whitespace trimming or case folding is performed.
- `required` defaults to `false`. The `nulls` array defaults to `[""]`; matches are exact. All primary-key fields must be populated, and key tuples must be unique across valid rows. A primary key is optional for `check` and required for `diff`.
- `enum` is a nonempty array of strings parsed as the field type. `minimum` and `maximum` are inclusive strings for dates or numbers. Unknown settings and duplicate JSON members are rejected. Separators: comma, semicolon, tab or pipe.
- Input must be UTF-8 (a BOM is allowed). The parser supports quoted separators, embedded newlines and doubled quotes. It ignores entirely blank data lines. Reports use 1-based physical input lines; regular row diagnostics point to the first line of a record, and a CSV parse failure points to the line reached by the parser. The runtime's CSV field-size limit applies.

## Read the report

| Exit | Meaning |
| --- | --- |
| `0` | Inputs valid; either drift not found or `--fail-on-drift` not requested. |
| `1` | Input validation issue, or drift detected with `--fail-on-drift`. Invalid inputs have no diff. |
| `2` | Invalid command/contract or unreadable input, including invalid UTF-8. |

A diff is a row-level comparison of declared columns, not a formatted text patch. CSV row order, header order and equivalent number spellings are ignored. For example, `1.00` and `1` are equal in a decimal field but different in a text field. `--diff-samples N` adds up to N source-line pairs for finding the records in your input files. The tool uses a temporary local SQLite index for exact typed key matching and SHA-256 row fingerprints. The temporary index contains primary-key values; run on a trusted machine and keep any shared reports private if line numbers or schema names are sensitive. Inputs are never rewritten.

CSV conventions are based on [RFC 4180](https://www.rfc-editor.org/rfc/rfc4180). The [Data Package Table Schema](https://datapackage.org/standard/table-schema/) documents the same broader need for tabular types, constraints and primary keys; CSV Contract uses its own small JSON format, not a compatible Table Schema implementation.

Run the tests with `python -m unittest -v`. The bundled examples use fictional records only. MIT licensed.
