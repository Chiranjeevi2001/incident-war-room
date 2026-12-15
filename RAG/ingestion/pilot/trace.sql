-- Bind start_utc and end_utc as UTC TIMESTAMP values. The end is exclusive.
SELECT e.event_utc, e.service_name, e.severity, e.trace_id,
       JSON_VALUE(e.record_json, '$.message') AS message,
       s.object_key || ':L' || TO_CHAR(e.line_no, 'FM999999999999') AS citation,
       e.record_json
  FROM plp1_r_events e
  JOIN plp1_r_sources s
    ON s.dataset_id = e.dataset_id AND s.source_id = e.source_id
 WHERE e.dataset_id = :dataset_id AND e.trace_id = :trace_id
   AND e.event_utc >= :start_utc AND e.event_utc < :end_utc
 ORDER BY e.event_utc, e.service_name, s.object_key, e.line_no;
