"""云端语音识别（可选）：火山方舟豆包模型。

短音频优先 Base64 直传 Responses API，避免 Files 上传/处理轮询耗时；
长音频走 Files API。要求模型输出带时间戳的 JSON 句数组。
与大模型增强共用 config.local.json 里的方舟 API Key；失败时由流水线回退本地识别。
"""
from __future__ import annotations

import base64
import json
import re
import time
import uuid
import urllib.error
import urllib.request
from pathlib import Path

from .asr import Transcript, Word
from .ffmpeg_utils import CancelToken
from .llm import get_key, load_local, mask_secret, sanitize, usable_secret

BASE = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_CLOUD_MODEL = "doubao-seed-2-2-turbo-261215"
# Base64 会膨胀约 1/3，保留余量；16k 单声道 WAV 约可覆盖 10 分钟内口播。
DIRECT_UPLOAD_LIMIT = 18 * 1024 * 1024

# 豆包语音（专用 ASR）录音文件识别极速版：一次请求同步返回，无需轮询
FLASH_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/recognize/flash"
FLASH_RESOURCE = "volc.bigasr.auc_turbo"


class CloudASError(RuntimeError):
    pass


def _cloud_model() -> str:
    return (load_local().get("cloud_asr_model") or DEFAULT_CLOUD_MODEL).strip()


def _header_secrets(headers: dict | None) -> list[str]:
    """从请求头里取出真实密钥（Bearer token / X-Api-Key），用于报错脱敏。"""
    out: list[str] = []
    for name, value in (headers or {}).items():
        if name.lower() in ("authorization", "x-api-key"):
            v = str(value).removeprefix("Bearer ").strip()
            if v:
                out.append(v)
    return out


def _request(url: str, *, method: str = "GET", headers: dict | None = None,
             data: bytes | None = None, timeout: int = 120, retries: int = 0) -> dict:
    last: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:300]
            raise CloudASError(
                f"方舟接口返回 {e.code}：{sanitize(detail, _header_secrets(headers))}"
            ) from e
        except (TimeoutError, OSError) as e:
            last = e
            # 只对 GET 轮询等天然幂等请求重试；POST 识别请求不自动重试，避免重复计费。
            if attempt < retries and method.upper() == "GET":
                time.sleep(1.5 * (attempt + 1))
                continue
            hint = "读取超时" if "timed out" in str(e).lower() else "网络连接失败"
            raise CloudASError(
                f"方舟接口{hint}（{timeout}s）：{sanitize(str(e), _header_secrets(headers))}"
            ) from e
        except Exception as e:  # noqa
            raise CloudASError(
                f"方舟接口请求失败：{sanitize(str(e), _header_secrets(headers))}"
            ) from e
    raise CloudASError(f"方舟接口请求失败：{last}")


def _multipart_body(fields: dict, filename: str, content: bytes) -> tuple[bytes, str]:
    boundary = "----autocut" + uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
        "Content-Type: audio/wav\r\n\r\n".encode("utf-8")
    )
    parts.append(content)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), boundary


def _upload(wav: Path, key: str) -> str:
    body, boundary = _multipart_body({"purpose": "user_data"}, wav.name, wav.read_bytes())
    data = _request(
        f"{BASE}/files", method="POST",
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}"},
        data=body, timeout=300,
    )
    file_id = data.get("id")
    if not file_id:
        raise CloudASError("文件上传返回缺少 id")
    for _ in range(60):
        info = _request(f"{BASE}/files/{file_id}",
                        headers={"Authorization": f"Bearer {key}"}, timeout=30, retries=2)
        status = info.get("status")
        if status in ("active", "processed"):
            return file_id
        if status in ("failed", "error"):
            raise CloudASError(f"音频文件处理失败：{status}")
        time.sleep(2)
    raise CloudASError("音频文件处理超时")


def _extract_json_array(text: str) -> list:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    s, e = text.find("["), text.rfind("]")
    if s == -1:
        raise CloudASError("云端返回里找不到 JSON 数组")
    return json.loads(text[s:e + 1])


