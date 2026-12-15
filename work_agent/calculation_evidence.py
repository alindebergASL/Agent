"""Bind named arithmetic inputs to numbered lines already read in the active turn."""

import csv
from bisect import bisect_left
import re
from decimal import Decimal

from .method_scripts import csv_columns


INPUT_PROPERTIES = {key: {"type": "string"} for key in ("name", "value", "source_url", "interpretation")}
INPUT_PROPERTIES["csv_column"] = {
    "type": ["integer", "null"],
    "description": "1-based CSV column containing this value, counting all fields including empty ones. Null for other formats.",
}
CONDITION_PROPERTIES = {key: {"type": "string"} for key in ("applies_to", "source_url", "interpretation")}
NUMBER = re.compile(r"(?<![\w.+-])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+|(?=\.\d))(?:\.\d+)?(?:[eE][+-]?\d{1,3})?(?!\w|\.\d|[-+])")
CURRENCY = r"(?:[$€£¥₹]|USD\b|EUR\b|GBP\b|CAD\b|AUD\b|JPY\b)"


NORMALIZATIONS = (
    (re.compile(rf"\(\s*{CURRENCY}\s*(\d[\d,.]*)\s*\)", re.I), r" -\1 "),
    (re.compile(rf"([+-])\s*{CURRENCY}\s*(?=[\d.])", re.I), r" \1"),
    (re.compile(r"(?<!\w)([+-])\s+(?=[\d.])"), r"\1"),
)


def numeric_matches(cell):
    """Yield (normalized literal, start, end) in the original cell's character coordinates."""
    text = cell.replace("−", "-")
    spans = None
    for pattern, replacement in NORMALIZATIONS:
        pieces, origins = [], []
        cursor = 0
        for match in pattern.finditer(text):
            first, last = match.span()
            literal = match.expand(replacement)
            pieces.extend((text[cursor:first], literal))
            if spans is None:
                origins.extend((i, i + 1) for i in range(cursor, first))
                source_span = (first, last)
            else:
                origins.extend(spans[cursor:first])
                source_span = (spans[first][0], spans[last - 1][1])
            origins.extend([source_span] * len(literal))
            cursor = last
        if pieces:
            text = "".join([*pieces, text[cursor:]])
            origins.extend(spans[cursor:] if spans is not None else
                           ((i, i + 1) for i in range(cursor, len(cell))))
            spans = origins
    for match in NUMBER.finditer(text):
        first, last = match.span()
        left = first - 1
        while left >= 0 and text[left].isspace():
            left -= 1
        if left >= 0 and text[left] == "(":
            right = last
            while right < len(text) and text[right].isspace():
                right += 1
            if right < len(text) and text[right] == ")":
                continue
        if spans is not None:
            first, last = spans[first][0], spans[last - 1][1]
        yield match.group().replace(",", ""), first, last


def numeric_values(cell):
    return (Decimal(literal) for literal, _, _ in numeric_matches(cell))


def _csv_spans(line, continuation=False):
    """Raw field offsets for a physical line. An open quote continues on the next line."""
    pos = 0
    while pos < len(line) or continuation:
        start = pos
        if continuation or line[pos] == '"':
            if not continuation:
                pos += 1
            continuation = False
            while True:
                quote = line.find('"', pos)
                if quote < 0:
                    yield start, None
                    return
                pos = quote + 1
                if pos == len(line) or line[pos] == ",":
                    break
                if line[pos] != '"':
                    raise ValueError("Unexpected text after a quoted CSV field.")
                pos += 1  # Escaped double quote
        else:
            pos = line.find(",", pos)
            if pos < 0:
                pos = len(line)
        yield start, pos
        pos += 1


def incomplete_csv_lines(lines, first, last):
    """Reject fragments even when a page starts in the middle of a quoted field."""
    incomplete = set()
    continuation = False
    for number in range(1, last + 1):
        line = lines[number - 1]
        if not continuation and '"' not in line:
            continue
        if continuation and number >= first:
            incomplete.add(number)
        try:
            for _, end in _csv_spans(line, continuation):
                continuation = end is None
        except ValueError:
            # Subsequent column positions are ambiguous after malformed quoting.
            incomplete.update(range(max(number, first), last + 1))
            break
        if continuation and number >= first:
            incomplete.add(number)
    return incomplete


def _csv_fields(line, start, end):
    """Translate raw excerpt offsets through CSV quotes, including very long fields."""
    for column, (field_start, field_end) in enumerate(_csv_spans(line), 1):
        if field_end is None or field_start >= end:
            return
        if field_end <= start:
            continue
        cell = line[field_start:field_end]
        lo, hi = max(start - field_start, 0), min(end, field_end) - field_start
        if cell.startswith('"'):
            offsets = []
            i = 1
            while i < len(cell):
                if cell[i] == '"':
                    i += 1
                    if i == len(cell) or cell[i] != '"':
                        break
                offsets.append(i)
                i += 1
            cell = "".join(cell[index] for index in offsets)
            lo, hi = bisect_left(offsets, lo), bisect_left(offsets, hi)
        yield column, cell, lo, hi


def range_values(filename, line, start, end, *, csv_columns=None):
    """Keep visible literals per column without losing the flat list used for other readers."""
    if start == end or not any(ch.isdecimal() for ch in line[start:end]):
        return []
    fields = [(None, line, start, end)]
    if filename.lower().endswith(".csv"):
        fields = _csv_fields(line, start, end)
    elif filename.lower().endswith((".xlsx", ".docx")):
        columns = line.split("\t", 2)
        if len(columns) == 3:
            if columns[1] not in ("number", "text"):
                return []
            offset = len(line) - len(columns[2])
            fields = [(None, columns[2], max(0, start - offset), end - offset)]
    values = []
    for column, field, lo, hi in fields:
        visible = [literal for literal, first, last in numeric_matches(field)
                   if first >= lo and last <= hi and len(literal) <= 64]
        if column and csv_columns is not None and visible:
            csv_columns[str(column)] = list(dict.fromkeys(visible))
        values.extend(visible)
    return list(dict.fromkeys(values))


