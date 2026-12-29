-- Calls that happen later, and businesses that call us back.

create extension if not exists pg_cron;
create extension if not exists pg_net with schema extensions;

-- Set when a business called us back about an earlier contact.
alter table public.contacts
  add column callback_of uuid references public.contacts (id) on delete set null;
create index contacts_callback_of_idx on public.contacts (callback_of);

-- A call to make later. It becomes a contact, through the same limits as any other, when its
-- time comes. Waiting while closed_at is null.
create table public.planned_calls (
  id uuid primary key default gen_random_uuid(),
  request_id uuid not null references public.requests (id) on delete cascade,
  business_id uuid references public.businesses (id) on delete set null,
  business_name text not null,
  to_number text not null check (to_number ~ '^\+1[2-9][0-9]{9}$'),
  is_rehearsal boolean not null,
  call_at timestamptz not null,
  -- The missed call this tries again, at most once. Null when it waits for opening hours.
  retry_of uuid unique references public.contacts (id) on delete cascade,
  -- For a call that places an order: what the person approved.
  quote_id uuid references public.quotes (contact_id) on delete cascade,
  approved_price numeric(10, 2),
  customer_phone text,
  -- Where the service that makes the call is reachable.
  service_url text not null,
  closed_at timestamptz,
  -- What became of it: a call, or a reason why not. Neither when it was cancelled.
  contact_id uuid references public.contacts (id) on delete set null,
  refusal text,
  created_at timestamptz not null default now(),
  check ((quote_id is null) = (approved_price is null))
);
create index planned_calls_request_id_idx on public.planned_calls (request_id);
create index planned_calls_business_id_idx on public.planned_calls (business_id);
create index planned_calls_quote_id_idx on public.planned_calls (quote_id);
create index planned_calls_contact_id_idx on public.planned_calls (contact_id);
create index planned_calls_waiting_idx on public.planned_calls (call_at) where closed_at is null;

alter table public.planned_calls enable row level security;
create policy "Users read planned calls of their requests" on public.planned_calls
  for select to authenticated using (request_id in (select id from public.requests));
revoke all on public.planned_calls from anon, authenticated;
grant select on public.planned_calls to authenticated;
grant select, insert, update, delete on public.planned_calls to service_role;

-- Deleting an account drops its planned calls, next to what erase_request does.
create function public.erase_planned_calls() returns trigger
language plpgsql set search_path = '' as $$
begin
  delete from public.planned_calls p where p.request_id = old.id;
  return new;
end;
$$;
revoke execute on function public.erase_planned_calls() from public, anon, authenticated;
create trigger requests_erase_planned_calls before update of user_id on public.requests
  for each row when (old.user_id is not null and new.user_id is null)
  execute function public.erase_planned_calls();

-- The first good moment to call a business from a given time on. We have no opening hours, so
-- 10 AM to 8 PM stands in for them. Null where we never call.
create function public.next_call_time(for_business uuid, earliest timestamptz)
returns timestamptz
language sql stable set search_path = '' as $$
  select case
      when extract(hour from place.clock) < 10
        then date_trunc('day', place.clock) + interval '10 hours'
      when extract(hour from place.clock) >= 20
        then date_trunc('day', place.clock) + interval '1 day 10 hours'
      else place.clock
    end at time zone place.time_zone
  from (
    select m.time_zone, earliest at time zone m.time_zone as clock
    from public.businesses b
    join public.cities c on c.slug = b.city_slug
    join public.metros m on m.slug = c.metro_slug
    where b.id = for_business and m.time_zone is not null
  ) place;
$$;

-- Plans a call to a real business that is closed now. Returns when it will be made, or the
-- reason for refusing. Returns neither when it can be called right away.
create function public.plan_if_closed(
  for_request uuid,
  to_business uuid,
  at_number text,
  service_url text,
  for_quote uuid default null,
  approved_price numeric default null,
  customer_phone text default null
) returns table (call_at timestamptz, refusal text)
language plpgsql set search_path = '' as $$
declare
  local_hour integer := (
    select extract(hour from now() at time zone m.time_zone)
    from public.businesses b
    join public.cities c on c.slug = b.city_slug
    join public.metros m on m.slug = c.metro_slug
    where b.id = to_business
  );
  known public.phone_numbers;
