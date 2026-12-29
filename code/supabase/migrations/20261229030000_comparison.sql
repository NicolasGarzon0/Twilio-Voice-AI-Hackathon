-- What it takes to compare quotes, and to ask a business the right things.

alter table public.requests
  -- The most the person wants to pay, in dollars.
  add column budget numeric(10, 2) check (budget >= 0),
  -- What they said any answer is fine for, such as the flavor.
  add column left_open text[] not null default '{}';

alter table public.quotes
  add column deposit text,
  -- Null when there is no deadline, or it is not clear.
  add column meets_deadline boolean,
  add column open_questions text[] not null default '{}';
