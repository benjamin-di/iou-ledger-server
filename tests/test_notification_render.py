"""Wire-size and whole-item guarantees for catch-up digests."""

import json
from dataclasses import replace

import httpx
import pytest

from iou_ledger import notifier
from iou_ledger.models import GroupRecord
from iou_ledger.notifier import _DigestItem, _render_request

_LIMIT = 5 * 1024 * 1024
_ITEM = _DigestItem(
    category="expense",
    date="2026-01-01",
    actor_id="alice",
    title='Dinner <&> "\\餐"',
    detail="Added by Alice",
    amount_text="EUR 1.00",
    delta_text="-EUR 1.00",
    delta_minor=-100,
    currency="EUR",
)


def _render(
    items: list[_DigestItem], *, sub: str = "sub-bob", url: str = "https://split.example.test"
) -> bytes:
    return _render_request(
        group=GroupRecord(id="demo-group", name="Demo Group", created_at="2026-01-01T00:00:00Z"),
        items=items,
        balances={"EUR": -100 * len(items), "JPY": 100, "USD": 100, "HKD": 100, "KWD": -100},
        acting_party="bob",
        recipient_person_id="bob",
        names={"alice": "Alice"},
        public_url=url,
        person_sub=sub,
        item_key=f"split:demo-group:1-{len(items)}",
    )


def test_publish_limit_includes_the_entire_utf8_envelope() -> None:
    # Pad each title in both formats. One extra ASCII byte in the recipient
    # identity changes the request size without changing any rendered text.
    n = 2000
    items = [replace(_ITEM, title=f"Line {i}: {_ITEM.title}" + "餐" * 300) for i in range(n)]
    space = _LIMIT - len(_render(items))
    assert space > 0
    width, extra = divmod(space // 2, n)
    for i, item in enumerate(items):
        items[i] = replace(item, title=item.title + "x" * (width + int(i < extra)))
    sub = "sub-bob" + "x" * (space % 2)
    exact = _render(items, sub=sub)
    assert len(exact) == _LIMIT
    full = json.loads(exact)
    assert full["body_html"].count("<tr>") == n
    assert full["rendered_md"].count("- **") == n
    assert exact == httpx.Request("POST", "https://split.example.test", json=full).content

    short = _render(items, sub=sub + "x")
    assert len(short) < _LIMIT
    preview = json.loads(short)
    assert preview["n_new"] == n
    assert preview["subject"] == full["subject"]
    assert "-EUR 2,000.00 net" in preview["subject"]
    assert preview["header"] == full["header"]
    assert preview["footer"] == full["footer"]
    assert (
        preview["footer"]["extra_links"][0]["url"] == "https://split.example.test/groups/demo-group"
    )
    assert preview["body_html"].count("<tr>") == 50
    assert preview["rendered_md"].count("- **") == 50
    assert "&lt;&amp;&gt;" in preview["body_html"]
    for part in (preview["body_html"], preview["rendered_md"]):
        assert "Showing 50 of 2000 updates" in part
        assert "Line 49:" in part and "Line 50:" not in part
        assert "You owe EUR 2,000.00" in part
        assert "You are owed JPY 100" in part
        assert "You owe KWD 0.100" in part


def test_preview_reduces_until_whole_items_fit_without_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exercise the same fallback with a smaller receiver budget.
    items = [_ITEM] * 60
    monkeypatch.setattr(notifier, "_MAX_PUBLISH_BYTES", 4096)
    raw = _render(items, url="")
    assert len(raw) <= 4096
    message = json.loads(raw)
    shown = message["body_html"].count("<tr>")
    assert 0 < shown < 50
    assert message["rendered_md"].count("- **") == shown
    assert message["footer"]["extra_links"] == []
    for part in (message["body_html"], message["rendered_md"]):
        assert f"Showing {shown} of 60 updates" in part
        assert "Open the group in Split" in part
        assert "/groups/" not in part

    # A single unusually large detail can exhaust the remaining budget.
    first = replace(_ITEM, detail="&" * 1000)
    summary = json.loads(_render([first, _ITEM], url=""))
    for part in (summary["body_html"], summary["rendered_md"]):
        assert "Showing 0 of 2 updates" in part
        assert "You owe EUR 2.00" in part
        assert "Dinner" not in part

    monkeypatch.setattr(notifier, "_MAX_PUBLISH_BYTES", 10)
    with pytest.raises(ValueError) as exc:
        _render(items, url="")
    assert "Dinner" not in str(exc.value)
