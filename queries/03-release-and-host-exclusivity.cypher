// Which releases and hosts of payment emit the root error? (only the canary release on the canary hosts)
MATCH (s:ErrorSignature {error_type: 'IdempotencyKeyFormatException'})-[:OF]->(svc:Service)
MATCH (svc)<-[:OF]-(rel:Release)
OPTIONAL MATCH (s)-[seen:SEEN_IN]->(rel)
WITH rel, sum(coalesce(seen.count, 0)) AS root_errors
OPTIONAL MATCH (rel)<-[:ROLLED_OUT]-(d:Deploy)-[:TO_HOST]->(h:Host)
RETURN rel.id AS release, root_errors, collect(DISTINCT h.name) AS deployed_to
ORDER BY root_errors DESC;
