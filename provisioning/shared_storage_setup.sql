-- One-time setup of the SHARED instance-storage Supabase project (instance BUGS #344).
--
-- Every instance signs in as its own Auth user. The control plane creates that user
-- with the service role and writes the instance's bucket into app_metadata, which
-- only the service role can change (a user can edit user_metadata, never
-- app_metadata). These policies let each user touch objects in that one bucket and
-- nothing else. No policy exists on storage.buckets, so instances cannot create,
-- list or delete buckets; the control plane does that with the service role.
--
-- Idempotent: safe to re-run. Apply with the Management API or the SQL editor.
-- Also turn public sign-ups off (auth config disable_signup = true); a self-made
-- user has no storage_bucket and so no access, but it should not exist at all.

drop policy if exists instance_bucket_select on storage.objects;
drop policy if exists instance_bucket_insert on storage.objects;
drop policy if exists instance_bucket_update on storage.objects;
drop policy if exists instance_bucket_delete on storage.objects;

create policy instance_bucket_select on storage.objects for select to authenticated
  using (bucket_id = (auth.jwt() -> 'app_metadata' ->> 'storage_bucket'));

create policy instance_bucket_insert on storage.objects for insert to authenticated
  with check (bucket_id = (auth.jwt() -> 'app_metadata' ->> 'storage_bucket'));

create policy instance_bucket_update on storage.objects for update to authenticated
  using (bucket_id = (auth.jwt() -> 'app_metadata' ->> 'storage_bucket'))
  with check (bucket_id = (auth.jwt() -> 'app_metadata' ->> 'storage_bucket'));

create policy instance_bucket_delete on storage.objects for delete to authenticated
  using (bucket_id = (auth.jwt() -> 'app_metadata' ->> 'storage_bucket'));

-- Keep-alive target (2027-01-01). A free project pauses after about a week without
-- activity, and then every tenant's downloads fail. .github/workflows/storage-keepalive.yml
-- calls this every 3 days with the publishable key. It returns 1 and touches no data;
-- only anon may execute it.
create or replace function public.keepalive() returns integer
  language sql stable security invoker set search_path = '' as $$ select 1 $$;
revoke all on function public.keepalive() from public;
grant execute on function public.keepalive() to anon;
