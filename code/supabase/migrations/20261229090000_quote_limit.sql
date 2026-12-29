-- The limit of 10 a day per person counted every call, so retries, callbacks and orders used it
-- up, and an approved order was refused. It counts the quotes someone asks for now. The limit of
-- 20 calls a day overall still counts every call, as each one costs money.
create or replace function public.open_contact(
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
  asked_again timestamptz;
begin
  perform pg_advisory_xact_lock(hashtext('open_contact'));
  perform public.close_stale_contacts();
  select asked.at + interval '24 hours' into asked_again
  from (
    select max(c.created_at) as at
    from public.contacts c
    join public.requests r on r.id = c.request_id
    left join public.orders o on o.contact_id = c.id
    where r.user_id = owner and c.created_at > since
      and c.callback_of is null and o.contact_id is null
    -- One quote, however often the business is tried for it.
    group by c.request_id, coalesce(c.business_id::text, c.business_name)
  ) asked
  order by asked.at desc offset 9 limit 1;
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
  elsif asked_again is not null and not is_order and not exists (
    select 1 from public.contacts c
    where c.request_id = for_request and c.business_id = to_business
  ) then
    refusal := 'You asked for 10 quotes in the last 24 hours, which is the limit. Retries, '
      'callbacks and orders do not count. You can ask again after '
      || (
        select to_char(asked_again at time zone zone.name, 'FMHH12:MI AM "on" FMDay')
          || case when zone.name = 'UTC' then ' (UTC)' else '' end
        from (
          select coalesce((
            select m.time_zone
            from public.businesses b
            join public.cities c on c.slug = b.city_slug
            join public.metros m on m.slug = c.metro_slug
            where b.id = to_business
          ), 'UTC') as name
        ) zone
      ) || '.';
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
