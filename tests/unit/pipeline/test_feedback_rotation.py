"""Only fresh, admitted, non-pagination peers count towards the optional pause."""
from omnicrawler.core.models import CrawlRequest
from omnicrawler.pipeline.feedback_rotation import FeedbackRotation


def test_multiple_nominees_share_one_turn_and_an_empty_claim_does_not_consume_the_pause():
    peers = [CrawlRequest(f"https://example.test/lot/{index}") for index in range(2)]
    links = [(p.fingerprint, p.url) for p in peers]
    turns = FeedbackRotation(1)
    assert turns.offer(links) == links
    turns.observe(peers)
    assert turns.offer(links) == []
    turns.observe([])
    assert turns.offer(links) == []
    turns.observe(peers)
    assert turns.offer(links) == links
    assert turns.receipt()["peer_batches"] == turns.receipt()["ordinary_turns"] == 1


def test_a_later_refusal_wrong_url_or_page_turn_cannot_be_counted_as_a_peer():
    peer = CrawlRequest("https://example.test/lot/a")
    links = [(peer.fingerprint, peer.url)]
    turns = FeedbackRotation(1)
    assert turns.offer(links) == links
    assert turns.offer([]) == []
    turns.observe([peer])
    turns.offer([(peer.fingerprint, "https://example.test/other")])
    turns.observe([peer])
    for kind in ("_priority_next", "_api_pagination_generated"):
        peer.meta = {kind: 1}
        turns.offer(links)
        turns.observe([peer])
    assert turns.receipt()["peer_batches"] == turns.receipt()["ordinary_turns"] == 0
