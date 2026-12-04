"""OpenTelemetry tracing, metrics, structured JSON logging, and ADK Observability Plugin.

Supports:
  - Always-on in-memory span ring buffer (exposed to the Focus Dashboard Live Trace Drawer)
  - Optional Console exporter (`OTEL_EXPORTER=console`)
  - Optional OTLP/HTTP exporter (`OTEL_EXPORTER=otlp` + `OTEL_EXPORTER_OTLP_ENDPOINT`)
  - Optional Google Cloud Trace exporter (`OTEL_EXPORTER=gcp`)
"""

from __future__ import annotations

import collections
import datetime
import json
import logging
import threading
import time
from typing import Any

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types as genai_types
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)

from focus_agent.config import Settings, get_settings


class RingBufferSpanExporter(SpanExporter):
    """Stores recent OpenTelemetry spans in memory for live dashboard inspection."""

    def __init__(self, maxlen: int = 120) -> None:
        self._lock = threading.Lock()
        self._spans: collections.deque[dict[str, Any]] = collections.deque(maxlen=maxlen)

    def export(self, spans: Any) -> SpanExportResult:
        with self._lock:
            for span in spans:
                self._spans.append(self._serialize(span))
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None

    def recent_spans(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._spans)[-limit:]
        items.reverse()
        return items

    @staticmethod
    def _serialize(span: ReadableSpan) -> dict[str, Any]:
        ctx = span.get_span_context()
        parent = span.parent
        start_ns = span.start_time or 0
        end_ns = span.end_time or start_ns
        duration_ms = round((end_ns - start_ns) / 1_000_000.0, 2)
        attrs = {}
        if span.attributes:
            for k, v in span.attributes.items():
                attrs[str(k)] = v if isinstance(v, (str, int, float, bool)) else str(v)
        return {
            "name": span.name,
            "traceId": f"{ctx.trace_id:032x}" if ctx else "",
            "spanId": f"{ctx.span_id:016x}" if ctx else "",
            "parentSpanId": f"{parent.span_id:016x}" if parent else "",
            "durationMs": duration_ms,
            "status": span.status.status_code.name if span.status else "UNSET",
            "attributes": attrs,
            "timestamp": datetime.datetime.fromtimestamp(start_ns / 1e9, tz=datetime.UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            if start_ns
            else "",
        }


class JsonLogFormatter(logging.Formatter):
    """Structured JSON log formatter enriched with active OpenTelemetry trace/span IDs."""

    def format(self, record: logging.LogRecord) -> str:
        span = trace.get_current_span()
        ctx = span.get_span_context() if span else None
        payload: dict[str, Any] = {
            "timestamp": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "severity": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if ctx and ctx.is_valid:
            payload["trace_id"] = f"{ctx.trace_id:032x}"
            payload["span_id"] = f"{ctx.span_id:016x}"
        for extra_key in ("run_id", "agent_name", "tool_name", "signal_id", "duration_ms"):
            if hasattr(record, extra_key):
                payload[extra_key] = getattr(record, extra_key)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


_TELEMETRY_LOCK = threading.Lock()
_INITIALIZED = False
_SPAN_BUFFER = RingBufferSpanExporter(maxlen=150)


def setup_telemetry(settings: Settings | None = None) -> tuple[trace.Tracer, metrics.Meter]:
    """Configures OpenTelemetry tracing, metrics, and JSON logging idempotently."""
    global _INITIALIZED
    settings = settings or get_settings()

    with _TELEMETRY_LOCK:
        if not _INITIALIZED:
            resource = Resource.create(
                {
                    "service.name": settings.otel_service_name,
                    "service.version": "1.0.0",
                    "deployment.environment": "synthetic-demo",
                }
            )
            provider = TracerProvider(resource=resource)
            provider.add_span_processor(SimpleSpanProcessor(_SPAN_BUFFER))

            exporter_mode = settings.otel_exporter.lower().strip()
            if exporter_mode == "console":
                provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
            elif exporter_mode == "otlp" and settings.otel_exporter_otlp_endpoint:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )

                endpoint = settings.otel_exporter_otlp_endpoint.rstrip("/")
                if not endpoint.endswith("/v1/traces"):
                    endpoint = f"{endpoint}/v1/traces"
                provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
            elif exporter_mode == "gcp":
                try:
                    from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter

                    provider.add_span_processor(BatchSpanProcessor(CloudTraceSpanExporter()))
                except Exception as exc:  # pragma: no cover - optional GCP extra
                    logging.getLogger(__name__).warning(
                        "CloudTraceSpanExporter unavailable (%s); continuing with local traces.",
                        exc,
                    )

            trace.set_tracer_provider(provider)
            metrics.set_meter_provider(MeterProvider(resource=resource))

            # Configure structured JSON logging on focus_agent namespace
            pkg_logger = logging.getLogger("focus_agent")
            pkg_logger.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))
            if not pkg_logger.handlers:
                handler = logging.StreamHandler()
                handler.setFormatter(JsonLogFormatter())
                pkg_logger.addHandler(handler)
            _INITIALIZED = True

    return trace.get_tracer("focus_agent"), metrics.get_meter("focus_agent")


