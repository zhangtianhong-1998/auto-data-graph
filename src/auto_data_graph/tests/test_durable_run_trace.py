"""Complete local diagnostics survive resource cleanup without persisting secrets."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from auto_data_graph.runtime.trace import RunTrace, bind_trace, current_trace, emit_trace, trace_artifacts, trace_path


def events(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


def test_trace_retains_complete_inputs_and_index_until_manual_cleanup(tmp_path):
    path = tmp_path / 'run_a.trace.jsonl'
    sink = RunTrace(path, secrets=['TOP_SECRET'])
    content = '完整输入' + (' x' * 200000)
    packet = {
        'messages': [{'content': content}], 'api_key': 'TOP_SECRET',
        'nested': {'password': 'SECOND_SECRET'}, 'text': 'Bearer TOP_SECRET',
        'uri': 'mysql://name:pass@localhost/db',
        'json_text': json.dumps({'client_secret': 'THIRD_SECRET'}),
        'tool_schema': {'type': 'object', 'properties': {'password': {'type': 'string', 'description': 'User secret'}}},
        'url': 'https://local.test?api_key=FOURTH_SECRET&mode=trace',
    }
    with bind_trace(sink):
        assert current_trace() is sink
        emit_trace('model_request', packet)
    packet.clear()
    assert current_trace() is None
    raw = path.read_text()
    assert all(s not in raw for s in ['TOP_SECRET', 'SECOND_SECRET', 'THIRD_SECRET', 'FOURTH_SECRET', 'name:pass'])
    assert events(path)[0]['data']['messages'][0]['content'] == content
    assert events(path)[0]['data']['tool_schema']['properties']['password'] == {'type': 'string', 'description': 'User secret'}
    index = json.loads(sink.index_path.read_text())
    assert index == {'seq': 1, 'offset': 0, 'length': path.stat().st_size, 'kind': 'model_request'}
    assert trace_path(tmp_path / 'run_a.result.json') == path
    assert trace_artifacts(path) == (path, sink.index_path, sink.status_path)
    # New binding continues the same archive, without replacing prior content.
    with bind_trace(RunTrace(path)):
        emit_trace('run_end', {'status': 'completed'})
    assert [e['seq'] for e in events(path)] == [1, 2]


def test_append_writer_is_thread_safe_and_context_flows_to_worker_thread(tmp_path):
    path = tmp_path / 'run.trace.jsonl'
    sink = RunTrace(path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: sink('tool_result', {'i': i}), range(40)))

    async def run():
        with bind_trace(sink):
            await asyncio.to_thread(emit_trace, 'thread_event', {'ok': True})

    asyncio.run(run())
    assert [e['seq'] for e in events(path)] == list(range(1, 42))
    raw = path.read_bytes()
    for line in sink.index_path.read_text().splitlines():
        item = json.loads(line)
        assert json.loads(raw[item['offset']:item['offset'] + item['length']])['seq'] == item['seq']


def test_failed_trace_write_is_visible_without_failing_extraction_or_deleting_history(tmp_path, monkeypatch):
    path = tmp_path / 'run.trace.jsonl'
    sink = RunTrace(path)
    with bind_trace(sink):
        emit_trace('first', {'ok': True})
    before = path.read_bytes()

    def fail(*args):
        raise OSError('PRIVATE_IO_DETAIL')

    monkeypatch.setattr(sink, '_append', fail)
    with bind_trace(sink):
        emit_trace('second', {'input': 'preserve independently'})
    assert sink.error_code == 'trace_write_failed' and sink.error_count == 1
    assert json.loads(sink.status_path.read_text()) == {'error_code': 'trace_write_failed', 'error_count': 1}
    assert path.read_bytes() == before and 'PRIVATE_IO_DETAIL' not in sink.status_path.read_text()


def test_trace_refuses_symlink_destinations(tmp_path):
    target = tmp_path / 'target'
    target.mkdir()
    link = tmp_path / 'linked'
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip('symlinks not permitted')
    sink = RunTrace(link / 'run.trace.jsonl')
    sink('test', {'input': 'must not write'})
    assert sink.error_code == 'trace_write_failed' and not list(target.iterdir())


def test_secrets_split_across_sse_deltas_are_withheld(tmp_path):
    path = tmp_path / 'run.trace.jsonl'
    stream = ''.join('data: ' + json.dumps({'choices': [{'delta': {'content': part}}]}) + '\n\n' for part in ['top-', 'secret'])
    with bind_trace(RunTrace(path, secrets=['top-secret'])):
        emit_trace('model_wire_response', {'body': stream})
    body = events(path)[0]['data']['body']
    assert body == '[REDACTED: stream contains credentials]'


def test_short_learned_credentials_preserve_ordinary_words_and_schema(tmp_path):
    path = tmp_path / 'work.trace.jsonl'
    sink = RunTrace(path)
    sink('tool', {'password': 'a', 'note': 'asset batch', 'separate': 'value a.'})
    item = events(path)[0]['data']
    assert item['password'] == '[REDACTED]' and item['note'] == 'asset batch'
    assert item['separate'] == 'value [REDACTED].'
    sink.add_secrets(['a'])
    sink('tool', {'note': 'asset'})
    assert events(path)[1]['data']['note'] == '[REDACTED]sset'
