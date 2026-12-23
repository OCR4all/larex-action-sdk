from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import math
import os
import random
import re
import time
import warnings
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import SplitResult, urlsplit

import httpx
from pydantic import BaseModel

from .exceptions import (
    ActionCancelled,
    ActionUrlSecurityError,
    CustomFileResultsUnsupported,
    EvaluationReportsUnsupported,
    IncrementalResultsUnsupported,
    PageResultRejected,
    ResultSubmissionError,
    RunReportsUnsupported,
)
from .models import (
    ActionCapabilities,
    ActionDispatchPayload,
    ActionFile,
    ActionInput,
    ActionKind,
    EvaluationReport,
    HeartbeatResponse,
    PageOutcome,
    PageOutcomeStatus,
    ResultFile,
    ResultStatus,
    RunReport,
    RunStatus,
)
from .results import ResultBuilder
from .retry import RetryPolicy

ParameterModelT = TypeVar("ParameterModelT", bound=BaseModel)

logger = logging.getLogger(__name__)
transport_logger = logging.getLogger("larex_actions.transport")


@dataclass(frozen=True)
class ActionSubprocessResult:
    args: tuple[str, ...]
    returncode: int
    stdout: bytes | None
    stderr: bytes | None


class ActionClient:
    def __init__(
        self,
        *,
        pull_url: str,
        heartbeat_url: str,
        result_url: str,
        secret: str,
        client: httpx.AsyncClient | None = None,
        timeout: float | httpx.Timeout = 120.0,
        enforce_url_security: bool = True,
        allowed_callback_origins: Collection[str] | None = None,
        allow_insecure_local_urls: bool = True,
        supports_incremental_page_results: bool = False,
        supports_custom_file_results: bool = False,
        supports_evaluation_reports: bool = False,
        supports_run_reports: bool = False,
        retry: RetryPolicy | None = None,
        cancel_check_interval: float = 1.0,
        larex_heartbeat_timeout: float | None = None,
        result_max_attempts: int | None = None,
        result_retry_backoff: float | None = None,
        result_retry_max_backoff: float | None = None,
        run_id: str | None = None,
        kind: ActionKind | None = None,
        evaluation_output_mode: str | None = None,
        resolve_url: Callable[[str], str] | None = None,
    ) -> None:
        self._resolve_url = resolve_url or str
        pull_url, heartbeat_url, result_url = map(
            self._resolve_url, (pull_url, heartbeat_url, result_url)
        )
        self._trusted_origin = _validate_callback_urls(
            pull_url=pull_url,
            heartbeat_url=heartbeat_url,
            result_url=result_url,
            enforce=enforce_url_security,
            allowed_callback_origins=allowed_callback_origins,
            allow_insecure_local_urls=allow_insecure_local_urls,
        )
        self._enforce_url_security = enforce_url_security
        self._allow_insecure_local_urls = allow_insecure_local_urls
        self.pull_url = pull_url
        self.heartbeat_url = heartbeat_url
        self.result_url = result_url
        self._secret = secret
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._owns_client = client is None
        self._cancel_requested = False
        self._cancelled_reported = False
        self._finished = False
        self._supports_incremental_page_results = supports_incremental_page_results
        self._supports_custom_file_results = supports_custom_file_results
        self._supports_evaluation_reports = supports_evaluation_reports
        self._supports_run_reports = supports_run_reports
        self._incremental_submission_started = False
        self._retry = _apply_deprecated_retry_arguments(
            retry or RetryPolicy(),
            result_max_attempts=result_max_attempts,
            result_retry_backoff=result_retry_backoff,
            result_retry_max_backoff=result_retry_max_backoff,
        )
        if cancel_check_interval < 0:
            raise ValueError("cancel_check_interval must not be negative")
        self._cancel_check_interval = cancel_check_interval
        self._heartbeat_failure_grace = _heartbeat_failure_grace(
            self._retry, larex_heartbeat_timeout
        )
        self._created_at = time.monotonic()
        self._last_heartbeat_at: float | None = None
        self._last_cancel_check_at: float | None = None
        self._kind = kind
        self._evaluation_output_mode = evaluation_output_mode
        self._run_id = run_id
        self._file_page_ids: dict[str, str] = {}

    @classmethod
    def from_dispatch(
        cls,
        payload: ActionDispatchPayload,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float | httpx.Timeout = 120.0,
        enforce_url_security: bool = True,
        allowed_callback_origins: Collection[str] | None = None,
        allow_insecure_local_urls: bool = True,
        retry: RetryPolicy | None = None,
        cancel_check_interval: float = 1.0,
        result_max_attempts: int | None = None,
        result_retry_backoff: float | None = None,
        result_retry_max_backoff: float | None = None,
        resolve_url: Callable[[str], str] | None = None,
    ) -> ActionClient:
        return cls(
            pull_url=payload.pull_url,
            heartbeat_url=payload.heartbeat_url,
            result_url=payload.result_url,
            secret=payload.secret.get_secret_value(),
            client=client,
            timeout=timeout,
            enforce_url_security=enforce_url_security,
            allowed_callback_origins=allowed_callback_origins,
            allow_insecure_local_urls=allow_insecure_local_urls,
            supports_incremental_page_results=payload.capabilities.incremental_page_results,
            supports_custom_file_results=payload.capabilities.custom_file_results,
            supports_evaluation_reports=payload.capabilities.evaluation_reports,
            supports_run_reports=payload.capabilities.run_reports,
            retry=retry,
            cancel_check_interval=cancel_check_interval,
            larex_heartbeat_timeout=payload.heartbeat_timeout_seconds,
            result_max_attempts=result_max_attempts,
            result_retry_backoff=result_retry_backoff,
            result_retry_max_backoff=result_retry_max_backoff,
            run_id=payload.run_id,
            kind=payload.kind,
            evaluation_output_mode=payload.evaluation_output_mode,
            resolve_url=resolve_url,
        )

    @property
    def heartbeat_failure_grace(self) -> float:
        return self._heartbeat_failure_grace

    @property
    def seconds_since_last_heartbeat(self) -> float:
        return time.monotonic() - (self._last_heartbeat_at or self._created_at)

    @property
    def finished(self) -> bool:
        return self._finished or self._cancelled_reported

    def record_heartbeat(self, *, cancel_requested: bool) -> None:
        self._last_heartbeat_at = time.monotonic()
        self._cancel_requested = self._cancel_requested or cancel_requested

    async def __aenter__(self) -> ActionClient:
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def pull_input(self) -> ActionInput:
        retry_deadline = self._heartbeat_deadline()
        last_warned_at: float | None = None
        attempt = 0
        while True:
            attempt += 1
            started = time.perf_counter()
            response: httpx.Response | None = None
            try:
                response = await self._client.get(self.pull_url, headers=self._auth_headers())
                response.raise_for_status()
                action_input = ActionInput.model_validate(response.json())
                break
            except Exception as exc:
                last_warned_at = await self._retry_read_or_raise(
                    "pull_input",
                    attempt,
                    started,
                    response,
                    exc,
                    retry_deadline,
                    last_warned_at,
                )
        self._kind = self._kind or action_input.kind
        self._evaluation_output_mode = (
            self._evaluation_output_mode or action_input.evaluation_output_mode
        )
        self._run_id = self._run_id or action_input.run_id
        self._file_page_ids.update(
            (file.id, page.id) for page in action_input.pages for file in (*page.images, *page.xml)
        )
        self._supports_incremental_page_results = (
            self._supports_incremental_page_results
            or action_input.capabilities.incremental_page_results
        )
        self._supports_custom_file_results = (
            self._supports_custom_file_results or action_input.capabilities.custom_file_results
        )
        self._supports_evaluation_reports = (
            self._supports_evaluation_reports or action_input.capabilities.evaluation_reports
        )
        self._supports_run_reports = (
            self._supports_run_reports or action_input.capabilities.run_reports
        )
        self._cancel_requested = self._cancel_requested or action_input.cancel_requested
        assert response is not None
        self._log_transport(
            "pull_input",
            "completed",
            started=started,
            http_status=response.status_code,
        )
        return action_input

    async def heartbeat(
        self,
        progress_percent: int | None = None,
        status_message: str | None = None,
        *,
        log: str | None = None,
        status: RunStatus = "running",
        error_message: str | None = None,
        raise_on_cancel: bool = False,
        run_report: RunReport | None = None,
    ) -> HeartbeatResponse:
        if status == "running" and raise_on_cancel:
            await self._raise_if_cancel_requested(status_message=status_message, log=log)

        try:
            heartbeat = await self._post_heartbeat(
                progress_percent=progress_percent,
                status_message=status_message,
                log=log,
                status=status,
                error_message=error_message,
                operation="fail" if status == "failed" else "heartbeat",
                run_report=run_report,
            )
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if (
                status != "running"
                or run_report is not None
                or not self._tolerate_heartbeat_failure(exc, "heartbeat")
            ):
                raise
            heartbeat = HeartbeatResponse.model_validate(
                {"cancelRequested": self._cancel_requested}
            )
        if status == "cancelled":
            self._cancel_requested = True
            self._cancelled_reported = True
            return heartbeat

        self._finished = self._finished or status == "failed"
        self._cancel_requested = self._cancel_requested or heartbeat.cancel_requested
        if raise_on_cancel:
            await self._raise_if_cancel_requested(status_message=status_message, log=log)
        return heartbeat

    async def check_cancelled(self) -> None:
        if not self._cancel_requested:
            if not self._cancel_check_due():
                return
            try:
                heartbeat = await self._post_heartbeat()
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                if not self._tolerate_heartbeat_failure(exc, "cancellation check"):
                    raise
                return
            finally:
                self._last_cancel_check_at = time.monotonic()
            self._cancel_requested = heartbeat.cancel_requested
        await self._raise_if_cancel_requested()

    def _cancel_check_due(self) -> bool:
        now = time.monotonic()
        return all(
            checked_at is None or now - checked_at >= self._cancel_check_interval
            for checked_at in (self._last_heartbeat_at, self._last_cancel_check_at)
        )

    def _tolerate_heartbeat_failure(self, error: Exception, purpose: str) -> bool:
        if isinstance(error, httpx.HTTPStatusError):
            status_code = error.response.status_code
            if status_code < 500 and not _is_retryable_status(status_code):
                return False
        silent_seconds = self.seconds_since_last_heartbeat
        if silent_seconds >= self._heartbeat_failure_grace:
            return False
        logger.warning(
            "Could not reach LAREX for run %s (%s, %s); continuing, "
            "last successful heartbeat %.0f seconds ago",
            self._run_id,
            purpose,
            type(error).__name__,
            silent_seconds,
        )
        return True

    async def cancelled(
        self,
        *,
        status_message: str | None = None,
        log: str | None = None,
    ) -> HeartbeatResponse:
        if self._cancelled_reported:
            return HeartbeatResponse.model_validate({"cancelRequested": True})

        heartbeat = await self._post_heartbeat(
            status="cancelled",
            status_message=status_message,
            log=log,
            operation="cancelled",
        )
        self._cancel_requested = True
        self._cancelled_reported = True
        return heartbeat

    async def _post_heartbeat(
        self,
        *,
        progress_percent: int | None = None,
        status_message: str | None = None,
        log: str | None = None,
        status: RunStatus = "running",
        error_message: str | None = None,
        operation: str = "heartbeat",
        run_report: RunReport | None = None,
    ) -> HeartbeatResponse:
        if run_report is not None:
            if not self._supports_run_reports:
                raise RunReportsUnsupported(
                    "This LAREX server did not advertise runReports support"
                )
            run_report = RunReport.model_validate(run_report.model_dump(by_alias=True))
            if run_report.page_outcomes:
                raise ValueError("Heartbeat run reports may only contain run-level issues")
        payload: dict[str, Any] = {
            "status": status,
            "progressPercent": progress_percent,
            "statusMessage": status_message,
            "log": log,
            "errorMessage": error_message,
            "runReport": run_report.model_dump(by_alias=True) if run_report is not None else None,
        }
        body = {key: value for key, value in payload.items() if value is not None}
        request_timeout = self._retry.heartbeat_request_timeout
        heartbeat_timeout = httpx.Timeout(request_timeout, connect=min(5.0, request_timeout))
        for attempt in range(1, self._retry.heartbeat_attempts + 1):
            started = time.perf_counter()
            response: httpx.Response | None = None
            try:
                response = await self._client.post(
                    self.heartbeat_url,
                    headers=self._auth_headers(),
                    json=body,
                    timeout=heartbeat_timeout,
                )
            except httpx.TransportError as exc:
                if attempt >= self._retry.heartbeat_attempts:
                    self._log_transport_failure(
                        operation, started, response, exc, result_status=status, attempt=attempt
                    )
                    raise
                retry_delay = self._retry_delay(attempt, None)
                self._log_transport(
                    operation,
                    "retry",
                    started=started,
                    result_status=status,
                    attempt=attempt,
                    error_type=type(exc).__name__,
                    retry_delay_seconds=retry_delay,
                )
                await asyncio.sleep(retry_delay)
                continue
            except Exception as exc:
                self._log_transport_failure(
                    operation, started, response, exc, result_status=status, attempt=attempt
                )
                raise

            received_response = response
            if (
                _is_retryable_status(received_response.status_code)
                and attempt < self._retry.heartbeat_attempts
            ):
                retry_delay = self._retry_delay(attempt, received_response)
                self._log_transport(
                    operation,
                    "retry",
                    started=started,
                    http_status=received_response.status_code,
                    result_status=status,
                    attempt=attempt,
                    retry_delay_seconds=retry_delay,
                )
                await asyncio.sleep(retry_delay)
                continue

            try:
                received_response.raise_for_status()
                heartbeat = HeartbeatResponse.model_validate(received_response.json())
            except Exception as exc:
                self._log_transport_failure(
                    operation,
                    started,
                    received_response,
                    exc,
                    result_status=status,
                    attempt=attempt,
                )
                raise
            self._last_heartbeat_at = time.monotonic()
            self._log_transport(
                operation,
                "completed",
                started=started,
                http_status=received_response.status_code,
                result_status=status,
                attempt=attempt,
            )
            return heartbeat
        raise RuntimeError("Heartbeat retry loop exited unexpectedly")

    async def download_bytes(self, file: ActionFile) -> bytes:
        retry_deadline = self._heartbeat_deadline()
        last_warned_at: float | None = None
        attempt = 0
        while True:
            attempt += 1
            started = time.perf_counter()
            response: httpx.Response | None = None
            try:
                url = self._download_url(file)
                response = await self._client.get(url, headers=self._auth_headers())
                response.raise_for_status()
                content = response.content
                break
            except Exception as exc:
                last_warned_at = await self._retry_read_or_raise(
                    "download_bytes",
                    attempt,
                    started,
                    response,
                    exc,
                    retry_deadline,
                    last_warned_at,
                    page_id=self._file_page_ids.get(file.id),
                    file_id=file.id,
                    file_type=_download_file_type(file),
                )
        assert response is not None
        self._log_transport(
            "download_bytes",
            "completed",
            started=started,
            http_status=response.status_code,
            page_id=self._file_page_ids.get(file.id),
            file_id=file.id,
            file_type=_download_file_type(file),
            byte_count=len(content),
        )
        return content

    async def download_to_path(self, file: ActionFile, path: str | Path) -> Path:
        target = Path(path)
        retry_deadline = self._heartbeat_deadline()
        last_warned_at: float | None = None
        attempt = 0
        while True:
            attempt += 1
            started = time.perf_counter()
            response: httpx.Response | None = None
            byte_count = 0
            try:
                url = self._download_url(file)
                target.parent.mkdir(parents=True, exist_ok=True)
                async with self._client.stream(
                    "GET",
                    url,
                    headers=self._auth_headers(),
                ) as received_response:
                    response = received_response
                    received_response.raise_for_status()
                    with target.open("wb") as output:
                        async for chunk in received_response.aiter_bytes():
                            output.write(chunk)
                            byte_count += len(chunk)
                break
            except Exception as exc:
                last_warned_at = await self._retry_read_or_raise(
                    "download_to_path",
                    attempt,
                    started,
                    response,
                    exc,
                    retry_deadline,
                    last_warned_at,
                    page_id=self._file_page_ids.get(file.id),
                    file_id=file.id,
                    file_type=_download_file_type(file),
                )
        assert response is not None
        self._log_transport(
            "download_to_path",
            "completed",
            started=started,
            http_status=response.status_code,
            page_id=self._file_page_ids.get(file.id),
            file_id=file.id,
            file_type=_download_file_type(file),
            byte_count=byte_count,
        )
        return target

    async def complete(
        self,
        results: ResultBuilder | None = None,
        message: str | None = None,
        *,
        run_report: RunReport | None = None,
    ) -> Mapping[str, Any]:
        await self._ensure_results_allowed()
        if self._incremental_submission_started and results is not None and results.files:
            raise ValueError("Incremental runs must be completed without bulk result files")
        return await self._post_results(
            results or ResultBuilder(),
            operation="complete",
            status="completed",
            message=message,
            page_id=None,
            run_report=run_report,
        )

    async def complete_evaluation(
        self,
        report: EvaluationReport,
        message: str | None = None,
        *,
        run_report: RunReport | None = None,
    ) -> Mapping[str, Any]:
        """Complete a dataset evaluation with exactly one structured report."""
        await self._ensure_results_allowed()
        if not self._supports_evaluation_reports:
            raise EvaluationReportsUnsupported(
                "This LAREX server did not advertise evaluationReports support"
            )
        return await self._post_results(
            ResultBuilder(),
            operation="complete_evaluation",
            status="completed",
            message=message,
            page_id=None,
            evaluation_report=report,
            run_report=run_report,
        )

    async def submit_page_results(
        self,
        page_id: str,
        results: ResultBuilder | None = None,
        message: str | None = None,
        *,
        page_status: PageOutcomeStatus | None = None,
        reason: str | None = None,
        warnings: list[str] | None = None,
    ) -> Mapping[str, Any]:
        """Settle one page; ``message`` updates run progress, ``reason`` explains its outcome.

        Status defaults to success. Failed/skipped pages require a reason and no files.
        Warnings flag nonfatal concerns, including for successful pages.
        """
        await self._ensure_results_allowed()
        if not self._supports_incremental_page_results:
            raise IncrementalResultsUnsupported(
                "This LAREX server did not advertise incrementalPageResults support"
            )
        if not page_id.strip():
            raise ValueError("page_id must not be blank")
        has_page_diagnostics = any(value is not None for value in (page_status, reason, warnings))
        outcome = None
        if has_page_diagnostics:
            outcome = PageOutcome(
                pageId=page_id,
                status=page_status if page_status is not None else "SUCCEEDED",
                message=reason,
                warnings=warnings if warnings is not None else [],
            )
        results = results or ResultBuilder()
        mismatched_page_ids = {file.page_id for file in results.files if file.page_id != page_id}
        if mismatched_page_ids:
            raise ValueError("Every incremental result file must match page_id")
        try:
            response = await self._post_results(
                results,
                operation="submit_page_results",
                status="running",
                message=message,
                page_id=page_id,
                page_outcome=outcome,
            )
        except PageResultRejected:
            self._incremental_submission_started = True
            raise
        self._incremental_submission_started = True
        return response

    async def upload_results(
        self,
        results: ResultBuilder,
        *,
        status: ResultStatus = "completed",
        message: str | None = None,
        run_report: RunReport | None = None,
    ) -> Mapping[str, Any]:
        await self._ensure_results_allowed()
        if status == "running":
            raise ValueError("Use submit_page_results for running incremental results")
        if self._incremental_submission_started and results.files:
            raise ValueError("Incremental runs cannot upload bulk result files")
        return await self._post_results(
            results,
            operation="upload_results",
            status=status,
            message=message,
            page_id=None,
            run_report=run_report,
        )

    async def fail(
        self,
        message: str,
        *,
        log: str | None = None,
        progress_percent: int | None = None,
        run_report: RunReport | None = None,
    ) -> HeartbeatResponse:
        if self._cancel_requested:
            return await self.cancelled(status_message=message, log=log)
        return await self.heartbeat(
            progress_percent=progress_percent,
            status_message=message,
            log=log,
            status="failed",
            error_message=message,
            run_report=run_report,
        )

    async def _ensure_results_allowed(self) -> None:
        await self._raise_if_cancel_requested()

    async def _raise_if_cancel_requested(
        self,
        *,
        status_message: str | None = None,
        log: str | None = None,
    ) -> None:
        if not self._cancel_requested:
            return
        await self.cancelled(status_message=status_message, log=log)
        raise ActionCancelled("LAREX requested cancellation")

    async def _post_results(
        self,
        results: ResultBuilder,
        *,
        operation: str,
        status: ResultStatus,
        message: str | None,
        page_id: str | None,
        evaluation_report: EvaluationReport | None = None,
        page_outcome: PageOutcome | None = None,
        run_report: RunReport | None = None,
    ) -> Mapping[str, Any]:
        if (page_outcome is not None or run_report is not None) and not self._supports_run_reports:
            raise RunReportsUnsupported("This LAREX server did not advertise runReports support")
        if (
            self._incremental_submission_started
            and run_report is not None
            and run_report.page_outcomes
        ):
            raise ValueError("Incremental completion uses previously submitted page outcomes")
        if (
            self._kind in {"TRAINING", "EVALUATION", "INTEGRATION"}
            and run_report is not None
            and run_report.page_outcomes
        ):
            raise ValueError("Only PROCESSING actions accept page outcomes in run reports")
        result_files = results.files
        if self._kind == "INTEGRATION" and (
            result_files
            or evaluation_report is not None
            or status == "running"
            or page_id is not None
        ):
            raise ValueError(
                "INTEGRATION actions accept only final status and message; "
                "use heartbeats for progress"
            )
        if evaluation_report is not None and result_files:
            raise ValueError("evaluation reports cannot be submitted with result files")
        if self._kind == "EVALUATION":
            file_mode = self._evaluation_output_mode == "FILES"
            if status == "running" or page_id is not None or page_outcome is not None:
                raise ValueError(
                    "Evaluation results apply to the whole run; use heartbeats for progress"
                )
            if file_mode:
                if evaluation_report is not None:
                    raise ValueError("File evaluations must not return evaluationReport")
                if any(
                    file.type != "file" or file.page_id is not None or file.variant is not None
                    for file in result_files
                ):
                    raise ValueError("Evaluation files must be run-level file outputs")
                if status == "completed" and not result_files:
                    raise ValueError("Completed file evaluations require at least one file")
            elif result_files or (status == "completed" and evaluation_report is None):
                raise ValueError(
                    "Report evaluations require complete_evaluation(report) without files"
                )
        if any(file.type == "file" for file in result_files) and not (
            self._supports_custom_file_results
        ):
            raise CustomFileResultsUnsupported(
                "This LAREX server did not advertise customFileResults support"
            )
        file_types = _result_file_types(result_files)
        retry_deadline = self._result_retry_deadline()
        last_warned_at: float | None = None
        attempt = 0
        while True:
            attempt += 1
            started = time.perf_counter()
            response: httpx.Response | None = None
            try:
                with ExitStack() as exit_stack:
                    response = await self._client.post(
                        self.result_url,
                        headers=self._auth_headers(),
                        files=results.httpx_files(
                            status=status,
                            message=message,
                            page_id=page_id,
                            evaluation_report=evaluation_report,
                            page_outcome=page_outcome,
                            run_report=run_report,
                            exit_stack=exit_stack,
                        ),
                    )
            except httpx.TransportError as exc:
                retry_delay = self._next_result_retry_delay(attempt, response, retry_deadline)
                if retry_delay is None:
                    self._log_transport_failure(
                        operation,
                        started,
                        response,
                        exc,
                        page_id=page_id,
                        result_status=status,
                        result_file_count=len(result_files),
                        result_file_types=file_types,
                        attempt=attempt,
                    )
                    raise
                last_warned_at = self._warn_retry(
                    f"deliver {operation}",
                    page_id,
                    type(exc).__name__,
                    retry_deadline,
                    last_warned_at,
                )
                self._log_transport(
                    operation,
                    "retry",
                    started=started,
                    page_id=page_id,
                    result_status=status,
                    result_file_count=len(result_files),
                    result_file_types=file_types,
                    attempt=attempt,
                    error_type=type(exc).__name__,
                    retry_delay_seconds=retry_delay,
                )
                await asyncio.sleep(retry_delay)
                continue
            except Exception as exc:
                self._log_transport_failure(
                    operation,
                    started,
                    response,
                    exc,
                    page_id=page_id,
                    result_status=status,
                    result_file_count=len(result_files),
                    result_file_types=file_types,
                    attempt=attempt,
                )
                raise

            assert response is not None
            received_response = response
            retry_delay = (
                self._next_result_retry_delay(attempt, received_response, retry_deadline)
                if _is_retryable_status(received_response.status_code)
                else None
            )
            if retry_delay is not None:
                last_warned_at = self._warn_retry(
                    f"deliver {operation}",
                    page_id,
                    f"HTTP {received_response.status_code}",
                    retry_deadline,
                    last_warned_at,
                )
                self._log_transport(
                    operation,
                    "retry",
                    started=started,
                    http_status=received_response.status_code,
                    page_id=page_id,
                    result_status=status,
                    result_file_count=len(result_files),
                    result_file_types=file_types,
                    attempt=attempt,
                    retry_delay_seconds=retry_delay,
                )
                await asyncio.sleep(retry_delay)
                continue

            try:
                _raise_for_result_status(received_response)
                data = received_response.json()
                _raise_if_run_failed(received_response, data)
            except Exception as exc:
                self._log_transport_failure(
                    operation,
                    started,
                    received_response,
                    exc,
                    page_id=page_id,
                    result_status=status,
                    result_file_count=len(result_files),
                    result_file_types=file_types,
                    attempt=attempt,
                )
                raise
            self._finished = self._finished or status != "running"
            self._log_transport(
                operation,
                "completed",
                started=started,
                http_status=received_response.status_code,
                page_id=page_id,
                result_status=status,
                result_file_count=len(result_files),
                result_file_types=file_types,
                attempt=attempt,
            )
            return data if isinstance(data, Mapping) else {"response": data}

    def _log_transport_failure(
        self,
        operation: str,
        started: float,
        response: httpx.Response | None,
        error: Exception,
        **metadata: object,
    ) -> None:
        self._log_transport(
            operation,
            "failed",
            started=started,
            http_status=response.status_code if response is not None else None,
            error_type=type(error).__name__,
            **metadata,
        )

    def _log_transport(
        self,
        operation: str,
        event: str,
        *,
        started: float,
        http_status: int | None = None,
        **metadata: object,
    ) -> None:
        if not transport_logger.isEnabledFor(logging.DEBUG):
            return
        fields: list[tuple[str, object]] = [
            ("operation", operation),
            ("event", event),
            ("run_id", self._run_id),
        ]
        fields.extend(
            (key, value) for key, value in metadata.items() if key in _TRANSPORT_LOG_METADATA_FIELDS
        )
        fields.extend(
            [
                ("http_status", http_status),
                ("duration_ms", round((time.perf_counter() - started) * 1_000, 1)),
            ]
        )
        rendered = " ".join(
            f"{key}={_safe_log_value(value)}" for key, value in fields if value is not None
        )
        transport_logger.debug("LAREX SDK transport %s", rendered)

    def _warn_retry(
        self,
        task: str,
        page_id: str | None,
        reason: str,
        deadline: float,
        last_warned_at: float | None,
    ) -> float | None:
        now = time.monotonic()
        if last_warned_at is not None and now - last_warned_at < _RETRY_WARNING_INTERVAL:
            return last_warned_at
        remaining = deadline - now
        logger.warning(
            "Could not %s for LAREX run %s%s (%s); %s",
            task,
            self._run_id,
            f" page {page_id}" if page_id else "",
            reason,
            "retrying until LAREX answers"
            if math.isinf(remaining)
            else f"retrying for up to {max(0.0, remaining):.0f} more seconds",
        )
        return now

    async def _retry_read_or_raise(
        self,
        operation: str,
        attempt: int,
        started: float,
        response: httpx.Response | None,
        error: Exception,
        deadline: float,
        last_warned_at: float | None,
        *,
        page_id: str | None = None,
        **metadata: object,
    ) -> float | None:
        retryable = isinstance(error, httpx.TransportError) or (
            isinstance(error, httpx.HTTPStatusError)
            and _is_retryable_status(error.response.status_code)
        )
        retry_delay = (
            self._next_read_retry_delay(attempt, response, deadline) if retryable else None
        )
        if retry_delay is None:
            self._log_transport_failure(
                operation, started, response, error, attempt=attempt, page_id=page_id, **metadata
            )
            raise error
        if self._retry.read_attempts is None and time.monotonic() < deadline:
            last_warned_at = self._warn_retry(
                f"complete {operation}",
                page_id,
                f"HTTP {error.response.status_code}"
                if isinstance(error, httpx.HTTPStatusError)
                else type(error).__name__,
                deadline,
                last_warned_at,
            )
        self._log_transport(
            operation,
            "retry",
            started=started,
            http_status=response.status_code if response is not None else None,
            attempt=attempt,
            error_type=type(error).__name__,
            retry_delay_seconds=retry_delay,
            page_id=page_id,
            **metadata,
        )
        await asyncio.sleep(retry_delay)
        return last_warned_at

    def _heartbeat_deadline(self) -> float:
        last_contact = self._last_heartbeat_at or self._created_at
        return last_contact + self._heartbeat_failure_grace

    def _next_read_retry_delay(
        self, attempt: int, response: httpx.Response | None, deadline: float
    ) -> float | None:
        retry_delay = self._retry_delay(attempt, response)
        if self._retry.read_attempts is not None:
            return retry_delay if attempt < self._retry.read_attempts else None
        if attempt < _MIN_READ_ATTEMPTS:
            return retry_delay
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        return min(retry_delay, remaining)

    def _result_retry_deadline(self) -> float:
        if self._retry.result_window is not None:
            return time.monotonic() + self._retry.result_window
        return self._heartbeat_deadline()

    def _next_result_retry_delay(
        self, attempt: int, response: httpx.Response | None, deadline: float
    ) -> float | None:
        if (
            self._retry.result_max_attempts is not None
            and attempt >= self._retry.result_max_attempts
        ):
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        return min(self._retry_delay(attempt, response), remaining)

    def _retry_delay(self, attempt: int, response: httpx.Response | None) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after is not None:
                try:
                    return max(0.0, min(float(retry_after), self._retry.max_backoff))
                except ValueError:
                    pass
        exponential = min(
            self._retry.max_backoff,
            self._retry.backoff * (2 ** min(attempt - 1, _MAX_BACKOFF_EXPONENT)),
        )
        return random.uniform(0, exponential)

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret}"}

    def _download_url(self, file: ActionFile) -> str:
        url = self._resolve_url(file.download_url)
        self._validate_download_url(url)
        return url

    def _validate_download_url(self, url: str) -> None:
        if not self._enforce_url_security:
            return
        parsed = _parse_url(url, "downloadUrl")
        _require_https_or_local(parsed, self._allow_insecure_local_urls, "downloadUrl")
        origin = _origin(parsed)
        if origin != self._trusted_origin:
            raise ActionUrlSecurityError(
                f"downloadUrl origin {origin} does not match trusted LAREX origin "
                f"{self._trusted_origin}"
            )


