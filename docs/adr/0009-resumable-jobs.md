# ADR 0009: Resumable jobs after transient provider failures

- Status: accepted
- Date: 2026-10-23

## Context

A job is five model-backed stages. The Anthropic SDK already retries a single HTTP request
(`ANTHROPIC_MAX_RETRIES`), but once those retries run out, the stage fails and the whole job
fails with it. A rate limit or an overloaded API in the reviewer threw away analysis,
architecture, code and delivery files that had already been generated and paid for, and the
only way forward was to submit again and pay for all five stages. `LLMTransientError.retryable`
was declared for this purpose but nothing read it. A worker restart had the same flaw: it
requeued a job with a clean slate.

## Options considered

- **Retry inside the stage, in-process** (sleep, call again): it holds a worker slot and the
  job's heartbeat through the wait, and a restart in the meantime still loses the work.
- **Requeue the whole job**: simple, but it pays again for every stage that finished.
- **Requeue with checkpoints (chosen)**: each stage's results are already persisted when it
  succeeds (requirements and architecture on the job row, files with their producing stage,
  stage status and usage). On a transient failure the job goes back to `queued` with a
  `run_after` time. The next attempt restores the finished stages from those rows and starts at
  the first stage that did not finish. The wait holds no worker slot, and a restart during it
  loses nothing.

## Decision

- **Automatic retries.** When a stage fails with an error whose `retryable` is true, and the job
  has used fewer than `JOB_TRANSIENT_RETRIES` retries (default 2), the orchestrator:
  - emits `stage.failed`;
  - and `JobRepository.schedule_retry` then:
    - moves the job `running` → `queued` (compare-and-set on the status, so a reaped or finished
      job is left alone);
    - sets `run_after = now + delay`, where the delay is `JOB_RETRY_DELAY_S` (default 30 s),
      doubled per retry, ±20% jitter, capped at 10 minutes;
    - increments `retries` and records `job.retry_scheduled` with the stage, attempt, delay and
      error.

  The job keeps its budget reservation while it waits. `claim_next` skips queued jobs whose
  `run_after` is in the future. Non-retryable errors (refusals, invalid output, configuration,
  budget exhaustion) fail at once, as before.
- **Resume.** On claim, `Orchestrator._restore` walks the stages in order and stops at the first
  one that did not succeed, or whose stored artifact no longer validates (a schema change
  between versions). It loads the requirements, architecture and files of the stages before
  that point into the pipeline state, discards files from any later stage, and records
  `job.resumed`. Then only the remaining stages run. The token and cost totals continue from the
  earlier attempts, which were billed.
- **Prompt version** (added December 2026). A stage's stored output says nothing about the prompt
  that produced it, so `stage_runs.prompt_version` records, when the stage succeeds, a SHA-256 of
  the system prompts the agent uses for the job's stack (the reviewer: repair, review and test
  repair) and the JSON schemas of its output models. `_restore` treats a succeeded stage whose
  version differs from today's, or is NULL (a row from before the column), like an artifact that
  no longer validates: it and every later stage run again, and the event log gets "The <stage>
  prompt changed since it ran; running it again". There is no age limit on a stored stage.
- **Checkpoints inside a stage** (added December 2026). The reviewer makes up to four calls with the
  default settings: three repair rounds, then the review. Each answer is saved in `stage_answers`
  the moment it arrives, in the same transaction as the job's token totals. When the stage runs
  again, a request whose fingerprint (SHA-256 of the prompts and output schema, the one eval
  recordings use) matches a saved answer gets that answer and no call is made.
  - The key is the request and not the call's position: a sandbox run sits between the reviewer's
    calls, so after a resume the third call may be a different question.
  - The answers are deleted when the stage succeeds, when the job is cancelled, and when the stage
    crashes, is refused or gets unusable output: the saved answers are part of what went wrong, so
    replaying them could fail every manual retry. They are kept after any other failure (provider
    errors, a rejected API key, the token budget or the stage limit), for a manual retry.
  - Saving is best effort. If the write fails, the stage goes on with the answer it has.
- **Stage token limit** (added December 2026). When a stage fails with a retryable error and its
  attempts together have used `STAGE_TOKEN_LIMIT` tokens (default 1,000,000; 0 is unlimited), the
  job is not requeued and fails with `stage_token_limit_exceeded`. It only decides whether to try
  again, so a large stage that does not fail is never stopped. A manual retry starts from zero.
- **Lost connections** (added December 2026). The SDK does not wrap errors raised while the stream
  is being read, so a connection dropped mid-answer used to fail the job as a crash. It is now a
  transient error like the others, and so is a stream that ends without its final event.
- **Manual retry.** `POST /api/v1/jobs/{id}/retry` requeues a `failed` job in the same way. It
  answers 409 if the job is not failed and 429 at the active-job limit. The reservation was
  released when the job failed, so a new one is taken in the same transaction as the requeue;
  if it no longer fits, the answer is 402 and the job is unchanged. The automatic retry count
  starts again from zero.
- **Shutdown requeue** (`reset_for_retry`) uses the same checkpoint-preserving requeue: a rolling
  deploy no longer re-bills the stages that finished.
- **Observability.** `autoswe_job_retries_total{reason="transient"|"manual"}`. A requeued run is
  not counted in `autoswe_jobs_finished_total`. Job spans carry
  `autoswe.job.resumed_stages`, and stage spans `autoswe.stage.retry_scheduled`. The job
  detail adds `retries`, and `run_after` while the job waits. The UI's activity log describes
  the three new events.

## Consequences

- Tests cover:
  - a transient architect failure: the analyst ran once, the architect twice, and the job
    succeeded with `retries: 1`;
  - the retry bound;
  - non-retryable errors;
  - a manual retry after a DevOps failure: only DevOps ran again;
  - the `run_after` gate on claims;
  - the 402 path, where only the reviewer ran again after budget room was restored;
  - a checkpoint that no longer validates, which is rerun;
  - the shutdown requeue keeping the analyst's and architect's work;
  - a reviewer that fails after a repair round: the repair is reused, not paid for again;
  - a saved answer that does not match the new request, which is asked again;
  - a stage that keeps losing its connection, stopped by the stage token limit;
  - a crash while a finished stage is being saved: its files, artifacts, "done" mark and the
    clearing of its saved answers are one transaction, so a reviewer's repair is never filed
    under an unfinished stage (a retry would delete it, and the file it replaced with it).
- The interrupted stage runs again from its start, but only the calls without a saved answer are
  made. Sandbox runs are repeated; they cost no tokens.
- The reviewer's prompt lists the project's files, and the validation issues found in them, by
  path, the order a resume reloads them in, so a resumed reviewer gets its saved answer back.
  One exception: the issues an earlier stage's file checks raised (an unsafe path, a duplicate,
  an oversized file) are in a live run's report but are not saved, so a resume leaves them out
  and the reviewer, or a rerun repair, asks again.
- The call that was in flight is paid for again. The SDK sends no idempotency key, and a
  request ID only comes back with the response, so its answer cannot be recovered.
- A `queued` job may have run before: its stages, `retries` and event log show the earlier
  attempts. Clients that took `queued` to mean "never ran" should look at those.
- A provider error that is retryable but persistent (an account-level rate limit) costs up to
  `JOB_TRANSIENT_RETRIES` extra attempts of one stage before the job fails, and the wait between
  them grows to about 2 minutes with the defaults.
