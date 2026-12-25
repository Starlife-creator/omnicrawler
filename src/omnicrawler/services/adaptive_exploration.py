"""Deterministic exploration policy for KADAPT-style adaptive crawling."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any


class AdaptiveExploration:
    """Balance rare-group exploration with recent-yield exploitation."""
    def __init__(self, groups: Iterable[str], *, explore_every: int = 5, cooldown_ticks: int = 3) -> None:
        names = list(dict.fromkeys(str(g) for g in groups))
        if not names:
            raise ValueError('at least one group is required')
        if explore_every < 1 or cooldown_ticks < 0:
            raise ValueError('invalid exploration parameters')
        self._order = names
        self._explore_every = explore_every
        self._cooldown = cooldown_ticks
        self._tick = 0
        self._state = {g: {'attempts': 0, 'successes': 0, 'ewma': 0.5, 'blocked_until': 0} for g in names}

    def choose(self, eligible: Iterable[str] | None = None) -> str | None:
        self._tick += 1
        allowed = None if eligible is None else set(eligible)
        candidates = [g for g in self._order if (allowed is None or g in allowed)
                      and self._state[g]['blocked_until'] <= self._tick]
        if not candidates:
            return None
        unseen = [g for g in candidates if self._state[g]['attempts'] == 0]
        if unseen:
            return unseen[0]
        if self._tick % self._explore_every == 0:
            return min(candidates, key=lambda g: (self._state[g]['attempts'], -self._state[g]['ewma'], self._order.index(g)))
        return max(candidates, key=lambda g: (self._state[g]['ewma'], -self._state[g]['attempts'], -self._order.index(g)))

    def observe(self, group: str, *, success: bool, restricted: bool = False) -> None:
        if group not in self._state:
            raise KeyError(group)
        state = self._state[group]
        if restricted:
            # Access restriction says nothing about value: only defer the group.
            state['blocked_until'] = self._tick + self._cooldown
            return
        state['attempts'] += 1
        state['successes'] += int(bool(success))
        state['ewma'] = round(0.7 * state['ewma'] + 0.3 * (1.0 if success else 0.0), 6)

    def snapshot(self) -> dict[str, Any]:
        return {'tick': self._tick, 'groups': {g: dict(s) for g, s in self._state.items()}}