class ActionContext:
    def __init__(
        self,
        *,
        payload: ActionDispatchPayload,
        client: ActionClient,
        temp_dir: Path | None = None,
    ) -> None:
        self.payload = payload
        self.client = client
        self._temp_dir = temp_dir

    @property
    def temp_dir(self) -> Path:
        if self._temp_dir is None:
            raise RuntimeError("temp_dir is only available in runs started by a Processor")
        return self._temp_dir

    @property
    def run_id(self) -> str:
        return self.payload.run_id

    @property
    def processor_id(self) -> str:
        return self.payload.processor_id

    @property
    def parameters(self) -> dict[str, Any]:
        return self.payload.parameters

    @property
    def capabilities(self) -> ActionCapabilities:
        return self.payload.capabilities

    @property
    def seconds_since_last_heartbeat(self) -> float:
        return self.client.seconds_since_last_heartbeat

    def parameters_as(self, model: type[ParameterModelT]) -> ParameterModelT:
        return model.model_validate(self.payload.parameters)

    async def pull_input(self) -> ActionInput:
        return await self.client.pull_input()

    async def heartbeat(
        self,
        progress_percent: int | None = None,
        status_message: str | None = None,
        *,
        log: str | None = None,
        raise_on_cancel: bool = False,
        run_report: RunReport | None = None,
    ) -> HeartbeatResponse:
        return await self.client.heartbeat(
            progress_percent=progress_percent,
            status_message=status_message,
            log=log,
            raise_on_cancel=raise_on_cancel,
            run_report=run_report,
        )

    async def log(
        self,
        message: str,
        *,
        progress_percent: int | None = None,
        status_message: str | None = None,
        raise_on_cancel: bool = False,
    ) -> HeartbeatResponse:
        return await self.heartbeat(
            progress_percent=progress_percent,
            status_message=status_message,
            log=message,
            raise_on_cancel=raise_on_cancel,
        )

    async def raise_if_cancelled(self) -> None:
        await self.check_cancelled()

    async def check_cancelled(self) -> None:
        await self.client.check_cancelled()

    async def cancelled(
        self,
        message: str | None = None,
        *,
        log: str | None = None,
    ) -> HeartbeatResponse:
        return await self.client.cancelled(status_message=message, log=log)

    async def download_bytes(self, file: ActionFile) -> bytes:
        return await self.client.download_bytes(file)

    async def download_to_path(self, file: ActionFile, path: str | Path) -> Path:
        return await self.client.download_to_path(file, path)

    async def run_subprocess(
        self,
        command: Sequence[str | os.PathLike[str]],
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        terminate_grace_seconds: float = 5.0,
        capture_output: bool = False,
        input: bytes | None = None,
        cancel_poll_seconds: float = 5.0,
    ) -> ActionSubprocessResult:
        if not command:
            raise ValueError("command must not be empty")
        if terminate_grace_seconds < 0:
            raise ValueError("terminate_grace_seconds must not be negative")
        if cancel_poll_seconds <= 0:
            raise ValueError("cancel_poll_seconds must be positive")

        normalized_command = tuple(os.fspath(part) for part in command)
        await self.check_cancelled()
        process = await asyncio.create_subprocess_exec(
            *normalized_command,
            cwd=os.fspath(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            stdin=asyncio.subprocess.PIPE if input is not None else None,
            stdout=asyncio.subprocess.PIPE if capture_output else None,
            stderr=asyncio.subprocess.PIPE if capture_output else None,
        )
        communicate_task = asyncio.create_task(process.communicate(input))
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout

        try:
            while True:
                wait_timeout = _subprocess_wait_timeout(
                    loop=loop,
                    deadline=deadline,
                    cancel_poll_seconds=cancel_poll_seconds,
                    timeout=timeout,
                    command_name=normalized_command[0],
                )
                try:
                    stdout, stderr = await _wait_for_subprocess_output(
                        communicate_task,
                        timeout=wait_timeout,
                    )
                except TimeoutError:
                    await self.check_cancelled()
                    continue
                return ActionSubprocessResult(
                    args=normalized_command,
                    returncode=process.returncode or 0,
                    stdout=stdout,
                    stderr=stderr,
                )
        except BaseException:
            await _terminate_subprocess(process, terminate_grace_seconds)
            raise
        finally:
            if not communicate_task.done():
                communicate_task.cancel()
                with suppress(asyncio.CancelledError):
                    await communicate_task

    def result_builder(self) -> ResultBuilder:
        return ResultBuilder()

    async def complete(
        self,
        results: ResultBuilder | None = None,
        message: str | None = None,
        *,
        run_report: RunReport | None = None,
    ) -> Mapping[str, Any]:
        return await self.client.complete(results, message, run_report=run_report)

    async def complete_evaluation(
        self,
        report: EvaluationReport,
        message: str | None = None,
        *,
        run_report: RunReport | None = None,
    ) -> Mapping[str, Any]:
        return await self.client.complete_evaluation(report, message, run_report=run_report)

    async def submit_page_results(
        self,
        page_id: str,
        results: ResultBuilder | None = None,
        message: str | None = None,
        *,
        page_status: PageOutcomeStatus | None = None,
        reason: str | None = None,
        warnings: list[str] | None = None,
    ) -> Mapping[str, Any]:
        """Submit page results and diagnostics; see :meth:`ActionClient.submit_page_results`."""
        return await self.client.submit_page_results(
            page_id,
            results,
            message,
            page_status=page_status,
            reason=reason,
            warnings=warnings,
        )

    async def upload_results(
        self,
        results: ResultBuilder,
        *,
        status: ResultStatus = "completed",
        message: str | None = None,
        run_report: RunReport | None = None,
    ) -> Mapping[str, Any]:
        return await self.client.upload_results(
            results, status=status, message=message, run_report=run_report
        )

    async def fail(
        self, message: str, *, log: str | None = None, run_report: RunReport | None = None
    ) -> HeartbeatResponse:
        return await self.client.fail(message, log=log, run_report=run_report)


def _validate_callback_urls(
    *,
    pull_url: str,
    heartbeat_url: str,
    result_url: str,
    enforce: bool,
    allowed_callback_origins: Collection[str] | None,
    allow_insecure_local_urls: bool,
) -> str:
    if not enforce:
        return ""

    parsed_urls = [
        _parse_url(pull_url, "pullUrl"),
        _parse_url(heartbeat_url, "heartbeatUrl"),
        _parse_url(result_url, "resultUrl"),
    ]
    origins = {_origin(parsed) for parsed in parsed_urls}
    if len(origins) != 1:
        raise ActionUrlSecurityError("LAREX callback URLs must all use the same origin")
    for parsed, field_name in zip(
        parsed_urls,
        ("pullUrl", "heartbeatUrl", "resultUrl"),
        strict=True,
    ):
        _require_https_or_local(parsed, allow_insecure_local_urls, field_name)

    trusted_origin = origins.pop()
    if allowed_callback_origins is not None:
        normalized_allowed = {_normalize_origin(origin) for origin in allowed_callback_origins}
        if trusted_origin not in normalized_allowed:
            raise ActionUrlSecurityError(
                f"LAREX callback origin {trusted_origin} is not in allowed_callback_origins"
            )
    return trusted_origin


def _parse_url(url: str, field_name: str) -> SplitResult:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        raise ActionUrlSecurityError(f"{field_name} must use http or https")
    if not parsed.hostname:
        raise ActionUrlSecurityError(f"{field_name} must include a host")
    if parsed.username or parsed.password:
        raise ActionUrlSecurityError(f"{field_name} must not include credentials")
    return parsed


def require_https_or_local(url: str) -> None:
    _require_https_or_local(_parse_url(url, "The LAREX address"), True, "The LAREX address")


def _require_https_or_local(
    parsed: SplitResult,
    allow_insecure_local_urls: bool,
    field_name: str,
) -> None:
    if parsed.scheme == "https":
        return
    if allow_insecure_local_urls and _is_local_or_private_host(parsed.hostname or ""):
        return
    raise ActionUrlSecurityError(f"{field_name} must use https")


def _normalize_origin(origin: str) -> str:
    parsed = _parse_url(origin, "allowed_callback_origins")
    return _origin(parsed)


def _heartbeat_failure_grace(policy: RetryPolicy, larex_heartbeat_timeout: float | None) -> float:
    if policy.heartbeat_failure_grace is not None:
        return policy.heartbeat_failure_grace
    if larex_heartbeat_timeout is not None and larex_heartbeat_timeout > 0:
        return float(larex_heartbeat_timeout)
    return _DEFAULT_HEARTBEAT_FAILURE_GRACE


def _apply_deprecated_retry_arguments(
    policy: RetryPolicy,
    *,
    result_max_attempts: int | None,
    result_retry_backoff: float | None,
    result_retry_max_backoff: float | None,
) -> RetryPolicy:
    overrides: dict[str, Any] = {}
    if result_max_attempts is not None:
        overrides["result_max_attempts"] = result_max_attempts
    if result_retry_backoff is not None:
        overrides["backoff"] = result_retry_backoff
    if result_retry_max_backoff is not None:
        overrides["max_backoff"] = result_retry_max_backoff
    if not overrides:
        return policy
    warnings.warn(
        "result_max_attempts, result_retry_backoff and result_retry_max_backoff are "
        "deprecated; pass retry=RetryPolicy(...) instead",
        FutureWarning,
        stacklevel=_caller_stacklevel(),
    )
    return replace(policy, **overrides)


def _caller_stacklevel() -> int:
    package_dir = str(Path(__file__).resolve().parent)
    current = inspect.currentframe()
    frame = current.f_back if current is not None else None
    level = 1
    while frame is not None and str(Path(frame.f_code.co_filename).resolve()).startswith(
        package_dir
    ):
        frame = frame.f_back
        level += 1
    return level


def _raise_if_run_failed(response: httpx.Response, data: object) -> None:
    if not isinstance(data, Mapping) or str(data.get("status", "")).upper() != "FAILED":
        return
    reason = data.get("errorMessage") or data.get("statusMessage")
    message = "LAREX did not accept the results because the run has already failed"
    if isinstance(reason, str) and reason:
        message += f": {reason[:_RESULT_ERROR_BODY_LIMIT]}"
    raise ResultSubmissionError(message, request=response.request, response=response)


def _is_retryable_status(status_code: int) -> bool:
    return status_code in {408, 429, 502, 503, 504}


_RESULT_ERROR_BODY_LIMIT = 2_048
_RETRY_WARNING_INTERVAL = 60.0
_MIN_READ_ATTEMPTS = 3
_MAX_BACKOFF_EXPONENT = 64
_DEFAULT_HEARTBEAT_FAILURE_GRACE = 1800.0
_BEARER_TOKEN_PATTERN = re.compile(r"(?i)(bearer\s+)[a-z0-9._~+/=-]+")
_TRANSPORT_LOG_METADATA_FIELDS = frozenset(
    {
        "attempt",
        "byte_count",
        "error_type",
        "file_id",
        "file_type",
        "page_id",
        "result_file_count",
        "result_file_types",
        "result_status",
        "retry_delay_seconds",
    }
)


def _result_file_types(files: Sequence[ResultFile]) -> str:
    counts = Counter(file.type for file in files)
    return ",".join(f"{file_type}:{counts[file_type]}" for file_type in sorted(counts)) or "none"


def _download_file_type(file: ActionFile) -> str:
    mime_type = (file.mime_type or "").lower()
    if "xml" in mime_type or file.file_name.lower().endswith(".xml"):
        return "xml"
    if mime_type.startswith("image/"):
        return "image"
    return "file"


def _safe_log_value(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return json.dumps(str(value), ensure_ascii=True)


def _raise_for_result_status(response: httpx.Response) -> None:
    if response.is_success:
        return
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = _safe_result_error_detail(response)
        message = (
            "LAREX rejected the Action result callback with HTTP "
            f"{response.status_code} {response.reason_phrase}"
        )
        if detail:
            message += f": {detail}"
        error_type = ResultSubmissionError
        if response.status_code == 422:
            try:
                body = response.json()
                if isinstance(body, dict) and body.get("code") == "ACTION_PAGE_RESULT_REJECTED":
                    error_type = PageResultRejected
            except ValueError:
                pass
        raise error_type(
            message,
            request=response.request,
            response=response,
        ) from exc


def _safe_result_error_detail(response: httpx.Response) -> str:
    if not response.content:
        return ""
    content_type = response.headers.get("content-type", "").lower()
    if content_type and "json" not in content_type and not content_type.startswith("text/"):
        media_type = content_type.split(";", 1)[0]
        return f"{len(response.content)}-byte {media_type} response"
    text = response.text
    if "json" in content_type:
        try:
            payload = response.json()
            if isinstance(payload, Mapping):
                for field in ("detail", "message", "error"):
                    value = payload.get(field)
                    if value is not None:
                        text = (
                            value
                            if isinstance(value, str)
                            else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                        )
                        break
        except (ValueError, TypeError):
            pass
    text = " ".join(text.split())
    text = _BEARER_TOKEN_PATTERN.sub(r"\1[REDACTED]", text)
    if len(text) > _RESULT_ERROR_BODY_LIMIT:
        return text[:_RESULT_ERROR_BODY_LIMIT] + "…"
    return text


def _origin(parsed: SplitResult) -> str:
    return f"{parsed.scheme}://{(parsed.hostname or '').lower()}:{_effective_port(parsed)}"


def _effective_port(parsed: SplitResult) -> int:
    if parsed.port is not None:
        return parsed.port
    return 443 if parsed.scheme == "https" else 80


def _is_local_or_private_host(host: str) -> bool:
    normalized = host.lower()
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return (
            normalized == "localhost"
            or normalized.endswith(".localhost")
            or normalized.endswith(".local")
            or normalized.endswith(".internal")
            or ("." not in normalized and ":" not in normalized)
        )
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback or address.is_private or address.is_link_local


async def _terminate_subprocess(
    process: asyncio.subprocess.Process,
    terminate_grace_seconds: float,
) -> None:
    if process.returncode is not None:
        return

    try:
        process.terminate()
    except ProcessLookupError:
        return

    try:
        await asyncio.wait_for(process.wait(), timeout=terminate_grace_seconds)
        return
    except TimeoutError:
        pass
    except ProcessLookupError:
        return

    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            return
        try:
            await process.wait()
        except ProcessLookupError:
            return


def _subprocess_wait_timeout(
    *,
    loop: asyncio.AbstractEventLoop,
    deadline: float | None,
    cancel_poll_seconds: float,
    timeout: float | None,
    command_name: str,
) -> float:
    if deadline is None:
        return cancel_poll_seconds

    remaining = deadline - loop.time()
    if remaining <= 0:
        raise TimeoutError(f"Subprocess timed out after {timeout} seconds: {command_name}")
    return min(cancel_poll_seconds, remaining)


async def _wait_for_subprocess_output(
    communicate_task: asyncio.Task[tuple[bytes | None, bytes | None]],
    *,
    timeout: float,
) -> tuple[bytes | None, bytes | None]:
    return await asyncio.wait_for(asyncio.shield(communicate_task), timeout=timeout)
