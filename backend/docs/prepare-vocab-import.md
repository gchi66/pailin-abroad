# Prepare vocabulary import

The importer uses the existing `prepare_vocab` and `prepare_vocab_questions` tables. If they have not been created, apply `supabase/migrations/20261130_prepare_vocab.sql` to the target Supabase project first. Apply `supabase/migrations/20261201_add_prepare_vocab_context_sentence_th.sql` before importing the new Thai context column. The importer uses the service role key and does not expose these tables to client access.

From `backend/`, install `requirements.txt`, then configure `SUPABASE_URL` and a service-role credential in `SUPABASE_KEY` or `SUPABASE_SERVICE_ROLE_KEY` in the environment or `.env`. The shared Supabase client uses `SUPABASE_SERVICE_ROLE_KEY` when present and otherwise uses `SUPABASE_KEY`, matching the other importers. Set `GOOGLE_APPLICATION_CREDENTIALS` to a service-account JSON file with Sheets API access. The existing `keys/lesson_importer_key.json` is the fallback. Share the working Sheet with that service account's email.

```sh
venv/bin/python -m app.tools.prepare_vocab_importer
venv/bin/python -m app.tools.prepare_vocab_importer --apply
```

The default Sheet ID and worksheet gid are the supplied working copy. The first command validates all rows and prints stage counts without writing. `--apply` verifies every selected audio snippet in Supabase before writing, upserts vocabulary by `record_id`, then inserts new questions or updates existing questions by their primary key. Every question receives a stable `source_key` derived from `record_id`. The importer does not require a unique constraint on `vocab_id`. Existing rows absent from the Sheet are left untouched. Repeating the command updates the same records.

## Add Thai context sentences manually

The reviewed translations are in `../../../outputs/prepare-vocab-review/context-th-translations.csv`, keyed by `record_id`. The single-column paste file is `../../../outputs/prepare-vocab-review/context_sentence_th_column.tsv`; its 1,941 values follow the Sheet's row order when it was exported. Insert a column immediately after `context_sentence_en` in the working Sheet, then paste the TSV (including its header) into the new column's first cell. Check that the Sheet's `record_id` order has not changed before using the single-column file. If it has changed, match translations by `record_id` using the keyed CSV instead.

Run `supabase/migrations/20261201_add_prepare_vocab_context_sentence_th.sql` in the Supabase SQL Editor for the same project used by `SUPABASE_URL`. Then run the dry run and `--apply` commands above. The migration is not applied by the importer.

For an offline export of the target worksheet, use `--csv /path/to/export.csv`. This is useful if the Sheet cannot be shared with the service account. The CSV must retain the original column headers. Removed review columns are not required.

The `audio_lesson_id` and `audio_key` columns are optional. When absent, the importer recovers those pointers from the checked-in Prepare lesson JSON using `record_id`, then verifies that the source lesson matches. The selected audio lesson ID retains a source level even when the word's difficulty stage differs. `context_sentence_th` is required and must contain Thai text. Thai options are stored as three `{label, text}` objects, matching the live table check constraint. The import rejects duplicate or malformed record IDs, missing fields, invalid stages or lesson IDs, repeated answer choices, and any correct choice that differs from the intended Thai meaning. It validates the complete worksheet before writing. A database or network failure during a write can leave earlier batches imported; rerunning the same command resumes safely through upserts.
