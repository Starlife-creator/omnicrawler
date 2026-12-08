"""Install from one explicitly selected signed catalog; share the GUI's installer."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from ..core.config import DEFAULTS, AppConfig, load_config
from ..core.runtime_paths import application_dir
from ..plugins.market_client import (
    catalog_cache_path,
    catalog_entry_identity,
    download_template_and_verify,
    fetch_catalog_verified,
    resolve_template_entry,
    verify_installed_template,
)
from ..security.egress import EgressBroker


def _source_and_trust(config: AppConfig, selection: str) -> tuple[str, str]:
    use_config_path = not selection
    sources = config.plugin_catalogs
    active = [s for s in sources if s.get("enabled", True)]
    if not selection:
        if len(active) != 1:
            raise ValueError("需要一个已启用的市场源；配置多个源时请用 --catalog 明确选择。")
        selection = str(active[0]["url"])
    remote = selection.startswith(("https://", "http://"))
    match = [s for s in sources if str(s["url"]) == selection]
    if not remote:
        # A relative path supplied on the command line is relative to the caller.
        selected_path = (
            config.resolve(selection) if use_config_path else Path(selection).expanduser().resolve()
        )
        if not selected_path.is_dir():
            raise ValueError("本地市场源必须为包含签名目录的目录。")
        match = [
            s
            for s in sources
            if not str(s["url"]).startswith(("http://", "https://"))
            and config.resolve(s["url"]) == selected_path
        ]
        selection = str(selected_path)
    elif not match:
        raise ValueError("远端市场源必须先在配置中启用；不会改用其他源或信任根。")
    if match and not any(s.get("enabled", True) for s in match):
        raise ValueError("所选市场源已停用。")
    # Never read a trust root out of a downloaded or user-specified catalog directory.
    default = str(config.section("plugins").get("trust_public_key") or "")
    if not default:
        bundled = application_dir() / "configs" / "plugin_trust.pub.pem"
        if bundled.is_file():
            default = str(bundled)
    keys = {str(s.get("trust") or default).strip() for s in match if s.get("enabled", True)}
    if len(keys) > 1:
        raise ValueError("同一市场地址配置了不同信任根，请先消除歧义。")
    trust = next(iter(keys), default)
    if not trust:
        raise ValueError("未找到市场公钥，无法安装。")
    if "-----BEGIN" not in trust and len(trust) < 512:
        key_path = config.resolve(trust)
        if key_path.is_file():
            trust = str(key_path)
    return selection, trust


def install_template(template_id: str, *, config_path: str, catalog: str, version: str) -> dict[str, Any]:
    cwd = Path.cwd().resolve()
    config = (
        load_config(config_path)
        if config_path
        else AppConfig(cwd / "template-market.yaml", cwd, deepcopy(DEFAULTS), cwd)
    )
    source, trust = _source_and_trust(config, catalog)
    broker = EgressBroker(config)
    dest = config.root / "templates_installed"
    cache = catalog_cache_path(dest / ".catalog-cache", source)
    signed_catalog = fetch_catalog_verified(source, trust, cache_path=cache, egress=broker)
    entry = resolve_template_entry(signed_catalog, template_id)
    if version and version != entry.get("version"):
        raise ValueError(f"目录版本为 {entry.get('version')}，不是请求的 {version}。")
    # Let the real installer validate the ID and the entire package. Only use the ID
    # for a conservative pre-existing destination check, never for a write here.
    if (dest / template_id).exists():
        raise FileExistsError("目标已存在；CLI 安装不会覆盖已有模板。请在模板市场核对版本后更新。")
    installed = download_template_and_verify(
        template_id,
        source,
        dest,
        trust,
        egress=broker,
        expected_entry_sha256=catalog_entry_identity(entry),
    )
    verified, reason = verify_installed_template(dest, template_id, trust)
    if not verified:
        raise ValueError(f"安装后复验失败：{reason}")
    return {
        "ok": True,
        "id": template_id,
        "version": entry["version"],
        "installed": str(installed),
        "verified": verified,
    }
