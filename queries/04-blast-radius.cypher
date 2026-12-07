// Everything downstream of any error that started after deploy #418: services, tiers, event counts.
MATCH (d:Deploy {id: 'deploy:payment-service-deploy#418'})<-[:STARTED_AFTER]-(start:ErrorSignature)
MATCH (start)-[:CAUSES]->*(s:ErrorSignature)-[:OF]->(svc:Service)
WITH DISTINCT svc, s
RETURN svc.name AS service, svc.tier AS tier, svc.team AS team, collect(DISTINCT s.error_type) AS errors, sum(s.count) AS events
ORDER BY tier, service;
