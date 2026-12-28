-- People choose a metro, not a city within it, and English is the only language.
alter table public.profiles add column metro_slug text references public.metros (slug);
update public.profiles p set metro_slug = c.metro_slug
  from public.cities c where c.slug = p.city_slug;
alter table public.profiles alter column metro_slug set not null;
alter table public.profiles drop column city_slug, drop column preferred_language;
create index profiles_metro_slug_idx on public.profiles (metro_slug);

update public.metros set name = 'Phoenix Metro' where slug = 'phoenix';

-- Searches the caller's whole metro. Naming a city searches around it instead:
-- distances are only known, limited and ranked on when there is a city.
create or replace function public.search_businesses(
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
    select b.*, ts_rank('{0.02, 0.1, 0.4, 1.0}', b.search, query.q) as relevance
    from query
    join public.businesses b on b.search @@ query.q
    where b.is_active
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
    m.is_chain, m.confidence, count(*) over ()
  from matches m
  where m.miles is null or m.miles <= within_miles
  order by m.relevance * m.confidence / (1 + coalesce(m.miles, 0) / 10) desc, m.id
  limit least(greatest(max_results, 1), 25);
$$;
