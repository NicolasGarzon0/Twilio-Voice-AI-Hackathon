-- A call rings for 30 seconds and lasts 4 minutes at most, so one still open after
-- 6 minutes is over and we were never told.
create or replace function public.close_stale_contacts() returns void
language sql set search_path = '' as $$
  update public.contacts c set
    status = case when heard.back then 'reviewing' else 'finished' end,
    outcome = case
      when heard.back then null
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
      and o.created_at < now() - interval '6 minutes'
  ) heard
  where c.id = heard.id;
$$;

-- The limit of two calls a day to one business protects it from repeated questions. An
-- order is what it wants to hear, so that limit no longer stops one. All others still apply.
drop function public.open_contact(uuid, uuid, text, boolean);
create function public.open_contact(
  for_request uuid,
  to_business uuid,
  at_number text,
  rehearsal boolean,
  is_order boolean default false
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
    if coalesce(known.line_type, 'unknown') not in ('landline', 'fixedVoip') then
      refusal := 'AI calls are only allowed to business landlines, and this is not a known one.';
    elsif coalesce(local_hour, 0) not between 8 and 19 then
      refusal := 'Businesses are only contacted between 8 AM and 8 PM their time.';
    elsif not is_order and (
      select count(*) from public.contacts c
      where c.to_number = at_number and c.created_at > since
    ) >= 2 then
      refusal := 'This business was already contacted twice in 24 hours.';
    end if;
  end if;

  if refusal is null then
    insert into public.contacts
      (request_id, business_id, business_name, to_number, is_rehearsal)
    select for_request, b.id, b.name, at_number, rehearsal
    from public.businesses b where b.id = to_business
    returning id into contact_id;
  end if;
  return next;
end;
$$;

revoke execute on function public.open_contact(uuid, uuid, text, boolean, boolean)
  from public, anon, authenticated;
grant execute on function public.open_contact(uuid, uuid, text, boolean, boolean) to service_role;

create or replace function public.open_order(
  for_quote uuid,
  approved_price numeric,
  customer_phone text
) returns table (contact_id uuid, refusal text)
language plpgsql set search_path = '' as $$
declare
  quoted public.contacts;
begin
  perform pg_advisory_xact_lock(hashtext('open_contact'));
  perform public.close_stale_contacts();
  select c.* into quoted from public.contacts c where c.id = for_quote;

  if exists (
    select 1 from public.orders o join public.contacts c on c.id = o.contact_id
    where c.request_id = quoted.request_id and c.status <> 'finished'
  ) then
    refusal := 'An order for this request is already being placed. Wait for that to finish.';
  elsif exists (
    select 1 from public.orders o join public.contacts c on c.id = o.contact_id
    where c.request_id = quoted.request_id and c.outcome = 'ordered'
  ) then
    refusal := 'This request was already ordered. To buy something else, start a new request.';
  elsif exists (
    select 1 from public.orders o join public.contacts c on c.id = o.contact_id
    where c.request_id = quoted.request_id and c.outcome = 'unclear'
  ) then
    refusal := 'An earlier call may already have placed this order. The user has to ask the '
      'business before anything else is ordered.';
  else
    select opened.contact_id, opened.refusal into contact_id, refusal
    from public.open_contact(
      quoted.request_id, quoted.business_id, quoted.to_number, quoted.is_rehearsal, true
    ) opened;
    if contact_id is not null then
      insert into public.orders (contact_id, quote_id, approved_price, customer_phone)
      values (open_order.contact_id, for_quote, open_order.approved_price,
        open_order.customer_phone);
    elsif refusal is null then
      refusal := 'This business is no longer listed.';
    end if;
  end if;
  return next;
end;
$$;
