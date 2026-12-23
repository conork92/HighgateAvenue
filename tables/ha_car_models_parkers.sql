-- Parkers-derived highlights on researched models.
-- Run in Supabase after ha_car_models.sql.

alter table ha_car_models
  add column if not exists engine_summary text,
  add column if not exists range_summary text,
  add column if not exists specs_highlights text,
  add column if not exists specs_fetched_at timestamptz;

comment on column ha_car_models.engine_summary is 'Engine / powertrain summary from Parkers specs';
comment on column ha_car_models.range_summary is 'Range or MPG summary from Parkers specs';

notify pgrst, 'reload schema';