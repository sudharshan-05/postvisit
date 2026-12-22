-- 007: link each consultation to a patient and record its spoken language.
-- Found in Step C: uploads were never linked to a patient (the patient view could
-- not find them) and every upload was transcribed as Tamil.

alter table public.consultations
    add column if not exists patient_id text,
    add column if not exists language text not null default 'ta';

alter table public.consultations
    drop constraint if exists consultations_language_check;
alter table public.consultations
    add constraint consultations_language_check check (language in ('ta', 'en'));

create index if not exists consultations_patient_id_idx
    on public.consultations(patient_id, created_at desc);
