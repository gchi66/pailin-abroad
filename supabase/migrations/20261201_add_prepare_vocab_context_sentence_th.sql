-- Thai companion sentence for reviewed Prepare vocabulary questions.
-- Nullable during backfill; the importer requires a nonempty value for every row.
alter table public.prepare_vocab_questions
  add column if not exists context_sentence_th text;
