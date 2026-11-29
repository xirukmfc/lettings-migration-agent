"""Re-cut the tables of a format before they are written: the same records in another set of files.

A real handover may split one kind of record over several files, by columns or by rows, or put
two kinds in one file. The product must take any of these (CLAUDE.md rule 8), so the generator
can produce them from any format. A format says `extends = "<base>"` and lists `[[reshape]]`
operations, applied in order:

- split_columns: file, key (columns repeated in every part), parts = [{name, columns}], where
  columns = "rest" takes every column not named in another part
- split_rows: file, parts = [names]: the rows dealt into consecutive blocks
- join: left, right, left_key, right_key, name, rename (right column -> new header): every
  right row goes next to its left row; the right key column is dropped (it repeats the left one)
- shuffle_columns: files = "all" or a list; a fixed order from a hash, the first column kept
  first when `keep_first` is true

- double_entry: file, ref, amount, refs, type, account, transaction, debit, credit, bank, accounts
  (client account names: landlord, deposit, unallocated): an accounts export. Each line becomes a
  transaction of two lines: the client's account (credit for money held for the client, debit
  for money paid out) and the other way on the bank account, with the refs left empty. The bank
  line's own ref is the client line's with a "B" after it. (decided 2026-11-29)
- unpad_ids: columns = {file: [headers]}, share: that share of the cells (picked by a hash) is
  written without leading zeros and with a space after it ('L-002' as 'L-2 '), as another system
  writes the same id. Record ids keep their own form; only the references change.

Nothing is lost: every cell of the base tables is in exactly one output file, except key columns,
which are repeated. tests/test_reshape.py checks that (double_entry adds the bank side).
"""

import re
from decimal import Decimal

import hashlib
from dataclasses import dataclass, field


@dataclass
class Table:
    name: str
    headers: list[str]
    rows: list[list[str]] = field(default_factory=list)
    total_row: bool = False  # the last row is a TOTAL line (error 16)


def _find(tables: list[Table], name: str) -> int:
    for i, t in enumerate(tables):
        if t.name == name:
            return i
    raise KeyError(f"reshape: no file {name!r} (files: {[t.name for t in tables]})")


def _project(t: Table, cols: list[str]) -> list[list[str]]:
    idx = [t.headers.index(c) for c in cols]
    return [[r[i] for i in idx] for r in t.rows]


def split_columns(tables: list[Table], op: dict) -> list[Table]:
    i = _find(tables, op["file"])
    t = tables[i]
    key = list(op["key"])
    named = [c for p in op["parts"] if p["columns"] != "rest" for c in p["columns"]]
    for c in key + named:
        if c not in t.headers:
            raise KeyError(f"reshape split_columns: {op['file']} has no column {c!r}")
    out = []
    for p in op["parts"]:
        cols = [c for c in t.headers if c not in key and c not in named] if p["columns"] == "rest" else list(p["columns"])
        cols = key + [c for c in cols if c not in key]
        out.append(Table(p["name"], cols, _project(t, cols), t.total_row))
    return tables[:i] + out + tables[i + 1:]


