"""声纹库：登记发言人样本，并把转写得到的说话人聚类映射为姓名。

特征使用 FunASR 自带的 CAM++ 模型（与转写时的 spk 模型同一目录），
每段样本提取 192 维向量，登记时取归一化均值作为该人的声纹中心；
转写后用每个说话人聚类的中心做余弦相似度匹配。
"""

import math
import shutil
import traceback
import uuid
from array import array
from datetime import datetime
from pathlib import Path

from app.config import Config
from app.pipeline import media
from app.providers.errors import ProviderError

DEFAULT_THRESHOLD = 0.55
MIN_SAMPLE_SEC = 1.0
MAX_SAMPLE_SEC = 120.0
SETTING_ENABLED = "speaker_match_enabled"
SETTING_THRESHOLD = "speaker_match_threshold"

_EMBEDDERS: dict[tuple[str, str], object] = {}

PASSAGE_TITLE = "声纹登记朗读文本"
PASSAGE_TEXT = (
    "在清晨的阳光下，我们沿着河边慢慢走着，聊起最近的工作和生活。"
    "天气不冷不热，远处传来孩子们的笑声，大家的心情都很轻松。"
    "声音是每个人独有的名片。无论是会议室里的讨论，还是电话中的问候，"
    "熟悉的声音总能让人立刻想起对方。现在，请用平时说话的语速和音量，"
    "把这段话自然、完整、清楚地读一遍。"
)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize(vector) -> list[float]:
    values = [float(item) for item in vector]
    norm = math.sqrt(sum(value * value for value in values))
    if norm <= 1e-9:
        return [0.0] * len(values)
    return [value / norm for value in values]


def cosine(left, right) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    return sum(a * b for a, b in zip(left, right))


def _pack(vector) -> bytes:
    return array("f", [float(item) for item in vector]).tobytes()


def _unpack(blob) -> list[float]:
    values = array("f")
    values.frombytes(blob)
    return list(values)


def _centroid(vectors: list[list[float]]) -> list[float]:
    vectors = [normalize(item) for item in vectors if item]
    if not vectors:
        return []
    total = [0.0] * len(vectors[0])
    for vector in vectors:
        for index, value in enumerate(vector):
            total[index] += value
    return normalize(total)


def _load_embedder(cfg: Config, asr_settings: dict | None):
    options = asr_settings or {}
    model_dir = Path(options.get("model_dir", cfg.funasr_model_dir))
    device = options.get("device", cfg.funasr_device)
    spk_dir = model_dir / "spk"
    if not spk_dir.exists():
        raise ProviderError("voiceprint_unavailable",
                            f"声纹模型缺失：{spk_dir}")
    key = (str(spk_dir), device)
    model = _EMBEDDERS.get(key)
    if model is None:
        try:
            from funasr import AutoModel
        except ImportError as exc:
            raise ProviderError(
                "voiceprint_unavailable",
                "未安装 funasr，请先部署 ASR 依赖") from exc
        model = AutoModel(model=str(spk_dir), device=device,
                          disable_update=True)
        _EMBEDDERS[key] = model
    return model


def extract_embedding(cfg: Config, asr_settings: dict | None,
                      wav_path: Path) -> list[float]:
    """从 16k 单声道 wav 提取归一化声纹向量。"""
    model = _load_embedder(cfg, asr_settings)
    try:
        result = model.generate(input=str(wav_path))
    except Exception as exc:
        traceback.print_exc()
        raise ProviderError("voiceprint_failed",
                            f"声纹提取失败：{exc}") from exc
    if not result or "spk_embedding" not in result[0]:
        raise ProviderError("voiceprint_failed", "未能提取声纹特征")
    tensor = result[0]["spk_embedding"]
    vector = tensor.detach().cpu().numpy().reshape(-1).tolist()
    return normalize(vector)


def _refresh_profile(conn, profile_id: int) -> None:
    rows = conn.execute(
        "SELECT embedding FROM speaker_sample WHERE profile_id=?",
        (profile_id,)).fetchall()
    center = _centroid([_unpack(row["embedding"]) for row in rows])
    conn.execute(
        "UPDATE speaker_profile SET embedding=?, sample_count=?, updated_at=?"
        " WHERE id=?",
        (_pack(center) if center else None, len(rows), _now(), profile_id))


