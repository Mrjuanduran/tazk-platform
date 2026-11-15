-- TAZK platform migration 001
-- Safe to run more than once. Only ADDS things: it never drops or rewrites your existing tables.
-- Run in Supabase: SQL Editor > New query > paste > Run.

-- 1. Services: a stable slug so the apps and the API can name a service without using a uuid
alter table public.services add column if not exists slug text;
alter table public.services add column if not exists sort_order int not null default 0;

update public.services set slug='cleaning'  where slug is null and name ilike '%clean%';
update public.services set slug='snow'      where slug is null and name ilike '%snow%';
update public.services set slug='battery'   where slug is null and name ilike '%battery%';
update public.services set slug='junk'      where slug is null and name ilike '%junk%';
update public.services set slug='handyman'  where slug is null and name ilike '%handyman%';
update public.services set slug='turnover'  where slug is null and (name ilike '%turnover%' or name ilike '%turn over%');

insert into public.services (name, slug, description, base_price, active, sort_order)
select v.name, v.slug, v.description, v.base_price, v.active, v.sort_order
from (values
  ('Snow removal',      'snow',     'Entryway included. Add driveway and cars', 35,  true,  1),
  ('Battery boost',     'battery',  'Dead battery in the cold',                  59,  true,  2),
  ('Move-out cleaning', 'cleaning', 'Move-in and move-out, top to bottom',       110, true,  3),
  ('Junk removal',      'junk',     'Sofas, mattresses, garage cleanouts',       69,  false, 4),
  ('Handyman',          'handyman', 'Repairs and small fixes',                   80,  false, 5),
  ('Property turnover', 'turnover', 'Ready to rent between tenants',             220, false, 6)
) as v(name, slug, description, base_price, active, sort_order)
where not exists (select 1 from public.services s where s.slug = v.slug);

create unique index if not exists services_slug_uidx on public.services (slug) where slug is not null;

-- 2. Service requests: price, level, storm, visits, payment
alter table public.service_requests add column if not exists zone text;
alter table public.service_requests add column if not exists level text;            -- snow: standard | active | vip
alter table public.service_requests add column if not exists when_mode text;        -- asap | today | tomorrow | date | next_storm
alter table public.service_requests add column if not exists options jsonb not null default '{}'::jsonb;
alter table public.service_requests add column if not exists price numeric(10,2);
alter table public.service_requests add column if not exists price_breakdown jsonb;
alter table public.service_requests add column if not exists storm jsonb;
alter table public.service_requests add column if not exists pay_method text not null default 'onsite';   -- onsite | card
alter table public.service_requests add column if not exists pay_status text not null default 'unpaid';   -- unpaid | collected | prepaid | paid
alter table public.service_requests add column if not exists visits_total int not null default 1;
alter table public.service_requests add column if not exists visits_done int not null default 0;
alter table public.service_requests add column if not exists pass_id uuid;
alter table public.service_requests add column if not exists completed_at timestamptz;
alter table public.service_requests add column if not exists updated_at timestamptz not null default now();

create or replace function public.tazk_touch_updated_at() returns trigger language plpgsql as $$
begin new.updated_at = now(); return new; end $$;
drop trigger if exists service_requests_touch on public.service_requests;
create trigger service_requests_touch before update on public.service_requests
for each row execute function public.tazk_touch_updated_at();

create index if not exists service_requests_customer_idx on public.service_requests (customer_id, created_at desc);
create index if not exists service_requests_status_idx on public.service_requests (status, created_at);

-- 3. Visits: Standard = 1, Active = 2, VIP = 3
create table if not exists public.job_visits (
  id uuid primary key default gen_random_uuid(),
  request_id uuid not null references public.service_requests(id) on delete cascade,
  visit_no int not null,
  label text not null,
  amount numeric(10,2) not null default 0,
  status text not null default 'pending',          -- pending | done
  crew_user_id uuid,
  photos text[] not null default '{}',
  completed_at timestamptz,
  created_at timestamptz not null default now(),
  unique (request_id, visit_no)
);

-- 4. Crew: shift and cash
create table if not exists public.crew_status (
  user_id uuid primary key,
  online boolean not null default false,
  zone text,
  cash_owed numeric(10,2) not null default 0,
  updated_at timestamptz not null default now()
);