def split_rows(tables: list[Table], op: dict) -> list[Table]:
    i = _find(tables, op["file"])
    t = tables[i]
    n = len(op["parts"])
    body = t.rows[:-1] if t.total_row else t.rows
    size = -(-len(body) // n)
    out = []
    for k, name in enumerate(op["parts"]):
        rows = body[k * size:(k + 1) * size]
        last = k == n - 1
        if last and t.total_row:
            rows = rows + [t.rows[-1]]
        out.append(Table(name, list(t.headers), rows, t.total_row and last))
    return tables[:i] + out + tables[i + 1:]


def join(tables: list[Table], op: dict) -> list[Table]:
    li, ri = _find(tables, op["left"]), _find(tables, op["right"])
    left, right = tables[li], tables[ri]
    lk, rk = left.headers.index(op["left_key"]), right.headers.index(op["right_key"])
    rename = op.get("rename", {})
    rcols = [c for c in right.headers if c != op["right_key"]]
    new_headers = left.headers + [rename.get(c, c) for c in rcols]
    if len(set(new_headers)) != len(new_headers):
        raise ValueError(f"reshape join: repeated headers {new_headers}: rename the right file's columns")
    by_key: dict[str, list[str]] = {}
    for r in right.rows:
        if r[rk] in by_key:
            raise ValueError(f"reshape join: {op['right']} has two rows for {r[rk]!r}")
        by_key[r[rk]] = [r[right.headers.index(c)] for c in rcols]
    left_keys = {r[lk] for r in left.rows}
    lost = sorted(set(by_key) - left_keys)
    if lost:
        raise ValueError(f"reshape join: rows of {op['right']} with no {op['left']} row would be lost: {lost[:3]}")
    blank = [""] * len(rcols)
    rows = [r + by_key.get(r[lk], blank) for r in left.rows]
    joined = Table(op["name"], new_headers, rows, left.total_row)
    rest = [t for k, t in enumerate(tables) if k not in (li, ri)]
    return rest[:min(li, ri)] + [joined] + rest[min(li, ri):]


def shuffle_columns(tables: list[Table], op: dict, salt: str) -> list[Table]:
    names = {t.name for t in tables} if op.get("files", "all") == "all" else set(op["files"])
    out = []
    for t in tables:
        if t.name not in names:
            out.append(t)
            continue
        fixed = t.headers[:1] if op.get("keep_first") else []
        moving = sorted((h for h in t.headers if h not in fixed),
                        key=lambda h: hashlib.sha256(f"{salt}|{t.name}|{h}".encode()).hexdigest())
        cols = fixed + moving
        out.append(Table(t.name, cols, _project(t, cols), t.total_row))
    return out


def double_entry(tables: list[Table], op: dict) -> list[Table]:
    i = _find(tables, op["file"])
    t = tables[i]
    assert not t.total_row, "double_entry: a ledger with a TOTAL line is not an accounts export"
    h = list(t.headers)
    col = {name: h.index(name) for name in [op["amount"], op["type"], *op["refs"]]}
    out_headers = [op["transaction"], op["account"]] + [x for x in h if x != op["amount"]] + [op["debit"], op["credit"]]
    deposit = re.compile(r"\bdep(osit)?s?\b", re.I)
    rows = []
    for n, r in enumerate(t.rows, start=1):
        value = Decimal(r[col[op["amount"]]] or "0")
        refs_given = any(r[col[x]] for x in op["refs"])
        acct = (op["accounts"]["deposit"] if deposit.search(r[col[op["type"]]] or "")
                else op["accounts"]["landlord"] if refs_given else op["accounts"]["unallocated"])
        rest = [c for k, c in enumerate(r) if h[k] != op["amount"]]
        size = f"{abs(value):.2f}"
        client = [f"TX-{n:05d}", acct] + rest + (["0.00", size] if value >= 0 else [size, "0.00"])
        bank_rest = [("" if h[k] in op["refs"] else (c + "B" if h[k] == op["ref"] else c))
                     for k, c in enumerate(r) if h[k] != op["amount"]]
        bank = [f"TX-{n:05d}", op["bank"]] + bank_rest + ([size, "0.00"] if value >= 0 else ["0.00", size])
        rows += [client, bank]
    return tables[:i] + [Table(t.name, out_headers, rows)] + tables[i + 1:]


def _unpad(v: str) -> str:
    return re.sub(r"\d+", lambda m: str(int(m.group())), v) + " "


def unpad_ids(tables: list[Table], op: dict, salt: str) -> list[Table]:
    out = []
    for t in tables:
        cols = op["columns"].get(t.name)
        if not cols:
            out.append(t)
            continue
        idx = [t.headers.index(c) for c in cols]
        rows = []
        for n, r in enumerate(t.rows):
            r = list(r)
            for k in idx:
                pick = int(hashlib.sha256(f"{salt}|{t.name}|{n}|{k}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
                if r[k] and pick < op["share"]:
                    r[k] = _unpad(r[k])
            rows.append(r)
        out.append(Table(t.name, list(t.headers), rows, t.total_row))
    return out


def apply(tables: list[Table], ops: list[dict], salt: str) -> list[Table]:
    for op in ops:
        kind = op["op"]
        if kind == "split_columns":
            tables = split_columns(tables, op)
        elif kind == "split_rows":
            tables = split_rows(tables, op)
        elif kind == "join":
            tables = join(tables, op)
        elif kind == "shuffle_columns":
            tables = shuffle_columns(tables, op, salt)
        elif kind == "double_entry":
            tables = double_entry(tables, op)
        elif kind == "unpad_ids":
            tables = unpad_ids(tables, op, salt)
        else:
            raise NotImplementedError(f"reshape: unknown op {kind!r}")
    return tables
