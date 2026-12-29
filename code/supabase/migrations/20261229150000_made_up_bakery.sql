-- A made up bakery, so the demo can be shown without the name of a real business. The listings
-- refresh and the website check only touch rows from Overture, so it stays.
alter table public.businesses
  drop constraint businesses_source_check,
  -- 'overture' rows are real listings. 'demo' rows are simulated vendors on numbers of ours.
  -- 'made_up' rows are not real and have no number, so a call always rings the user.
  add constraint businesses_source_check check (source in ('overture', 'demo', 'made_up'));

insert into public.businesses
  (source, source_id, name, category, category_terms, category_parents, city_slug, lat, lon,
   confidence)
select 'made_up', 'butterquill-bakery', 'Butterquill Bakery', 'bakery',
  'bakery cake shop birthday cake wedding cake custom cakes cupcake shop dessert shop',
  'food and drink', c.slug, c.lat, c.lon, 1
from public.cities c where c.slug = 'phoenix-az';

drop function public.search_businesses(text[], text, double precision, boolean, text, integer);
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
  is_made_up boolean,
  total_matches bigint
)
language sql stable security invoker set search_path = '' as $$
  with origin as (
    select c.metro_slug, c.lat, c.lon from public.cities c where c.slug = in_city
    union all
    select p.metro_slug, null, null from public.profiles p
    where in_city is null and p.id = (select auth.uid())
  ),
  wanted as (
    -- Each term counts for a fifth less than the one before it.
    select q, power(0.8, position - 1) as weight
    from unnest(terms) with ordinality as t(term, position)
    cross join lateral plainto_tsquery('english', t.term) as q
    where numnode(q) > 0
  ),
  query as (
    select string_agg('(' || q::text || ')', ' | ')::tsquery as q,
      replace(string_agg(q::text, ' | '), '&', '|')::tsquery as any_word
    from wanted
  ),
  -- Materialized so the text index narrows the table before anything is scored.
  hits as materialized (
    select b.*, ts_filter(b.search, '{b}') @@ query.any_word as is_named_for_it,
      case when b.verified_at > now() - interval '90 days' then b.verified_at end as fresh_check,
      b.source = 'made_up' as is_made_up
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
  scored as (
    select h.*, c.name as city_name, found.relevance,
      case when o.lat is not null then public.miles_between(o.lat, o.lon, h.lat, h.lon) end as miles
    from hits h
    join public.cities c on c.slug = h.city_slug
    join origin o on o.metro_slug = c.metro_slug
    cross join lateral (
      -- The best match counts most. Matching more terms, or saying so in the name, helps,
      -- but a full match of an earlier term still wins.
      select 0.95 * max(match.score) + 0.05 * sum(match.score)
        + case when h.is_named_for_it then 0.1 else 0 end as relevance
      from (
        select w.weight * case
          when ts_filter(h.search, '{a}') @@ w.q then 1
          when ts_filter(h.search, '{a,b}') @@ w.q then 0.5
          when h.search @@ w.q then 0.1
          else 0
        end as score
        from wanted w
      ) match
    ) found
  ),
  matches as (
    select s.*,
      -- Doubling lifts verified listings without letting them pass a better category match. A
      -- made up shop has no website to check, so it gets the same.
      s.relevance * s.confidence
        * case when s.fresh_check is null and not s.is_made_up then 1 else 2 end
        / (1 + coalesce(s.miles, 0) / 10) as score
    from scored s
    where s.miles is null or s.miles <= within_miles
  ),
  -- Branches share a name. The best one stands for all of them.
  named as (
    select distinct on (lower(btrim(m.name))) m.*
    from matches m
    order by lower(btrim(m.name)), m.score desc, m.id
  )
  select
    n.id, n.name, n.category, n.address, n.city_name,
    round(n.miles::numeric, 1), n.phones, n.emails, n.websites,
    n.is_chain, n.confidence, n.fresh_check, n.is_made_up, count(*) over ()
  from named n
  order by n.score desc, n.id
  limit least(greatest(max_results, 1), 25);
$$;
revoke execute on function public.search_businesses(text[], text, double precision, boolean, text, integer)
  from public, anon;
grant execute on function public.search_businesses(text[], text, double precision, boolean, text, integer)
  to authenticated;
