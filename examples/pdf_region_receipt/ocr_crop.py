"""Preview one trusted local PDF crop; optional offline English OCR only with a pinned approval."""
from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import selectors
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from time import monotonic

from inspect_region import BlockedError, _archive, _local_root, local, read, require, sha

# This optional example is restricted to one observed Linux build. No PATH lookup,
# executable/config selection, automatic install, alternate model or network fallback.
_DATA = "/usr/share/tesseract-ocr/5/tessdata"
_PINS = {
    "/usr/bin/pdfinfo": "a1a371340d7b76e7d501da9136cc9256dfdb9cbdf09300520d7a3b4465343e67",
    "/usr/bin/pdfimages": "213eba4a36ef021f49a0abc94292a7566baba8dfafef5017467166d9f06074f5",
    "/usr/bin/pdftotext": "7fe3559cac3ba61dd93650a1ba90499b9fc488184ef8d0f2f1305ddf52c0378b",
    "/usr/bin/pdftoppm": "f22d753dfb4c31c9f0198d608982dac5b06a3c5d9a08d7d9bf0c6004f08a1a56",
    "/usr/bin/tesseract": "74b76a5b994adcc18be362bf64ed5118082b2401d5d9a35242e92fc4c62e2b4b",
    _DATA + "/eng.traineddata": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
}
_ENV = {"PATH": "/usr/bin", "LANG": "C", "LC_ALL": "C", "HOME": "/dev/null",
        "TMPDIR": "/dev/null", "XDG_CONFIG_HOME": "/dev/null", "XDG_CACHE_HOME": "/dev/null",
        "OMP_THREAD_LIMIT": "1", "OMP_NUM_THREADS": "1"}
_FLAGS = {"scope": "local_poppler_crop_only", "source_authenticated": False, "text_replaced": False}
_CACHE = b"Fontconfig error: No writable cache directories"


def _tools():
    require(sys.platform == "linux", "unsupported_platform")
    versions = {}
    for name, digest in _PINS.items():
        path = Path(name)
        _local_root(path.parent)
        stamp = local(path, 6 << 20)
        require(all(not p.lstat().st_mode & 0o022 for p in (path, *path.parents)), "untrusted_tools")
        read(path, 6 << 20, digest, stamp)
        versions[name] = stamp
    return versions


def _allowed_stderr(tool, stderr):
    # The drained pipe buffer is a bytearray; split bytes so the lines are hashable.
    return not stderr or (tool in {"pdftoppm", "pdftotext"} and set(bytes(stderr).splitlines()) == {_CACHE})


