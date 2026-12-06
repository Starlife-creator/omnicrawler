"""B1-2：三个「首个任务」断点的守卫。

三个断点各自对应一条判据，本文件把判据变成可执行断言：

① 欢迎框上每个 ``addButton`` 的按钮都必须在 ``clickedButton()`` 的分支里出现 ——
   否则就是一个「点了没反应」的死按钮（实测：默认按钮「1. 向导模式」原先没有任何
   分支，而全新用户的第一个动作就是回车）。
② 「去登录」按 **NavKey** 跳，不按 ``NavIndex`` 静态行号 —— 实测未装 PDF 栈时
   ``NavIndex.LOGIN_SESSION=11`` 实际指向 YAML 编辑器。
③ ``run_task()`` 在试跑未通过时**不启动 worker**（fail-closed），``resume=True`` 豁免。

★ 每条守卫都做过反向断言（装回缺口必红），见交付报告。
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnicrawler.gui.delegates import login_session as login_module
from omnicrawler.gui.delegates import run_controller as run_module
from omnicrawler.gui.delegates.login_session import LoginSessionDelegate
from omnicrawler.gui.delegates.run_controller import RunController
from omnicrawler.gui.navigation import NAV_LAYOUT, NavKey, visible_entries

REPO_ROOT = Path(__file__).resolve().parents[3]
ENV_CHECKER = REPO_ROOT / "src" / "omnicrawler" / "gui" / "delegates" / "env_checker.py"
LOGIN_SESSION = REPO_ROOT / "src" / "omnicrawler" / "gui" / "delegates" / "login_session.py"


# ── ① 欢迎框：按钮不许是死的 ─────────────────────────────────


def _welcome_dialog_tree() -> ast.FunctionDef:
    """返回 ``show_welcome_dialog`` 的 AST（找不到就判红，不静默跳过）。"""
    tree = ast.parse(ENV_CHECKER.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "show_welcome_dialog":
            return node
    pytest.fail("env_checker.py 里找不到 show_welcome_dialog")


def _addbutton_targets(func: ast.FunctionDef) -> set[str]:
    """addButton(...) 被赋给了哪些变量名（只认 x = msg.addButton(...) 形态）。

    用真实父节点判定赋值，而不是靠 ast.walk 的遍历顺序推断。
    """
    names: set[str] = set()
    for parent in ast.walk(func):
        if isinstance(parent, ast.Assign):
            value, targets = parent.value, parent.targets
        elif isinstance(parent, ast.AnnAssign):
            value, targets = parent.value, [parent.target]
        else:
            continue
        if not (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)):
            continue
        if value.func.attr != "addButton":
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                names.add(target.id)
    return names


def test_welcome_dialog_has_no_dead_buttons() -> None:
    """★ 每个 addButton 的按钮都必须在 clickedButton() 的比较分支里出现。

    判据用 AST 而不是 grep：要看清「这个按钮变量有没有被拿去做 == 比较」，
    而不是「文件里出现过这个名字」。
    """
    func = _welcome_dialog_tree()
    buttons = _addbutton_targets(func)
    assert buttons, "没解析出任何 addButton 按钮 —— 空集合会让断言恒真"

    # 只认**相等比较**：clicked == btn 才是「按这个按钮会做事」。
    # `is not None` 这类存在性检查不算 —— 那正是死按钮能长期存活的写法。
    compared: set[str] = set()
    for node in ast.walk(func):
        if not isinstance(node, ast.Compare):
            continue
        if not any(isinstance(op, ast.Eq) for op in node.ops):
            continue
        for operand in (node.left, *node.comparators):
            if isinstance(operand, ast.Name):
                compared.add(operand.id)

    dead = sorted(buttons - compared)
    assert not dead, (
        f"欢迎框上存在「点了没反应」的死按钮：{dead}；"
        "每个 addButton 的按钮都必须出现在 clickedButton() 的分支里"
    )


def test_welcome_dialog_default_button_is_handled() -> None:
    """默认按钮（回车命中的那个）必须真的做点什么。

    全新用户的第一个动作就是回车；默认按钮指向死分支 = 首个任务走不下去。
    """
    func = _welcome_dialog_tree()
    default_arg: ast.expr | None = None
    for node in ast.walk(func):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setDefaultButton"
            and node.args
        ):
            default_arg = node.args[0]
    assert default_arg is not None, "欢迎框没有 setDefaultButton —— 回车没有确定行为"
    assert isinstance(default_arg, ast.Name), "setDefaultButton 的实参必须是具名按钮变量"

    handled: set[str] = set()
    for node in ast.walk(func):
        if not isinstance(node, ast.Compare):
            continue
        if not any(isinstance(op, ast.Eq) for op in node.ops):
            continue
        for operand in (node.left, *node.comparators):
            if isinstance(operand, ast.Name):
                handled.add(operand.id)
    assert default_arg.id in handled, (
        f"默认按钮 {default_arg.id} 没有任何 clickedButton 分支 —— 回车等于什么都没发生"
    )


# ── ② 「去登录」按 key 跳 ────────────────────────────────────


def test_login_row_number_is_wrong_without_pdf_stack() -> None:
    """★ 先把缺陷钉成事实：NavIndex.LOGIN_SESSION 的行号在未装 PDF 栈时不是登录页。

    这条是**缺陷本身的证据**（不是守卫）：它证明按行号跳是真错的，
    因此按 key 跳是必要的。若将来编排表改了导致这条不再成立，
    说明判据该重新审视，而不是悄悄删掉。
    """
    from omnicrawler.gui.navigation import NavIndex

    entries = visible_entries({"pdf": False, "qml": False})
    row = NavIndex.LOGIN_SESSION
    assert row < len(entries), "行号越界"
    assert entries[row].key != NavKey.LOGIN_SESSION, (
        "未装 PDF 栈时 NavIndex.LOGIN_SESSION 竟然真的指向登录页 —— "
        "若编排表已改，请重新评估本任务的前提"
    )


class _NavStub:
    def __init__(self) -> None:
        self.rows: list[int] = []

    def setCurrentRow(self, row: int) -> None:  # noqa: N802 - 对齐 Qt 命名
        self.rows.append(row)


class _ViewStub:
    def prefill(self, *, account: str = "", url: str = "") -> None:
        """不需要真的填。"""


def _delegate_with_nav(host: Any) -> LoginSessionDelegate:
    delegate = LoginSessionDelegate(host)
    delegate.view = _ViewStub()  # type: ignore[assignment]
    return delegate


def test_open_page_uses_runtime_row_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    """★ 行号必须来自运行期映射表，而不是 NavIndex 静态常量。

    构造一个「login_session 实际在第 3 行」的主机（等价于能力过滤后的侧栏），
    断言跳到的是第 3 行 —— 静态行号 11 必然判红。
    """
    from omnicrawler.core.config import load_config

    config_path = REPO_ROOT / "tests" / "unit" / "gui" / "_tmp_login_gate.yaml"
    config_path.write_text(
        "project: {name: gate, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org/list]}\n",
        encoding="utf-8",
    )
    try:
        config = load_config(config_path)
    finally:
        config_path.unlink()

    nav = _NavStub()
    host = SimpleNamespace(
        _config=object(),
        _nav=nav,
        _nav_row_by_key={NavKey.LOGIN_SESSION: 3},
        _login_app_config=lambda: config,
    )
    delegate = _delegate_with_nav(host)
    delegate._cached_source = host._config
    delegate._cached_config = config

    delegate.open_page()

    assert nav.rows == [3], (
        f"跳到了第 {nav.rows} 行；应按 _nav_row_by_key 跳到 3（静态 NavIndex 行号是 11）"
    )


def test_open_page_warns_when_key_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """key 找不到时给可操作提示，不静默失败、也不跳错页。"""
    from omnicrawler.core.config import load_config

    config_path = REPO_ROOT / "tests" / "unit" / "gui" / "_tmp_login_gate2.yaml"
    config_path.write_text(
        "project: {name: gate, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org/list]}\n",
        encoding="utf-8",
    )
    try:
        config = load_config(config_path)
    finally:
        config_path.unlink()

    messages: list[str] = []

    class _Toast:
        @staticmethod
        def instance() -> Any:
            return SimpleNamespace(warning=lambda text: messages.append(text))

    monkeypatch.setattr(login_module, "ToastManager", _Toast)

    nav = _NavStub()
    host = SimpleNamespace(
        _config=object(),
        _nav=nav,
        _nav_row_by_key={},
        _login_app_config=lambda: config,
    )
    delegate = _delegate_with_nav(host)
    delegate._cached_source = host._config
    delegate._cached_config = config

    delegate.open_page()

    assert nav.rows == [], "找不到 key 时不得跳到任意一行"
    assert messages, "找不到 key 时必须给出可见提示（静默失败会像按钮坏了）"


# ── ③ 试跑闸下沉到唯一运行出口 ───────────────────────────────


class _RunnerStub:
    def __init__(self) -> None:
        self.started: list[bool] = []
        self.config_path: Any = None
        self.is_running = False
        self.state = "running"

    def start(self, config: Any, resume: bool = False) -> bool:
        self.started.append(resume)
        return True

    def get_pid(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _qt_app() -> Any:
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


#: 桩主机必须活过委托：委托只持 weakref（回收契约）。
_KEEPALIVE: list[Any] = []


def _run_host(*, trial_ok: bool | None) -> Any:
    """构造 run_task() 的最小主机（真 QWidget —— run_task 会建 QTimer(mw)）。

    ``trial_ok=None`` ⇒ **不给** ``_task_canvas``（fail-closed 要验这条）。

    配置用**真的** ``CrawlConfig``：``run_task()`` 会走 ``validate_full_config``，
    假对象过不了校验，测出来的就不是运行出口的真实行为。
    """
    from PySide6.QtWidgets import QPushButton, QWidget

    from omnicrawler.gui.core.config_model import CrawlConfig, FieldDef

    host = QWidget()
    _KEEPALIVE.append(host)
    host._omnicrawler_available = True
    host._config = CrawlConfig(
        project_name="gate",
        workspace=str(REPO_ROOT / "tests" / "unit" / "gui" / "_tmp_gate_work"),
        seed_urls=["https://example.org/"],
        fields=[FieldDef("标题", "h2")],
    )
    host._config_path = REPO_ROOT / "tests" / "unit" / "gui" / "_tmp_run_gate.yaml"
    host._project_root = REPO_ROOT
    host._task_runner = _RunnerStub()
    host._task_history = SimpleNamespace(add_record=lambda **kwargs: None)
    host._resource_monitor = SimpleNamespace(set_pid=lambda pid: None)
    host._log_console = SimpleNamespace(clear=lambda: None, append_log=lambda *a, **k: None)
    host._set_status = lambda message: None
    host._nav = _NavStub()
    host._run_delegate = SimpleNamespace(update_elapsed=lambda: None)
    for name in ("_run_btn", "_stop_btn", "_pause_btn"):
        setattr(host, name, QPushButton(host))
    host._progress_bar = SimpleNamespace(setRange=lambda *a: None, setValue=lambda *a: None)
    host._progress_url_label = SimpleNamespace(setText=lambda *a: None)
    host._elapsed_label = SimpleNamespace(setText=lambda *a: None)
    if trial_ok is not None:
        host._task_canvas = SimpleNamespace(trial_matches_fields=lambda: trial_ok)
    return host


def _stop_timer(host: Any) -> None:
    """run_task 放行后会起 1s 计时器；用例结束必须停掉，否则后台空转。"""
    timer = getattr(host, "_task_elapsed_timer", None)
    if timer is not None:
        timer.stop()


@pytest.fixture
def _no_dialogs(monkeypatch: pytest.MonkeyPatch) -> None:
    """QMessageBox.warning 不该在单测里真弹（离屏模态框会挂死而不是失败）。"""
    monkeypatch.setattr(run_module.QMessageBox, "warning", staticmethod(lambda *a, **k: None))


def _controller(host: Any, monkeypatch: pytest.MonkeyPatch) -> RunController:
    controller = RunController(host)
    monkeypatch.setattr(controller, "_ensure_dependencies", lambda: True)
    return controller


def test_run_task_does_not_start_worker_without_trial(
    monkeypatch: pytest.MonkeyPatch, _no_dialogs: None
) -> None:
    """★ 试跑未通过 ⇒ 不得启动 worker（worker.start 一次都不能被调）。"""
    host = _run_host(trial_ok=False)
    controller = _controller(host, monkeypatch)

    controller.run_task()

    assert host._task_runner.started == [], "试跑未通过却启动了 worker —— 闸门被绕过"


def test_run_task_fails_closed_without_canvas(
    monkeypatch: pytest.MonkeyPatch, _no_dialogs: None
) -> None:
    """★ _task_canvas 缺席也**不放行**（fail-closed）。

    若用「取不到就默认放行」兜底，这条会红 —— 那正是闸门上装洞的形态。
    """
    host = _run_host(trial_ok=None)
    controller = _controller(host, monkeypatch)

    controller.run_task()

    assert host._task_runner.started == [], "画布缺席时仍启动了 worker —— 闸门 fail-open"


def test_run_task_starts_worker_after_trial(
    monkeypatch: pytest.MonkeyPatch, _no_dialogs: None
) -> None:
    """试跑通过 ⇒ 正常启动（正向对照，闸门不能把正常路径也堵死）。"""
    host = _run_host(trial_ok=True)
    controller = _controller(host, monkeypatch)
    try:
        controller.run_task()
    finally:
        _stop_timer(host)

    assert host._task_runner.started == [False], "试跑通过后应启动 worker（非 resume）"


def test_resume_is_exempt_from_trial_gate(
    monkeypatch: pytest.MonkeyPatch, _no_dialogs: None
) -> None:
    """★ resume=True 豁免：断点续跑用已验证过的同一份配置，拦住会让人无法续跑。"""
    host = _run_host(trial_ok=False)
    controller = _controller(host, monkeypatch)
    try:
        controller.run_task(resume=True)
    finally:
        _stop_timer(host)

    assert host._task_runner.started == [True], "resume 路径被试跑闸误拦"


def test_quick_experience_does_not_seed_a_network_url() -> None:
    """★ 「快速体验」不得把种子钉在网络网址上（原 example.com/news 实测 404）。

    判据用 AST 收集该函数里的**字符串字面量**，而不是全文 grep ——
    注释里提到旧网址是允许的（那是缺陷记录），真正要禁的是"把它当种子用"。
    """
    tree = ast.parse(ENV_CHECKER.read_text(encoding="utf-8"))
    func = next(
        (
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "quick_experience"
        ),
        None,
    )
    assert func is not None, "env_checker.py 里找不到 quick_experience"

    network_literals = sorted(
        {
            node.value
            for node in ast.walk(func)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.startswith(("http://", "https://"))
        }
    )
    assert not network_literals, (
        f"quick_experience 仍会把种子指向网络网址：{network_literals}；"
        "快速体验必须零网络可跑通"
    )


def test_nav_layout_keeps_core_rows_stable() -> None:
    """★ 反向护栏：只有 login_session 是真错的，别为了「统一」把该对的也改坏。

    HOME/WORKSPACE/MONITOR/RESULTS 排在所有 requires 项之前，
    所以能力过滤后行号不变 —— 这条断言把该不变式钉住。
    """
    from omnicrawler.gui.navigation import NavIndex

    stable = {
        NavKey.HOME: NavIndex.HOME,
        NavKey.WORKSPACE: NavIndex.WORKSPACE,
        NavKey.MONITOR: NavIndex.MONITOR,
        NavKey.RESULTS: NavIndex.RESULTS,
    }
    for caps in ({"pdf": False, "qml": False}, {"pdf": True, "qml": True},
                 {"pdf": False, "qml": True}, {"pdf": True, "qml": False}):
        entries = visible_entries(caps)
        for key, row in stable.items():
            assert row < len(entries), f"{caps}: {key} 行号越界"
            assert entries[row].key == key, (
                f"{caps}: NavIndex 行 {row} 实际是 {entries[row].key}，应为 {key}"
            )

    # 空集合判红：编排表不能是空的。
    assert NAV_LAYOUT, "NAV_LAYOUT 为空会让上面所有断言恒真"
