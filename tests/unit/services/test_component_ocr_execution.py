from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import stat
import subprocess
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from omnicrawler.plugins.plugin_broker import CapabilityBroker
from omnicrawler.plugins.plugin_broker_contracts import CapabilityError
from omnicrawler.services import component_ocr_execution, component_runtime
from omnicrawler.services.component_manager import ComponentManager

_PNG = b"\x89PNG\r\n\x1a\nfixture"


def _install(root, binary):
    key = Ed25519PrivateKey.generate()
    manager = ComponentManager(root / "components", trusted_public_key=key.public_key().public_bytes_raw())
    manifest = {"name": "signed-ocr", "version": "1.2", "files": {"engine.exe": hashlib.sha256(binary).hexdigest()},
                "runtime": {"engine": "paddle", "protocol": "ocr-file-v1", "entrypoint": "engine.exe",
                            "model_license": "test-only"}}
    contents = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    manifest["signature"] = base64.b64encode(key.sign(contents)).decode()
    with zipfile.ZipFile(root / "sample.ocp", "w") as package:
        package.writestr("component.json", json.dumps(manifest))
        member = zipfile.ZipInfo("engine.exe")
        member.create_system = 3
        member.external_attr = (stat.S_IFREG | 0o755) << 16
        package.writestr(member, binary)
    manager.import_offline(root / "sample.ocp")
    return manager


@pytest.fixture(autouse=True)
def _isolate_ocr_data_root(tmp_path, monkeypatch):
    root = tmp_path / "isolated-ocr-data"
    root.mkdir()
    monkeypatch.setattr(component_ocr_execution, "portable_data_root", lambda: root)


def _call(*, permissions=("component:ocr",)):
    broker = CapabilityBroker(permissions=set(permissions), system_info={})
    return broker.dispatch("component.ocr.recognize", {"engine": "paddle", "component": "signed-ocr",
                           "lang": "ch", "png_base64": base64.b64encode(_PNG).decode()})


def test_broker_uses_signed_native_protocol_without_pdf_plugin(tmp_path, monkeypatch):
    manager = _install(tmp_path, b"fixture")
    monkeypatch.setattr(component_runtime, "default_component_manager", lambda: manager)
    monkeypatch.setenv("OCR_TEST_SECRET", "never-forward-this")
    monkeypatch.setenv("HTTP_PROXY", "never-forward-this")

    def run(argv, **opts):
        assert argv[-1] == "--offline" and opts["timeout"] == 120
        assert not ({"OCR_TEST_SECRET", "HTTP_PROXY", "PYTHONPATH"} & opts["env"].keys())
        assert opts["env"]["OMNICRAWLER_COMPONENT_OFFLINE"] == "1"
        request = json.loads(Path(argv[2]).read_text(encoding="utf8"))
        assert (opts["cwd"] / request["input"]).read_bytes() == _PNG
        assert request["lang"] == "ch" and request["engine"] == "paddle"
        Path(argv[4]).write_text(json.dumps({"format": 1, "text": "OMNI 42", "confidence": 0.9,
                                              "input_sha256": request["input_sha256"]}), encoding="utf8")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(CapabilityError, match="component:ocr"):
        _call(permissions=())
    assert _call() == {"text": "OMNI 42", "confidence": 0.9, "engine": "paddle",
                       "component": "signed-ocr", "version": "1.2"}
    (Path(manager.list()[0]["path"]) / "engine.exe").write_bytes(b"changed")
    with pytest.raises(CapabilityError, match="哈希"):
        _call()


@pytest.mark.parametrize("change", [{"input_sha256": "other"}, {"confidence": -1}, {"format": True},
                                    {"confidence": True}, {"confidence": float("nan")}, {"text": 7}])