_INSTRUCTION = (
    "你是专业的语音识别引擎。请转写用户提供的口播音频，并严格遵守："
    "1. 只输出 JSON 数组，每个元素形如 {\"start\": 数字, \"end\": 数字, \"text\": \"…\"}，时间单位为秒；"
    "2. 每个元素是一句语义完整的话，保留自然的中文标点（逗号、句号、问号等）；"
    "不要按固定字数切成短条，不要把一句话从词语中间截断，后续程序会负责字幕分行；"
    "3. 不要输出嗯、啊、呃、哦、哎这类无意义语气词；"
    "4. 按说话顺序排列，时间戳必须对应整句在音频里的真实起止位置，不得编造；"
    "5. 除 JSON 数组外不要输出任何解释性内容。"
)


def transcribe_cloud(wav: Path, duration: float, cancel: CancelToken,
                     on_log=None, model: str | None = None) -> tuple[Transcript, dict]:
    key = get_key()
    if not key:
        raise CloudASError("未配置方舟 API Key")
    use_model = (model or _cloud_model()).strip()
    audio_size = wav.stat().st_size
    if audio_size <= DIRECT_UPLOAD_LIMIT:
        if on_log:
            on_log(f"直接提交音频到方舟识别（{audio_size / 1024 / 1024:.1f}MB，无需先上传文件）…")
        b64 = base64.b64encode(wav.read_bytes()).decode("ascii")
        audio_item = {"type": "input_audio",
                      "audio_url": f"data:audio/wav;base64,{b64}"}
    else:
        if on_log:
            on_log(f"音频较大（{audio_size / 1024 / 1024:.1f}MB），上传到方舟 Files API…")
        file_id = _upload(wav, key)
        audio_item = {"type": "input_audio", "file_id": file_id}
    cancel.check()
    body = {
        "model": use_model,
        "instructions": _INSTRUCTION,
        "input": [{"type": "message", "role": "user", "content": [
            audio_item,
            {"type": "input_text", "text": "请按要求转写并输出 JSON 数组。"},
        ]}],
    }
    data = _request(
        f"{BASE}/responses", method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        data=json.dumps(body).encode("utf-8"), timeout=600,
    )
    content = ""
    for item in data.get("output", []):
        if item.get("type") != "message":
            continue
        for c in item.get("content", []):
            # 方舟不同模型版本返回 text 或 output_text，两种都要认
            if c.get("type") in ("text", "output_text"):
                content += c.get("text", "")
    if not content:
        item_types = [i.get("type") for i in data.get("output", [])]
        content_types = [c.get("type") for i in data.get("output", []) for c in i.get("content", [])]
        raise CloudASError(
            f"方舟返回结构异常，没有识别文本（output 项：{item_types}，内容类型：{content_types}）"
        )
    segments = _extract_json_array(content)

    words: list[Word] = []
    for seg in segments:
        try:
            s, e = float(seg["start"]), float(seg["end"])
            # 标点在这里保留：它是下游自然断句的重要信号，最终上屏前再统一去除
            t = str(seg["text"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if not t:
            continue
        s = max(0.0, min(s, duration))
        e = max(s, min(e, duration))
        words.append(Word(start=s, end=e, text=t))
    if not words:
        raise CloudASError("云端未返回有效识别内容")
    text = "".join(w.text for w in words)
    usage = data.get("usage", {}) or {}
    return Transcript(words=words, text=text, model="cloud:" + use_model), usage


# ---------- 豆包语音：录音文件识别（极速版 / 闲时版，专用 ASR） ----------
IDLE_SUBMIT_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/idle/submit"
IDLE_QUERY_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/idle/query"
IDLE_RESOURCE = "volc.bigasr.auc_idle"


def get_speech_key() -> str:
    # 环境变量（含 .env 加载）优先，其次才是 config.local.json
    import os
    return (usable_secret(os.environ.get("SPEECH_API_KEY"))
            or usable_secret(load_local().get("speech_api_key")))


def speech_configured() -> bool:
    return bool(get_speech_key())


def _post_json(url: str, headers: dict, body: dict, timeout: int = 300) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise CloudASError(
            f"语音接口返回 {e.code}：{sanitize(detail, _header_secrets(headers))}"
        ) from e
    except Exception as e:  # noqa
        raise CloudASError(
            f"语音接口请求失败：{sanitize(str(e), _header_secrets(headers))}"
        ) from e


def _speech_body(wav: Path) -> dict:
    return {
        "audio": {
            "data": base64.b64encode(wav.read_bytes()).decode("ascii"),
            "format": "wav", "rate": 16000, "bits": 16, "channel": 1,
            "language": "zh-CN",
        },
        "request": {
            "model_name": "bigmodel",
            "enable_itn": True,      # 口语数字/日期规整为书面格式
            "enable_punc": True,     # 标点先保留，下游 build_cues 会全部去掉
            "enable_ddc": True,      # 语义顺滑：去语气词、重复词
            "show_utterances": True, # 返回分句/分词及时间戳
        },
    }


def _parse_speech_result(data: dict, duration: float, cancel: CancelToken,
                         label: str) -> Transcript:
    result = data.get("body", {}).get("result", {})
    utterances = result.get("utterances", [])
    words: list[Word] = []
    for u in utterances:
        cancel.check()
        wlist = u.get("words")
        if wlist:
            for w in wlist:
                try:
                    s, e = float(w["start_time"]) / 1000, float(w["end_time"]) / 1000
                except (KeyError, TypeError, ValueError):
                    continue
                words.append(Word(start=max(0.0, min(s, duration)),
                                  end=max(s, min(e, duration)), text=str(w.get("text", ""))))
        else:
            try:
                s, e = float(u["start_time"]) / 1000, float(u["end_time"]) / 1000
            except (KeyError, TypeError, ValueError):
                continue
            words.append(Word(start=max(0.0, min(s, duration)),
                              end=max(s, min(e, duration)), text=str(u.get("text", ""))))
    if not words:
        raise CloudASError(f"{label}未返回有效识别内容")
    return Transcript(words=words, text=str(result.get("text", "")), model=label)


def transcribe_flash(wav: Path, duration: float, cancel: CancelToken,
                     on_log=None) -> Transcript:
    key = get_speech_key()
    if not key:
        raise CloudASError("未配置豆包语音 API Key")
    if on_log:
        on_log("调用录音文件识别极速版（base64 直传，同步返回）")
    request_id = str(uuid.uuid4())
    data = _post_json(
        FLASH_URL,
        {"Content-Type": "application/json", "X-Api-Key": key,
         "X-Api-Resource-Id": FLASH_RESOURCE, "X-Api-Request-Id": request_id,
         "X-Api-Sequence": "-1"},
        _speech_body(wav),
    )
    headers = data.get("headers", {})
    if str(headers.get("X-Api-Status-Code")) != "20000000":
        raise CloudASError(f"极速版识别失败：{headers.get('X-Api-Message')}")
    return _parse_speech_result(data, duration, cancel, "flash:auc_turbo")


def transcribe_idle(wav: Path, duration: float, cancel: CancelToken,
                    on_log=None, max_wait: int = 1200) -> Transcript:
    key = get_speech_key()
    if not key:
        raise CloudASError("未配置豆包语音 API Key")
    request_id = str(uuid.uuid4())
    base_headers = {"Content-Type": "application/json", "X-Api-Key": key,
                    "X-Api-Resource-Id": IDLE_RESOURCE, "X-Api-Request-Id": request_id,
                    "X-Api-Sequence": "-1"}
    if on_log:
        on_log("提交录音文件识别闲时版（闲时算力，结果需轮询）")
    submitted = _post_json(IDLE_SUBMIT_URL, base_headers, _speech_body(wav))
    sub_headers = submitted.get("headers", submitted)
    if str(sub_headers.get("X-Api-Status-Code")) != "20000000":
        raise CloudASError(f"闲时版提交失败：{sub_headers.get('X-Api-Message')}")

    waited = 0
    while waited < max_wait:
        cancel.check()
        data = _post_json(IDLE_QUERY_URL, base_headers, {}, timeout=60)
        headers = data.get("headers", {})
        code = str(headers.get("X-Api-Status-Code"))
        if code == "20000000":
            if on_log:
                on_log(f"闲时版识别完成（等待 {waited}s）")
            return _parse_speech_result(data, duration, cancel, "idle:auc_idle")
        if on_log and (waited % 30 == 0):
            on_log(f"闲时版排队/处理中，已等待 {waited}s：{headers.get('X-Api-Message')}")
        time.sleep(5)
        waited += 5
    raise CloudASError(
        f"闲时版超过 {max_wait}s 未出结果（闲时任务可能最长 24 小时），"
        "可改用极速版，或稍后在控制台查看任务结果"
    )


def transcribe_speech(wav: Path, duration: float, cancel: CancelToken,
                      variant: str = "turbo", on_log=None) -> Transcript:
    if variant == "idle":
        return transcribe_idle(wav, duration, cancel, on_log)
    return transcribe_flash(wav, duration, cancel, on_log)
