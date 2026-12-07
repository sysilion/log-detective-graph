// From the root error to the deploy that preceded it, the Jenkins build, its commits, files and authors.
MATCH (s:ErrorSignature {error_type: 'IdempotencyKeyFormatException'})-[sa:STARTED_AFTER]->(d:Deploy)
WITH d, min(sa.gap_s) AS seconds_after_deploy
MATCH (d)-[:FROM_BUILD]->(b:Build)-[:INCLUDES]->(c:Commit)<-[:AUTHORED]-(who:Person)
OPTIONAL MATCH (c)-[:TOUCHES]->(f:File)
RETURN b.id AS build, seconds_after_deploy, c.short AS commit, c.message AS message,
       who.handle AS author, collect(f.name) AS files
ORDER BY commit;
