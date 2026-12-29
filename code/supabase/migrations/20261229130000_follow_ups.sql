-- Calls about an order that was already placed: to change it, to cancel it, or to check on it.

alter table public.contacts
  drop constraint contacts_outcome_check,
  add constraint contacts_outcome_check check (outcome in (
    'quoted', 'unavailable', 'follow_up', 'declined', 'wrong_number',
    'voicemail', 'no_answer', 'failed', 'cancelled',
    -- Only for calls that place an order. Changed means the terms were no longer the
    -- approved ones, and unclear that the business may or may not have the order.
    'ordered', 'changed', 'unclear',
    -- Only for calls about a placed order. Settled means the business did or answered what
    -- was asked, and not_settled that the order is as it was.
    'settled', 'not_settled'));

alter table public.orders add column cancelled_at timestamptz;

create table public.follow_ups (
  contact_id uuid primary key references public.contacts (id) on delete cascade,
  -- Goes with the order, so deleting an account empties this table too.
  order_id uuid not null references public.orders (contact_id) on delete cascade,
  kind text not null check (kind in ('change', 'cancel', 'check')),
  -- What the person wants, in their words. The agent settles nothing else.
  message text,
  -- What the business said. Null when it did not come up.
  has_order boolean,
  ready_by text,
  customer_steps text[] not null default '{}',
  created_at timestamptz not null default now(),
  check (kind <> 'change' or message is not null)
);
create index follow_ups_order_id_idx on public.follow_ups (order_id);

alter table public.follow_ups enable row level security;
create policy "Users read follow ups of their contacts" on public.follow_ups
  for select to authenticated using (contact_id in (select id from public.contacts));
revoke all on public.follow_ups from anon, authenticated;
grant select on public.follow_ups to authenticated;
grant select, insert, update, delete on public.follow_ups to service_role;

create function public.open_follow_up(for_order uuid, kind text, message text)
returns table (contact_id uuid, refusal text)
language plpgsql set search_path = '' as $$
declare
  placed public.contacts;
begin
  perform pg_advisory_xact_lock(hashtext('open_contact'));
  perform public.close_stale_contacts();
  select c.* into placed from public.contacts c where c.id = for_order;

  if exists (
    select 1 from public.orders o where o.contact_id = for_order and o.cancelled_at is not null
  ) then
    refusal := 'This order was already cancelled.';
  elsif placed.outcome = 'unclear' and open_follow_up.kind <> 'check' then
    refusal := 'It is not known if the business has this order. Check that first.';
  elsif placed.outcome is null or placed.outcome not in ('ordered', 'unclear') then
    refusal := 'No order was placed on that call.';
  elsif exists (
    select 1 from public.follow_ups f join public.contacts c on c.id = f.contact_id
    where f.order_id = for_order and c.status <> 'finished'
  ) then
    refusal := 'A call about this order is still going on. Wait for that to finish.';
  elsif (
    select count(*) from public.follow_ups f
    where f.order_id = for_order and f.created_at > now() - interval '24 hours'
  ) >= 5 then
    refusal := 'The business was already called 5 times about this order in 24 hours.';
  else
    -- Like an order, this does not count toward the two calls a day for quotes.
    select opened.contact_id, opened.refusal into contact_id, refusal
    from public.open_contact(
      placed.request_id, placed.business_id, placed.to_number, placed.is_rehearsal, true
    ) opened;
    if contact_id is not null then
      insert into public.follow_ups (contact_id, order_id, kind, message)
      values (open_follow_up.contact_id, for_order, open_follow_up.kind, open_follow_up.message);
    elsif refusal is null then
      refusal := 'This business is no longer listed.';
    end if;
  end if;
  return next;
end;
$$;
revoke execute on function public.open_follow_up(uuid, text, text)
  from public, anon, authenticated;
grant execute on function public.open_follow_up(uuid, text, text) to service_role;

-- A business that missed a call about an order and calls back continues that one. Anything else
-- goes on as before, in open_callback.
create function public.open_follow_up_callback(from_number text) returns uuid
language plpgsql set search_path = '' as $$
declare
  missed public.contacts;
  opened uuid;
  since timestamptz := now() - interval '24 hours';
begin
  perform pg_advisory_xact_lock(hashtext('open_contact'));
  perform public.close_stale_contacts();
  select c.* into missed
  from public.contacts c
  join public.follow_ups f on f.contact_id = c.id
  join public.orders o on o.contact_id = f.order_id and o.cancelled_at is null
  join public.requests r on r.id = c.request_id and r.user_id is not null
  where c.to_number = from_number and c.created_at > now() - interval '7 days'
  order by c.created_at desc
  limit 1;
  if missed.id is null
    or missed.status <> 'finished'
    or missed.outcome not in ('voicemail', 'no_answer', 'failed')
    or exists (
      select 1 from public.phone_numbers p
      where p.number = from_number and p.blocked_at is not null
    )
    or exists (
      select 1 from public.contacts c
      where c.to_number = from_number
        and (c.status in ('queued', 'active') or c.created_at > missed.created_at)
    )
    -- The spending limit of open_contact.
    or (select count(*) from public.contacts c where c.created_at > since) >= 20
  then
    return null;
  end if;

  insert into public.contacts
    (request_id, business_id, business_name, to_number, is_rehearsal, callback_of)
  values (missed.request_id, missed.business_id, missed.business_name, from_number,
    missed.is_rehearsal, missed.id)
  returning id into opened;
  insert into public.follow_ups (contact_id, order_id, kind, message)
  select opened, f.order_id, f.kind, f.message
  from public.follow_ups f where f.contact_id = missed.id;
  return opened;
end;
$$;
revoke execute on function public.open_follow_up_callback(text) from public, anon, authenticated;
grant execute on function public.open_follow_up_callback(text) to service_role;
