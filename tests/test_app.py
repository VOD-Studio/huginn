from datetime import datetime, timezone
from types import SimpleNamespace

from huginn.app import message_text, render_draft, split_text
from huginn.store import Draft


def msg(**kw):
    base = dict(photo=(), video=None, animation=None, voice=None, video_note=None, audio=None,
                document=None, poll=None, text=None, caption=None, forward_origin=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_message_text_variants():
    assert message_text(msg(text=" 你好 ")) == "你好"
    assert message_text(msg()) is None  # e.g. a sticker
    assert message_text(msg(photo=(1,), caption="截图")) == "[图片] 截图"
    assert message_text(msg(document=SimpleNamespace(file_name="log.txt"))) == "[文件 log.txt]"
    assert message_text(msg(document=SimpleNamespace(file_name=None))) == "[文件]"
    fwd = msg(text="hi", forward_origin=object())
    assert message_text(fwd) == "[转发] hi"
    assert message_text(fwd, mark_forward=False) == "hi"


def test_split_text():
    text = "\n".join(["a" * 10] * 100)
    parts = split_text(text, 105)
    assert all(len(p) <= 105 for p in parts)
    assert "\n".join(parts) == text


def test_render_draft_escapes_and_truncates():
    d = Draft(1, 1, "[vpn] <b>坏了</b>", "x & y\n" + "z" * 4000, ["bug"], "pending", None, None)
    out = render_draft(d, "<i>note</i>")
    assert "&lt;b&gt;坏了&lt;/b&gt;" in out
    assert "x &amp; y" in out
    assert "预览已截断" in out
    assert out.endswith("<i>note</i>")
