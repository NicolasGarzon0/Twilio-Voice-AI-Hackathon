-- What a business says beyond a price: another offer than the one asked for, and what the
-- customer has to do.

alter table public.quotes
  -- What they offer when it is not what was asked for, such as "vanilla cake for 12".
  -- Null when the offer matches the request.
  add column offered_instead text,
  -- What they asked the customer to do, in order, such as sending a deposit.
  add column customer_steps text[] not null default '{}';
