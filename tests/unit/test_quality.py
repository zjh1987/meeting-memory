from app.pipeline import quality


def _segments(*texts):
    return [{"text": text} for text in texts]


def test_short_transcript_is_skipped():
    skipped, reason = quality.analyze(_segments("好的", "收到，下周再说。"))
    assert skipped is True
    assert "少于 50" in reason


def test_no_chinese_counts_as_short():
    skipped, reason = quality.analyze(_segments("hello world, this is a test."))
    assert skipped is True
    assert "少于 50" in reason


def test_fillers_only_is_not_meaningful():
    text = "嗯嗯，这个这个，那个那个，然后就是，对，好的，谢谢。"
    skipped, reason = quality.analyze(_segments(text * 3))
    assert skipped is True
    assert "实质性内容" in reason


def test_repeated_single_character_is_not_meaningful():
    skipped, reason = quality.analyze(_segments("会" * 60))
    assert skipped is True
    assert "实质性内容" in reason


def test_normal_transcript_passes():
    segments = _segments(
        "今天主要过一下三季度的项目进度，以及年底前需要完成的几项工作。",
        "数据同步接口在高峰期会丢数据，需要对方在月底前给出排期和修复方案。",
        "张敏负责整理问题清单，下周一下班前发到项目群里同步给所有人。",
    )
    skipped, reason = quality.analyze(segments)
    assert skipped is False
    assert reason == ""
