from omnicrawler.services.adaptive_exploration import AdaptiveExploration


def test_unseen_groups_are_explored_first() -> None:
    policy = AdaptiveExploration(['rare', 'common'])
    assert policy.choose() == 'rare'
    policy.observe('rare', success=True)
    assert policy.choose() == 'common'
    policy.observe('common', success=True)
    assert policy.choose() == 'rare'


def test_recent_yield_moves_exploitation_to_other_group() -> None:
    policy = AdaptiveExploration(['a', 'b'], explore_every=99)
    policy.observe('a', success=True)
    policy.observe('a', success=True)
    policy.observe('b', success=False)
    assert policy.choose() == 'a'
    for _ in range(5):
        policy.observe('a', success=False)
    for _ in range(5):
        policy.observe('b', success=True)
    assert policy.choose() == 'b'


def test_restriction_defers_without_penalising_value() -> None:
    policy = AdaptiveExploration(['a', 'b'], explore_every=99, cooldown_ticks=3)
    policy.observe('a', success=True)
    policy.observe('b', success=True)
    policy.observe('a', success=False, restricted=True)
    assert policy.choose() == 'b'
    assert policy.choose() == 'b'
    assert policy.choose() == 'a'
