-- What each listing's own website says about it. Filled in by the website check.
alter table public.businesses
  add column website_status text check (website_status in (
    'matched', 'unclear', 'unreadable',
    -- These keep a listing out of search.
    'closing', 'gone', 'moved', 'parked', 'wrong_site'
  )),
  add column website_checked_at timestamptz,
  -- Last time the website showed the name together with the phone or address.
  add column verified_at timestamptz;

-- Leaves out listings whose website failed the check, and ranks the ones verified
-- in the last 90 days higher. Dropped rather than replaced because it returns a new column.
drop function public.search_businesses(
  text[], text, double precision, boolean, text, integer);
create function public.search_businesses(
  terms text[],
  in_city text default null,
  within_miles double precision default 15,
  include_chains boolean default false,
  channel text default null,
  max_results integer default 10
) returns table (
  id uuid,
  name text,
  category text,
  address text,
  city text,
  distance_miles numeric,
  phones text[],
  emails text[],
  websites text[],
  is_chain boolean,
  confidence real,
  verified_at timestamptz,
  total_matches bigint
)
language sql stable security invoker set search_path = '' as $$
  with origin as (
    select c.metro_slug, c.lat, c.lon from public.cities c where c.slug = in_city
    union all
    select p.metro_slug, null, null from public.profiles p
    where in_city is null and p.id = (select auth.uid())
  ),
  query as (
    select string_agg('(' || q::text || ')', ' | ')::tsquery as q
    from unnest(terms) as t(term)
    cross join lateral plainto_tsquery('english', t.term) as q
    where numnode(q) > 0
  ),
  -- Materialized so the text index narrows the table before distances are computed.
  hits as materialized (
    select b.*,
      case when b.verified_at > now() - interval '90 days' then b.verified_at end as fresh_check,
      ts_rank('{0.02, 0.1, 0.4, 1.0}', b.search, query.q) as relevance
    from query
    join public.businesses b on b.search @@ query.q
    where b.is_active
      and (b.website_status is null
        or b.website_status in ('matched', 'unclear', 'unreadable'))
      and (include_chains or not b.is_chain)
      and case channel
        when 'phone' then b.phones <> '{}'
        when 'email' then b.emails <> '{}'
        when 'website' then b.websites <> '{}'
        else true
      end
  ),
  matches as (
    select h.*, c.name as city_name,
      case when o.lat is not null then public.miles_between(o.lat, o.lon, h.lat, h.lon) end as miles
    from hits h
    join public.cities c on c.slug = h.city_slug
    join origin o on o.metro_slug = c.metro_slug
  )
  select
    m.id, m.name, m.category, m.address, m.city_name,
    round(m.miles::numeric, 1), m.phones, m.emails, m.websites,
    m.is_chain, m.confidence, m.fresh_check, count(*) over ()
  from matches m
  where m.miles is null or m.miles <= within_miles
  -- Doubling lifts verified listings without letting them pass a better category match.
  order by
    m.relevance * m.confidence * case when m.fresh_check is null then 1 else 2 end
      / (1 + coalesce(m.miles, 0) / 10) desc,
    m.id
  limit least(greatest(max_results, 1), 25);
$$;

revoke execute on function public.search_businesses(
  text[], text, double precision, boolean, text, integer) from public, anon;
grant execute on function public.search_businesses(
  text[], text, double precision, boolean, text, integer) to authenticated;
