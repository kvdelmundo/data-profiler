-- SQL Server inventory helpers (metadata only: no table data is read).
-- Run in SSMS against the source database to decide scope before profiling.

-- 1) Tables with approximate row counts (from partition stats; use COUNT(*) for exact reconciliation)
SELECT s.name AS schema_name,
       t.name AS table_name,
       SUM(p.rows) AS approx_rows,
       t.modify_date AS schema_last_changed
FROM sys.tables t
JOIN sys.schemas s    ON s.schema_id = t.schema_id
JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id IN (0, 1)
GROUP BY s.name, t.name, t.modify_date
ORDER BY approx_rows DESC;

-- 2) All columns with types (handy for picking tables and spotting sensitive columns)
SELECT TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION, COLUMN_NAME, DATA_TYPE,
       CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE
FROM INFORMATION_SCHEMA.COLUMNS
ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION;

-- 3) Columns whose names suggest sensitive data: review and add to exclude_fields / patterns
SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE
FROM INFORMATION_SCHEMA.COLUMNS
WHERE COLUMN_NAME LIKE '%ssn%'    OR COLUMN_NAME LIKE '%social%' OR COLUMN_NAME LIKE '%tax%'
   OR COLUMN_NAME LIKE '%tin%'    OR COLUMN_NAME LIKE '%birth%'  OR COLUMN_NAME LIKE '%dob%'
   OR COLUMN_NAME LIKE '%passport%' OR COLUMN_NAME LIKE '%license%' OR COLUMN_NAME LIKE '%card%'
   OR COLUMN_NAME LIKE '%acct%'   OR COLUMN_NAME LIKE '%account_n%' OR COLUMN_NAME LIKE '%bank%'
   OR COLUMN_NAME LIKE '%routing%' OR COLUMN_NAME LIKE '%password%' OR COLUMN_NAME LIKE '%salary%'
   OR COLUMN_NAME LIKE '%medical%' OR COLUMN_NAME LIKE '%diag%'
ORDER BY TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME;

-- 4) Candidate audit / last-modified columns (for last_modified_field in the config)
SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE
FROM INFORMATION_SCHEMA.COLUMNS
WHERE DATA_TYPE IN ('datetime', 'datetime2', 'smalldatetime', 'datetimeoffset', 'date')
  AND (COLUMN_NAME LIKE '%modif%' OR COLUMN_NAME LIKE '%updat%' OR COLUMN_NAME LIKE '%chang%'
       OR COLUMN_NAME LIKE '%last%')
ORDER BY TABLE_SCHEMA, TABLE_NAME;