def _csv_literal(value, supplied, candidates):
    # Decimal alone equates a padded identifier with an ordinary quantity.
    # Preserve the digit spelling of zero-padded integers even in a selected field.
    for candidate in candidates:
        if candidate != supplied and (re.fullmatch(r"[+-]?0[0-9]+", candidate)
                                      or re.fullmatch(r"[+-]?0[0-9]+", supplied)):
            continue
        if value == Decimal(candidate):
            return candidate
    return None


def _csv_binding(item, line, value, receipts):
    column = item.get("csv_column")
    if type(column) is not int or not 1 <= column < 2**63:
        raise ValueError("Provide csv_column, the 1-based position of the CSV field containing this value.")
    if isinstance(line, list):
        for segment in line:
            literals = segment.get("csv_columns", {}).get(str(column), ())
            match = _csv_literal(value, item["value"], literals)
            if match is not None:
                return dict(item, source_text=segment["text"], source_value=match,
                            start_char=segment["start_char"], end_char=segment["end_char"])
    else:
        try:
            cells = next(csv.reader([line], strict=True), [])
        except csv.Error as exc:
            raise ValueError("Cite a complete CSV row on one line.") from exc
        if column > len(cells):
            raise ValueError(f"CSV column {column} is outside this row of {len(cells)} fields.")
        cell = cells[column - 1]
        match = _csv_literal(value, item["value"], (v for v, _, _ in numeric_matches(cell)))
        if match is not None:
            binding = dict(item, source_text=line, source_field=cell, source_value=match)
            # Column context is optional. Only use a complete first row already
            # read from this exact source, including its revision or pin.
            url = item["source_url"]
            first_url = url.partition("#")[0] + "#L1"
            if first_url != url and first_url in receipts and isinstance(receipts[first_url][1], str):
                try:
                    labels = csv_columns(receipts[first_url][1].encode("utf-8"))
                except ValueError:
                    return binding
                if len(labels) == len(cells) and len(labels[column - 1]) <= 100:
                    binding["column_first_row"] = labels[column - 1]
            return binding
    raise ValueError(f"Read the complete value for {item['name']} in CSV column {column} and check the field.")


def calculate_with_evidence(expression, inputs, receipts, calculate, conditions=()):
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= 16:
        raise ValueError("Bind 1 to 16 named inputs to numbered source lines already read.")
    values, bindings = {}, []
    for item in inputs:
        if (not isinstance(item, dict) or item.keys() - INPUT_PROPERTIES.keys()
                or not all(isinstance(item.get(k), str) for k in INPUT_PROPERTIES if k != "csv_column")):
            raise ValueError("Each input needs a name, numeric value, source_url and interpretation.")
        name, literal, url = item["name"], item["value"], item["source_url"]
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,39}", name) or name in values:
            raise ValueError("Use distinct variable names starting with a letter.")
        if len(literal) > 64 or not re.fullmatch(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d{1,3})?", literal):
            raise ValueError("Provide the numeric source value as a decimal string.")
        if not 1 <= len(item["interpretation"].strip()) <= 500:
            raise ValueError("Explain what this value means, including any operative condition.")
        if url not in receipts:
            raise ValueError("Read the exact source line first, then use its URL with a #L line anchor.")
        filename, line = receipts[url]
        value = Decimal(literal)
        if filename.lower().endswith(".csv"):
            bindings.append(_csv_binding(item, line, value, receipts))
            values[name] = value
            continue
        if item.get("csv_column") is not None:
            raise ValueError("Set csv_column to null for non-CSV evidence.")
        if isinstance(line, list):
            for segment in line:
                if any(value == Decimal(candidate) for candidate in segment["numeric_values"]):
                    bindings.append({**item, "source_text": segment["text"],
                                     "start_char": segment["start_char"], "end_char": segment["end_char"]})
                    values[name] = value
                    break
            else:
                raise ValueError(f"Read a range containing the complete numeric value for {name}.")
            continue
        cells = [line]
        if filename.lower().endswith((".xlsx", ".docx")) and "\t" in line:
            fields = line.split("\t", 2)
            if len(fields) == 3:
                cells = [fields[2]] if fields[1] in ("number", "text") else []
        if not any(value in numeric_values(cell) for cell in cells):
            raise ValueError(f"The cited line does not contain the value given for {name}.")
        values[name] = value
        bindings.append({**item, "source_text": line})
    if not isinstance(conditions, (list, tuple)) or len(conditions) > 16:
        raise ValueError("Supply up to 16 governing passages.")
    governing_passages = []
    for condition in conditions:
        if (not isinstance(condition, dict) or condition.keys() != CONDITION_PROPERTIES.keys()
                or not all(isinstance(value, str) for value in condition.values())
                or condition["applies_to"] not in values or condition["source_url"] not in receipts
                or not 1 <= len(condition["interpretation"].strip()) <= 500):
            raise ValueError("Tie each condition to a bound input and a previously read passage, and explain it.")
        passage = receipts[condition["source_url"]][1]
        if isinstance(passage, list):
            # A condition has no numeric operand to identify its passage. Keep
            # the excerpts and their positions distinct rather than joining gaps.
            governing_passages.append({**condition, "source_ranges": [
                (segment["start_char"], segment["end_char"]) for segment in passage
            ]})
        else:
            governing_passages.append({**condition, "source_text": passage})
    return {"expression": expression, "result": calculate(expression, values),
            "inputs": bindings, "conditions": governing_passages}