begin
  -- The hours in which open_contact allows a call.
  if local_hour is null or local_hour between 8 and 19 then
    return next;
    return;
  end if;
  perform pg_advisory_xact_lock(hashtext('open_contact'));
  select * into known from public.phone_numbers p where p.number = at_number;

  -- Everything is checked again before the call. These would not change by then.
  if known.blocked_at is not null then
    refusal := 'This business asked not to be contacted.';
  elsif coalesce(known.line_type, 'unknown') not in ('landline', 'fixedVoip') then
    refusal := 'AI calls are only allowed to business landlines, and this is not a known one.';
  elsif for_quote is not null and exists (
    select 1 from public.orders o join public.contacts c on c.id = o.contact_id
    where c.request_id = for_request
      and (c.status <> 'finished' or c.outcome in ('ordered', 'unclear'))
  ) then
    refusal := 'An order for this request was already placed, or may have been. Check it first.';
  elsif (
    select count(*) from public.planned_calls p join public.requests r on r.id = p.request_id
    where p.closed_at is null
      and r.user_id = (select q.user_id from public.requests q where q.id = for_request)
  ) >= 10 then
    refusal := 'You already have 10 calls planned, which is the limit.';
  else
    if for_quote is not null then
      -- This order takes the place of one that still waits for its call.
      update public.planned_calls p set closed_at = now()
      where p.request_id = for_request and p.quote_id is not null and p.closed_at is null;
    end if;
    insert into public.planned_calls as p (
      request_id, business_id, business_name, to_number, is_rehearsal, call_at,
      quote_id, approved_price, customer_phone, service_url
    )
    select for_request, b.id, b.name, at_number, false, public.next_call_time(b.id, now()),
      for_quote, plan_if_closed.approved_price, plan_if_closed.customer_phone,
      plan_if_closed.service_url
    from public.businesses b where b.id = to_business
    returning p.call_at into call_at;
  end if;
  return next;
end;
$$;

-- Plans one more try after a call that nobody answered. Returns when, or null.
create function public.plan_retry(for_contact uuid, service_url text) returns timestamptz
language sql set search_path = '' as $$
  insert into public.planned_calls (
    request_id, business_id, business_name, to_number, is_rehearsal, call_at, retry_of,
    quote_id, approved_price, customer_phone, service_url
  )
  select c.request_id, c.business_id, c.business_name, c.to_number, c.is_rehearsal, t.call_at,
    c.id, o.quote_id, o.approved_price, o.customer_phone, plan_retry.service_url
  from public.contacts c
  left join public.orders o on o.contact_id = c.id
  cross join lateral (
    -- A rehearsal rings our own phone, where nobody wants to wait an hour.
    select case when c.is_rehearsal then now() + interval '5 minutes'
      else public.next_call_time(c.business_id, now() + interval '1 hour') end as call_at
  ) t
  where c.id = for_contact
    and c.status = 'finished'
    and c.outcome in ('no_answer', 'voicemail')
    and c.callback_of is null
    and o.accepted_at is null
    and t.call_at is not null
    and not exists (
      select 1 from public.planned_calls p
      where p.contact_id = c.id and p.retry_of is not null
    )
  on conflict (retry_of) do nothing
  returning call_at;
$$;

-- Turns a planned call into a contact once it is due. The contact is null and the refusal set
-- when it should not be called, now or ever.
create function public.start_planned_call(plan_id uuid)
returns table (contact_id uuid, refusal text)
language plpgsql set search_path = '' as $$
declare
  plan public.planned_calls;
begin
  perform pg_advisory_xact_lock(hashtext('open_contact'));
  select * into plan from public.planned_calls p
  where p.id = plan_id and p.closed_at is null and p.call_at <= now()
  for update;
  if plan.id is null then
    refusal := 'This call is not due.';
    return next;
    return;
  end if;
  perform public.close_stale_contacts();
  if exists (
    select 1 from public.contacts c
    where c.to_number = plan.to_number and c.status in ('queued', 'active')
  ) then
    -- Left waiting, for the next minute.
    refusal := 'This number is on another call.';
    return next;
    return;
  end if;

  if not exists (
    select 1 from public.businesses b where b.id = plan.business_id and b.is_active
  ) then
    refusal := 'This business is no longer listed.';
  elsif plan.quote_id is not null then
    select o.contact_id, o.refusal into contact_id, refusal
    from public.open_order(plan.quote_id, plan.approved_price, plan.customer_phone) o;
  elsif exists (
    select 1 from public.orders o join public.contacts c on c.id = o.contact_id
    where c.request_id = plan.request_id and c.outcome = 'ordered'
  ) then
    refusal := 'Not called, because this request was already ordered.';
  else
    select o.contact_id, o.refusal into contact_id, refusal
    from public.open_contact(
      plan.request_id, plan.business_id, plan.to_number, plan.is_rehearsal
    ) o;
  end if;

  update public.planned_calls p
  set closed_at = now(), contact_id = start_planned_call.contact_id,
    refusal = start_planned_call.refusal
  where p.id = plan.id;
  return next;
