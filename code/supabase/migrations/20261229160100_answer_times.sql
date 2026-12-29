-- How long the agent took to answer, on each line that it said in reply to the business.
alter table public.messages add column wait_ms integer check (wait_ms >= 0);
