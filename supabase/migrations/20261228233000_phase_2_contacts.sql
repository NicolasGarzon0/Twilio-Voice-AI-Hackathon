-- Phase 2: contacting businesses by phone call and text.
-- Only the web service writes here, with the secret key. People read their own rows.

-- Local time decides when a business may be contacted. Without it, none in the metro are.
alter table public.metros add column time_zone text;
update public.metros set time_zone = 'America/Phoenix' where slug = 'phoenix';

create table public.requests (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  -- The first name the agent gives. Nothing else about the person is shared.
  caller_name text not null,
  item text not null check (char_length(btrim(item)) between 1 and 300),
  details text check (char_length(details) <= 1500),
  needed_by text check (char_length(needed_by) <= 120),
  created_at timestamptz not null default now()
);
create index requests_user_id_idx on public.requests (user_id, created_at);

-- One attempt to reach one business.
create table public.contacts (
  id uuid primary key default gen_random_uuid(),
  request_id uuid not null references public.requests (id) on delete cascade,
  -- Reloading the listings deletes the bad ones, so the name is kept here.
  business_id uuid references public.businesses (id) on delete set null,
  business_name text not null,
  channel text not null check (channel in ('call', 'text')),
  to_number text not null check (to_number ~ '^\+1[2-9][0-9]{9}$'),
  -- True when the number is one of ours, so no real business is reached.
  is_rehearsal boolean not null,
  status text not null default 'queued'
    check (status in ('queued', 'active', 'reviewing', 'finished')),
  outcome text check (outcome in (
    'quoted', 'unavailable', 'follow_up', 'declined', 'wrong_number',
    'voicemail', 'no_answer', 'no_reply', 'failed', 'cancelled')),
  summary text,
  twilio_sid text unique,
  transcript_complete boolean not null default false,
  created_at timestamptz not null default now(),
  ended_at timestamptz
);
create index contacts_request_id_idx on public.contacts (request_id);
create index contacts_business_id_idx on public.contacts (business_id);
create index contacts_to_number_idx on public.contacts (to_number, created_at);
create index contacts_created_at_idx on public.contacts (created_at);
-- A business is never contacted twice at once, and a reply has one conversation to go to.
create unique index contacts_one_open_per_number on public.contacts (to_number)
  where status in ('queued', 'active');

create table public.messages (
  id uuid primary key default gen_random_uuid(),
  contact_id uuid not null references public.contacts (id) on delete cascade,
  speaker text not null check (speaker in ('agent', 'business')),
  body text not null,
  -- Set on texts, so one that Twilio delivers twice is handled once.
  twilio_sid text unique,
  created_at timestamptz not null default now()
);
create index messages_contact_id_idx on public.messages (contact_id, created_at);

create table public.quotes (
  contact_id uuid primary key references public.contacts (id) on delete cascade,
  price numeric(10, 2) check (price >= 0),
  price_details text,
  ready_by text,
  conditions text,
  created_at timestamptz not null default now()
);

-- What we know about a number, whichever business or person it came up for.
create table public.phone_numbers (
  number text primary key,
  line_type text,
  text_allowed_at timestamptz,
  -- The business's own words, kept as proof of consent.
  text_allowed_words text,
  blocked_at timestamptz
);

-- Closes conversations whose ending we never heard about.
create function public.close_stale_contacts() returns void
language sql set search_path = '' as $$
  update public.contacts c set
    status = case when heard.back then 'reviewing' else 'finished' end,
    outcome = case
      when heard.back then null
      when c.channel = 'text' then 'no_reply'
      else 'failed'
    end,
    transcript_complete = true,
    ended_at = now()
  from (
    select o.id, exists (
      select 1 from public.messages m where m.contact_id = o.id and m.speaker = 'business'
    ) as back
    from public.contacts o
    where o.status in ('queued', 'active')
      and o.created_at < now() - case o.channel
        when 'call' then interval '10 minutes' else interval '24 hours' end
  ) heard
  where c.id = heard.id;
$$;

