"""帮助文案与真实配置默认值的一致性守卫。

为什么单独一个文件：`help_registry` 是 **GUI 实际展示**的那套帮助
（`HelpTooltip` 直接读它），与 `field_spec` 那套（零调用方）是两回事。
两套都需要各自的判据。
"""


def test_help_registry_documented_defaults_match_code() -> None:
    """帮助文案里写的「默认 N」必须与 `core/config_defaults.py` 一致。

    2026-12-01 核对：GUI 实际展示的 `help_registry` 五条**目前全对**
    （并发 4 / 最大页数 100 / 深度 3 / 延迟 1 / 超时 25）。
    但**没有任何机制保证它继续对** —— 这与 `field_spec` 那三处漂移是同一个形状，
    只是那边已经漂了、这边还没漂。补一条判据把它钉住。

    注意：help_id 是 **UI 锚点名**，不一定等于配置键
    （如 `http.delay` ↔ `http.delay_seconds`），所以映射显式写在下面。
    """
    import re

    from omnicrawler.core.config_defaults import DEFAULTS
    from omnicrawler.services.help_registry import HELP_ENTRIES

    #: help_id → (配置段, 键)。只登记**文案里承诺了具体默认值**的条目。
    mapping = {
        "crawl.concurrency": ("crawl", "concurrency"),
        "crawl.max_pages": ("crawl", "max_pages"),
        "crawl.max_depth": ("crawl", "max_depth"),
        "http.delay": ("http", "delay_seconds"),
        "http.timeout": ("http", "timeout_seconds"),
    }

    problems = []
    for help_id, (section, key) in mapping.items():
        entry = HELP_ENTRIES.get(help_id)
        assert entry is not None, f"help_registry 里没有 {help_id} —— 映射过期了"
        actual = DEFAULTS[section][key]
        blob = " ".join(
            [entry.what, entry.how, entry.default_behavior, entry.change_impact, entry.example]
        )
        match = re.search(r"默认\s*([0-9]+)", blob)
        if match is None:
            problems.append(f"{help_id}: 文案里没有「默认 N」，但这条已登记为承诺默认值")
            continue
        claimed = match.group(1)
        same = str(actual) == claimed or (
            isinstance(actual, float) and str(int(actual)) == claimed
        )
        if not same:
            problems.append(f"{help_id}: 文案写默认 {claimed}，代码是 {actual!r}")

    assert not problems, (
        "帮助文案的默认值与真实配置不一致（用户会按错误前提判断）：\n"
        + "\n".join(problems)
    )
