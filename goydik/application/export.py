"""Bounded CSV/JSONL serialization shared by the bot and the local exporter."""
import csv
import io
import json

from goydik.application.ports import TrainingRepository

MAX_PART = 8 * 1024 * 1024


def csv_cell(value):
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def csv_line(values):
    stream = io.StringIO(newline="")
    csv.writer(stream, delimiter=";", quoting=csv.QUOTE_ALL).writerow(map(csv_cell, values))
    return stream.getvalue().encode("utf-8")


def export_parts(store: TrainingRepository, fmt="csv", days=0, rated=False, chat=None, max_bytes=MAX_PART):
    """Split only between examples. Repeat the spreadsheet header in each CSV document."""
    if fmt not in {"csv", "jsonl"}:
        raise ValueError("Поддерживаются csv и jsonl.")
    header = b""
    buf = bytearray()
    count = 0
    for row in store.rows(days, rated, chat):
        if fmt == "csv":
            if not header:
                header = b"\xef\xbb\xbf" + csv_line(row.keys())
            data = csv_line(row.values())
        else:
            data = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if count and len(buf) + len(data) > max_bytes:
            yield bytes(buf), count
            buf.clear()
            count = 0
        if not count:
            buf.extend(header)
        buf.extend(data)
        count += 1
    if count:
        yield bytes(buf), count
