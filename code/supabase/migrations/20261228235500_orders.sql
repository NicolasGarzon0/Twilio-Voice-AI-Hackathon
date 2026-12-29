-- Placing an order: a second call that accepts a quote the person approved.

alter table public.contacts
  drop constraint contacts_outcome_check,
  add constraint contacts_outcome_check check (outcome in (
    'quoted', 'unavailable', 'follow_up', 'declined', 'wrong_number',
    'voicemail', 'no_answer', 'failed', 'cancelled',
    -- Only for calls that place an order. Changed means the terms were no longer the
    -- approved ones, and unclear that the business may or may not have the order.
    'ordered', 'changed', 'unclear'));

-- A contact with a row here is a call to place an order.
create table public.orders (
  contact_id uuid primary key references public.contacts (id) on delete cascade,
  -- The approved quote, which came from an earlier contact.
  quote_id uuid not null references public.quotes (contact_id) on delete cascade,
  -- The agent cannot accept a higher total than this.
  approved_price numeric(10, 2) not null check (approved_price >= 0),
  -- Shared with the business only because the person agreed to it.
  customer_phone text check (customer_phone ~ '^\+1[2-9][0-9]{9}$'),
  -- When the agent told the business to go ahead.
  accepted_at timestamptz,
  confirmation text,
  created_at timestamptz not null default now()
);
create index orders_quote_id_idx on public.orders (quote_id);

-- The one way to start an order. Orders wait for each other here, so two requests
-- at once cannot buy the same thing twice.
create function public.open_order(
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
      quoted.request_id, quoted.business_id, quoted.to_number, quoted.is_rehearsal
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

alter table public.orders enable row level security;
create policy "Users read orders of their contacts" on public.orders
  for select to authenticated using (contact_id in (select id from public.contacts));
revoke all on public.orders from anon, authenticated;
grant select on public.orders to authenticated;
grant select, insert, update, delete on public.orders to service_role;
revoke execute on function public.open_order(uuid, numeric, text)
  from public, anon, authenticated;
grant execute on function public.open_order(uuid, numeric, text) to service_role;
