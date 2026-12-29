-- Deleting an account erases what the person asked for and what businesses answered.
-- A bare record of each contact stays, because the daily limits count them: otherwise
-- deleting an account would reset the spending limit. Nothing in it points to the person.

alter table public.requests
  alter column user_id drop not null,
  drop constraint requests_user_id_fkey,
  add constraint requests_user_id_fkey
    foreign key (user_id) references auth.users (id) on delete set null;

-- Runs inside the deletion of the user, so an account never disappears without this.
-- A new table that holds something personal about a contact has to be emptied here too.
create function public.erase_request() returns trigger
language plpgsql set search_path = '' as $$
begin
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
revoke execute on function public.erase_request() from public, anon, authenticated;

create trigger requests_erase before update of user_id on public.requests
  for each row when (old.user_id is not null and new.user_id is null)
  execute function public.erase_request();

-- Supabase adds this function to hosted projects to turn on row level security for new
-- tables. It runs by itself, so nobody needs to call it through the API.
do $$
begin
  if to_regprocedure('public.rls_auto_enable()') is not null then
    revoke execute on function public.rls_auto_enable() from public, anon, authenticated;
  end if;
end;
$$;
