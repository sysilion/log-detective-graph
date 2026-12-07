// Suspects a flat search would raise, and why the graph rules them out: no path to the symptom.
MATCH (sym:ErrorSignature {error_type: 'UpstreamTimeoutException'})
MATCH (d:Deploy)-[:ROLLED_OUT]->(rel:Release)
WHERE d.at >= datetime('2026-12-03T12:00:00Z') AND d.at <= datetime('2026-12-03T14:05:00Z')
OPTIONAL MATCH (rel)<-[:SEEN_IN]-(s:ErrorSignature)
OPTIONAL MATCH path = (s)-[:CAUSES]->*(sym)
RETURN d.id AS deploy, d.at AS at, rel.id AS release, count(path) AS paths_to_checkout_symptom
ORDER BY at;
