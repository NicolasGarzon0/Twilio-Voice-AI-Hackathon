-- Phase 1: where people live, who they are, and which local businesses exist.
-- Calls, quotes and orders arrive with the agent in phase 2.

create table public.metros (
  slug text primary key,
  name text not null,
  -- Bounding box the business pipeline downloads.
  min_lon double precision not null,
  min_lat double precision not null,
  max_lon double precision not null,
  max_lat double precision not null,
  check (min_lon < max_lon and min_lat < max_lat)
);

create table public.cities (
  slug text primary key,
  name text not null,
  state text not null,
  metro_slug text not null references public.metros (slug),
  lat double precision not null,
  lon double precision not null,
  -- Other spellings the source data uses for the same place.
  aliases text[] not null default '{}',
  unique (name, state)
);
create index cities_metro_slug_idx on public.cities (metro_slug);

create table public.profiles (
  id uuid primary key references auth.users (id) on delete cascade,
  full_name text not null check (char_length(btrim(full_name)) between 1 and 120),
  phone text not null check (phone ~ '^\+1[2-9][0-9]{9}$'),
  city_slug text not null references public.cities (slug),
  preferred_language text not null default 'en' check (preferred_language in ('en', 'es')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index profiles_city_slug_idx on public.profiles (city_slug);

create table public.businesses (
  id uuid primary key default gen_random_uuid(),
  -- 'overture' rows are real listings. 'demo' rows are simulated vendors we own.
  source text not null check (source in ('overture', 'demo')),
  source_id text not null,
  source_release text,
  name text not null,
  category text not null,
  category_terms text not null default '',
  category_parents text not null default '',
  address text,
  postcode text,
  city_slug text not null references public.cities (slug),
  lat double precision not null,
  lon double precision not null,
  phones text[] not null default '{}',
  emails text[] not null default '{}',
  websites text[] not null default '{}',
  socials text[] not null default '{}',
  is_chain boolean not null default false,
  confidence real not null check (confidence between 0 and 1),
  is_active boolean not null default true,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  search tsvector generated always as (
    setweight(to_tsvector('english', category_terms), 'A')
    || setweight(to_tsvector('english', name), 'B')
    || setweight(to_tsvector('english', category_parents), 'C')
  ) stored,
  unique (source, source_id)
);
create index businesses_search_idx on public.businesses using gin (search);
create index businesses_city_active_idx on public.businesses (city_slug) where is_active;

create function public.touch_updated_at() returns trigger
language plpgsql set search_path = '' as $$
begin
  new.updated_at := now();
  return new;
end;
$$;

create trigger profiles_touch_updated_at before update on public.profiles
  for each row execute function public.touch_updated_at();

create function public.miles_between(
  lat1 double precision, lon1 double precision,
  lat2 double precision, lon2 double precision
) returns double precision
language sql immutable parallel safe set search_path = '' as $$
  select 3958.8 * 2 * asin(least(1, sqrt(
    power(sin(radians(lat2 - lat1) / 2), 2)
    + cos(radians(lat1)) * cos(radians(lat2)) * power(sin(radians(lon2 - lon1) / 2), 2)
  )));
$$;

-- Ranks businesses in the same metro as the chosen city, or the caller's home
-- city when none is given. Runs as the caller, so row level security applies.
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
  total_matches bigint
)
language sql stable security invoker set search_path = '' as $$
  with origin as (
    select c.slug, c.metro_slug, c.lat, c.lon
    from public.cities c
    where c.slug = coalesce(
      in_city,
      (select p.city_slug from public.profiles p where p.id = (select auth.uid()))
    )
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
    select h.*, c.name as city_name, public.miles_between(o.lat, o.lon, h.lat, h.lon) as miles
    from hits h
    join public.cities c on c.slug = h.city_slug
    join origin o on o.metro_slug = c.metro_slug
  )
  select
    m.id, m.name, m.category, m.address, m.city_name,
    round(m.miles::numeric, 1), m.phones, m.emails, m.websites,
    m.is_chain, m.confidence, count(*) over ()
  from matches m
  where m.miles <= within_miles
  order by m.relevance * m.confidence / (1 + m.miles / 10) desc, m.id
  limit least(greatest(max_results, 1), 25);
$$;

alter table public.metros enable row level security;
alter table public.cities enable row level security;
alter table public.profiles enable row level security;
alter table public.businesses enable row level security;

-- The signup page needs the city list before anyone has an account.
create policy "Anyone can read metros" on public.metros
  for select to anon, authenticated using (true);
create policy "Anyone can read cities" on public.cities
  for select to anon, authenticated using (true);

create policy "Signed in users can read businesses" on public.businesses
  for select to authenticated using (true);

create policy "Users read their own profile" on public.profiles
  for select to authenticated using ((select auth.uid()) = id);
create policy "Users create their own profile" on public.profiles
  for insert to authenticated with check ((select auth.uid()) = id);
create policy "Users update their own profile" on public.profiles
  for update to authenticated
  using ((select auth.uid()) = id) with check ((select auth.uid()) = id);

revoke all on public.metros, public.cities, public.profiles, public.businesses
  from anon, authenticated;
grant select on public.metros, public.cities to anon, authenticated;
grant select on public.businesses to authenticated;
grant select, insert, update on public.profiles to authenticated;

revoke execute on function public.search_businesses(
  text[], text, double precision, boolean, text, integer) from public, anon;
grant execute on function public.search_businesses(
  text[], text, double precision, boolean, text, integer) to authenticated;
revoke execute on function public.touch_updated_at() from public, anon, authenticated;

insert into public.metros (slug, name, min_lon, min_lat, max_lon, max_lat)
values ('phoenix', 'Phoenix metro', -112.9, 33.0, -111.4, 33.95);

-- Coordinates are the median location of each city's listings in Overture Maps.
insert into public.cities (slug, name, state, metro_slug, lat, lon, aliases) values
  ('anthem-az', 'Anthem', 'AZ', 'phoenix', 33.8652, -112.1388, '{}'),
  ('apache-junction-az', 'Apache Junction', 'AZ', 'phoenix', 33.4145, -111.5584, '{}'),
  ('avondale-az', 'Avondale', 'AZ', 'phoenix', 33.4565, -112.3311, '{}'),
  ('buckeye-az', 'Buckeye', 'AZ', 'phoenix', 33.4341, -112.5580, '{}'),
  ('carefree-az', 'Carefree', 'AZ', 'phoenix', 33.8241, -111.9228, '{}'),
  ('cave-creek-az', 'Cave Creek', 'AZ', 'phoenix', 33.7985, -111.9650, '{}'),
  ('chandler-az', 'Chandler', 'AZ', 'phoenix', 33.3038, -111.8595, '{}'),
  ('el-mirage-az', 'El Mirage', 'AZ', 'phoenix', 33.6090, -112.3259, '{}'),
  ('fountain-hills-az', 'Fountain Hills', 'AZ', 'phoenix', 33.6049, -111.7178, '{}'),
  ('gilbert-az', 'Gilbert', 'AZ', 'phoenix', 33.3345, -111.7597, '{}'),
  ('glendale-az', 'Glendale', 'AZ', 'phoenix', 33.5970, -112.1872, '{}'),
  ('gold-canyon-az', 'Gold Canyon', 'AZ', 'phoenix', 33.3581, -111.4549, '{}'),
  ('goodyear-az', 'Goodyear', 'AZ', 'phoenix', 33.4569, -112.3698, '{}'),
  ('guadalupe-az', 'Guadalupe', 'AZ', 'phoenix', 33.3668, -111.9631, '{}'),
  ('laveen-az', 'Laveen', 'AZ', 'phoenix', 33.3767, -112.1685, '{"Laveen Village"}'),
  ('litchfield-park-az', 'Litchfield Park', 'AZ', 'phoenix', 33.5068, -112.3547, '{"Litchfield"}'),
  ('maricopa-az', 'Maricopa', 'AZ', 'phoenix', 33.0611, -112.0444, '{}'),
  ('mesa-az', 'Mesa', 'AZ', 'phoenix', 33.4051, -111.7745, '{}'),
  ('paradise-valley-az', 'Paradise Valley', 'AZ', 'phoenix', 33.5346, -111.9424, '{}'),
  ('peoria-az', 'Peoria', 'AZ', 'phoenix', 33.6210, -112.2449, '{}'),
  ('phoenix-az', 'Phoenix', 'AZ', 'phoenix', 33.5000, -112.0679, '{}'),
  ('queen-creek-az', 'Queen Creek', 'AZ', 'phoenix', 33.2478, -111.6349, '{}'),
  ('san-tan-valley-az', 'San Tan Valley', 'AZ', 'phoenix', 33.1942, -111.5626, '{"Santan Valley"}'),
  ('scottsdale-az', 'Scottsdale', 'AZ', 'phoenix', 33.5838, -111.9146, '{}'),
  ('sun-city-az', 'Sun City', 'AZ', 'phoenix', 33.6182, -112.2816, '{}'),
  ('sun-city-west-az', 'Sun City West', 'AZ', 'phoenix', 33.6598, -112.3597, '{}'),
  ('sun-lakes-az', 'Sun Lakes', 'AZ', 'phoenix', 33.2188, -111.8668, '{}'),
  ('surprise-az', 'Surprise', 'AZ', 'phoenix', 33.6374, -112.3801, '{}'),
  ('tempe-az', 'Tempe', 'AZ', 'phoenix', 33.4033, -111.9346, '{}'),
  ('tolleson-az', 'Tolleson', 'AZ', 'phoenix', 33.4481, -112.2643, '{}'),
  ('waddell-az', 'Waddell', 'AZ', 'phoenix', 33.5653, -112.4444, '{}'),
  ('youngtown-az', 'Youngtown', 'AZ', 'phoenix', 33.5961, -112.3004, '{}');
