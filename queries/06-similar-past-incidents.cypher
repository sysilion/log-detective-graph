// Vector search over postmortems, using each error signature's own embedding as the query.
MATCH (s:ErrorSignature {level: 'ERROR'})
WHERE s.first_seen >= datetime('2026-12-03T13:00:00Z')
CALL (s) {
  MATCH (i:Incident)
  SEARCH i IN (VECTOR INDEX incident_embedding FOR s.embedding LIMIT 1) SCORE AS score
  RETURN i, score
}
RETURN s.id AS signature, i.id AS incident, i.title AS title, round(score, 3) AS score
ORDER BY score DESC;
