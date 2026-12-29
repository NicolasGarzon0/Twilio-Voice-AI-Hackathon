-- The live call card: whether someone is watching, and what the agent asks them during a call.

-- When the card last looked. The agent only asks when somebody is there to answer.
alter table public.requests add column watched_at timestamptz;

create table public.questions (
  id uuid primary key default gen_random_uuid(),
  contact_id uuid not null references public.contacts (id) on delete cascade,
  body text not null,
  -- Suggested answers. The person can also write their own.
  options text[] not null default '{}',
  answer text check (char_length(answer) between 1 and 300),
  created_at timestamptz not null default now(),
  -- Set when the agent has the answer or stopped waiting. Nothing can be answered after this.
  closed_at timestamptz
);
create index questions_contact_id_idx on public.questions (contact_id, created_at);

alter table public.questions enable row level security;
create policy "Users read questions of their contacts" on public.questions
  for select to authenticated using (contact_id in (select id from public.contacts));
revoke all on public.questions from anon, authenticated;
grant select on public.questions to authenticated;
grant select, insert, update, delete on public.questions to service_role;

-- The same as before, and it erases the questions too.
create or replace function public.erase_request() returns trigger
language plpgsql set search_path = '' as $$
begin
  delete from public.questions q using public.contacts c
    where c.id = q.contact_id and c.request_id = old.id;
  delete from public.messages m using public.contacts c
    where c.id = m.contact_id and c.request_id = old.id;
  delete from public.orders o using public.contacts c
    where c.id = o.contact_id and c.request_id = old.id;
  delete from public.quotes q using public.contacts c
    where c.id = q.contact_id and c.request_id = old.id;
  update public.contacts c set
    summary = null,
    twilio_sid = null,
    outcome = case when c.status = 'finished' then c.outcome else 'cancelled' end,
    ended_at = coalesce(c.ended_at, now()),
    status = 'finished'
  where c.request_id = old.id;
  new.caller_name := '';
  new.item := 'Deleted';
  new.details := null;
  new.needed_by := null;
  return new;
end;
$$;