def get_tracer() -> trace.Tracer:
    tracer, _ = setup_telemetry()
    return tracer


def get_meter() -> metrics.Meter:
    _, meter = setup_telemetry()
    return meter


def get_recent_spans(limit: int = 40) -> list[dict[str, Any]]:
    """Returns serialized recent OTel spans for the dashboard Live Trace Drawer."""
    return _SPAN_BUFFER.recent_spans(limit=limit)


def current_trace_id() -> str:
    """Returns the hex trace_id of the active OpenTelemetry span, or ''."""
    span = trace.get_current_span()
    ctx = span.get_span_context() if span else None
    if ctx and ctx.is_valid:
        return f"{ctx.trace_id:032x}"
    return ""


class FocusObservabilityPlugin(BasePlugin):
    """ADK Plugin recording structured logs, OpenTelemetry metrics, and token usage."""

    def __init__(self, name: str = "focus_observability") -> None:
        super().__init__(name=name)
        self._logger = logging.getLogger("focus_agent.observability")
        meter = get_meter()
        self._agent_counter = meter.create_counter(
            "focus.agent.invocations",
            description="Number of ADK agent invocations",
        )
        self._tool_counter = meter.create_counter(
            "focus.tool.calls",
            description="Number of ADK tool invocations",
        )
        self._token_counter = meter.create_counter(
            "focus.llm.tokens",
            description="LLM prompt and candidate token counts",
        )
        self._tool_timers: dict[str, float] = {}

    async def before_agent_callback(
        self, *, agent: BaseAgent, callback_context: CallbackContext
    ) -> genai_types.Content | None:
        self._agent_counter.add(1, {"gen_ai.agent.name": agent.name})
        self._logger.info(
            "Agent started: %s",
            agent.name,
            extra={"agent_name": agent.name},
        )
        return None

    async def after_agent_callback(
        self, *, agent: BaseAgent, callback_context: CallbackContext
    ) -> genai_types.Content | None:
        self._logger.info(
            "Agent completed: %s",
            agent.name,
            extra={"agent_name": agent.name},
        )
        return None

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        self._logger.debug(
            "Model request for agent=%s",
            callback_context.agent_name,
            extra={"agent_name": callback_context.agent_name},
        )
        return None

    async def after_model_callback(
        self, *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> LlmResponse | None:
        usage = getattr(llm_response, "usage_metadata", None)
        if usage:
            prompt_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
            output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
            cached_tokens = int(getattr(usage, "cached_content_token_count", 0) or 0)
            attrs = {"gen_ai.agent.name": callback_context.agent_name}
            if prompt_tokens:
                self._token_counter.add(prompt_tokens, {**attrs, "token.type": "prompt"})
            if output_tokens:
                self._token_counter.add(output_tokens, {**attrs, "token.type": "output"})
            if cached_tokens:
                self._token_counter.add(cached_tokens, {**attrs, "token.type": "cached"})
        return None

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        key = f"{tool_context.agent_name}:{tool.name}"
        self._tool_timers[key] = time.perf_counter()
        self._tool_counter.add(
            1, {"tool.name": tool.name, "gen_ai.agent.name": tool_context.agent_name}
        )
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        key = f"{tool_context.agent_name}:{tool.name}"
        started = self._tool_timers.pop(key, None)
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2) if started else 0.0
        self._logger.info(
            "Tool completed: %s (%.2fms)",
            tool.name,
            elapsed_ms,
            extra={
                "agent_name": tool_context.agent_name,
                "tool_name": tool.name,
                "duration_ms": elapsed_ms,
            },
        )
        return None
