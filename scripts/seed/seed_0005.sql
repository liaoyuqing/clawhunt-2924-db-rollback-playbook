-- Fictional seed data for the schema at revision 0005 (cents-only fee column).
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

INSERT INTO members (id, org_id, site_id, full_name, email, monthly_fee_cents, joined_on, created_at, created_by, updated_at)
SELECT
    md5('member' || g::text)::uuid,
    md5((1 + (g % 100))::text)::uuid,
    md5('site' || (1 + (g % 12))::text)::uuid,
    '测试联系人' || lpad(g::text, 4, '0'),
    'member' || lpad(g::text, 4, '0') || '@example.invalid',
    (ARRAY[19900, 29900, 49900, 1, 101, 8888])[1 + (g % 6)],
    date '2023-01-01' + ((g % 900) || ' days')::interval,
    now() - ((g % 500) || ' days')::interval,
    md5('creator' || g::text)::uuid,
    now() - ((g % 20) || ' days')::interval
FROM generate_series(1, 5000) AS g;

INSERT INTO resource_listings (id, org_id, site_id, title, category, price_cents, created_at, created_by, updated_at)
SELECT
    md5('res' || g::text)::uuid,
    md5((1 + (g % 100))::text)::uuid,
    md5('site' || (1 + (g % 12))::text)::uuid,
    '可对接资源' || lpad(g::text, 4, '0'),
    (ARRAY['产能','渠道','资金','技术','人才'])[1 + (g % 5)],
    (g * 1000)::bigint,
    now() - ((g % 300) || ' days')::interval,
    md5('creator' || g::text)::uuid,
    now() - ((g % 10) || ' days')::interval
FROM generate_series(1, 800) AS g;

ANALYZE orgs;
ANALYZE sites;
ANALYZE members;
ANALYZE resource_listings;
