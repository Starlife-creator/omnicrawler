"""Proxy validation never resolves hosts or discloses supplied usernames/passwords."""
import json

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.core.proxy_config import parse_proxy_endpoint


@pytest.mark.parametrize("raw", [
    "http://fixture-private@proxy.invalid:8080", "http://fixture-private:@proxy.invalid:8080",
    "http://fixture%3Aprivate:fixture-private@proxy.invalid", "http://:fixture-private@proxy.invalid", "http://fixture-private:abc%zz@proxy.invalid",
    "http://fixture-private:S%0dX@proxy.invalid", "http://proxy.invalid:fixture-private",
    "http://fixture-private:fixture-password@proxy.invalid/path", "http://proxy.invalid/?token=fixture-private",
    {"password": "fixture-private"}, "http://[fixture-private", "socks5://fixture-private:secret@proxy.invalid",
])
def test_config_reports_malformed_proxy_without_echoing_input(tmp_path, raw):
    p = tmp_path / "task.json"
    p.write_text(json.dumps({"source": {"kind": "file", "local_files": ["sample.txt"]},
                             "http": {"proxy": raw}}))
    with pytest.raises(ConfigParseError, match=r"http\.proxy") as error:
        load_config(p)
    assert "fixture-private" not in str(error.value) and "fixture-password" not in str(error.value)
    with pytest.raises(ValueError) as exc:
        parse_proxy_endpoint(raw)
    assert "fixture-private" not in str(exc.value) and "fixture-password" not in str(exc.value)


def test_accepted_authenticated_endpoint_does_not_expose_userinfo_as_server():
    proxy = parse_proxy_endpoint("https://fixture%40account:fixture%3Asecret@[2001:db8::1]:3128")
    assert proxy.server == "https://[2001:db8::1]:3128"
    assert proxy.browser_options() == {"server": proxy.server, "username": "fixture@account", "password": "fixture:secret"}
    assert "fixture" not in repr(proxy)