def _samples_dir(cfg: Config, profile_id: int) -> Path:
    path = cfg.data_dir / "voiceprints" / str(profile_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


def create_profile(conn, name: str, created_by: int | None = None) -> int:
    clean = (name or "").strip()
    if not clean:
        raise ValueError("姓名不能为空")
    if len(clean) > 40:
        raise ValueError("姓名不能超过 40 个字符")
    exists = conn.execute("SELECT 1 FROM speaker_profile WHERE name=?",
                          (clean,)).fetchone()
    if exists:
        raise ValueError(f"声纹库中已有“{clean}”")
    cursor = conn.execute(
        "INSERT INTO speaker_profile (name, sample_count, created_by,"
        " created_at, updated_at) VALUES (?, 0, ?, ?, ?)",
        (clean, created_by, _now(), _now()))
    return int(cursor.lastrowid)


def rename_profile(conn, profile_id: int, name: str) -> None:
    clean = (name or "").strip()
    if not clean:
        raise ValueError("姓名不能为空")
    exists = conn.execute(
        "SELECT 1 FROM speaker_profile WHERE name=? AND id<>?",
        (clean, profile_id)).fetchone()
    if exists:
        raise ValueError(f"声纹库中已有“{clean}”")
    conn.execute("UPDATE speaker_profile SET name=?, updated_at=? WHERE id=?",
                 (clean, _now(), profile_id))


def list_profiles(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT p.id, p.name, p.sample_count, p.created_by, p.updated_at,"
        " COALESCE(SUM(s.duration_sec), 0) AS duration_sec"
        " FROM speaker_profile p"
        " LEFT JOIN speaker_sample s ON s.profile_id=p.id"
        " GROUP BY p.id ORDER BY p.name").fetchall()
    return [{
        "id": row["id"],
        "name": row["name"],
        "sample_count": row["sample_count"],
        "created_by": row["created_by"],
        "duration_sec": round(float(row["duration_sec"] or 0), 1),
        "updated_at": row["updated_at"],
    } for row in rows]


def add_sample(conn, cfg: Config, asr_settings: dict | None,
               profile_id: int, src_path: Path, ext: str) -> dict:
    """把临时音频登记为某个人的一段样本，返回样本信息。"""
    profile = conn.execute("SELECT 1 FROM speaker_profile WHERE id=?",
                           (profile_id,)).fetchone()
    if profile is None:
        raise ValueError("声纹不存在")
    count = conn.execute(
        "SELECT COUNT(*) AS n FROM speaker_sample WHERE profile_id=?",
        (profile_id,)).fetchone()["n"]
    if count >= 10:
        raise ValueError("每个人最多登记 10 段声音样本")
    work_dir = _samples_dir(cfg, profile_id)
    target = work_dir / f"{uuid.uuid4().hex[:16]}{ext}"
    wav = cfg.data_dir / "voiceprints" / f".{uuid.uuid4().hex[:16]}.16k.wav"
    try:
        media.to_wav(src_path, wav)
        duration = media.wav_duration_sec(wav)
        if duration < MIN_SAMPLE_SEC:
            raise ValueError("样本太短，请录制至少 1 秒的清晰语音")
        if duration > MAX_SAMPLE_SEC:
            raise ValueError(f"样本超过 {MAX_SAMPLE_SEC:.0f} 秒，"
                             "请截取其中一段清晰单人语音")
        embedding = extract_embedding(cfg, asr_settings, wav)
    finally:
        wav.unlink(missing_ok=True)
    shutil.move(str(src_path), str(target))
    conn.execute(
        "INSERT INTO speaker_sample (profile_id, audio_filename,"
        " duration_sec, embedding, created_at) VALUES (?,?,?,?,?)",
        (profile_id, target.name, duration, _pack(embedding), _now()))
    _refresh_profile(conn, profile_id)
    return {"profile_id": profile_id, "filename": target.name,
            "duration_sec": round(duration, 1)}


def delete_sample(conn, cfg: Config, profile_id: int, sample_id: int) -> bool:
    row = conn.execute(
        "SELECT audio_filename FROM speaker_sample WHERE id=? AND profile_id=?",
        (sample_id, profile_id)).fetchone()
    if row is None:
        return False
    conn.execute("DELETE FROM speaker_sample WHERE id=?", (sample_id,))
    (_samples_dir(cfg, profile_id) / row["audio_filename"]).unlink(
        missing_ok=True)
    _refresh_profile(conn, profile_id)
    return True


def get_settings(conn) -> dict:
    rows = conn.execute(
        "SELECT key, value FROM app_setting WHERE key IN (?,?)",
        (SETTING_ENABLED, SETTING_THRESHOLD)).fetchall()
    raw = {row["key"]: row["value"] for row in rows}
    threshold = DEFAULT_THRESHOLD
    try:
        threshold = float(raw.get(SETTING_THRESHOLD, DEFAULT_THRESHOLD))
    except (TypeError, ValueError):
        pass
    return {"enabled": raw.get(SETTING_ENABLED, "1") != "0",
            "threshold": min(max(threshold, 0.0), 1.0)}


def save_settings(conn, data: dict) -> dict:
    enabled = bool(data.get("enabled", True))
    try:
        threshold = float(data.get("threshold", DEFAULT_THRESHOLD))
    except (TypeError, ValueError) as exc:
        raise ValueError("匹配阈值必须是 0 到 1 之间的数字") from exc
    threshold = min(max(threshold, 0.0), 1.0)
    values = {SETTING_ENABLED: "1" if enabled else "0",
              SETTING_THRESHOLD: f"{threshold:.2f}"}
    for key, value in values.items():
        conn.execute(
            "INSERT INTO app_setting (key, value, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
            " updated_at=excluded.updated_at", (key, value, _now()))
    return get_settings(conn)


def identify(conn, centers: dict[int, list[float]],
             threshold: float | None = None) -> dict[int, str]:
    """把聚类中心匹配到已登记姓名；同一姓名只分配给最相似的一个聚类。"""
    options = get_settings(conn)
    if not options["enabled"]:
        return {}
    limit = options["threshold"] if threshold is None else threshold
    rows = conn.execute(
        "SELECT name, embedding FROM speaker_profile"
        " WHERE embedding IS NOT NULL").fetchall()
    if not rows or not centers:
        return {}
    profiles = [(row["name"], _unpack(row["embedding"])) for row in rows]
    candidates = []
    for spk, center in centers.items():
        unit = normalize(center)
        for name, embedding in profiles:
            candidates.append((cosine(unit, embedding), int(spk), name))
    candidates.sort(reverse=True)
    matched: dict[int, str] = {}
    used_names: set[str] = set()
    for score, spk, name in candidates:
        if score < limit:
            break
        if spk in matched or name in used_names:
            continue
        matched[spk] = name
        used_names.add(name)
    return matched


def remove_profile(conn, cfg: Config, profile_id: int) -> bool:
    row = conn.execute("SELECT 1 FROM speaker_profile WHERE id=?",
                       (profile_id,)).fetchone()
    if row is None:
        return False
    conn.execute("DELETE FROM speaker_profile WHERE id=?", (profile_id,))
    shutil.rmtree(_samples_dir(cfg, profile_id), ignore_errors=True)
    return True
