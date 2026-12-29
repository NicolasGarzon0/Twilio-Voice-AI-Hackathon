-- In the demo a call rings the phone of the person who asked, and they play the business.
-- Anyone can type any number at sign up, so the first call asks whoever picks up to press 1.

-- When whoever answered this phone agreed to demo calls for this person. Only for rehearsals.
alter table public.contacts add column confirmed_at timestamptz;

-- People who already talked to the agent on a test call have agreed.
update public.contacts c set confirmed_at = c.created_at
where c.is_rehearsal and exists (
  select 1 from public.messages m where m.contact_id = c.id and m.speaker = 'business'
);

-- Later calls to the same phone for the same person need no key press, however they start.
create function public.carry_confirmation() returns trigger
language plpgsql set search_path = '' as $$
begin
  if exists (
    -- Demo vendors answer on numbers of ours.
    select 1 from public.businesses b where b.id = new.business_id and b.source = 'demo'
  ) or exists (
    select 1 from public.contacts c
    join public.requests r on r.id = c.request_id
    join public.requests mine on mine.id = new.request_id and mine.user_id = r.user_id
    where c.to_number = new.to_number and c.is_rehearsal and c.confirmed_at is not null
  ) then
    new.confirmed_at := now();
  end if;
  return new;
end;
$$;
revoke execute on function public.carry_confirmation() from public, anon, authenticated;
create trigger contacts_carry_confirmation before insert on public.contacts
  for each row when (new.is_rehearsal and new.confirmed_at is null)
  execute function public.carry_confirmation();

-- The number of a demo call belongs to the person, so it goes with their account. One that nobody
-- confirmed stays: it may be a stranger's, and it counts toward the limit that protects them.
create function public.erase_own_number() returns trigger
language plpgsql set search_path = '' as $$
begin
  update public.contacts c set to_number = '+15555550100', confirmed_at = null
  where c.request_id = old.id and c.is_rehearsal and c.confirmed_at is not null;
  return new;
end;
$$;
revoke execute on function public.erase_own_number() from public, anon, authenticated;
-- Runs after requests_erase, which closes the calls, because triggers go by name.
create trigger requests_erase_own_number before update of user_id on public.requests
  for each row when (old.user_id is not null and new.user_id is null)
  execute function public.erase_own_number();
