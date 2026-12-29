"""Budget exhaustion retains the understood draft and resolved questions."""
from __future__ import annotations

import json

from omnicrawler.services.ai_safety import AIBudgetExceededError
from omnicrawler.services.natural_language_task import compile_with_ai


class _Provider:
    name = "fixture"
    model = "fixture-1"
    def __init__(self, text: str | None = None):
        self.text = text
        self.calls = 0
    def generate(self, messages, **kwargs):
        self.calls += 1
        if self.text is None:
            raise AIBudgetExceededError("预算已用完")
        return type("R", (), {"text": self.text})()
def _payload(questions):
    return json.dumps({
        "known_requirements": {"url": "https://example.com/list", "intent": "collect_section"},
        "assumptions": [], "unresolved_questions": questions,
        "explanations": [], "risks": [], "recommended_actions": [], "config_patch": {},
    }, ensure_ascii=False)
def test_budget_exhaustion_preserves_fields_and_answered_questions(tmp_path):
    first_provider = _Provider(_payload([
        {"question": "是否需要登录", "why": "区分公开与私有页面"},
        {"question": "价格是否含税", "why": "口径"},
    ]))
    request = "抓取 https://example.com/list 的 sku、title，按 sku 去重，输出 CSV"
    first = compile_with_ai(request, first_provider)
    assert first.ai_enhanced and len(first.ai_questions) == 2
    budget_provider = _Provider(None)
    resumed = compile_with_ai(request, budget_provider, previous_draft=first,
                              answers={"是否需要登录": "否"})
    assert budget_provider.calls == 1
    assert resumed.budget_exhausted and resumed.ai_enhanced
    assert [q["question"] for q in resumed.ai_questions] == ["价格是否含税"]
    assert resumed.answered_questions == ({"question": "是否需要登录", "answer": "否"},)
    assert resumed.task.fields == first.task.fields
    assert resumed.task.deduplicate_by == first.task.deduplicate_by == ("sku",)
    assert resumed.task.output_formats == first.task.output_formats
    assert any("预算已耗尽" in warning for warning in resumed.task.warnings)
def test_successful_answer_filters_reasked_question():
    provider = _Provider(_payload([{"question": "是否需要登录", "why": "区分页面"}]))
    draft = compile_with_ai("抓取 https://example.com/list 的标题", provider,
                            answers={"是否需要登录": "否"})
    assert draft.ai_questions == ()
    assert draft.answered_questions == ({"question": "是否需要登录", "answer": "否"},)
    assert not draft.budget_exhausted
