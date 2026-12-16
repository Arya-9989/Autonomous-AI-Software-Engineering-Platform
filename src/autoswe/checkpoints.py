"""Checkpoints inside a stage: every model answer is saved as soon as it arrives.

The orchestrator wraps the job's provider in a :class:`StageCheckpoints` for each stage it runs.
When a stage is interrupted and runs again, a call that asks exactly what an earlier attempt
already asked gets the saved answer and costs nothing. "Exactly" is the request's fingerprint
(prompts and output schema), not its position: in the reviewer a sandbox run sits between the
calls, so the third call of a resumed stage need not be the question the third call was before.

It also enforces the stage's token limit, across attempts.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from typing import Self

from pydantic import BaseModel, ValidationError

from autoswe.db import Database
from autoswe.llm.base import LLMError, LLMRequest, LLMResponse, TokenUsage, fingerprint
from autoswe.metering import MeteredProvider, usage_columns
from autoswe.models import StageAnswer
from autoswe.repository import JobRepository

STAGE_LIMIT_EXCEEDED = "stage_token_limit_exceeded"


class StageTokenLimitError(LLMError):
    """The stage's attempts together used more than STAGE_TOKEN_LIMIT. Not retryable."""

    code = STAGE_LIMIT_EXCEEDED


class StageCheckpoints:
    """The provider one stage of one job talks to."""

    def __init__(
        self,
        inner: MeteredProvider,
        db: Database,
        job_id: str,
        stage: str,
        *,
        token_limit: int | None = None,
        on_reuse: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.name = inner.name
        self.model = inner.model
        self.metered = inner.metered
        self._inner = inner
        self._db = db
        self._job_id = job_id
        self._stage = stage
        self._limit = token_limit
        self._on_reuse = on_reuse
        self._spent = 0
        self._saved: defaultdict[str, deque[StageAnswer]] = defaultdict(deque)

    async def load(self) -> Self:
        async with self._db.session() as session:
            self._spent, answers = await JobRepository(session).stage_progress(
                self._job_id, self._stage
            )
        for answer in answers:
            self._saved[answer.request_sha256].append(answer)
        return self

    async def generate[T: BaseModel](self, request: LLMRequest[T]) -> LLMResponse[T]:
        key = fingerprint(request)
        # Each saved answer is served once, in order: a stage that asks the same thing twice
        # in one attempt gets two answers, as it did the first time.
        if self._saved[key]:
            answer = self._saved[key].popleft()
            try:
                output = request.output_type.model_validate(answer.output)
            except ValidationError:
                pass  # a validator changed since it was saved: ask again
            else:
                if self._on_reuse is not None:
                    await self._on_reuse(request.agent)
                return LLMResponse(output=output, model=answer.model)

        if self._limit is not None and self._spent >= self._limit:
            raise StageTokenLimitError(
                f"Stage token limit reached: {self._spent} of {self._limit} tokens used"
            )
        before = self._inner.meter.total
        try:
            response = await self._inner.generate(request)
        except LLMError:
            await self._record(before, None)
            raise
        await self._record(
            before,
            StageAnswer(
                job_id=self._job_id, stage=self._stage, request_sha256=key,
                model=response.model, output=response.output.model_dump(mode="json"),
            ),
        )  # fmt: skip
        return response

    async def _record(self, before: TokenUsage, answer: StageAnswer | None) -> None:
        total = self._inner.meter.total
        tokens = (total - before).total_tokens
        self._spent += tokens
        async with self._db.session() as session:
            await JobRepository(session).record_call(
                self._job_id, self._stage, tokens=tokens, totals=usage_columns(total),
                answer=answer,
            )  # fmt: skip
