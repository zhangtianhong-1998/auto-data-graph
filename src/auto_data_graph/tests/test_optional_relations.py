"""Composite null reference coverage stays consistent between SQL and cross-source checks."""
from auto_data_graph.contracts import ColumnSpec, TableSpec
from auto_data_graph.cross_source import check_cross_source_reference
from auto_data_graph.sources import MemorySource


def test_composite_null_coverage_is_consistent_between_sql_and_cross_source():
    left = TableSpec(source_id='a', name='refs', columns=[ColumnSpec(name=c) for c in ('tenant', 'code')])
    right = left.model_copy(update={'source_id': 'b', 'name': 'objects'})
    local = right.model_copy(update={'source_id': 'a'})
    rows = [('N', 'A'), (None, None), ('N', None)]
    with MemorySource([left, local], {'public.refs': rows, 'public.objects': [('N', 'A')]}) as source:
        with MemorySource([right], {'public.objects': [('N', 'A')]}) as target:
            sql = source.check_reference(left, ['tenant', 'code'], local, ['tenant', 'code'])
            remote = check_cross_source_reference(source, left, ['tenant', 'code'], target, right, ['tenant', 'code'])
    assert sql['null_refs'] == remote['null_refs'] == 2
    assert sql['partial_null_refs'] == remote['partial_null_refs'] == 1
    assert sql['unique_matches'] == remote['unique_matches'] == 1