-- The one way to start a contact. Every limit is checked here, in one transaction,
-- so parallel requests cannot slip past them. Returns an id or the reason for refusing.
create function public.open_contact(
  for_request uuid,
  to_business uuid,
  by_channel text,
  at_number text,
  rehearsal boolean
) returns table (contact_id uuid, refusal text)
language plpgsql set search_path = '' as $$
declare
  known public.phone_numbers;
  local_hour integer;
  owner uuid := (select r.user_id from public.requests r where r.id = for_request);
  since timestamptz := now() - interval '24 hours';
begin
  perform pg_advisory_xact_lock(hashtext('open_contact'));
  perform public.close_stale_contacts();
  select * into known from public.phone_numbers p where p.number = at_number;

  if known.blocked_at is not null then
    refusal := 'This business asked not to be contacted.';
  elsif exists (
    select 1 from public.contacts c
    where c.to_number = at_number and c.status in ('queued', 'active')
  ) then
    refusal := 'This number is already being contacted. Wait for that to finish.';
  -- A call costs up to about 35 cents, so this caps a day's spending near 7 dollars.
  elsif (select count(*) from public.contacts c where c.created_at > since) >= 20 then
    refusal := 'Ringaround has reached its limit for today. Try again tomorrow.';
  elsif (
    select count(*) from public.contacts c join public.requests r on r.id = c.request_id
    where r.user_id = owner and c.created_at > since
  ) >= 10 then
    refusal := 'You have reached 10 businesses in 24 hours, which is the limit.';
  elsif not rehearsal then
    select extract(hour from now() at time zone m.time_zone) into local_hour
    from public.businesses b
    join public.cities c on c.slug = b.city_slug
    join public.metros m on m.slug = c.metro_slug
    where b.id = to_business;

    -- US rules treat an AI voice as a robocall. Calling a mobile, or a number that
    -- pays for incoming calls, needs consent we do not have.
    if by_channel = 'call'
      and coalesce(known.line_type, 'unknown') not in ('landline', 'fixedVoip') then
      refusal := 'AI calls are only allowed to business landlines, and this is not a known one.';
    elsif by_channel = 'text' and known.text_allowed_at is null then
      refusal := 'This business has not agreed to receive texts. Call it instead.';
    elsif coalesce(local_hour, 0) not between 8 and 19 then
      refusal := 'Businesses are only contacted between 8 AM and 8 PM their time.';
    elsif (
      select count(*) from public.contacts c
      where c.to_number = at_number and c.created_at > since
    ) >= 2 then
      refusal := 'This business was already contacted twice in 24 hours.';
    end if;
  end if;

  if refusal is null then
    insert into public.contacts
      (request_id, business_id, business_name, channel, to_number, is_rehearsal)
    select for_request, b.id, b.name, by_channel, at_number, rehearsal
    from public.businesses b where b.id = to_business
    returning id into contact_id;
  end if;
  return next;
end;
$$;

alter table public.requests enable row level security;
alter table public.contacts enable row level security;
alter table public.messages enable row level security;
alter table public.quotes enable row level security;
alter table public.phone_numbers enable row level security;

create policy "Users read their own requests" on public.requests
  for select to authenticated using ((select auth.uid()) = user_id);
-- Each of these leans on the policy of the table above it.
create policy "Users read contacts of their requests" on public.contacts
  for select to authenticated using (request_id in (select id from public.requests));
create policy "Users read messages of their contacts" on public.messages
  for select to authenticated using (contact_id in (select id from public.contacts));
create policy "Users read quotes of their contacts" on public.quotes
  for select to authenticated using (contact_id in (select id from public.contacts));

revoke all on public.requests, public.contacts, public.messages, public.quotes,
  public.phone_numbers from anon, authenticated;
grant select on public.requests, public.contacts, public.messages, public.quotes to authenticated;
grant select, insert, update, delete on public.requests, public.contacts, public.messages,
  public.quotes, public.phone_numbers to service_role;

revoke execute on function public.close_stale_contacts() from public, anon, authenticated;
revoke execute on function public.open_contact(uuid, uuid, text, text, boolean)
  from public, anon, authenticated;
grant execute on function public.close_stale_contacts() to service_role;
grant execute on function public.open_contact(uuid, uuid, text, text, boolean) to service_role;
