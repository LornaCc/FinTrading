"""Incremental review reuses support only when the full evidence contract matches."""
from copy import deepcopy
import time

import pytest

from app.agent import runner
from app.db import add_event, db_conn
from test_semantic_review_batches import _report, _reply, batch_context


def test_unchanged_support_reused_but_insufficient_is_never_upgraded(batch_context, monkeypatch):
    env, citation = batch_context
    calls = []

    def model(*args, **kwargs):
        calls.append(args[4])
        return _reply(args[4], 'supports' if len(calls) < 2 else 'insufficient')

    monkeypatch.setattr(runner, '_model_call', model)
    with db_conn(env.db_path) as conn:
        report = _report(citation, 1)
        first = runner._review_evidence(conn, env, None, 'Jbatch', report, time.monotonic())
        second = runner._review_evidence(conn, env, None, 'Jbatch', report, time.monotonic(), previous_review=first)
        assert len(calls) == 1 and second['checks'][0]['reused_unchanged_evidence'] is True
        report['key_findings'][0]['text'] = '另一主张：2024年度营业收入100元。'
        third = runner._review_evidence(conn, env, None, 'Jbatch', report, time.monotonic(), previous_review=second)
        fourth = runner._review_evidence(conn, env, None, 'Jbatch', report, time.monotonic(), previous_review=third)
    assert len(calls) == 3
    assert third['checks'][0]['status'] == fourth['checks'][0]['status'] == 'insufficient'
    assert not fourth['checks'][0].get('reused_unchanged_evidence')


@pytest.mark.parametrize('change', ['audit', 'source', 'system'])
def test_changed_visible_context_invalidates_old_support(batch_context, monkeypatch, change):
    env, citation = batch_context
    calls = []

    def model(*args, **kwargs):
        calls.append(args[4])
        return _reply(args[4])

    monkeypatch.setattr(runner, '_model_call', model)
    with db_conn(env.db_path) as conn:
        report = _report(citation, 1)
        first = runner._review_evidence(conn, env, None, 'Jbatch', report, time.monotonic())
        if change == 'audit':
            add_event(conn, 'Jbatch', 'tool', 'read_source', '本地补读', detail={'result': {'ok': True}})
            conn.commit()
        elif change == 'source':
            conn.execute("UPDATE chunks SET text=text || ' 更正说明。' WHERE id=?", (citation['chunk_id'],))
            conn.commit()
        else:
            from app.agent import evidence_review
            original = evidence_review.build_review_batches

            def newer(*args, **kwargs):
                plan = deepcopy(original(*args, **kwargs))
                plan['batches'][0]['messages'][0]['content'] += '\n额外的审查要求。'
                return plan

            monkeypatch.setattr(evidence_review, 'build_review_batches', newer)
        second = runner._review_evidence(conn, env, None, 'Jbatch', report, time.monotonic(), previous_review=first)
    assert len(calls) == 2
    assert not second['checks'][0].get('reused_unchanged_evidence')
