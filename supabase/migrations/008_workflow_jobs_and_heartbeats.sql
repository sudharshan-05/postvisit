-- 008: durable job queue with leases, and worker heartbeats (docs/reliability.md).
--
-- Before: uploaded consultations were handed to a thread pool inside the API
-- process; a restart or deploy dropped queued and running jobs. Now each job is a
-- row. A worker claims one row at a time with a lease and renews the lease while it
-- works. If the worker dies, the lease expires and another worker claims the job
-- again (attempt + 1), up to max_attempts.

create table if not exists public.workflow_jobs (
    id uuid primary key default gen_random_uuid(),
    consultation_id uuid not null references public.consultations(id) on delete cascade,
    workflow_run_id uuid not null references public.workflow_runs(id) on delete cascade,

    -- What the worker needs to run the workflow: media path on the shared volume,
    -- original file name, media type, language.
    payload jsonb not null default '{}'::jsonb,

    status text not null default 'queued',
    attempt integer not null default 0,
    max_attempts integer not null default 3,

    lease_owner text,
    lease_expires_at timestamptz,
    last_error text,

    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    started_at timestamptz,
    finished_at timestamptz,

    constraint workflow_jobs_status_check check (status in ('queued', 'running', 'completed', 'failed'))
);

create index if not exists workflow_jobs_claim_idx on public.workflow_jobs (status, created_at);
create index if not exists workflow_jobs_lease_idx on public.workflow_jobs (status, lease_expires_at);
create index if not exists workflow_jobs_consultation_idx on public.workflow_jobs (consultation_id);

create table if not exists public.worker_heartbeats (
    worker_id text primary key,
    last_seen timestamptz not null default now(),
    current_job uuid,
    started_at timestamptz not null default now(),
    info jsonb not null default '{}'::jsonb
);

-- Claim the oldest job that is queued, or running with an expired lease and
-- attempts left. FOR UPDATE SKIP LOCKED: two workers never claim the same row.
-- Jobs whose lease expired after their last attempt are failed by the worker
-- (it also marks the consultation failed), not here.
create or replace function public.claim_workflow_job(p_worker_id text, p_lease_seconds integer)
returns setof public.workflow_jobs
language plpgsql
as $$
begin
    return query
    update public.workflow_jobs j
       set status = 'running',
           attempt = j.attempt + 1,
           lease_owner = p_worker_id,
           lease_expires_at = now() + make_interval(secs => p_lease_seconds),
           started_at = coalesce(j.started_at, now()),
           updated_at = now()
     where j.id = (
           select q.id
             from public.workflow_jobs q
            where q.status = 'queued'
               or (q.status = 'running' and q.lease_expires_at < now() and q.attempt < q.max_attempts)
            order by q.created_at
            for update skip locked
            limit 1)
    returning j.*;
end;
$$;

-- Server-side clock for lease renewal, so worker clock drift cannot shorten a lease.
create or replace function public.renew_workflow_job(p_job_id uuid, p_worker_id text, p_attempt integer,
                                                     p_lease_seconds integer)
returns boolean
language plpgsql
as $$
declare
    renewed integer;
begin
    update public.workflow_jobs
       set lease_expires_at = now() + make_interval(secs => p_lease_seconds),
           updated_at = now()
     where id = p_job_id and lease_owner = p_worker_id and attempt = p_attempt and status = 'running';
    get diagnostics renewed = row_count;
    return renewed = 1;
end;
$$;

-- Only the service role (the API and the worker) may touch these tables.
alter table public.workflow_jobs enable row level security;
alter table public.worker_heartbeats enable row level security;
revoke all on function public.claim_workflow_job(text, integer) from public, anon, authenticated;
revoke all on function public.renew_workflow_job(uuid, text, integer, integer) from public, anon, authenticated;
grant execute on function public.claim_workflow_job(text, integer) to service_role;
grant execute on function public.renew_workflow_job(uuid, text, integer, integer) to service_role;
