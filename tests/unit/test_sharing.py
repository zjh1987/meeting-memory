import pytest

from app.services import sharing


def test_share_token_roundtrip_and_tamper():
    token, expires = sharing.create_token(
        "secret", "meeting-1", 7, ["summary", "actions"])
    assert expires
    data = sharing.read_token("secret", token)
    assert data["meeting_uid"] == "meeting-1"
    assert data["user_id"] == 7
    assert data["modules"] == ["summary", "actions"]

    assert sharing.read_token("other-secret", token) is None
    assert sharing.read_token("secret", token + "x") is None
    assert sharing.read_token("secret", token, now=data["expires"]) is None


def test_share_token_rejects_unknown_modules():
    token, _ = sharing.create_token("secret", "m", 1, ["bad-module"])
    assert sharing.read_token("secret", token) is None


def test_normalize_modules_filters_dedupes_and_defaults():
    available = ["summary", "actions", "custom:risks", "relations"]
    assert sharing.normalize_modules(
        "summary, actions, summary, unknown", available
    ) == ["summary", "actions"]
    assert sharing.normalize_modules("", available) == available
    assert sharing.normalize_modules(
        "unknown", available, default=False) == []
    assert sharing.normalize_modules(
        ["custom:risks", "bad key", "custom:Risks"], available
    ) == ["custom:risks"]


def test_available_modules_and_export_order():
    ctx = {
        "tmpl": {
            "sections": ["actions", "summary", "custom:risks"],
            "custom_sections": [{"key": "risks", "title": "风险与依赖"}],
        },
        "minutes": {"summary": "摘要内容", "topics": [], "decisions": [],
                    "open_issues": [], "people": []},
        "actions": [{"task": "待办", "owner": "说话人1"}],
        "custom_minutes": {"risks": {"items": [{"text": "风险一"}]}},
        "relations": [{"kind": "topic_repeat"}],
        "transcript": [{"speaker": "说话人1", "text": "内容"}],
    }
    available = sharing.available_modules(ctx)
    assert [item["key"] for item in available] == [
        "actions", "summary", "custom:risks", "relations", "transcript"]
    assert available[2]["label"] == "风险与依赖"

    assert sharing.build_export_sections(
        ctx, ["summary", "custom:risks", "transcript"]
    ) == ["summary", "custom:risks", "transcript"]
    assert sharing.build_export_sections(ctx, ["summary"]) == ["summary"]


def test_export_filename_is_safe():
    assert sharing.export_filename("季度/复盘:会") == "季度-复盘-会-会议纪要.html"
    assert sharing.export_filename("") == "会议纪要-会议纪要.html"
