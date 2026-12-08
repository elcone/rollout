SELECT table_catalog, table_type
FROM information_schema.tables
WHERE table_catalog = current_database()
    AND table_schema = ?
    AND table_name = ?
    AND table_type IN ('BASE TABLE', 'VIEW')
