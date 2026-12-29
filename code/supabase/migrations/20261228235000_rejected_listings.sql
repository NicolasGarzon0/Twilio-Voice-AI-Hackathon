-- Listings deleted because their website failed the check. Kept only so the next
-- load does not bring them back. Nothing outside the pipeline reads it.
create table public.rejected_listings (
  source_id text primary key,
  -- A listing gets another chance when its source gives it a different website.
  websites text[] not null,
  reason text not null,
  rejected_at timestamptz not null default now()
);
alter table public.rejected_listings enable row level security;
revoke all on public.rejected_listings from anon, authenticated;
