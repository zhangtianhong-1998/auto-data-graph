"""End-to-end orchestration entrypoint routed exclusively to the Harness construction runtime."""
from __future__ import annotations

from .errors import AutoDataGraphError


def make_model(config):
    """Resolve the sole supported construction runtime; no in-process legacy LLM client."""
    from .construction.runner import runtime_options
    return runtime_options(config)


def run_pipeline(config, adapters, *, rules=None, documents=(), model=None, discover_only=False):
    from .runtime.locking import run_lock
    from .runtime.trace import emit_trace
    from .runtime.trace_lifecycle import execution_trace
    with run_lock(config.output_dir), execution_trace(config):
        if rules is not None:
            rules = list(rules)
        emit_trace('pipeline_started', {'discover_only': discover_only,
            'rules': [r.model_dump(mode='json') for r in rules] if rules is not None else None})
        try:
            report = _run(config, adapters, rules=rules, documents=documents, model=model, discover_only=discover_only)
        except BaseException as exc:
            emit_trace('pipeline_error', {'error_type': type(exc).__name__,
                'code': exc.code if isinstance(exc, AutoDataGraphError) else 'pipeline_interrupted'})
            raise
        emit_trace('pipeline_completed', {'report': report.model_dump(mode='json')})
        return report


def _run(config, adapters, *, rules, documents, model, discover_only):
    """Construction is owned by Harness; legacy proposal scheduling and rule execution are removed."""
    from .construction.harness import HarnessOptions
    from .construction.runner import run_construction
    if rules or config.rules:
        raise AutoDataGraphError("legacy_rule_input_removed")
    if documents:
        raise AutoDataGraphError("legacy_document_input_removed")
    if model is not None and not isinstance(model, HarnessOptions):
        raise AutoDataGraphError("legacy_model_runtime_removed")
    return run_construction(config, adapters, options=model, discover_only=discover_only)
