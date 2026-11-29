\copy (SELECT row_id, op, payload FROM change_log ORDER BY seq) TO 'E:/pgtmp2924/scenario_a_change_log_capture.csv' WITH (FORMAT csv, HEADER true)
