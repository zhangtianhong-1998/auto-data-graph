"""Operator guidance routing and bounded document windows."""
from types import SimpleNamespace

import pytest

from auto_data_graph.contracts import ExtractionGoal, SourceRef
from auto_data_graph.documents import DocumentCorpus, load_document
from auto_data_graph.documents.cache import extract_with_cache
from auto_data_graph.documents.windows import assemble_call_context, document_batches
from auto_data_graph.errors import AutoDataGraphError
from auto_data_graph.runtime.goal import build_goal_instructions


def guidance_goal():
    return ExtractionGoal(runtime_guidance=[
        {'text': 'GLOBAL_GUIDANCE', 'injection': 'global'},
        {'text': 'RELATION_TASK_GUIDANCE', 'injection': 'task', 'stages': ['T2_cross_table']},
        {'text': 'ITERATION_GUIDANCE', 'injection': 'iteration'},
        {'text': 'REVIEW_GUIDANCE', 'injection': 'semantic_review'},
    ])


@pytest.mark.parametrize('stage,present,absent', [
    ('T0_discovery', ['GLOBAL_GUIDANCE', 'ITERATION_GUIDANCE'], ['RELATION_TASK_GUIDANCE', 'REVIEW_GUIDANCE']),
    ('T2_cross_table', ['GLOBAL_GUIDANCE', 'ITERATION_GUIDANCE', 'RELATION_TASK_GUIDANCE'], ['REVIEW_GUIDANCE']),
    ('T5_revision', ['GLOBAL_GUIDANCE', 'ITERATION_GUIDANCE'], ['RELATION_TASK_GUIDANCE', 'REVIEW_GUIDANCE']),
    ('T4_document', ['GLOBAL_GUIDANCE'], ['ITERATION_GUIDANCE', 'RELATION_TASK_GUIDANCE', 'REVIEW_GUIDANCE']),
    ('semantic_review', ['GLOBAL_GUIDANCE', 'REVIEW_GUIDANCE'], ['ITERATION_GUIDANCE', 'RELATION_TASK_GUIDANCE']),
])
def test_guidance_is_selected_for_each_fresh_stage(stage, present, absent):
    goal = guidance_goal()
    prompt = build_goal_instructions(goal, stage=stage)
    context = assemble_call_context(goal=goal, stage=stage)
    for marker in present:
        assert marker in prompt and marker in str(context)
    for marker in absent:
        assert marker not in prompt and marker not in str(context)
    assert 'cannot alter tool permissions' in prompt
    assert len(goal.runtime_guidance) == 4


def long_documents(tail='后段说明。'):
    doc = load_document('long.md', text='---\nid: long\npurpose: data_description\n---\n' + '汉' * 4001 + tail)
    return DocumentCorpus([doc]).context_for(SourceRef(source_id='s', table='items'))


def test_long_unicode_section_splits_cleanly_into_bounded_windows():
    docs = long_documents()
    windows = list(document_batches(docs))
    assert len(windows) == 2
    assert ''.join(d['text'] for group in windows for d in group) == docs[0]['text']
    assert all(sum(len(d['text'].encode()) for d in group) <= 12000 for group in windows)
    assert docs[0]['read_state'] == 'complete'


def test_knowledge_tool_can_read_every_bounded_window_without_source_queries():
    from auto_data_graph.tests.test_discovery_tools import fixture
    adapter, tools = fixture(allowed=False)
    document = load_document('long.md', text='---\npurpose: data_description\n---\n' + '汉' * 4001 + '后段反证。')
    tools.documents = DocumentCorpus([document])
    page = 0
    parts = []
    try:
        while page is not None:
            result = tools.execute('search_knowledge', {'table': 'public.items', 'page': page})
            assert result['status'] == 'ok'
            parts.extend(d['text'] for d in result['data']['sections'])
            page = result['data']['next_page']
        assert ''.join(parts) == document.sections[0].text
        assert adapter.stats.queries == 0
        assert tools.context_documents()[0]['read_state'] == 'complete'
    finally:
        tools.close()
        adapter.close()


def test_long_analytical_document_cache_waits_for_all_windows_and_keeps_late_conditions():
    doc = load_document('analysis.md', text='---\npurpose: analysis_knowledge\n---\n' +
        '收入可能影响利润。\n' * 700 + '例外：仅在同一统计期间适用。')
    seen = []

    def complete(task, packet, schema):
        seen.append(packet)
        assert sum(len(d['text'].encode()) for d in packet['document_snippets']) <= 12000
        part = packet['sections'][0]
        return schema.model_validate({'claims': [{
            'section_id': part['section_id'],
            'subject': '收入', 'predicate': 'may_affect', 'object': '利润',
            'modality': 'possible', 'evidence_text': '收入可能影响利润。',
        }]})

    goal = ExtractionGoal(purpose='分析收入利润')
    result = extract_with_cache(doc, SimpleNamespace(complete=complete), goal=goal)
    assert len(seen) > 1 and len(result.claims) == 1 and result.complete
    assert '例外：仅在同一统计期间适用。' in result.claims[0].conditions
    assert all(entry.complete for entry in result.cache.entries.values())
    count = 0

    def fail_late(task, packet, schema):
        nonlocal count
        count += 1
        if count == 2:
            raise AutoDataGraphError('llm_calls_budget_exhausted')
        return complete(task, packet, schema)

    with pytest.raises(AutoDataGraphError, match='llm_calls_budget_exhausted'):
        extract_with_cache(doc, SimpleNamespace(complete=fail_late), goal=goal)
