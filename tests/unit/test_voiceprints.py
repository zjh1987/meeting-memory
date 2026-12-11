import pytest

from app.services import voiceprints


def _add_profile(conn, name, vector):
    cursor = conn.execute(
        "INSERT INTO speaker_profile (name, embedding, sample_count,"
        " created_at, updated_at) VALUES (?,?,?,?,?)",
        (name, voiceprints._pack(voiceprints.normalize(vector)), 1,
         "2026-12-11 10:00:00", "2026-12-11 10:00:00"))
    return int(cursor.lastrowid)


def test_normalize_and_cosine():
    unit = voiceprints.normalize([3, 4])
    assert unit == pytest.approx([0.6, 0.8])
    assert voiceprints.cosine(unit, unit) == pytest.approx(1.0)
    assert voiceprints.cosine(unit, voiceprints.normalize([4, -3])) == pytest.approx(0.0)
    assert voiceprints.normalize([0, 0]) == [0.0, 0.0]


def test_identify_matches_closest_and_keeps_names_unique(conn):
    _add_profile(conn, "张敏", [1, 0, 0])
    _add_profile(conn, "李工", [0, 1, 0])
    centers = {
        0: [0.98, 0.02, 0.0],
        1: [0.96, 0.05, 0.0],
        2: [0.0, 0.99, 0.01],
    }
    matched = voiceprints.identify(conn, centers)
    assert matched == {0: "张敏", 2: "李工"}


def test_identify_respects_threshold_and_switch(conn):
    _add_profile(conn, "张敏", [1, 0, 0])
    assert voiceprints.identify(conn, {0: [0.4, 0.9, 0.0]}) == {}
    assert voiceprints.identify(
        conn, {0: [0.4, 0.9, 0.0]}, threshold=0.3) == {0: "张敏"}

    voiceprints.save_settings(conn, {"enabled": False, "threshold": 0.5})
    assert voiceprints.identify(conn, {0: [1.0, 0.0, 0.0]}) == {}


def test_settings_roundtrip(conn):
    assert voiceprints.get_settings(conn)["enabled"] is True
    saved = voiceprints.save_settings(conn, {"enabled": False,
                                             "threshold": 0.68})
    assert saved == {"enabled": False, "threshold": 0.68}
    assert voiceprints.get_settings(conn) == saved


def test_profile_crud_and_samples(conn, cfg, monkeypatch, tmp_path):
    pid = voiceprints.create_profile(conn, "张敏")
    with pytest.raises(ValueError):
        voiceprints.create_profile(conn, "张敏")
    voiceprints.rename_profile(conn, pid, "张敏（产品）")

    src = tmp_path / "sample.m4a"
    src.write_bytes(b"fake-audio")
    wav = tmp_path / "sample.16k.wav"
    wav.write_bytes(b"fake-wav")
    monkeypatch.setattr("app.pipeline.media.to_wav",
                        lambda source, target: wav)
    monkeypatch.setattr("app.pipeline.media.wav_duration_sec",
                        lambda path: 5.5)
    monkeypatch.setattr(voiceprints, "extract_embedding",
                        lambda cfg_arg, options, path: [1.0, 0.0, 0.0])

    sample = voiceprints.add_sample(conn, cfg, {}, pid, src, ".m4a")
    assert sample["duration_sec"] == 5.5
    assert not src.exists()

    rows = voiceprints.list_profiles(conn)
    assert rows == [{"id": pid, "name": "张敏（产品）", "sample_count": 1,
                     "created_by": None, "duration_sec": 5.5,
                     "updated_at": rows[0]["updated_at"]}]
    profile = conn.execute(
        "SELECT embedding FROM speaker_profile WHERE id=?", (pid,)).fetchone()
    assert voiceprints._unpack(profile["embedding"]) == pytest.approx(
        [1.0, 0.0, 0.0])

    sample_id = conn.execute(
        "SELECT id FROM speaker_sample WHERE profile_id=?",
        (pid,)).fetchone()["id"]
    assert voiceprints.delete_sample(conn, cfg, pid, sample_id) is True
    assert conn.execute(
        "SELECT sample_count FROM speaker_profile WHERE id=?",
        (pid,)).fetchone()["sample_count"] == 0

    assert voiceprints.remove_profile(conn, cfg, pid) is True
    assert voiceprints.list_profiles(conn) == []
    assert not (cfg.data_dir / "voiceprints" / str(pid)).exists()


def test_short_sample_is_rejected(conn, cfg, monkeypatch, tmp_path):
    pid = voiceprints.create_profile(conn, "张敏")
    src = tmp_path / "short.wav"
    src.write_bytes(b"fake")
    monkeypatch.setattr("app.pipeline.media.to_wav",
                        lambda source, target: target)
    monkeypatch.setattr("app.pipeline.media.wav_duration_sec",
                        lambda path: 0.3)
    with pytest.raises(ValueError):
        voiceprints.add_sample(conn, cfg, {}, pid, src, ".wav")
    assert src.exists()
