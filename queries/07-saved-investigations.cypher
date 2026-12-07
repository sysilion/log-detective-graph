// What earlier runs concluded (written back by `ldg investigate --save` / "Save to graph").
MATCH (inv:Investigation)
OPTIONAL MATCH (inv)-[:FOUND_ROOT]->(root:ErrorSignature)
OPTIONAL MATCH (inv)-[:BLAMES]->(d:Deploy)
OPTIONAL MATCH (inv)-[:SUSPECTS]->(c:Commit)
OPTIONAL MATCH (inv)-[:RULED_OUT]->(x)
RETURN inv.id AS id, inv.question AS question, root.id AS root, d.id AS blamed, c.short AS commit,
       collect(x.id) AS ruled_out, inv.verdict AS verdict;
