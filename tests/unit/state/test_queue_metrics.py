from datetime import UTC, datetime, timedelta

from omnicrawler.core.models import CrawlRequest
from omnicrawler.state import StateStore


def test_queue_metrics_reports_storage_oldest_wait_and_in_progress(tmp_path):
    state_path = tmp_path / 'state.sqlite3'
    with StateStore(state_path) as state:
        empty = state.queue_metrics()
        assert empty == {
            'pending_tasks': 0, 'in_progress_tasks': 0,
            'pending_metadata_bytes': 0, 'pending_body_bytes': 0,
            'pending_bytes': 0, 'oldest_pending_seconds': None,
        }
        post = CrawlRequest('https://example.org/post', method='POST', body=b'abcdef', meta={'tag': 'x'})
        get = CrawlRequest('https://example.org/get', headers={'Accept': 'text/html'})
        assert state.enqueue(post) and state.enqueue(get)
        old = (datetime.now(UTC) - timedelta(seconds=12)).isoformat(timespec='microseconds')
        state.conn.execute('UPDATE frontier SET created_at=? WHERE url=?', (old, post.url))
        state.conn.commit()
        before = state.queue_metrics(now=datetime.now(UTC))
        assert before['pending_tasks'] == 2 and before['in_progress_tasks'] == 0
        assert before['pending_body_bytes'] == 6
        assert before['pending_metadata_bytes'] > 0
        assert before['pending_bytes'] == before['pending_body_bytes'] + before['pending_metadata_bytes']
        assert 11.0 <= before['oldest_pending_seconds'] <= 15.0
        claimed = state.claim(1)
        assert [request.url for request in claimed] == [post.url]
        after = state.queue_metrics(now=datetime.now(UTC))
        assert after['pending_tasks'] == 1 and after['in_progress_tasks'] == 1
        assert after['pending_body_bytes'] == 0
        assert after['pending_bytes'] < before['pending_bytes']
