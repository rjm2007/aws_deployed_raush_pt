-- 012_laguna_niguel_hours.sql — Laguna Niguel (tebra_location_id = 1) final clinic hours.
-- Source: client website, confirmed FINAL by the user Dec 18 2026:
--   Mon–Thu 7 AM–7 PM, Fri 7 AM–6 PM, Sat 8 AM–5 PM, Sun closed. Other clinics unchanged.
-- Code side: app/utils/time_utils.py get_location_hours() (the engine clips slots to it).
-- Idempotent (re-running changes nothing). Safe on AWS Postgres and the Supabase rollback copy.
-- 1. clinician_hours: Friday rows ending 19:00 -> 18:00 (earlier-ending split / short rows untouched);
--    Saturday 08:00–14:00 rows -> 08:00–17:00.
-- 2. clinic_faq (old /faq-search table): the 5 answers that state LN hours.

begin;

update public.clinician_hours
   set end_time = time '18:00'
 where tebra_location_id = 1 and weekday = 4 and end_time = time '19:00';

update public.clinician_hours
   set end_time = time '17:00'
 where tebra_location_id = 1 and weekday = 5 and start_time = time '08:00' and end_time = time '14:00';

do $$
begin
    if to_regclass('public.clinic_faq') is not null then
        update public.clinic_faq set answer = replace(answer,
            'Laguna Niguel, CA 92677. Open every Saturday morning.',
            'Laguna Niguel, CA 92677. Open every Saturday, 8 AM–5 PM.'), updated_at = now()
         where practice = 'rausch_pt' and answer like '%Open every Saturday morning.%';
        update public.clinic_faq set answer = replace(answer,
            'Laguna Niguel: Monday–Friday 7 AM–7 PM; every Saturday 8 AM–2 PM.',
            'Laguna Niguel: Monday–Thursday 7 AM–7 PM; Friday 7 AM–6 PM; every Saturday 8 AM–5 PM.'), updated_at = now()
         where practice = 'rausch_pt' and answer like '%Laguna Niguel: Monday–Friday 7 AM–7 PM; every Saturday 8 AM–2 PM.%';
        update public.clinic_faq set answer = replace(answer,
            'Laguna Niguel is open every Saturday, 8 AM–2 PM. Dana Point and Mission Viejo are open on alternating Saturdays, same hours,',
            'Laguna Niguel is open every Saturday, 8 AM–5 PM. Dana Point and Mission Viejo are open on alternating Saturdays, 8 AM–2 PM,'), updated_at = now()
         where practice = 'rausch_pt' and answer like '%Laguna Niguel is open every Saturday, 8 AM–2 PM.%';
        update public.clinic_faq set answer = replace(answer,
            'For a guaranteed Saturday, Laguna Niguel is open every week.',
            'For a guaranteed Saturday, Laguna Niguel is open every week, 8 AM–5 PM.'), updated_at = now()
         where practice = 'rausch_pt' and answer like '%Laguna Niguel is open every week.%';
        update public.clinic_faq set answer = replace(answer,
            'Laguna Niguel and Dana Point also have evening appointments until 7 PM.',
            'Dana Point has evening appointments until 7 PM; Laguna Niguel until 7 PM Monday–Thursday and 6 PM on Friday.'), updated_at = now()
         where practice = 'rausch_pt' and answer like '%Laguna Niguel and Dana Point also have evening appointments until 7 PM.%';
    end if;
end $$;

commit;
