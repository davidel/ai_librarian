"""Line-delimited JSON reading and writing."""

import json


def read_jsonl(path):
  """Read a JSONL file into a list of dicts, skipping blank lines."""
  records = []
  with open(path, encoding="utf-8") as handle:
    for line in handle:
      if line.strip():
        records.append(json.loads(line))
  return records


def write_jsonl(path, records):
  """Write records as compact JSON lines, one per document."""
  with open(path, "w", encoding="utf-8") as handle:
    for record in records:
      handle.write(json.dumps(record, separators=(",", ":")) + "\n")


def append_jsonl(path, record):
  """Append a single record as one JSON line."""
  with open(path, "a", encoding="utf-8") as handle:
    handle.write(json.dumps(record, separators=(",", ":")) + "\n")
