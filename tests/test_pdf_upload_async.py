"""A slow PDF decoder must not block the server's conversation/SSE event loop."""
import asyncio
import io
import threading

from fastapi import UploadFile


def test_upload_parsing_leaves_event_loop_responsive(env, monkeypatch):
    from app import main
    started, release = threading.Event(), threading.Event()

    def slow_ingest(*args, **kwargs):
        started.set()
        release.wait(timeout=3)
        return {'source_id': 'Sfixture', 'status': 'ready', 'deduplicated': False}

    monkeypatch.setattr(main, 'ingest_upload', slow_ingest)

    async def scenario():
        task = asyncio.create_task(main.upload_sources([
            UploadFile(filename='slow.pdf', file=io.BytesIO(b'fixture'))]))
        try:
            assert await asyncio.to_thread(started.wait, 1)
            # This coroutine must resume while parsing is still waiting.
            assert not task.done(), 'PDF parsing blocked the API event loop'
        finally:
            release.set()
            result = await task
        assert result['results'][0]['status'] == 'ready'

    asyncio.run(scenario())