def test_broker_rejects_stale_or_invalid_ocr_results(tmp_path, monkeypatch, change):
    manager = _install(tmp_path, b"fixture")
    monkeypatch.setattr(component_runtime, "default_component_manager", lambda: manager)

    calls = []

    def run(argv, **opts):
        calls.append(argv)
        reply = {"format": 1, "text": "OK", "confidence": 1, "input_sha256": hashlib.sha256(_PNG).hexdigest()}
        reply.update(change)
        Path(argv[4]).write_text(json.dumps(reply), encoding="utf8")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(CapabilityError):
        _call()
    assert len(calls) == 1  # A setup failure is not proof that a bad reply was rejected.


def test_signed_cli_runs_as_real_process(tmp_path, monkeypatch):
    # Real native executable, with the user's configured writable runtime data
    # area separate from both the signed package and system TEMP. It checks
    # the actual bytes and the request binding before returning the known answer.
    digest = hashlib.sha256(_PNG).hexdigest()
    source = tmp_path / "receipt.c"
    source.write_text(r'''#include <stdio.h>
#include <stdlib.h>
#include <string.h>
int main(int argc, char **argv) {
    const unsigned char sample[] = {137,80,78,71,13,10,26,10,'f','i','x','t','u','r','e'};
    unsigned char png[64]; char request[4096]; size_t n; FILE *f;
    if (argc != 6 || strcmp(argv[1],"--request") || strcmp(argv[3],"--result") ||
        strcmp(argv[5],"--offline") || getenv("OCR_TEST_SECRET")) return 1;
    if (!(f=fopen("input.png","rb"))) return 2;
    n=fread(png,1,sizeof png,f); fclose(f);
    if (n!=sizeof sample || memcmp(png,sample,n)) return 3;
    if (!(f=fopen("request.json","rb"))) return 4;
    n=fread(request,1,sizeof request-1,f); fclose(f); request[n]=0;
    if (!strstr(request,"EXPECTED_SHA")) return 5;
    if (!(f=fopen("result.json","wb"))) return 6;
    fputs("{\"format\":1,\"text\":\"native receipt\",\"input_sha256\":\"EXPECTED_SHA\"}",f);
    return fclose(f)!=0;
}
'''.replace("EXPECTED_SHA", digest), encoding="ascii")
    target = tmp_path / "engine.exe"
    if os.name == "nt":
        where = Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft Visual Studio/Installer/vswhere.exe"
        if shutil.which("cl") and os.environ.get("INCLUDE"):
            cmd = ["cl", "/nologo", "/TC", source.name, "/Fe:engine.exe"]
        elif where.is_file():
            install = subprocess.check_output([str(where), "-latest", "-products", "*", "-requires",
                "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath"],
                text=True, timeout=15).strip()
            setup = Path(install) / "VC/Auxiliary/Build/vcvars64.bat"
            if not install or not setup.is_file():
                pytest.skip("No native MSVC fixture compiler")
            build = tmp_path / "build-fixture.cmd"
            build.write_text(f'@echo off\ncall "{setup}" >nul || exit /b 1\n'
                             'cl /nologo /TC receipt.c /Fe:engine.exe\n', encoding="mbcs")
            cmd = [os.environ["ComSpec"], "/d", "/c", build.name]
        else:
            pytest.skip("No native MSVC fixture compiler")
    else:
        cc = shutil.which("cc")
        if not cc:
            pytest.skip("No native C fixture compiler")
        cmd = [cc, source.name, "-o", target.name]
    subprocess.run(cmd, cwd=tmp_path, check=True, capture_output=True, timeout=60)
    data_root = tmp_path / "user-data"
    data_root.mkdir()
    monkeypatch.setattr(component_ocr_execution, "portable_data_root", lambda: data_root)
    manager = _install(tmp_path, target.read_bytes())
    monkeypatch.setattr(component_runtime, "default_component_manager", lambda: manager)
    monkeypatch.setenv("OCR_TEST_SECRET", "only-in-host")
    assert _call() == {"text": "native receipt", "confidence": None, "engine": "paddle",
                       "component": "signed-ocr", "version": "1.2"}
    assert list((data_root / ".omnicrawler/cache/ocr-jobs").iterdir()) == []
