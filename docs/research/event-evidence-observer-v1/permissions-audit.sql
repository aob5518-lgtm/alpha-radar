-- 仅目录预检。在目标数据库用已有受审运维连接执行，不读取业务行或凭据。
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '2s';
SET LOCAL lock_timeout = '100ms';

SELECT jsonb_build_object('kind','database','name',d.datname,'public_privileges',
  ARRAY(SELECT privilege_type FROM
    aclexplode(COALESCE(d.datacl,acldefault('d',d.datdba))) WHERE grantee=0))
FROM pg_database d WHERE d.datallowconn ORDER BY d.datname;

SELECT jsonb_build_object('kind','login_roles','entries',COALESCE(jsonb_agg(
  jsonb_build_object('role',rolname,'superuser',rolsuper,'bypassrls',rolbypassrls,
    'inherit',rolinherit,'create_role',rolcreaterole,'create_db',rolcreatedb,
    'replication',rolreplication) ORDER BY rolname),'[]'::jsonb))
FROM pg_roles WHERE rolcanlogin;

SELECT jsonb_build_object('kind','role_membership','entries',COALESCE(jsonb_agg(
  jsonb_build_object('member',m.rolname,'role',r.rolname,'options',
    to_jsonb(a) - 'oid' - 'member' - 'roleid' - 'grantor'
  ) ORDER BY m.rolname,r.rolname),'[]'::jsonb))
FROM pg_auth_members a JOIN pg_roles m ON m.oid=a.member
JOIN pg_roles r ON r.oid=a.roleid;

SELECT jsonb_build_object('kind','schema','schema',n.nspname,
  'public_privileges',ARRAY(SELECT privilege_type FROM
    aclexplode(COALESCE(n.nspacl,acldefault('n',n.nspowner))) WHERE grantee=0))
FROM pg_namespace n WHERE n.nspname NOT LIKE 'pg_temp_%' AND n.nspname NOT LIKE 'pg_toast%'
ORDER BY n.nspname;

SELECT jsonb_build_object('kind','default_acl','owner',r.rolname,
  'schema',n.nspname,'object_type',d.defaclobjtype,'acl',d.defaclacl::text)
FROM pg_default_acl d JOIN pg_roles r ON r.oid=d.defaclrole
LEFT JOIN pg_namespace n ON n.oid=d.defaclnamespace
ORDER BY r.rolname,n.nspname,d.defaclobjtype;
SELECT jsonb_build_object('kind','default_acl_count','count',count(*)) FROM pg_default_acl;

SELECT jsonb_build_object('kind','public_relation_acl','object',
  format('%I.%I',n.nspname,c.relname),'privilege',a.privilege_type)
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
CROSS JOIN LATERAL aclexplode(c.relacl) a
WHERE a.grantee=0 AND n.nspname NOT IN ('pg_catalog','information_schema')
ORDER BY n.nspname,c.relname,a.privilege_type;
SELECT jsonb_build_object('kind','public_column_acl','object',
  format('%I.%I',n.nspname,c.relname),'column',x.attname,'privilege',a.privilege_type)
FROM pg_attribute x JOIN pg_class c ON c.oid=x.attrelid
JOIN pg_namespace n ON n.oid=c.relnamespace
CROSS JOIN LATERAL aclexplode(x.attacl) a
WHERE x.attnum>0 AND NOT x.attisdropped AND a.grantee=0
ORDER BY n.nspname,c.relname,x.attname,a.privilege_type;
SELECT jsonb_build_object('kind','public_business_acl_counts','relation',(
  SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  CROSS JOIN LATERAL aclexplode(c.relacl) a
  WHERE a.grantee=0 AND n.nspname NOT IN ('pg_catalog','information_schema')),
  'column',(SELECT count(*) FROM pg_attribute x CROSS JOIN LATERAL aclexplode(x.attacl) a
  WHERE x.attnum>0 AND NOT x.attisdropped AND a.grantee=0));

SELECT jsonb_build_object('kind','public_security_definer','schema',n.nspname,
  'routine',p.oid::regprocedure::text,'owner',pg_get_userbyid(p.proowner),
  'extension',e.extname,'public_schema_usage',EXISTS(
    SELECT FROM aclexplode(COALESCE(n.nspacl,acldefault('n',n.nspowner))) s
    WHERE s.grantee=0 AND s.privilege_type='USAGE'),
  'schema_usage_required_by_observer',n.nspname='public')
FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
LEFT JOIN pg_depend dep ON dep.classid='pg_proc'::regclass AND dep.objid=p.oid
  AND dep.refclassid='pg_extension'::regclass AND dep.deptype='e'
LEFT JOIN pg_extension e ON e.oid=dep.refobjid
WHERE p.prosecdef AND EXISTS(
  SELECT FROM aclexplode(COALESCE(p.proacl,acldefault('f',p.proowner))) a
  WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
ORDER BY n.nspname,p.oid::regprocedure::text;

SELECT jsonb_build_object('kind','extension','name',e.extname,'version',e.extversion,
  'schema',n.nspname,'member_groups',COALESCE((
  SELECT jsonb_object_agg(catalog, members) FROM (
    SELECT d.classid::regclass::text AS catalog, count(*) AS members FROM pg_depend d
    WHERE d.refclassid='pg_extension'::regclass AND d.refobjid=e.oid AND d.deptype='e'
    GROUP BY d.classid
  ) kinds
  ),'{}'::jsonb),'public_execute_routines',(
    SELECT count(*) FROM pg_depend d JOIN pg_proc p ON p.oid=d.objid
    WHERE d.refclassid='pg_extension'::regclass AND d.refobjid=e.oid AND d.deptype='e'
      AND d.classid='pg_proc'::regclass AND EXISTS(
      SELECT FROM aclexplode(COALESCE(p.proacl,acldefault('f',p.proowner))) a
      WHERE a.grantee=0 AND a.privilege_type='EXECUTE')))
FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace ORDER BY e.extname;

SELECT jsonb_build_object('kind','source_table','owner',pg_get_userbyid(c.relowner),
  'rls',c.relrowsecurity,'forced_rls',c.relforcerowsecurity,
  'columns',ARRAY(SELECT a.attname FROM pg_attribute a WHERE a.attrelid=c.oid
    AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum))
FROM pg_class c WHERE c.oid='public.event_shadow_signals'::regclass;

EXPLAIN (COSTS, FORMAT JSON)
SELECT id, asset_id, market_instrument_id, reference_instrument_id, symbol,
  horizon_minutes, version, settlement_version, direction, score, episode_at,
  confirmed_at, generated_at, expires_at, reference_price, reference_source, assessment
FROM public.event_shadow_signals
WHERE generated_at >= CURRENT_TIMESTAMP - interval '10 minutes' AND generated_at < CURRENT_TIMESTAMP
ORDER BY generated_at,id LIMIT 100;
ROLLBACK;
