-- Fictional seed data for the schema at revision 0002 (legacy fee columns present).
-- Every name, address and amount below is invented for drill purposes only.
SET client_min_messages = warning;

TRUNCATE members, resource_listings, sites, orgs RESTART IDENTITY CASCADE;

INSERT INTO orgs (id, org_id, site_id, name, industry, created_at, created_by, updated_at)
SELECT
    md5(g::text)::uuid,
    md5(g::text)::uuid,
    md5((g + 7)::text)::uuid,
    '会员企业' || lpad(g::text, 3, '0'),
    (ARRAY['先进制造','商贸流通','数字服务','生命健康','文旅会展'])[1 + (g % 5)],
    now() - ((g % 400) || ' days')::interval,
    md5('creator' || g::text)::uuid,
    now() - ((g % 40) || ' days')::interval
FROM generate_series(1, 100) AS g;

INSERT INTO sites (id, org_id, site_id, name, city, created_at, updated_at)
SELECT
    md5('site' || g::text)::uuid,
    md5(g::text)::uuid,
    md5('site' || g::text)::uuid,
    '会员空间·' || lpad(g::text, 3, '0') || '号馆',
    (ARRAY['上海','苏州','杭州','南京','合肥'])[1 + (g % 5)],
    now() - ((g % 200) || ' days')::interval,
    now() - ((g % 30) || ' days')::interval
FROM generate_series(1, 12) AS g;

-- 5000 members; legacy fee is a NUMERIC USD column that the platform is migrating away from.
INSERT INTO members (id, org_id, site_id, full_name, email, legacy_plan_code, monthly_fee_usd, joined_on, created_at, created_by, updated_at)
SELECT
    md5('member' || g::text)::uuid,
    md5((1 + (g % 100))::text)::uuid,
    md5('site' || (1 + (g % 12))::text)::uuid,
    '测试联系人' || lpad(g::text, 4, '0'),
    'member' || lpad(g::text, 4, '0') || '@example.invalid',
    (ARRAY['BASIC','PRO','ENT'])[1 + (g % 3)],
    (ARRAY[199.00, 299.00, 499.00, 0.01, 1.005, 88.88])[1 + (g % 6)]::numeric(12,2),
    date '2023-01-01' + ((g % 900) || ' days')::interval,
    now() - ((g % 500) || ' days')::interval,
    md5('creator' || g::text)::uuid,
    now() - ((g % 20) || ' days')::interval
FROM generate_series(1, 5000) AS g;

ANALYZE orgs;
ANALYZE sites;
ANALYZE members;
