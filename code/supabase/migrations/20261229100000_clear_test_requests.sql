-- Clears the requests made while testing, so they don't affect new ones. Their contacts,
-- messages, quotes, orders, questions and planned calls go with them. Accounts and
-- listings stay. The cutoff keeps anything asked for after the cleanup was decided.
delete from public.requests where created_at < '2026-12-29 19:31:01+00';
