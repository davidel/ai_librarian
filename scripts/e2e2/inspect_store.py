"""Read-only inspection of an e2e index store."""
import argparse
import json
import sqlite3


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--db",
                      default=".chatty/scratch/e2e2/build/index.db",
                      help="index store to inspect (read-only; run "
                      "artifacts live under .chatty/scratch/, never "
                      "in-tree)")
  args = parser.parse_args()

  # Read-only URI open: a plain connect() would create an empty DB
  # file (and its parent dir) when the path is missing or mistyped.
  conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
  cur = conn.cursor()
  print("packages:")
  for row in cur.execute("SELECT package_id, version, language, origin_type,"
                         " root_folder_name FROM packages"):
    print(" ", row)
  print("\nsymbols:", cur.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])
  for row in cur.execute(
      "SELECT kind, qualified_name, substr(summary, 1, 70), length(summary) "
      "FROM symbols ORDER BY kind, qualified_name"):
    preview = row[2] if row[2] else ""
    print(f"  {row[0]:<10} {row[1]:<42} len={row[3]:<4} {preview}")
  # Deferrals are a per-package kv side record, not symbols columns:
  # "pkg:<package_id>:deferred" -> {members: {reason, error}} (see
  # IndexPipeline._persist_deferred).
  for (key,) in cur.execute("SELECT key FROM kv_symbol WHERE key LIKE '%:deferred'"):
    blob = cur.execute("SELECT blob FROM kv_symbol WHERE key = ?", (key,)).fetchone()[0]
    try:
      entries = json.loads(blob)
    except ValueError:
      entries = {}
    print(f"deferred: {len(entries)} entries in {key}")
    for members, entry in entries.items():
      print(f"  DEFERRED {members}: {entry.get('reason')}"
            f" {str(entry.get('error'))[:100]}")
  print("\nkv_symbol keys:", [r[0] for r in cur.execute("SELECT key FROM kv_symbol")])
  row = cur.execute(
      "SELECT blob FROM kv_symbol WHERE key LIKE '%websearch%'").fetchone()
  if row:
    print("\nwebsearch finding sample:")
    try:
      print(json.dumps(json.loads(row[0]), indent=1)[:1500])
    except Exception:  # not JSON — print raw
      print(str(row[0])[:1500])
  conn.close()


if __name__ == "__main__":
  main()
