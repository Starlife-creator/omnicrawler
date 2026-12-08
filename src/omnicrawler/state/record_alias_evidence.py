"""Static, host-only SQL projection for delivery: only alias-conflict arrays, never all evidence."""

# The fast path avoids parsing ordinary field evidence without a conflict key.
# Escaped JSON keys still take the parsed path. Never interpolate user input.
ALIAS_EVIDENCE_SQL = """CASE
    WHEN instr(evidence_json, '_field_alias_conflicts') > 0 OR instr(evidence_json, char(92) || 'u') > 0
    THEN (SELECT json_group_object(e.key, json(e.value)) FROM json_each(records.evidence_json) AS e
          WHERE e.type='array' AND (e.key='_field_alias_conflicts' OR e.key GLOB '_field_alias_conflicts_[0-9]*'))
    END"""
