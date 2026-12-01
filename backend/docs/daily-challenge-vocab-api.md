# Daily Challenge vocabulary API

Daily Challenge uses the existing `daily_challenge_sessions` and `daily_challenge_items` tables, reviewed Prepare vocabulary, Exercise Bank questions, lesson Practice items, and Speaking Coach questions. Streak credit is not connected yet.

Both routes require a Supabase bearer token. The database tables remain service-role only.

## Start or resume

`POST /api/daily-challenge/start` with `{"timezone":"Asia/Bangkok"}` starts today's session or returns its current state. The server reads `users.current_level` and snapshots it on the session. Level 1 uses five Beginner vocabulary questions whose audio came from Level 1. Higher levels mix vocabulary with grammar unlocked at or below the learner's level; Exercise Bank topics linked to multiple lessons unlock at their highest linked level. The provisional mix uses one Speaking Coach item, one to three grammar items, and the remaining vocabulary items. If no eligible Speaking Coach question exists, another grammar item fills its slot. The server computes the 10 PM deadline in the supplied IANA timezone and keeps that timezone fixed on the session.

The response includes `session_id`, `challenge_date`, `timezone`, `deadline_at`, `level`, `status`, `completed_count`, `total_count`, `results`, and `current_item`. `results` gives the position and correctness of answered items so the mobile progress row survives resume. Only the current question is returned. Vocabulary items include the English word, context sentences, three Thai choices, and the lesson/audio keys. Grammar items include a sanitized Exercise Bank-style question payload. Speaking items include the prompt, public prompt audio URL, tip, and examples. Private grading material stays in the item presentation snapshot and is not sent before answering. A completed or expired session returns `current_item: null`.

The first return of an item records `shown_at`. Selection avoids items shown in the previous 90 days; if the eligible pool is exhausted, it reuses the least recently shown questions. The selected choices and correct option are snapshotted privately in `daily_challenge_items.presentation`, so reimports do not reshuffle choices or change grading mid-session. The API sends only `options_th` from this private snapshot.

## Answer

`POST /api/daily-challenge/items/<item_id>/answer` with `{"selected_option":"A"}` grades vocabulary. Grammar sends `{"user_answer": ...}` and uses the Exercise Bank grader without calling its progress-writing endpoint. The response includes `last_answer` feedback and the next item. A judgment that requires a rewrite leaves the item pending until the rewrite is submitted. Repeating the same final answer is idempotent; trying to change an answered item returns 409. Requests received at or after the stored deadline are rejected. The fifth answer marks the session completed, but does not yet award the app streak.

The session and item inserts are recoverable on a repeated start call if a request was interrupted. A session is unique per user and local date. The endpoint needs an authenticated user; guests will need an account before starting this first version.

## Speaking

`POST /api/daily-challenge/items/<item_id>/speaking-evaluate` accepts multipart `audio`. It uses the existing Speaking Coach evaluator and usage limits, but writes only the Daily Challenge item. It does not advance the source lesson's Speaking Coach session. A clear evaluation counts as one answered item; `pass` marks it correct and other evaluated outcomes mark it incorrect. `unclear_audio` leaves the item pending so the learner can record again. The 10 PM deadline is checked when the upload request arrives.

`POST /api/daily-challenge/items/<item_id>/replace-speaking` swaps the current pending speaking item for an eligible vocabulary question when the learner cannot speak. The position remains the same and no item is counted as answered by the swap.

## Audio

`GET /api/daily-challenge/items/<item_id>/audio-url` requires the same bearer token. It verifies that the item belongs to the signed-in user's session, resolves the Prepare snippet from the item's vocabulary source, and returns a short-lived `url` signed by the backend. The mobile player requests this URL when the learner taps play. The private storage bucket cannot be signed with the app's public Supabase key.
