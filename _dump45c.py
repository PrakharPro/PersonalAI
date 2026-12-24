import sqlite3, json
db = sqlite3.connect('data/experience_graph.db')
db.row_factory = sqlite3.Row
cur = db.cursor()
for t in ('entity_edges', 'entity_nodes'):
    cur.execute("PRAGMA table_info(%s)" % t)
    print(t, [c[1] for c in cur.fetchall()])
cur.execute("SELECT * FROM entity_edges")
rows = [dict(x) for x in cur.fetchall()]
hits = [x for x in rows if 'playbook' in str(x).lower() and '45' in str(x)]
print("EDGE HITS:", len(hits))
for h in hits[:10]:
    print(h)
print("sample edges:", rows[:3])
print("---- playbook-ish node names for 45")
cur.execute("SELECT * FROM entity_nodes")
n = [dict(x) for x in cur.fetchall() if '45' in str(x)[:200] and 'playbook' in str(x).lower()]
print(n[:5])