def _run(tool, options, payload, limit, stop):
    """One fixed child, bounded pipes. No caller-selected flags/paths or inherited environment."""
    exe = "/usr/bin/" + tool
    require(exe in _PINS and len(payload) <= 8 << 20 and 0 < limit <= 1 << 20, "invalid_tool")
    deadline = min(stop, monotonic() + 4)
    require(monotonic() < deadline, "time_budget")
    out, err = bytearray(), bytearray()
    with subprocess.Popen([exe, *options], shell=False, cwd="/", env=_ENV, close_fds=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            with selectors.DefaultSelector() as queue:
                for stream in (child.stdin, child.stdout, child.stderr):
                    if stream is None:
                        raise BlockedError("pipe_unavailable")
                    os.set_blocking(stream.fileno(), False)
                    mode = selectors.EVENT_WRITE if stream is child.stdin else selectors.EVENT_READ
                    queue.register(stream, mode)
                pos = 0
                while queue.get_map():
                    remain = deadline - monotonic()
                    require(remain > 0, "time_budget")
                    for key, _ in queue.select(remain):
                        if key.fileobj is child.stdin:
                            pos += os.write(key.fd, payload[pos:pos+4096])
                            if pos == len(payload):
                                queue.unregister(key.fd)
                                key.fileobj.close()
                            continue
                        chunk = os.read(key.fd, 8192)
                        if not chunk:
                            queue.unregister(key.fd)
                            continue
                        dest, cap = (out, limit) if key.fileobj is child.stdout else (err, 16384)
                        require(len(dest) + len(chunk) <= cap, "tool_output_limit")
                        dest.extend(chunk)
            require(child.wait(timeout=max(0.001, deadline-monotonic())) == 0, "tool_failed")
        finally:
            if child.poll() is None:
                child.kill()
    require(monotonic() < deadline, "time_budget")
    require(_allowed_stderr(tool, err), "tool_diagnostic")
    return bytes(out)


def _metadata(blob, page, selection, stop):
    report = _run("pdfinfo", [*selection, "-box", "-"], blob, 16384, stop).decode("utf-8")

    def value(field):
        rows = re.findall(r"^" + field + r":[ \t]+([^\n]*)$", report, re.MULTILINE)
        require(len(rows) == 1, "ambiguous_metadata")
        return rows[0]

    require(value("Encrypted") == value("JavaScript") == "no" and value("Form") == "none"
            and page <= int(value("Pages")) <= 32, "unsupported_document")
    prefix = rf"Page +{page} +"
    require(value(prefix+"rot") == "0", "unsupported_rotation")
    media = value(prefix+"MediaBox").split()
    require(len(media) == 4 and media == value(prefix+"CropBox").split()
            and media[:2] == ["0.00", "0.00"], "unsupported_extent")
    width, height = map(float, media[2:])
    require(width.is_integer() and height.is_integer() and 0 < width <= 1600 and 0 < height <= 1600
            and width * height * 4 <= 2500000, "unsupported_extent")
    extent = re.fullmatch(r"([0-9]+) x ([0-9]+) pts(?: \([^)]+\))?", value(prefix+"size"))
    require(extent is not None and (int(extent[1]), int(extent[2])) == (width, height), "inconsistent_extent")
    rows = _run("pdfimages", [*selection, "-list", "-"], blob, 8192, stop).splitlines()
    require(len(rows) == 3, "not_single_image")
    image = rows[2].split()
    require(len(image) >= 5 and int(image[0]) == page and image[2] == b"image", "not_single_image")
    iw, ih = map(int, image[3:5])
    require(0 < iw <= 4096 and 0 < ih <= 4096 and iw*ih <= 8000000, "image_limit")
    return [2*int(width), 2*int(height)]


_DOCTYPE = (b'<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" '
            b'"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">')
_XHTML = "http://www.w3.org/1999/xhtml"
_META = ("Subject", "Keywords", "Author", "Creator", "Producer", "CreationDate", "ModDate")


def _bbox_page(raw):
    """Accept only the flat XHTML vocabulary emitted by the pinned pdftotext -bbox."""
    # Never pass the external DOCTYPE (or an alternate declaration) to the XML reader.
    xml = raw.removeprefix(_DOCTYPE)
    require(len(xml) < len(raw) and xml.startswith(b'<html xmlns="http://www.w3.org/1999/xhtml">')
            and b"<!" not in xml and b"<?" not in xml, "unsupported_text")
    try:
        declarations = []
        root = None
        for event, node in ET.iterparse(io.BytesIO(xml), events=("start-ns", "end")):
            if event == "start-ns":
                declarations.append(node)
            else:
                root = node  # The last closing tag is the document element.
        if root is None or declarations != [("", _XHTML)]:
            raise BlockedError("unsupported_text")
    except ET.ParseError as exc:
        raise BlockedError("unsupported_text") from exc

    def element(node, name, attrs=(), *, leaf=False):
        require(node.tag == f"{{{_XHTML}}}{name}" and set(node.attrib) == set(attrs)
                and not (node.tail or "").strip(), "unsupported_text")
        require(not len(node) if leaf else not (node.text or "").strip(), "unsupported_text")

    element(root, "html")
    require(len(root) == 2, "unsupported_text")
    head, body = root
    element(head, "head")
    previous = -1
    for index, field in enumerate(head):
        if index == 0 and field.tag == f"{{{_XHTML}}}title":
            element(field, "title", leaf=True)
            continue
        element(field, "meta", ("name", "content"), leaf=True)
        name = field.attrib["name"]
        require(field.text is None and name in _META and _META.index(name) > previous, "unsupported_text")
        previous = _META.index(name)
    element(body, "body")
    require(len(body) == 1, "unsupported_text")
    doc = body[0]
    element(doc, "doc")
    require(len(doc) == 1, "unsupported_text")
    page = doc[0]
    element(page, "page", ("width", "height"))
    require(0 < len(page) <= 10000, "missing_native")
    for word in page:
        element(word, "word", ("xMin", "yMin", "xMax", "yMax"), leaf=True)
        require((word.text or "").strip(), "unsupported_text")
    return page


def _native(blob, selection, size, box, stop):
    # Only Poppler's own top-left 144 dpi grid is supported. Do not infer PDFium equivalence.
    raw = _run("pdftotext", [*selection, "-bbox", "-enc", "UTF-8", "-", "-"], blob, 512 << 10, stop)
    page = _bbox_page(raw)
    require([2*float(page.attrib[k]) for k in ("width", "height")] == size, "inconsistent_extent")
    lft, top, right, bottom = box
    for word in page:
        a, b, c, d = (2*float(word.attrib[key]) for key in ("xMin", "yMin", "xMax", "yMax"))
        require(all(map(math.isfinite, (a,b,c,d))) and 0 <= a < c <= size[0] and 0 <= b < d <= size[1],
                "unsupported_text")
        require(c <= lft or right <= a or d <= top or bottom <= b, "native_overlap")
    return sha(raw)


def observe(workspace, run, filename, digest, manifest_sha, page, box, *, approve=False, approval=None):
    """Preview by default. An approval pins the displayed observation, not an operator's identity."""
    require(type(approve) is bool and ((approve and isinstance(approval, str)
            and re.fullmatch("[a-f0-9]{64}", approval)) or (not approve and approval is None)), "approval_required")
    require(type(box) in (tuple, list) and len(box) == 4 and all(type(v) is int for v in box), "bad_box")
    box = tuple(box)
    x, y, right, bottom = box
    width, height = right-x, bottom-y
    require(0 <= x < right <= 3200 and 0 <= y < bottom <= 3200 and width * height <= 500000, "bad_box")
    with _archive(workspace, run, filename, digest, manifest_sha, page, 144) as (blob, facts, stop, verify):
        versions = _tools()
        selection = ["-f", str(page), "-l", str(page)]
        size = _metadata(blob, page, selection, stop)
        require(right <= size[0] and bottom <= size[1] and width*height*5 < size[0]*size[1]*3, "bad_box")
        native = _native(blob, selection, size, box, stop)
        header = f"P5\n{width} {height}\n255\n".encode()
        length = len(header) + width*height
        pgm = _run("pdftoppm", [*selection, "-singlefile", "-r", "144", "-x", str(x), "-y", str(y),
                                "-W", str(width), "-H", str(height), "-gray", "-"], blob, length, stop)
        require(len(pgm) == length and pgm.startswith(header), "malformed_crop")
        pixels = pgm[len(header):]
        require(min(pixels) < max(pixels), "uniform_crop")
        result = {**_FLAGS, **facts, "profile": "explicit-crop-eng-v1", "page": page, "dpi": 144,
                  "frame": "top_left_exclusive", "pixel_box": list(box), "full_pixels": size,
                  "crop_pixels": [width, height], "pgm_bytes": length, "pgm_sha256": sha(pgm),
                  "protected_native_sha256": native, "raster_sha256": sha(pixels),
                  "renderer": "poppler 25.03.0", "engine": "tesseract 5.5.0 eng",
                  "tool_sha256": {Path(name).name: s for name, s in _PINS.items()}}
        key = sha(json.dumps(result, sort_keys=True, separators=(",", ":")).encode("ascii"))
        result["approval_sha256"] = key
        if approve:
            require(approval == key, "approval_mismatch")
            verify()
            require(_tools() == versions, "changed_tools")
            raw = _run("tesseract", ["stdin", "stdout", "--tessdata-dir", _DATA, "-l", "eng",
                                     "--psm", "7", "--dpi", "144"], pgm, 2048, stop)
            text = raw.decode("utf-8").removesuffix("\n")
            require(text.strip() and text.isprintable(), "unusable_text")
            require(_native(blob, selection, size, box, stop) == native, "native_mismatch")
            result.update(text=text, status="local_crop_ocr", ocr_executed=True)
        else:
            result.update(status="awaiting_crop_approval", ocr_executed=False)
        require(_tools() == versions, "changed_tools")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for option in ("workspace", "run", "filename", "sha256", "manifest-sha256"):
        parser.add_argument("--" + option, required=True)
    parser.add_argument("--page", required=True, type=int)
    parser.add_argument("--box", required=True, type=int, nargs=4, metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"))
    parser.add_argument("--approve-local-ocr", action="store_true")
    parser.add_argument("--approval-sha256")
    options = [arg.partition("=")[0] for arg in sys.argv[1:] if arg.startswith("--")]
    if len(options) != len(set(options)):
        parser.error("each selector must appear only once")
    args = parser.parse_args()
    try:
        output = observe(args.workspace, args.run, args.filename, args.sha256, args.manifest_sha256,
                         args.page, args.box, approve=args.approve_local_ocr, approval=args.approval_sha256)
    except Exception as exc:  # noqa: BLE001 - never reveal paths, native text, partial OCR or tool diagnostics.
        reason = str(exc) if isinstance(exc, BlockedError) else "unsupported_or_detached"
        print(json.dumps({**_FLAGS, "status": "needs_review", "reason": reason}))
        return 2
    print(json.dumps(output, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
