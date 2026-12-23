"""Request-path ref guard: a leaked store-form text_ref / image_ref content
part must be repaired to live form at the wire chokepoint (_openai_client.
_repair_ref_parts, called from Completions.create) instead of 400-ing at the
provider. Modelled on tests/test_session_textrefs.py: bare test_* functions,
isolated NX_HOME/NX_SESSIONS_DIR tempdir, NX_ENV_FILE=/dev/null."""
import os
import sys
import tempfile

import nx._openai_client as oc
from nx import _sessions_fs as fs

_T = tempfile.mkdtemp(prefix="nx-refguard-")
os.environ["NX_HOME"] = _T
os.environ["NX_SESSIONS_DIR"] = os.path.join(_T, "sessions")
os.environ["NX_ENV_FILE"] = "/dev/null"
for k in list(os.environ):
    if k.startswith("NX_") and k not in (
            "NX_HOME", "NX_SESSIONS_DIR", "NX_ENV_FILE"):
        del os.environ[k]


def _ref_part(text):
    ref = fs._text_to_ref(text)
    assert ref is not None
    return ref


def test_text_ref_with_sidecar_restored_to_full_text():
    full = "X" * 70000 + "END"
    msgs = [{"role": "user",
             "content": [{"type": "text_ref", **_ref_part(full)}]}]
    out = oc._repair_ref_parts(msgs)
    part = out[0]["content"][0]
    assert part == {"type": "text", "text": full}


def test_text_ref_missing_sidecar_degrades_to_preview():
    ref = _ref_part("Y" * 70000)
    os.remove(os.path.join(fs._textrefs_dir(), ref["sha256"] + ".txt"))
    msgs = [{"role": "user", "content": [dict(ref)]}]
    out = oc._repair_ref_parts(msgs)  # must not raise
    part = out[0]["content"][0]
    assert part["type"] == "text"
    assert part["text"].startswith("Y" * 100)  # the 512-char preview survived
    assert "[payload missing from session store]" in part["text"]


def test_no_ref_parts_identity_unchanged():
    msgs = [
        {"role": "system", "content": "be good"},
        {"role": "user", "content": [
            {"type": "text", "text": "hello"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]},
    ]
    out = oc._repair_ref_parts(msgs)
    assert out is msgs


def test_no_text_ref_type_remains_after_guard():
    full = "Z" * 70000
    ref = _ref_part(full)
    msgs = [
        {"role": "user", "content": [
            {"type": "text", "text": "see attachment"},
            {"type": "text_ref", **ref},
        ]},
    ]
    out = oc._repair_ref_parts(msgs)
    for m in out:
        c = m.get("content")
        if isinstance(c, list):
            for p in c:
                assert p.get("type") != "text_ref"
                assert p.get("type") != "image_ref"


def test_image_ref_repaired_via_sidecar():
    from nx import _images as im
    part = {"type": "image_url",
            "image_url": {"url": "data:image/png;base64,QUJDRA=="}}
    ref = im._data_url_to_ref(dict(part))
    if ref is None:
        return  # skip when image sidecar env unsupported
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": "[image: x.png, 4 bytes]"},
        dict(ref),
    ]}]
    out = oc._repair_ref_parts(msgs)
    p = out[0]["content"][1]
    assert p["type"] == "image_url"
    assert p["image_url"]["url"].startswith("data:image/png;base64,")


def test_hook_present_in_completions_create():
    import inspect
    src = inspect.getsource(oc._Completions.create)
    assert "_repair_ref_parts(messages)" in src


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as e:
                fails += 1
                print(f"FAIL {name}: {e}")
    sys.exit(1 if fails else 0)
