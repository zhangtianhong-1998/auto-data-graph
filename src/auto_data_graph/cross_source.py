"""Bounded reference checks across independently authorized source snapshots.

Only registered local aggregate/DISTINCT operators run on either source. No
federated SQL, row transfer to another database, files, or raw result persistence
is provided. Successful coverage is an instance observation, not semantic proof.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import sys

from .contracts import canonical, digest
from .errors import AutoDataGraphError
from .sources.base import aggregate_count, row_bytes
from .source_values import scalar_cell, typed_key, SOURCE_KEY_SEMANTICS_VERSION


_RECOVERABLE = frozenset({
    "result_truncated", "memory_budget_exhausted", "query_timeout",
    "query_cancelled", "query_execution_failed", "query_budget_exhausted",
    "run_time_budget_exhausted", "returned_rows_budget_exhausted",
    "returned_bytes_budget_exhausted", "runtime_capability_unverified",
    "read_only_transaction_failed", "snapshot_close_failed",
    "excel_error_cell_in_projection", "formula_cache_missing_in_projection", "cross_source_incomplete",
    "cross_source_snapshot_unverified", "cross_source_source_changed",
    "cross_source_value_unsupported", "invalid_aggregate_shape",
})
_COUNT_FIELDS = ("source_ref_tuples", "null_refs", "partial_null_refs", "unmatched", "ambiguous", "unique_matches")


def _registered_table(adapter, requested):
    matches = [table for table in adapter.describe()
               if (table.source_id, table.schema_name, table.name) ==
               (requested.source_id, requested.schema_name, requested.name)]
    if len(matches) != 1:
        raise AutoDataGraphError("unauthorized_object")
    return matches[0]


def _cell(value):
    # Never coerce codes, booleans or numbers across sources. A caller must
    # establish and implement any domain conversion outside this checker.
    try:
        return scalar_cell(value)
    except AutoDataGraphError:
        raise AutoDataGraphError("cross_source_value_unsupported") from None


def _key(values):
    try:
        return typed_key(values)
    except AutoDataGraphError:
        raise AutoDataGraphError("cross_source_value_unsupported") from None


def _coverage(table, columns, predicate):
    from .query.predicate import ScopeConjunction
    scope = ({"user_predicate": predicate.user_predicate,
              "partition_filter": predicate.partition_filter}
             if isinstance(predicate, ScopeConjunction) else predicate)
    return {
        "source_id": table.source_id, "schema": table.schema_name, "table": table.name,
        "columns": list(columns), "scope_fingerprint": digest(scope),
        "schema_version": digest(table.model_dump(mode="json", by_alias=True)), "projection_version": None,
        "expected_distinct_tuples": None, "observed_distinct_tuples": 0,
        "returned_rows": 0, "returned_bytes": 0,
        "complete": False, "consistent": False,
        "scanned_rows": None, "scan_measurement": "unknown",
    }


def check_cross_source_reference(
    source_adapter, source_table, source_columns,
    target_adapter, target_table, target_columns, *,
    discriminator_columns=None, predicate=None, target_predicate=None,
    source_normalizers=None, target_normalizers=None,
    max_working_bytes=32 * 1024 * 1024, max_distinct_rows=None,
    metadata_only=False,
):
    """Return only counts and coverage, with no returned rows or value samples.

    Counts have the same DISTINCT-tuple semantics as ``check_reference``.
    Target duplicates alone are harmless; conflicting discriminator tuples make
    a key ambiguous. Any NULL key component makes a source tuple a NULL
    reference, and a target tuple ineligible for matching.

    ``confirmed`` means complete unambiguous reference coverage in the two
    local snapshots, never semantic identity or a distributed point-in-time
    snapshot. Incomplete work returns None counts and ``status='unresolved'``;
    it must not publish/retract graph facts. Authorization errors still raise.
    """
    if metadata_only:
        raise AutoDataGraphError("metadata_only_query_forbidden")
    if (not isinstance(max_working_bytes, int) or isinstance(max_working_bytes, bool) or
            max_working_bytes <= 0 or (max_distinct_rows is not None and
            (not isinstance(max_distinct_rows, int) or isinstance(max_distinct_rows, bool) or
             max_distinct_rows <= 0))):
        raise AutoDataGraphError("invalid_result_limit")
    source_columns = list(source_columns)
    target_columns = list(target_columns)
    discriminator_columns = list(discriminator_columns or [])
    if not source_columns or len(source_columns) != len(target_columns):
        raise AutoDataGraphError("reference_arity_mismatch")
    if len(source_columns) > 32 or len(discriminator_columns) > 32:
        raise AutoDataGraphError("invalid_column_selection")
    source_table = _registered_table(source_adapter, source_table)
    target_table = _registered_table(target_adapter, target_table)
    # The compiler binds columns to the registered catalog and source ID.
    source_adapter.compiler.columns(source_table, source_columns)
    target_adapter.compiler.columns(target_table, target_columns)
    if discriminator_columns:
        target_adapter.compiler.columns(target_table, discriminator_columns)
    target_projection = list(dict.fromkeys(target_columns + discriminator_columns))
    target_key_indexes = [target_projection.index(column) for column in target_columns]
    source_coverage = _coverage(source_table, source_columns, predicate)
    target_coverage = _coverage(target_table, target_projection, target_predicate)
    result = {
        **dict.fromkeys(_COUNT_FIELDS), "complete": False, "consistent": False,
        "confirmed": False, "semantic_identity_confirmed": False,
        "status": "unresolved", "reasons": [],
        "source_key_semantics": SOURCE_KEY_SEMANTICS_VERSION,
        "consistency_scope": "independent_source_snapshots",
        "coverage": {"source": source_coverage, "target": target_coverage},
        "working_memory": {"limit_bytes": max_working_bytes, "estimated_peak_bytes": 0,
            "measurement": "conservative_python_key_storage", "exact": False,
            "scope": "retained_reference_keys_and_distinct_tracking",
            "excludes": ["adapter_batches", "database_scan_memory", "model_response"]},
    }
    source_keys = {}
    target_bindings = {}
    held_bytes = 0

    def attribute_failure(error, source_id, phase):
        # Attach only program-known endpoint identity; never driver messages,
        # SQL or data values. Outer snapshot cleanup preserves this attribution.
        error.cross_source_failure_source_id = source_id
        error.cross_source_failure_phase = phase

    @contextmanager
    def source_operation(source_id, phase):
        try:
            yield
        except AutoDataGraphError as error:
            attribute_failure(error, source_id, phase)
            raise

    @contextmanager
    def source_snapshot(adapter):
        source_ids = {table.source_id for current, table in (
            (source_adapter, source_table), (target_adapter, target_table)) if current is adapter}
        body_error = None
        opened = False
        try:
            with adapter.snapshot():
                opened = True
                try:
                    yield
                except BaseException as error:
                    body_error = error
                    raise
        except AutoDataGraphError as error:
            # ExitStack may throw the other endpoint's failure through this
            # context. A shared adapter with two source IDs is also ambiguous.
            if error is not body_error and len(source_ids) == 1:
                attribute_failure(error, next(iter(source_ids)),
                                  'snapshot_close' if opened else 'snapshot_open')
            raise

    def reserve(size, phase):
        nonlocal held_bytes
        attempted = held_bytes + size
        if attempted > max_working_bytes:
            error = AutoDataGraphError("memory_budget_exhausted")
            error.cross_source_memory_diagnostic = {
                'code': error.code, 'phase': phase, 'limit_bytes': max_working_bytes,
                'estimated_retained_bytes': held_bytes, 'requested_bytes': size,
                'estimated_required_bytes': attempted,
                'measurement': 'conservative_python_key_storage', 'exact': False}
            raise error
        held_bytes = attempted
        result['working_memory']['estimated_peak_bytes'] = max(
            result['working_memory']['estimated_peak_bytes'], held_bytes)

    def read_projection(adapter, table, columns, scope, coverage, consume, seen_keys=None):
        with source_operation(table.source_id, 'projection'):
            return _read_projection(adapter, table, columns, scope, coverage, consume, seen_keys)

    def _read_projection(adapter, table, columns, scope, coverage, consume, seen_keys):
        nonlocal held_bytes
        cap = min(max_distinct_rows or adapter.limits.max_result_rows,
                  adapter.limits.max_result_rows)
        before = adapter.probe("profile_column_group", table, {"columns": columns}, scope)
        expected = aggregate_count(before.get("distinct_tuples"))
        if expected is None:
            raise AutoDataGraphError("invalid_aggregate_shape")
        coverage["expected_distinct_tuples"] = expected
        if expected > cap:
            raise AutoDataGraphError("result_truncated")
        # Source keys (and target keys without discriminators) are already the
        # exact DISTINCT tuple index. Reuse it for duplicate detection instead
        # of retaining a second copy of every key.
        owns_seen = seen_keys is None
        seen = set() if owns_seen else seen_keys
        set_bytes = 0
        hash_sum = 0
        stream = adapter.project(table, columns, predicate=scope, distinct=True, limit=cap)
        try:
            for batch in stream:
                with batch:
                    if tuple(batch.columns) != tuple(columns):
                        raise AutoDataGraphError("batch_shape_invalid")
                    for row in batch:
                        if len(row) != len(columns):
                            raise AutoDataGraphError("batch_shape_invalid")
                        coverage["returned_rows"] += 1
                        coverage["returned_bytes"] += row_bytes(row)
                        if coverage["returned_rows"] > cap:
                            raise AutoDataGraphError("result_truncated")
                        encoded = _key(row)
                        if encoded in seen:
                            raise AutoDataGraphError("cross_source_incomplete")
                        if owns_seen:
                            size = sys.getsizeof(encoded) + 256
                            reserve(size, 'projection_distinct_tracking')
                            set_bytes += size
                            seen.add(encoded)
                        consume(row, encoded)
                        coverage["observed_distinct_tuples"] += 1
                        hash_sum = (hash_sum + int.from_bytes(
                            hashlib.sha256(encoded.encode()).digest(), "big")) % (1 << 256)
            if len(seen) != expected:
                raise AutoDataGraphError("cross_source_incomplete")
            after = adapter.probe("profile_column_group", table, {"columns": columns}, scope)
            if before != after:
                coverage["consistent"] = False
                raise AutoDataGraphError("cross_source_source_changed")
            coverage["projection_version"] = digest(
                "typed_distinct_set_v2", SOURCE_KEY_SEMANTICS_VERSION, len(seen), f"{hash_sum:064x}")
            coverage["complete"] = True
        finally:
            if owns_seen:
                seen.clear()
            held_bytes -= set_bytes
            close = getattr(stream, "close", None)
            if close is not None:
                close()

    from .construction.fusion import apply_key_normalizers, validate_key_normalizers
    try:
        src_norms = validate_key_normalizers(source_normalizers)
        tgt_norms = validate_key_normalizers(target_normalizers)
    except ValueError:
        raise AutoDataGraphError("invalid_key_normalizer") from None
    has_normalizers = bool(src_norms or tgt_norms)
    norm_empty_source = 0
    norm_empty_target = 0

    def collect_source(row, encoded):
        nonlocal norm_empty_source
        missing = any(value is None for value in row)
        entirely_null = all(value is None for value in row)
        effective_key = encoded
        if src_norms and not missing:
            try:
                normalized = apply_key_normalizers(row, source_columns, src_norms)
                effective_key = _key(normalized)
            except AutoDataGraphError:
                norm_empty_source += 1
                missing = True
        if effective_key not in source_keys:
            reserve(sys.getsizeof(effective_key) + 256, 'source_key_index')
            source_keys[effective_key] = (missing, entirely_null)
        elif not missing and source_keys[effective_key][0]:
            source_keys[effective_key] = (False, False)

    def collect_target(row, projected_key):
        nonlocal norm_empty_target
        key_values = tuple(row[index] for index in target_key_indexes)
        if any(value is None for value in key_values):
            encoded = _key(key_values) if (discriminator_columns or tgt_norms) else projected_key
            if encoded not in target_bindings:
                reserve(sys.getsizeof(encoded) + 256, 'target_key_index')
                target_bindings[encoded] = 0
            return
        if tgt_norms:
            try:
                key_values = tuple(apply_key_normalizers(key_values, target_columns, tgt_norms))
            except AutoDataGraphError:
                norm_empty_target += 1
                return
            encoded = _key(key_values)
        else:
            encoded = _key(key_values) if discriminator_columns else projected_key
        if encoded not in target_bindings:
            reserve(sys.getsizeof(encoded) + 256, 'target_key_index')
            target_bindings[encoded] = 0
        # The full key+discriminator projection is checked for DISTINCT above;
        # each such tuple contributes exactly one binding. Only 0/1/many matters
        # for coverage, so per-key discriminator sets would duplicate the index.
        target_bindings[encoded] = min(2, target_bindings[encoded] + 1)

    try:
        with ExitStack() as snapshots:
            # A deterministic order avoids opposing lock acquisition by callers.
            for adapter in sorted({id(source_adapter): source_adapter,
                                   id(target_adapter): target_adapter}.values(), key=id):
                snapshots.enter_context(source_snapshot(adapter))
            for adapter, coverage in ((source_adapter, source_coverage),
                                      (target_adapter, target_coverage)):
                with source_operation(coverage['source_id'], 'catalog'):
                    coverage["consistent"] = bool(adapter.capabilities().consistent_snapshot)
                    if not coverage['consistent']:
                        raise AutoDataGraphError("cross_source_snapshot_unverified")
            read_projection(source_adapter, source_table, source_columns, predicate,
                            source_coverage, collect_source, None if has_normalizers else source_keys)
            read_projection(target_adapter, target_table, target_projection, target_predicate,
                            target_coverage, collect_target,
                            None if (discriminator_columns or has_normalizers) else target_bindings)
            for adapter, table, coverage in (
                (source_adapter, source_table, source_coverage),
                (target_adapter, target_table, target_coverage),
            ):
                with source_operation(table.source_id, 'catalog'):
                    if (not adapter.capabilities().consistent_snapshot or
                            digest(_registered_table(adapter, table).model_dump(
                                mode="json", by_alias=True)) != coverage["schema_version"]):
                        coverage["consistent"] = False
                        raise AutoDataGraphError("cross_source_source_changed")
            counts = dict.fromkeys(_COUNT_FIELDS, 0)
            counts["source_ref_tuples"] = len(source_keys)
            for encoded, (missing, entirely_null) in source_keys.items():
                if missing:
                    counts["null_refs"] += 1
                    counts["partial_null_refs"] += not entirely_null
                    continue
                matches = target_bindings.get(encoded, 0)
                counts["unmatched" if not matches else "ambiguous" if matches > 1 else "unique_matches"] += 1
        # Snapshot-close failures cannot leave a successful publication signal.
        result.update(counts)
        if has_normalizers:
            non_null = max(0, counts["source_ref_tuples"] - counts["null_refs"])
            matched_total = counts["unique_matches"] + counts["ambiguous"]
            result["normalization_applied"] = True
            result["normalized_overlap_rate"] = round(matched_total / non_null, 4) if non_null else 0.0
            result["normalization_empty_source"] = norm_empty_source
            result["normalization_empty_target"] = norm_empty_target
        result["complete"] = result["consistent"] = True
        result["confirmed"] = bool(counts["source_ref_tuples"]) and not any(
            counts[field] for field in ("null_refs", "unmatched", "ambiguous"))
        result["status"] = "confirmed" if result["confirmed"] else "candidate"
        if not counts["source_ref_tuples"]:
            result["reasons"].append("empty_source_reference")
    except AutoDataGraphError as error:
        if error.code not in _RECOVERABLE:
            raise
        result["reasons"].append(error.code)
        memory_diagnostic = getattr(error, 'cross_source_memory_diagnostic', None)
        if memory_diagnostic is not None:
            result['memory_diagnostic'] = memory_diagnostic
        source_id = getattr(error, 'cross_source_failure_source_id', None)
        if source_id in {source_table.source_id, target_table.source_id}:
            from .sources.database_errors import safe_database_diagnostic
            database = safe_database_diagnostic(error)
            result['failure'] = {'source_id': source_id, 'code': error.code,
                'retryable': error.retryable,
                'phase': getattr(error, 'cross_source_failure_phase', 'unknown'),
                **({'database': database} if database else {})}
        if error.code == "snapshot_close_failed":
            for coverage in result["coverage"].values():
                coverage["consistent"] = False
        result["consistent"] = (
            error.code not in {"cross_source_source_changed", "snapshot_close_failed"} and
            all(side["consistent"] for side in result["coverage"].values()))
    finally:
        source_keys.clear()
        target_bindings.clear()
    return result
