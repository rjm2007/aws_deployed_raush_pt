-- Bump every sequence owned by a public table column (serial/bigserial/identity) to max(column),
-- so new inserts don't collide with restored ids. Empty table → next value 1. Idempotent; run after restore.
DO $$
DECLARE r record; m bigint;
BEGIN
  FOR r IN
    SELECT s.oid::regclass AS seq, tb.oid::regclass AS tbl, a.attname AS col
      FROM pg_depend d
      JOIN pg_class s  ON s.oid = d.objid AND s.relkind = 'S'
      JOIN pg_class tb ON tb.oid = d.refobjid
      JOIN pg_namespace n ON n.oid = tb.relnamespace AND n.nspname = 'public'
      JOIN pg_attribute a ON a.attrelid = tb.oid AND a.attnum = d.refobjsubid
     WHERE d.deptype IN ('a', 'i')
  LOOP
    EXECUTE format('SELECT max(%I) FROM %s', r.col, r.tbl) INTO m;
    IF m IS NULL THEN
      PERFORM setval(r.seq, 1, false);
    ELSE
      PERFORM setval(r.seq, m, true);
    END IF;
    RAISE NOTICE 'fix_sequences: % -> %', r.seq, coalesce(m, 0);
  END LOOP;
END $$;
