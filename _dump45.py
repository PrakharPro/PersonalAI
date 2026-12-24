import sqlite3, json, textwrap

db = sqlite3.connect('data/experience_graph.db')
db.row_factory = sqlite3.Row
cur = db.cursor()
cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
print("TABLES:", [r[0] for r in cur.fetchall()])
cur.execute("PRAGMA table_info(procedural_playbooks)")
cols = cur.fetchall()
print("COLS:", [(c[1], c[2]) for c in cols])

cur.execute("SELECT * FROM procedural_playbooks WHERE id=45")
row = cur.fetchone()
if row is None:
    print("NO ROW id=45")
    raise SystemExit
print("=" * 60)
for k in row.keys():
    v = row[k]
    s = str(v)
    if len(s) > 1200:
        s = s[:1200] + " ...[TRUNC %d total]" % len(str(v))
    print("### %s:\n%s\n" % (k, s))