end;
$$;

-- A business calls us back. Opens a contact to finish what the last call to it was about, or
-- returns null when there is nothing to finish or a limit is reached.
create function public.open_callback(from_number text) returns uuid
language plpgsql set search_path = '' as $$
declare
  earlier public.contacts;
  opened uuid;
  since timestamptz := now() - interval '24 hours';
begin
  perform pg_advisory_xact_lock(hashtext('open_contact'));
  perform public.close_stale_contacts();
  if exists (
    select 1 from public.phone_numbers p where p.number = from_number and p.blocked_at is not null
  ) or exists (
    select 1 from public.contacts c
    where c.to_number = from_number and c.status in ('queued', 'active')
  )
  -- The spending limit of open_contact. Hours and line types only matter when we call.
  or (select count(*) from public.contacts c where c.created_at > since) >= 20
  or (
    select count(*) from public.contacts c
    where c.to_number = from_number and c.callback_of is not null and c.created_at > since
  ) >= 3 then
    return null;
  end if;

  select c.* into earlier from public.contacts c
  -- Nobody waits for the answer once the account is deleted.
  join public.requests r on r.id = c.request_id and r.user_id is not null
  left join public.orders o on o.contact_id = c.id
  where c.to_number = from_number
    and c.created_at > now() - interval '7 days'
    and case
      -- An order may only be placed while its approval waits for another try.
      when o.contact_id is not null then exists (
        select 1 from public.planned_calls p where p.retry_of = c.id and p.closed_at is null
      )
      else c.status = 'reviewing' or c.outcome in (
        'quoted', 'follow_up', 'unavailable', 'voicemail', 'no_answer', 'failed'
      )
    end
    -- The person cancelled the next try, so they want nothing more from this business.
    and not exists (
      select 1 from public.planned_calls p
      where p.retry_of = c.id and p.closed_at is not null
        and p.contact_id is null and p.refusal is null
    )
    and not exists (
      select 1 from public.orders other join public.contacts oc on oc.id = other.contact_id
      where oc.request_id = c.request_id
        and (oc.status <> 'finished' or oc.outcome in ('ordered', 'unclear'))
    )
  order by c.created_at desc
  limit 1;
  if earlier.id is null then
    return null;
  end if;

  insert into public.contacts
    (request_id, business_id, business_name, to_number, is_rehearsal, callback_of)
  values (earlier.request_id, earlier.business_id, earlier.business_name, from_number,
    earlier.is_rehearsal, earlier.id)
  returning id into opened;
  insert into public.orders (contact_id, quote_id, approved_price, customer_phone)
  select opened, p.quote_id, p.approved_price, p.customer_phone
  from public.planned_calls p
  where p.retry_of = earlier.id and p.closed_at is null and p.quote_id is not null;
  -- They reached us, so there is no need to try again.
  update public.planned_calls p set closed_at = now(), contact_id = opened
  where p.retry_of = earlier.id and p.closed_at is null;
  return opened;
end;
$$;

-- Runs every minute. It wakes the service only when a call is due, and the service asks
-- start_planned_call, so a request to it from anyone else changes nothing.
create function public.wake_for_planned_calls() returns void
language plpgsql set search_path = '' as $$
begin
  update public.planned_calls p
  set closed_at = now(), refusal = 'This call could not be made in time.'
  where p.closed_at is null and p.call_at < now() - interval '3 hours';
  perform net.http_post(
    url := due.service_url || '/calls/due', timeout_milliseconds := 30000
  )
  from (
    select distinct p.service_url from public.planned_calls p
    where p.closed_at is null and p.call_at <= now()
  ) due;
end;
$$;

revoke execute on function public.next_call_time(uuid, timestamptz)
  from public, anon, authenticated;
revoke execute on function
  public.plan_if_closed(uuid, uuid, text, text, uuid, numeric, text)
  from public, anon, authenticated;
revoke execute on function public.plan_retry(uuid, text) from public, anon, authenticated;
revoke execute on function public.start_planned_call(uuid) from public, anon, authenticated;
revoke execute on function public.open_callback(text) from public, anon, authenticated;
revoke execute on function public.wake_for_planned_calls() from public, anon, authenticated;
grant execute on function public.next_call_time(uuid, timestamptz) to service_role;
grant execute on function
  public.plan_if_closed(uuid, uuid, text, text, uuid, numeric, text) to service_role;
grant execute on function public.plan_retry(uuid, text) to service_role;
grant execute on function public.start_planned_call(uuid) to service_role;
grant execute on function public.open_callback(text) to service_role;

select cron.schedule(
  'planned-calls', '* * * * *', 'select public.wake_for_planned_calls()'
);
