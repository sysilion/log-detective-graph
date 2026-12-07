// Walk CAUSES edges (errors that came first in the same traces) upstream from checkout's new error to the root.
MATCH (sym:ErrorSignature)-[:OF]->(:Service {name: 'checkout'})
WHERE sym.first_seen >= datetime('2026-12-03T13:00:00Z')
MATCH p = (root:ErrorSignature)-[:CAUSES]->+(sym)
WHERE NOT EXISTS { (:ErrorSignature)-[:CAUSES]->(root) }
RETURN [n IN nodes(p) | n.service + ' ' + n.error_type] AS chain,
       [r IN relationships(p) | r.traces] AS shared_traces;
