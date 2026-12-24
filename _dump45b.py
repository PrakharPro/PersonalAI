import sqlite3, json

db = sqlite3.connect('data/experience_graph.db')
db.row_factory = sqlite3.Row
cur = db.cursor()
cur.execute("SELECT * FROM procedural_playbooks WHERE id=45")
r = dict(cur.fetchone())
print("TITLE_FULL_LEN", len(r['title']))
print("TITLE_FULL:\n", r['title'])
print("STEPS_RAW_LEN", len(r['steps_json']))
print("STEPS_PRETTY:\n", json.dumps(json.loads(r['steps_json']), indent=2))
print("SUMMARY_LEN", len(r['summary']))
print("SUMMARY_FULL:\n", r['summary'])
print("---- row count / id range")
cur.execute("SELECT COUNT(*), MIN(id), MAX(id) FROM procedural_playbooks")
print(cur.fetchone()[:])
print("---- any cols mentioning args/invoke/procedure?")
cur.execute("PRAGMA table_info(procedural_playbooks)")
print([c[1] for c in cur.fetchall()])
print("---- fts row for id 45")
cur.execute("SELECT * FROM procedural_playbooks_fts WHERE rowid=45")
try:
    fr = cur.fetchone()
    print(dict(fr) if fr else None)
except Exception as e:
    print("fts err", e)
print("---- entity edges touching playbook 45")
cur.execute("SELECT * FROM entity_edges WHERE source LIKE '%45%' OR target LIKE '%45%' LIMIT 20")
for e in cur.fetchall():
    print(dict(e))
