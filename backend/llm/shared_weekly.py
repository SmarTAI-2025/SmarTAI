"""Admission and rotation for explicitly published platform models."""
import asyncio
from time import monotonic

from backend.llm.concurrency import AdmissionRouteBusy
from backend.llm.providers import ProviderRequestError
from backend.llm.request_timeouts import current_response_scope, provider_local_step
from backend.progress.recognition_activity import report_provider_state
from backend.services.shared_keys import POOL_ID, RouteChanged, check_dispatch_route, select_route
from backend.services.model_quota import ModelQuotaError
from backend.services.shared_weekly_budget import reserve
from backend.services.submission_work_budget import wait_for_admission


async def _reserve_when_available(provider, owner, inputs, maximum, route):
    waiting = False
    while True:
        try:
            return reserve(owner, provider.model, inputs, max_output_tokens=maximum, key_route=route)
        except ModelQuotaError as exc:
            if str(exc) != "shared_pool_budget_pending":
                raise
            # Other in-flight responses release unused reservations. A pending
            # hold must not be presented as an already-spent weekly allowance.
            if not waiting:
                await provider_local_step(report_provider_state(provider, "queued"), best_effort=True)
                waiting = True
            check_dispatch_route(route)
            await asyncio.sleep(0.1)


class _UpstreamRouteRejected(ProviderRequestError):
    pass


async def invoke_weekly(provider, owner, messages, *, max_output_tokens=None, scope=POOL_ID):
    if not getattr(provider.config, "shared_model_id", None):
        raise ModelQuotaError("shared_pool_billing_unavailable")
    minimums = {}
    waiting_for_key = False
    rejected_ids = set()
    deferred = {}
    last_rejection = None
    while True:
        try:
            route = select_route(config=provider.config, minimums=minimums, rejected_ids=rejected_ids,
                                 deferred=deferred, scope=scope)
        except ModelQuotaError as exc:
            if str(exc) == "provider_quota_exceeded" and last_rejection is not None:
                raise last_rejection from None
            if str(exc) != "shared_pool_budget_pending":
                raise
            if not waiting_for_key:
                await provider_local_step(report_provider_state(provider, "queued"), best_effort=True)
                waiting_for_key = True
            from backend.services.execution_control import current_execution
            control = current_execution()
            if control is not None:
                await control.check(provider)
            await wait_for_admission(asyncio.sleep(0.1))
            continue
        from backend.llm.registry import build_configured_provider
        from backend.llm.managed_shared import invoke_managed
        selected = build_configured_provider(route.config.model_copy(update={"api_key": route.secret}),
                                             stored=None, shared_pool=True)
        try:
            return await invoke_managed(selected, provider, owner, messages, max_output_tokens, route)
        except RouteChanged as exc:
            # Only local admission can request reselection, before paid generation.
            if exc.minimum > 1:
                minimums[route.version, route.model_id] = exc.minimum
        except AdmissionRouteBusy as exc:
            deferred[route.id] = monotonic() + exc.retry_after
        except _UpstreamRouteRejected as exc:
            last_rejection = exc.__cause__ or exc
            response_scope = current_response_scope()
            if response_scope and (response_scope.submission_may_exist or response_scope.had_uncertain_attempt):
                raise last_rejection from None
            rejected_ids.add(route.id)
