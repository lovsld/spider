"""Remote OpenAI-compatible vision client for passive CAPTCHA evaluation.

Uses Python standard library HTTP/JSON primitives only (zero new external
dependencies). Never receives Ground Truth and never triggers browser clicks.
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import struct
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_AI_API_BASE = "http://100.95.148.100:12345/v1"
DEFAULT_AI_TIMEOUT = 300.0
DEFAULT_CONNECT_TIMEOUT = 15.0
DEFAULT_PRECHECK_TIMEOUT = 30.0
AUTO_MODEL_SENTINELS = {"", "auto", "通过/v1/models获取"}

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_IMAGE_UNSUPPORTED_RE = re.compile(
    r"(image_url|image input|vision|multimodal|does not support images|"
    r"unsupported.*image|cannot.*image|content must be a string|"
    r"expected string.*content|unknown content type)",
    re.IGNORECASE,
)


class AIClientError(Exception):
    """Base error for remote AI CAPTCHA evaluation."""

    error_type: str = "ai_error"


class AIConnectionError(AIClientError):
    """Remote AI endpoint could not be reached."""

    error_type = "connection_error"


class AITimeoutError(AIClientError):
    """Remote AI request timed out."""

    error_type = "timeout"


class UnsupportedImageInputError(AIClientError):
    """Remote model/endpoint rejected multimodal image input."""

    error_type = "unsupported_image_input"


class AIResponseFormatError(AIClientError):
    """Remote AI returned an HTTP error or unparseable/invalid JSON output."""

    error_type = "invalid_response"


class AIAuthenticationError(AIClientError):
    """Remote AI rejected missing or invalid API key (HTTP 401/403)."""

    error_type = "authentication_error"


def load_dotenv(path: Path | None = None) -> dict[str, str]:
    """Read key=value pairs from repo-root .env without overriding env vars."""
    env_path = path or (Path(__file__).resolve().parents[1] / ".env")
    loaded: dict[str, str] = {}
    if not env_path.is_file():
        return loaded
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return loaded
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            loaded[key] = value
            if not os.environ.get(key):
                os.environ[key] = value
    return loaded


def _parse_bool_env(value: str | None, default: bool = True) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def _parse_float_env(value: str | None, default: float) -> float:
    if value is None or not value.strip():
        return default
    try:
        parsed = float(value.strip())
        return parsed if parsed > 0 else default
    except ValueError:
        return default


@dataclass
class AIConfig:
    api_base: str = DEFAULT_AI_API_BASE
    model: str = "auto"
    timeout: float = DEFAULT_AI_TIMEOUT
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    api_key: str = ""
    enabled: bool = True
    precheck_timeout: float = DEFAULT_PRECHECK_TIMEOUT

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> "AIConfig":
        load_dotenv(env_path)
        api_base = (os.environ.get("AI_API_BASE") or DEFAULT_AI_API_BASE).strip().rstrip("/")
        model = (os.environ.get("AI_MODEL") or "auto").strip()
        timeout = _parse_float_env(os.environ.get("AI_TIMEOUT"), DEFAULT_AI_TIMEOUT)
        connect_timeout = _parse_float_env(
            os.environ.get("AI_CONNECT_TIMEOUT"),
            min(timeout, DEFAULT_CONNECT_TIMEOUT),
        )
        precheck_timeout = _parse_float_env(
            os.environ.get("AI_PRECHECK_TIMEOUT"),
            min(timeout, DEFAULT_PRECHECK_TIMEOUT),
        )
        api_key = (
            os.environ.get("AI_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or os.environ.get("DEEPSEEK_API_KEY")
            or ""
        ).strip()
        enabled = _parse_bool_env(os.environ.get("AI_CAPTCHA_EVAL"), default=True)
        return cls(
            api_base=api_base,
            model=model,
            timeout=timeout,
            connect_timeout=connect_timeout,
            api_key=api_key,
            enabled=enabled,
            precheck_timeout=precheck_timeout,
        )


@dataclass
class AICaptchaPrediction:
    challenge_id: str
    model: str
    raw_output: str
    parsed_json: dict[str, Any]
    objects: list[dict[str, Any]]
    target_prediction: dict[str, float] | None
    confidence: float | None
    reasoning_summary: str
    uncertainties: list[str] = field(default_factory=list)
    click_points: list[dict[str, float]] = field(default_factory=list)
    is_uncertain: bool = False
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "challenge_id": self.challenge_id,
            "model": self.model,
            "raw_output": self.raw_output,
            "parsed_json": self.parsed_json,
            "objects": self.objects,
            "target_prediction": self.target_prediction,
            "click_points": self.click_points,
            "confidence": self.confidence,
            "reasoning_summary": self.reasoning_summary,
            "uncertainties": self.uncertainties,
            "is_uncertain": self.is_uncertain,
            "latency_ms": round(self.latency_ms, 2),
        }


def read_png_dimensions(image_bytes: bytes) -> tuple[int, int] | None:
    """Extract (width, height) from a PNG byte buffer without Pillow."""
    if len(image_bytes) < 24 or image_bytes[:8] != _PNG_SIGNATURE:
        return None
    if image_bytes[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", image_bytes[16:24])
    if width <= 0 or height <= 0:
        return None
    return int(width), int(height)


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return True
    return "timed out" in str(exc).lower()


def _extract_message_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise AIResponseFormatError("AI 响应缺少 choices 字段")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        raise AIResponseFormatError("AI 响应缺少 message 字段")
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        joined = "\n".join(p for p in parts if p)
        if joined:
            return joined
    raise AIResponseFormatError("AI 响应 content 为空或格式不受支持")


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if not text:
        raise AIResponseFormatError("AI 返回空内容，无法解析 JSON")

    candidates = [text]
    fenced = re.findall(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    candidates.extend(block.strip() for block in fenced if block.strip())

    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(text[first_brace : last_brace + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise AIResponseFormatError(f"AI 输出不是合法 JSON 对象: {text[:240]}")


def _normalize_bbox(value: Any) -> dict[str, float] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise AIResponseFormatError("target_prediction 必须为对象或 null")
    coords: dict[str, float] = {}
    for key in ("x", "y", "width", "height"):
        raw = value.get(key)
        if raw is None or isinstance(raw, bool):
            return None
        try:
            num = float(raw)
        except (TypeError, ValueError) as exc:
            raise AIResponseFormatError(f"target_prediction.{key} 不是合法数字: {raw!r}") from exc
        coords[key] = num
    if coords["width"] <= 0 or coords["height"] <= 0:
        return None
    return coords


def _normalize_click_points(value: Any) -> list[dict[str, float]]:
    """Parse model click coordinates: [{"x": 10, "y": 20}, ...] or [[10, 20], ...]."""
    if value is None:
        return []
    if not isinstance(value, list):
        return []
    points: list[dict[str, float]] = []
    for raw in value:
        if isinstance(raw, dict):
            x_raw, y_raw = raw.get("x"), raw.get("y")
        elif isinstance(raw, (list, tuple)) and len(raw) >= 2:
            x_raw, y_raw = raw[0], raw[1]
        else:
            continue
        if isinstance(x_raw, bool) or isinstance(y_raw, bool):
            continue
        try:
            x, y = float(x_raw), float(y_raw)
        except (TypeError, ValueError):
            continue
        points.append({"x": round(x, 2), "y": round(y, 2)})
    return points


def _center_of_bbox(bbox: dict[str, float]) -> dict[str, float]:
    return {
        "x": round(bbox["x"] + bbox["width"] / 2.0, 2),
        "y": round(bbox["y"] + bbox["height"] / 2.0, 2),
    }


def _derive_click_points(
    objects: list[dict[str, Any]],
    target_prediction: dict[str, float] | None,
) -> list[dict[str, float]]:
    """Backward compatibility: older models return only bboxes, not click_points.

    Prefer the centres of objects that fall inside target_prediction (the union
    of all selected targets); otherwise fall back to the union bbox centre.
    Without a target_prediction we never invent a click (the model is uncertain).
    """
    if target_prediction is None:
        return []

    left = target_prediction["x"]
    top = target_prediction["y"]
    right = left + target_prediction["width"]
    bottom = top + target_prediction["height"]

    points: list[dict[str, float]] = []
    seen: set[tuple[float, float]] = set()
    for obj in objects:
        try:
            bbox = _normalize_bbox(obj.get("bbox"))
        except AIResponseFormatError:
            continue
        if bbox is None:
            continue
        center = _center_of_bbox(bbox)
        if not (left <= center["x"] <= right and top <= center["y"] <= bottom):
            continue
        key = (center["x"], center["y"])
        if key in seen:
            continue
        seen.add(key)
        points.append(center)

    if points:
        return points
    return [_center_of_bbox(target_prediction)]


def _normalize_prediction_payload(
    parsed: dict[str, Any],
    *,
    challenge_id: str,
    model: str,
    raw_output: str,
    latency_ms: float,
) -> AICaptchaPrediction:
    resolved_id = str(parsed.get("challenge_id") or challenge_id).strip() or challenge_id
    raw_objects = parsed.get("objects")
    if raw_objects is None:
        objects: list[dict[str, Any]] = []
    elif isinstance(raw_objects, list):
        objects = [obj for obj in raw_objects if isinstance(obj, dict)]
    else:
        raise AIResponseFormatError("objects 字段必须为数组")

    target_prediction = _normalize_bbox(parsed.get("target_prediction"))
    click_points = _normalize_click_points(parsed.get("click_points"))
    if not click_points:
        click_points = _derive_click_points(objects, target_prediction)

    raw_confidence = parsed.get("confidence")
    confidence: float | None = None
    if raw_confidence is not None and not isinstance(raw_confidence, bool):
        try:
            confidence = max(0.0, min(1.0, float(raw_confidence)))
        except (TypeError, ValueError):
            confidence = None

    reasoning_summary = str(parsed.get("reasoning_summary") or "").strip()

    raw_uncertainties = parsed.get("uncertainties")
    if raw_uncertainties is None:
        uncertainties: list[str] = []
    elif isinstance(raw_uncertainties, list):
        uncertainties = [str(item).strip() for item in raw_uncertainties if str(item).strip()]
    else:
        uncertainties = [str(raw_uncertainties).strip()] if str(raw_uncertainties).strip() else []

    is_uncertain = target_prediction is None or not click_points or (
        bool(uncertainties) and (confidence is None or confidence < 0.3)
    )

    normalized_json = {
        "challenge_id": resolved_id,
        "objects": objects,
        "target_prediction": target_prediction,
        "click_points": click_points,
        "confidence": confidence,
        "reasoning_summary": reasoning_summary,
        "uncertainties": uncertainties,
    }
    return AICaptchaPrediction(
        challenge_id=resolved_id,
        model=model,
        raw_output=raw_output,
        parsed_json=normalized_json,
        objects=objects,
        target_prediction=target_prediction,
        click_points=click_points,
        confidence=confidence,
        reasoning_summary=reasoning_summary,
        uncertainties=uncertainties,
        is_uncertain=is_uncertain,
        latency_ms=latency_ms,
    )


def build_messages(
    *,
    challenge_id: str,
    prompt_text: str,
    image_width: int,
    image_height: int,
    image_b64: str,
) -> list[dict[str, Any]]:
    """Build OpenAI-compatible multimodal messages (never contains Ground Truth)."""
    system_prompt = (
        "你是一个用于验证码安全强度评测的视觉分析助手。"
        "你只能根据给定的验证码截图和题目文字进行客观分析，并返回严格合法的 JSON。\n"
        "重要规则：\n"
        "1. 目标位置坐标必须使用截图像素坐标系，原点 (0, 0) 在截图左上角，"
        "x 与 width 范围为 [0, image_width]，y 与 height 范围为 [0, image_height]。\n"
        "2. 如果图片模糊、题目缺失、存在多义性或你无法可靠判断目标区域，"
        "必须明确说明无法判断：将 target_prediction 设为 null，"
        "click_points 设为空数组，在 uncertainties 中写明具体原因，并给出较低 confidence，严禁强制猜测。\n"
        "3. 九宫格点选类验证码可能有多个目标，必须逐个给出目标 bbox 与点击坐标；"
        "题目要求按顺序点击时，click_points 必须按题目顺序排列。\n"
        "4. 仅输出 JSON 对象，不要附加额外解释文本。"
    )
    user_instruction = (
        f"challenge_id: {challenge_id}\n"
        f"图片尺寸: width={image_width}, height={image_height} (单位: px)\n"
        f"验证码题目文字: {prompt_text or '(未提取到明确题目文字，请结合截图判断；若无法判断请返回 null)'}\n\n"
        "补充要求：\n"
        "- objects 只列出题目要求点选的目标对象（不要列出干扰项）；每个目标一个对象。\n"
        "- click_points 给出需要依次点击的像素坐标，每个目标是其 bbox 的中心点；"
        "若题目要求“按顺序点击”，click_points 的顺序必须与题目要求的顺序一致。\n"
        "- 没有任何目标、无法确认目标或无法给出可靠坐标时，target_prediction 与 "
        "click_points 都返回空值（null / 空数组），不要猜测。\n\n"
        "请严格按以下 JSON 结构输出：\n"
        "{\n"
        f'  "challenge_id": "{challenge_id}",\n'
        '  "objects": [\n'
        '    {"label": "对象描述", "color": "颜色", "shape": "形状", '
        '"spatial_relation": "空间关系", "bbox": {"x": 0, "y": 0, "width": 0, "height": 0}}\n'
        "  ],\n"
        '  "target_prediction": {"x": 320, "y": 180, "width": 80, "height": 70},\n'
        '  "click_points": [{"x": 360, "y": 215}],\n'
        '  "confidence": 0.92,\n'
        '  "reasoning_summary": "识别结果摘要",\n'
        '  "uncertainties": []\n'
        "}"
    )
    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_instruction},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{image_b64}"},
                },
            ],
        },
    ]


class AICaptchaClient:
    """OpenAI-compatible client for remote DeepSeek-V4.1 vision inference."""

    def __init__(self, config: AIConfig | None = None, urlopen: Any = None) -> None:
        self.config = config or AIConfig.from_env()
        self._urlopen = urlopen or urllib.request.urlopen
        self._resolved_model: str | None = (
            None if self.config.model in AUTO_MODEL_SENTINELS else self.config.model
        )

    def _headers(self, json_body: bool = False) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if json_body:
            headers["Content-Type"] = "application/json"
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        return headers

    def discover_model(self) -> str:
        """Resolve model ID from GET /v1/models when AI_MODEL is auto/placeholder."""
        if self._resolved_model:
            return self._resolved_model
        url = f"{self.config.api_base}/models"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with self._urlopen(req, timeout=self.config.connect_timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if exc.code in {401, 403}:
                raise AIAuthenticationError(
                    f"AI 服务鉴权失败 (HTTP {exc.code})，请在 .env 中配置有效的 AI_API_KEY: {detail[:240]}"
                ) from exc
            raise AIResponseFormatError(f"GET /models 返回 HTTP {exc.code}: {detail[:240]}") from exc
        except (urllib.error.URLError, OSError) as exc:
            if _is_timeout_exception(exc):
                raise AITimeoutError(f"获取模型列表超时: {exc}") from exc
            raise AIConnectionError(f"无法连接 AI 服务 ({url}): {exc}") from exc

        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise AIResponseFormatError(f"GET /models 返回非 JSON: {body[:200]}") from exc

        models = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(models, list) or not models:
            raise AIResponseFormatError("GET /models 未返回任何可用模型")

        ids = [
            str(item["id"]).strip()
            for item in models
            if isinstance(item, dict) and item.get("id")
        ]
        if not ids:
            raise AIResponseFormatError("GET /models 返回列表中缺少模型 id")

        preferred = next((mid for mid in ids if "deepseek" in mid.lower()), ids[0])
        self._resolved_model = preferred
        return preferred

    def precheck(self, timeout: float | None = None) -> dict[str, Any]:
        """Verify the AI endpoint is reachable and the model can actually answer.

        Resolution of /models (when AI_MODEL is auto) is followed by a tiny
        text-only chat completion, so an endpoint that accepts TCP connections
        but cannot infer is detected before a collection run starts.
        Raises AIClientError subclasses on failure.
        """
        if not self.config.enabled:
            return {"ok": True, "skipped": True, "reason": "AI_CAPTCHA_EVAL 未启用"}

        probe_timeout = self.config.precheck_timeout if timeout is None else timeout
        if probe_timeout <= 0:
            probe_timeout = DEFAULT_PRECHECK_TIMEOUT
        started = time.monotonic()
        model = self.discover_model()
        url = f"{self.config.api_base}/chat/completions"
        request_payload = {
            "model": model,
            "messages": [
                {"role": "user", "content": "连通性自检：请只回复 OK。"}
            ],
            "temperature": 0.0,
            "max_tokens": 8,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(request_payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(json_body=True),
            method="POST",
        )

        try:
            with self._urlopen(req, timeout=probe_timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if exc.code in {401, 403}:
                raise AIAuthenticationError(
                    f"AI 预检鉴权失败 (HTTP {exc.code})，请检查 AI_API_KEY: {detail[:240]}"
                ) from exc
            if exc.code in {408, 504}:
                raise AITimeoutError(f"AI 预检超时 HTTP {exc.code}: {detail[:240]}") from exc
            raise AIResponseFormatError(
                f"AI 预检返回 HTTP {exc.code}: {detail[:240]}"
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            if _is_timeout_exception(exc):
                raise AITimeoutError(f"AI 预检超时 ({probe_timeout:.0f}s): {exc}") from exc
            raise AIConnectionError(f"无法连接 AI 服务 ({url}): {exc}") from exc

        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise AIResponseFormatError(
                f"AI 预检响应不是合法 JSON: {body[:240]}"
            ) from exc

        if isinstance(payload, dict) and payload.get("error"):
            err_text = json.dumps(payload["error"], ensure_ascii=False)
            raise AIResponseFormatError(f"AI 预检返回错误: {err_text[:240]}")

        choices = payload.get("choices") if isinstance(payload, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise AIResponseFormatError(f"AI 预检未返回有效 choices: {body[:240]}")

        return {
            "ok": True,
            "skipped": False,
            "model": model,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 2),
        }

    def analyze_captcha(
        self,
        *,
        image_bytes: bytes,
        prompt_text: str,
        image_width: int | None = None,
        image_height: int | None = None,
        challenge_id: str = "",
    ) -> AICaptchaPrediction:
        """Send screenshot + prompt + dimensions to remote AI and parse JSON output."""
        if not image_bytes:
            raise ValueError("image_bytes 不能为空")
        if image_width is None or image_height is None:
            dims = read_png_dimensions(image_bytes)
            if dims is None:
                raise ValueError("无法识别截图尺寸，请传入 image_width 和 image_height")
            image_width, image_height = dims

        resolved_id = challenge_id.strip() or f"challenge-{int(time.time() * 1000)}"
        model = self.discover_model()
        image_b64 = base64.b64encode(image_bytes).decode("ascii")
        messages = build_messages(
            challenge_id=resolved_id,
            prompt_text=prompt_text,
            image_width=int(image_width),
            image_height=int(image_height),
            image_b64=image_b64,
        )
        request_payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.0,
        }
        url = f"{self.config.api_base}/chat/completions"
        req = urllib.request.Request(
            url,
            data=json.dumps(request_payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(json_body=True),
            method="POST",
        )

        started = time.monotonic()
        try:
            with self._urlopen(req, timeout=self.config.timeout) as resp:
                raw_http_body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code in {401, 403}:
                raise AIAuthenticationError(
                    f"AI 服务鉴权失败 (HTTP {exc.code})，请在 .env 中配置有效的 AI_API_KEY: {err_body[:240]}"
                ) from exc
            if exc.code in {408, 504}:
                raise AITimeoutError(f"AI 请求超时 HTTP {exc.code}: {err_body[:240]}") from exc
            if exc.code in {400, 415, 422} and _IMAGE_UNSUPPORTED_RE.search(err_body):
                raise UnsupportedImageInputError(
                    f"AI 模型或接口不支持图片输入 (HTTP {exc.code}): {err_body[:240]}"
                ) from exc
            raise AIResponseFormatError(
                f"AI 接口返回 HTTP {exc.code}: {err_body[:240]}"
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            if _is_timeout_exception(exc):
                raise AITimeoutError(f"AI 推理超时 ({self.config.timeout}s): {exc}") from exc
            raise AIConnectionError(f"AI 服务连接失败 ({url}): {exc}") from exc

        latency_ms = (time.monotonic() - started) * 1000.0
        try:
            response_json = json.loads(raw_http_body)
        except json.JSONDecodeError as exc:
            raise AIResponseFormatError(
                f"AI HTTP 响应不是合法 JSON: {raw_http_body[:240]}"
            ) from exc

        if isinstance(response_json, dict) and response_json.get("error"):
            err_text = json.dumps(response_json["error"], ensure_ascii=False)
            if _IMAGE_UNSUPPORTED_RE.search(err_text):
                raise UnsupportedImageInputError(f"AI 服务不支持图片输入: {err_text[:240]}")
            raise AIResponseFormatError(f"AI 服务返回错误: {err_text[:240]}")

        raw_output = _extract_message_text(response_json)
        parsed = _extract_json_object(raw_output)
        return _normalize_prediction_payload(
            parsed,
            challenge_id=resolved_id,
            model=model,
            raw_output=raw_output,
            latency_ms=latency_ms,
        )
