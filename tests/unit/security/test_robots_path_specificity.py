"""A narrower site denial must not depend on where its line appears."""
from urllib.robotparser import RobotFileParser

import pytest

from omnicrawler.security.robots_specificity import ConservativeRobots


@pytest.mark.parametrize("rules", [
    ["Allow: /", "Disallow: /private"],
    ["Disallow: /private", "Allow: /"],
    ["Allow: /public/", "Disallow: /", "Disallow: /public/closed"],
])
def test_additional_check_never_opens_a_legacy_denial(rules):
    old, checked = RobotFileParser(), ConservativeRobots()
    lines = ["User-agent: *", *rules]
    for parser in (old, checked):
        parser.parse(lines)
    for path in ("/", "/public/item", "/public/closed", "/private", "/other"):
        assert not checked.can_fetch("OmniCrawler", path) or old.can_fetch("OmniCrawler", path)
    assert not checked.can_fetch("OmniCrawler", "/public/closed" if len(rules) == 3 else "/private")


def test_group_choice_unchanged_and_more_specific_deny_rechecked():
    checked = ConservativeRobots()
    checked.parse(["User-agent: Other", "Disallow: /", "", "User-agent: *",
                   "Allow: /", "Disallow: /private"])
    assert checked.can_fetch("OmniCrawler", "/public") and not checked.can_fetch("OmniCrawler", "/private")
    assert not checked.can_fetch("Other", "/public")