create table if not exists public.crew_applications (
  id uuid primary key default gen_random_uuid(),
  full_name text not null,
  phone text not null,
  zone text,
  skills text,
  status text not null default 'new',               -- new | approved | declined
  user_id uuid,
  created_at timestamptz not null default now()
);

-- 5. Season passes
create table if not exists public.season_passes (
  id uuid primary key default gen_random_uuid(),
  customer_id uuid not null,
  type text not null check (type in ('season','vip')),
  season text not null,
  price numeric(10,2) not null,
  storms_cap int not null,
  storms_used int not null default 0,
  status text not null default 'active',            -- active | expired | refunded
  created_at timestamptz not null default now()
);
create table if not exists public.pass_storm_uses (
  id uuid primary key default gen_random_uuid(),
  pass_id uuid not null references public.season_passes(id) on delete cascade,
  storm_key text not null,
  request_id uuid,
  created_at timestamptz not null default now(),
  unique (pass_id, storm_key)
);

-- 6. Storms, notices, config
create table if not exists public.storm_events (
  id uuid primary key default gen_random_uuid(),
  storm_key text not null unique,
  starts_at timestamptz,
  ends_at timestamptz,
  inches numeric(5,2),
  tier text,
  created_at timestamptz not null default now()
);
create table if not exists public.notifications_log (
  id uuid primary key default gen_random_uuid(),
  kind text not null,                               -- heads_up | delay_warning | ...
  storm_key text,
  audience text,
  payload jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now()
);
create table if not exists public.app_config (
  key text primary key,
  value jsonb not null,
  updated_at timestamptz not null default now(),
  updated_by uuid
);

-- 7. Atomic assignment (replaces insert-then-update in two steps)
create or replace function public.assign_service_request(p_request_id uuid, p_crew_user_id uuid)
returns jsonb language plpgsql security definer set search_path = public as $$
declare r public.service_requests;
begin
  select * into r from public.service_requests where id = p_request_id for update;
  if not found then return jsonb_build_object('assigned', false, 'reason', 'not_found'); end if;
  if r.status not in ('pending','confirmed') then
    return jsonb_build_object('assigned', false, 'reason', 'not_available');
  end if;
  insert into public.job_assignments (request_id, crew_user_id) values (p_request_id, p_crew_user_id);
  update public.service_requests set status = 'assigned' where id = p_request_id;
  return jsonb_build_object('assigned', true, 'request_id', p_request_id);
end $$;
revoke all on function public.assign_service_request(uuid, uuid) from public, anon, authenticated;
grant execute on function public.assign_service_request(uuid, uuid) to service_role;

do $$ begin
  create unique index if not exists job_assignments_request_uidx on public.job_assignments (request_id);
exception when others then
  raise notice 'job_assignments has duplicate request_id rows. Clean them up, then create the unique index.';
end $$;

-- 8. Row level security. The API uses the service role (bypasses RLS), so these tables are closed to direct access.
alter table public.job_visits         enable row level security;
alter table public.crew_status        enable row level security;
alter table public.crew_applications  enable row level security;
alter table public.season_passes      enable row level security;
alter table public.pass_storm_uses    enable row level security;
alter table public.storm_events       enable row level security;
alter table public.notifications_log  enable row level security;
alter table public.app_config         enable row level security;

drop policy if exists "own passes" on public.season_passes;
create policy "own passes" on public.season_passes for select to authenticated using (customer_id = auth.uid());
drop policy if exists "own visits" on public.job_visits;
create policy "own visits" on public.job_visits for select to authenticated
  using (exists (select 1 from public.service_requests r where r.id = request_id and r.customer_id = auth.uid()));
drop policy if exists "read config" on public.app_config;
create policy "read config" on public.app_config for select to authenticated using (true);
drop policy if exists "read storms" on public.storm_events;
create policy "read storms" on public.storm_events for select to authenticated using (true);

-- 9. Roles
do $$ begin
  alter table public.profiles add constraint profiles_role_check check (role in ('customer','crew','admin'));
exception when duplicate_object then null; when others then raise notice 'profiles.role has other values. Check them before adding the constraint.'; end $$;
