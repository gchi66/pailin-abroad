# Daily Challenge vocabulary API

Daily Challenge uses the existing `daily_challenge_sessions` and `daily_challenge_items` tables, reviewed Prepare vocabulary, Exercise Bank questions, lesson Practice items, and Speaking Coach questions. Completed sessions are eligible for daily streak credit.

All routes require a Supabase bearer token. The database tables remain service-role only.

## Start or resume

`GET /api/daily-challenge/status?timezone=Asia%2FBangkok` reads today's status without creating a session. It returns `status` (`null`, `in_progress`, `completed`, or `expired`), `challenge_date`, and whether the midnight deadline has passed. My Pathway uses this to show the independent Challenge card state.

For a learner with no session today, the Supabase Python client's `maybe_single()` call may return `None`. Both this status route and Start must treat that as an empty result. A missing session is the normal first-use case.

`POST /api/daily-challenge/start` with `{"timezone":"Asia/Bangkok"}` starts today's session or returns its current state. The server reads `users.current_level` and snapshots it on the session. Level 1 uses three Beginner vocabulary questions whose audio came from Level 1, one Level 1 grammar question, and one Level 1 Speaking Coach question. Higher levels mix vocabulary with grammar unlocked at or below the learner's level; Exercise Bank topics linked to multiple lessons unlock at their highest linked level. Speaking Coach items are placed only in slot 4 or 5; vocabulary and grammar are shuffled into the other slots. The provisional mix uses one Speaking Coach item, one to three grammar items, and the remaining vocabulary items. For levels 1–4 the target is three vocabulary, one grammar, and one speaking item; levels 5–8 use two vocabulary, two grammar, and one speaking item; levels 9–16 use one vocabulary, three grammar, and one speaking item. If no eligible Speaking Coach question exists, another grammar item fills its slot. Grammar candidates from both Exercise Bank and Lesson Practice can be multiple choice with choices and an answer, or correct/incorrect judgments with a built-in worked example. Plain sentence transformations, open answers, and fill-in-the-blank exercises are excluded. Incorrect judgments must include a correction target; Quick Practice exercises remain excluded. If there are fewer eligible grammar items than requested, vocabulary fills the remaining slots and the server logs the shortage. The server computes the midnight deadline in the supplied IANA timezone and keeps that timezone fixed on the session.

The response includes `session_id`, `challenge_date`, `timezone`, `deadline_at`, `level`, `status`, `completed_count`, `total_count`, `results`, and `current_item`. `results` gives the position and correctness of answered items so the mobile progress row survives resume. Only the current question is returned. Vocabulary items include the English word, context sentences, three Thai choices, and the lesson/audio keys. Grammar items include a sanitized Exercise Bank-style question payload. Speaking items include the prompt, public prompt audio URL, tip, and examples. Private grading material stays in the item presentation snapshot and is not sent before answering. A completed or expired session returns `current_item: null`.

Lesson Practice grammar prompts may include `[img:key]` markers and `prompt_blocks`. The challenge resolves these through `lesson_images`, rewrites legacy public image URLs to the active Supabase storage project, removes the marker and alt-text artifact from the prompt, and returns `prompt_images`. The same cleanup runs when serving an item already saved in a session, so existing in-progress challenges can resume with their image. Item-level `content.image_url` is also normalized.

The first return of an item records `shown_at`. Selection avoids items shown in the previous 90 days; if the eligible pool is exhausted, it reuses the least recently shown questions. On resume, unanswered questions that have never been shown can be rebalanced to the current mix, including older vocabulary-only sessions and unseen unsupported grammar items. Unseen speaking items saved in slots 1–3 are moved into an available slot 4 or 5 during rebalancing. Already displayed and answered questions retain their original snapshots and positions. Updates require both pending status and null `shown_at`, so concurrent display or submission cannot have its grading replaced. The selected choices and correct option are snapshotted privately in `daily_challenge_items.presentation`, so reimports do not reshuffle choices or change grading mid-session. The API sends only `options_th` from this private snapshot.

## Answer

`POST /api/daily-challenge/items/<item_id>/answer` with `{"selected_option":"A"}` grades vocabulary. Grammar sends `{"user_answer": ...}` and uses the Exercise Bank grader without calling its progress-writing endpoint. The response includes `last_answer` feedback and the next item. A judgment that requires a rewrite leaves the item pending until the rewrite is submitted. Repeating the same final answer is idempotent; trying to change an answered item returns 409. Requests received at or after the stored deadline are rejected. The fifth answer marks the session completed; the completion screen then requests streak credit.

The session and item inserts are recoverable on a repeated start call if a request was interrupted. A session is unique per user and local date. The endpoint needs an authenticated user; guests will need an account before starting this first version. After the fifth answer, the mobile completion screen calls the streak check-in endpoint. Entering a lesson calls the same endpoint. Either action earns the local day's streak; repeated check-ins on the same day are idempotent.

## Speaking

`POST /api/daily-challenge/items/<item_id>/speaking-evaluate` accepts multipart `audio`. It uses the existing Speaking Coach evaluator and usage limits, but writes only the Daily Challenge item. It does not advance the source lesson's Speaking Coach session. A first-attempt `retry` leaves the item pending, stores the evaluation, and allows the normal second instructional attempt. `unclear_audio` leaves the item pending without consuming that instructional attempt, preserving the previous retry context. Five consecutive unclear recordings require skipping/replacing the question. Only a terminal evaluation counts as answered: `pass` marks it correct and a final correction outcome marks it incorrect. Resume includes attempt number and prior feedback. The midnight deadline is checked when the upload request arrives.

`POST /api/daily-challenge/items/<item_id>/replace-speaking` swaps the current pending speaking item for an eligible vocabulary question when the learner cannot speak. The position remains the same and no item is counted as answered by the swap.

## Audio

`GET /api/daily-challenge/items/<item_id>/audio-url` requires the same bearer token. It verifies that the item belongs to the signed-in user's session, resolves the Prepare snippet from the item's vocabulary source, and returns a short-lived `url` signed by the backend. The mobile player requests this URL when the learner taps play. The private storage bucket cannot be signed with the app's public Supabase key.

## Admin speaking preview

`GET /api/daily-challenge/preview/speaking-question?practice_type=open` loads a real active Speaking Coach question (`open`, `pronunciation`, or `translation`) without creating a session. It returns display fields only.

`POST /api/daily-challenge/preview/speaking-evaluate` accepts multipart `audio`, `question_id`, `instructional_attempt_number`, `unclear_audio_count`, and JSON `previous_evaluation`. The server reads the actual question and grading context; it does not trust client-supplied prompts or answers. It uses the same evaluator, usage reservation, and retry policy as the live question. Both routes require an authenticated admin. Preview assessment writes no lesson/challenge sessions, items, answers, completion, or streaks; normal speaking usage limits still apply.
