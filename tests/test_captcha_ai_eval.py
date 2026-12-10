"""Unit tests for remote AI CAPTCHA evaluation, scoring, reporting, and fallback."""
from __future__ import annotations

import io
import json
import socket
import struct
import sys
import tempfile
import urllib.error
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "collector"))

import ai_captcha_client as ai_mod  # noqa: E402
import captcha_eval as eval_mod  # noqa: E402
import collect as collect_mod  # noqa: E402


def _make_png(width: int = 400, height: int = 240) -> bytes:
    """Create a minimal valid PNG of (width, height) using stdlib zlib."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + (b"\x00\x00\x00" * width) for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


class _FakeHTTPResponse:
    def __init__(self, payload: dict | str) -> None:
        self._body = (
            payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        ).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *_args) -> None:
        return None


def test_config_loads_dotenv_and_discovers_model(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        env_file = Path(td) / ".env"
        env_file.write_text(
            "AI_API_BASE=http://100.95.148.100:12345/v1\n"
            "AI_MODEL=通过/v1/models获取\n"
            "AI_TIMEOUT=300\n",
            encoding="utf-8",
        )
        for key in ("AI_API_BASE", "AI_MODEL", "AI_TIMEOUT"):
            monkeypatch.delenv(key, raising=False)

        cfg = ai_mod.AIConfig.from_env(env_file)
        assert cfg.api_base == "http://100.95.148.100:12345/v1"
        assert cfg.timeout == 300.0
        assert ai_mod.DEFAULT_AI_TIMEOUT == 300.0

        seen_urls: list[str] = []

        def fake_urlopen(req, timeout=None):
            seen_urls.append(req.full_url)
            if req.full_url.endswith("/models"):
                return _FakeHTTPResponse({"data": [{"id": "other-model"}, {"id": "deepseek-v4.1"}]})
            body = json.loads(req.data.decode("utf-8"))
            assert body["model"] == "deepseek-v4.1"
            user_parts = body["messages"][1]["content"]
            assert any(p["type"] == "image_url" for p in user_parts)
            assert "400" in user_parts[0]["text"] and "240" in user_parts[0]["text"]
            return _FakeHTTPResponse({
                "choices": [{
                    "message": {
                        "content": '```json\n{"challenge_id": "test-001", "objects": [{"color": "红色", "shape": "三角形", "spatial_relation": "左侧", "bbox": {"x": 320, "y": 180, "width": 80, "height": 70}}], "target_prediction": {"x": 320, "y": 180, "width": 80, "height": 70}, "confidence": 0.92, "reasoning_summary": "识别结果摘要", "uncertainties": []}\n```'
                    }
                }]
            })

        client = ai_mod.AICaptchaClient(cfg, urlopen=fake_urlopen)
        png = _make_png(400, 240)
        pred = client.analyze_captcha(
            image_bytes=png,
            prompt_text="请点击左侧红色三角形",
            challenge_id="test-001",
        )
        assert seen_urls == [
            "http://100.95.148.100:12345/v1/models",
            "http://100.95.148.100:12345/v1/chat/completions",
        ]
        assert pred.challenge_id == "test-001"
        assert pred.target_prediction == {"x": 320.0, "y": 180.0, "width": 80.0, "height": 70.0}
        assert pred.confidence == 0.92
        assert pred.is_uncertain is False


def test_ai_client_error_classifications():
    png = _make_png(120, 80)
    cfg = ai_mod.AIConfig(api_base="http://127.0.0.1:12345/v1", model="deepseek-v4.1", timeout=5.0)

    # 1. Connection failure
    def conn_fail(_req, timeout=None):
        raise urllib.error.URLError("connection refused")

    with pytest.raises(ai_mod.AIConnectionError):
        ai_mod.AICaptchaClient(cfg, urlopen=conn_fail).analyze_captcha(
            image_bytes=png, prompt_text="test", challenge_id="c1"
        )

    # 2. Timeout
    def timeout_fail(_req, timeout=None):
        raise socket.timeout("timed out")

    with pytest.raises(ai_mod.AITimeoutError):
        ai_mod.AICaptchaClient(cfg, urlopen=timeout_fail).analyze_captcha(
            image_bytes=png, prompt_text="test", challenge_id="c2"
        )

    # 3. Unsupported image input
    def image_unsupported(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url,
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"error": {"message": "Model does not support image_url input"}}'),
        )

    with pytest.raises(ai_mod.UnsupportedImageInputError):
        ai_mod.AICaptchaClient(cfg, urlopen=image_unsupported).analyze_captcha(
            image_bytes=png, prompt_text="test", challenge_id="c3"
        )

    # 3b. Missing/invalid API key (HTTP 401)
    def auth_failed(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"error":{"message":"missing or invalid API key","type":"authentication_error","code":401}}'),
        )

    with pytest.raises(ai_mod.AIAuthenticationError):
        ai_mod.AICaptchaClient(cfg, urlopen=auth_failed).analyze_captcha(
            image_bytes=png, prompt_text="test", challenge_id="c3b"
        )

    # 4. Malformed JSON output
    def bad_json(_req, timeout=None):
        return _FakeHTTPResponse({"choices": [{"message": {"content": "not json at all"}}]})

    with pytest.raises(ai_mod.AIResponseFormatError):
        ai_mod.AICaptchaClient(cfg, urlopen=bad_json).analyze_captcha(
            image_bytes=png, prompt_text="test", challenge_id="c4"
        )

    # 5. Uncertain response (null target_prediction)
    def uncertain_resp(_req, timeout=None):
        return _FakeHTTPResponse({
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "challenge_id": "c5",
                        "objects": [],
                        "target_prediction": None,
                        "confidence": 0.15,
                        "reasoning_summary": "图像遮挡严重，无法判断",
                        "uncertainties": ["目标被完全遮挡"],
                    })
                }
            }]
        })

    pred = ai_mod.AICaptchaClient(cfg, urlopen=uncertain_resp).analyze_captcha(
        image_bytes=png, prompt_text="test", challenge_id="c5"
    )
    assert pred.is_uncertain is True
    assert pred.target_prediction is None
    assert pred.uncertainties == ["目标被完全遮挡"]


def test_scoring_all_seven_metrics_and_reports():
    with tempfile.TemporaryDirectory() as td:
        eval_dir = Path(td) / "eval"
        gt_map = {
            "ch-1": {
                "challenge_id": "ch-1",
                "difficulty": "hard",
                "question_type": "multi_condition",
                "target_bbox": {"x": 100, "y": 100, "width": 80, "height": 80},
                "attributes": {
                    "color": "红色",
                    "shape": "三角形",
                    "spatial_relation": "左侧",
                    "multi_condition": True,
                },
            },
            "ch-2": {
                "challenge_id": "ch-2",
                "difficulty": "easy",
                "question_type": "color_only",
                "target_bbox": {"x": 200, "y": 50, "width": 60, "height": 60},
                "attributes": {"color": "蓝色"},
            },
        }
        ai_responses = {
            "ch-1": {
                "challenge_id": "ch-1",
                "objects": [
                    {
                        "label": "左侧红色三角形",
                        "color": "red",
                        "shape": "triangle",
                        "spatial_relation": "left",
                        "bbox": {"x": 104, "y": 100, "width": 80, "height": 80},
                    }
                ],
                "target_prediction": {"x": 104, "y": 100, "width": 80, "height": 80},
                "confidence": 0.91,
                "reasoning_summary": "位于左侧的红色三角形",
                "uncertainties": [],
            },
            "ch-2": {
                "challenge_id": "ch-2",
                "objects": [{"color": "绿色", "shape": "圆形", "bbox": {"x": 10, "y": 10, "width": 40, "height": 40}}],
                "target_prediction": {"x": 10, "y": 10, "width": 40, "height": 40},
                "confidence": 0.65,
                "reasoning_summary": "误选了绿色圆形",
                "uncertainties": [],
            },
        }
        seen_ai_requests: list[str] = []

        def fake_urlopen(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            text = payload["messages"][1]["content"][0]["text"]
            seen_ai_requests.append(text)
            # Ground Truth difficulty/target_bbox must never be leaked to AI.
            assert "hard" not in text and "100" not in text
            cid = "ch-1" if "ch-1" in text else "ch-2"
            return _FakeHTTPResponse({"choices": [{"message": {"content": json.dumps(ai_responses[cid])}}]})

        cfg = ai_mod.AIConfig(api_base="http://127.0.0.1:12345/v1", model="deepseek-v4.1")
        evaluator = eval_mod.CaptchaEvaluator(
            eval_dir=eval_dir,
            client=ai_mod.AICaptchaClient(cfg, urlopen=fake_urlopen),
            gt_fetcher=lambda cid: gt_map.get(cid),
        )
        png = _make_png(320, 220)

        r1 = evaluator.evaluate_challenge(challenge_id="ch-1", prompt_text="选左侧红色三角形", image_bytes=png)
        assert r1["evaluation"]["target_correct"] is True
        assert r1["evaluation"]["center_distance_px"] == 4.0
        assert r1["evaluation"]["iou"] > 0.9
        assert r1["evaluation"]["color_correct"] is True
        assert r1["evaluation"]["shape_correct"] is True
        assert r1["evaluation"]["spatial_relation_correct"] is True
        assert r1["evaluation"]["multi_condition_correct"] is True
        assert Path(r1["screenshot_path"]).is_file()

        # Duplicate trigger for ch-1 must not call AI again.
        dup = evaluator.evaluate_challenge(challenge_id="ch-1", prompt_text="选左侧红色三角形", image_bytes=png)
        assert dup["status"] == "duplicate"
        assert len(seen_ai_requests) == 1

        r2 = evaluator.evaluate_challenge(challenge_id="ch-2", prompt_text="选蓝色图形", image_bytes=png)
        assert r2["evaluation"]["target_correct"] is False
        assert r2["evaluation"]["color_correct"] is False
        assert r2["evaluation"]["multi_condition_correct"] is None

        report = json.loads(evaluator.report_json_path.read_text(encoding="utf-8"))
        assert report["duplicate_triggers"] == 1
        assert report["overall"]["total"] == 2
        assert report["overall"]["target_accuracy"] == 0.5
        assert report["overall"]["color_accuracy"] == 0.5
        assert report["overall"]["shape_accuracy"] == 1.0
        assert report["overall"]["spatial_relation_accuracy"] == 1.0
        assert report["overall"]["multi_condition_accuracy"] == 1.0
        assert "hard" in report["by_difficulty"]
        assert "easy" in report["by_difficulty"]
        assert "multi_condition" in report["by_question_type"]
        md = evaluator.report_md_path.read_text(encoding="utf-8")
        assert "按难度分析" in md and "按题型分析" in md


def test_ai_client_derives_click_points_from_target_objects():
    """Older model output only has bboxes; clicks must use each target centre,
    not the centre of the union bbox (which can fall between two tiles)."""
    client = ai_mod.AICaptchaClient(
        ai_mod.AIConfig(api_base="http://127.0.0.1:12345/v1", model="deepseek-v4.1"),
        urlopen=lambda _req, timeout=None: _FakeHTTPResponse({
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "challenge_id": "multi-1",
                        "objects": [
                            {"label": "斧头", "bbox": {"x": 110, "y": 150, "width": 100, "height": 100}},
                            {"label": "斧头", "bbox": {"x": 110, "y": 250, "width": 100, "height": 100}},
                        ],
                        "target_prediction": {"x": 110, "y": 150, "width": 100, "height": 200},
                        "confidence": 0.9,
                        "reasoning_summary": "两个斧头",
                        "uncertainties": [],
                    })
                }
            }]
        }),
    )
    pred = client.analyze_captcha(image_bytes=_make_png(320, 412), prompt_text="请选中所有斧头", challenge_id="multi-1")
    assert pred.click_points == [{"x": 160.0, "y": 200.0}, {"x": 160.0, "y": 300.0}]
    assert pred.is_uncertain is False

    # Explicit click_points (and click order) must be preserved verbatim.
    explicit = ai_mod._normalize_prediction_payload(
        {
            "challenge_id": "ordered-1",
            "objects": [],
            "target_prediction": {"x": 0, "y": 0, "width": 300, "height": 300},
            "click_points": [{"x": 250, "y": 50}, [50, 250]],
            "confidence": 0.8,
            "uncertainties": [],
        },
        challenge_id="ordered-1",
        model="test",
        raw_output="{}",
        latency_ms=1.0,
    )
    assert explicit.click_points == [{"x": 250.0, "y": 50.0}, {"x": 50.0, "y": 250.0}]


def test_click_captcha_maps_screenshot_coords_and_confirms():
    """Screenshot is clipped + dpr-scaled; click points must map to CSS coords,
    in order, followed by the Geetest confirm button."""
    capture = {
        "challenge_id": "sess-1",
        "prompt_text": "请选中下图中所有的：斧头",
        "image_width": 400,
        "image_height": 600,
        "rect": {"x": 100, "y": 50, "width": 200, "height": 300},
        "clip": {"x": 100, "y": 50, "width": 200, "height": 300},
        "dpr": 2,
    }
    prediction = {
        "click_points": [{"x": 100, "y": 150}, {"x": 300, "y": 450}],
        "confidence": 0.9,
        "is_uncertain": False,
    }

    class _FakeMouse:
        def __init__(self, page):
            self._page = page

        def click(self, x, y):
            self._page.clicks.append((round(x, 2), round(y, 2)))
            # Clicking the confirm button solves the challenge.
            if (round(x, 2), round(y, 2)) == (250.0, 400.0):
                self._page.present = False

    class _FakePage:
        def __init__(self):
            self.present = True
            self.clicks = []
            self.mouse = _FakeMouse(self)

        def evaluate(self, script, *_args):
            if "geetest_btn" in script:
                return {"x": 250, "y": 400, "width": 80, "height": 40, "text": "确认"}
            if "customSelectors" in script:
                return {
                    "found": True,
                    "is_pre_captcha_prompt": False,
                    "challenge_id": "sess-1",
                    "prompt_text": "请选中下图中所有的：斧头",
                }
            return self.present

        def wait_for_timeout(self, _ms):
            pass

    page = _FakePage()
    result = eval_mod.click_captcha_with_prediction(page, capture, prediction)
    assert result["status"] == "solved"
    assert page.clicks == [(150.0, 125.0), (250.0, 275.0), (250.0, 400.0)]


def test_click_captcha_skips_low_confidence_and_stale_challenge():
    capture = {
        "challenge_id": "sess-2",
        "prompt_text": "请选中斧头",
        "image_width": 100,
        "image_height": 100,
        "rect": {"x": 0, "y": 0, "width": 100, "height": 100},
        "dpr": 1,
    }

    class _Page:
        present = True

        def __init__(self):
            self.clicks = []

            class _Mouse:
                def click(self, x, y):
                    self_outer.clicks.append((x, y))
            self_outer = self
            self.mouse = _Mouse()

        def evaluate(self, script, *_args):
            if "customSelectors" in script:
                return {"found": True, "is_pre_captcha_prompt": False, "challenge_id": "sess-2",
                        "prompt_text": "请选中斧头"}
            return True

        def wait_for_timeout(self, _ms):
            pass

    page = _Page()
    low = eval_mod.click_captcha_with_prediction(
        page, capture, {"click_points": [{"x": 50, "y": 50}], "confidence": 0.2}
    )
    assert low["status"] == "skipped" and low["reason"] == "low_confidence"
    assert page.clicks == []

    # Challenge changed between screenshot and click -> never click stale coords.
    stale = eval_mod.click_captcha_with_prediction(
        page,
        {**capture, "challenge_id": "old-session"},
        {"click_points": [{"x": 50, "y": 50}], "confidence": 0.9},
    )
    assert stale["status"] == "aborted" and stale["reason"] == "challenge_changed"
    assert page.clicks == []


def test_evaluate_challenge_clicks_after_inference_and_records_result():
    """End-to-end: evaluate_challenge must click, add auto_click, keep metrics."""
    from types import SimpleNamespace

    class _FakeClient:
        config = SimpleNamespace(enabled=True, model="test-model")

        def analyze_captcha(self, **_kwargs):
            return ai_mod.AICaptchaPrediction(
                challenge_id="click-1",
                model="test-model",
                raw_output="{}",
                parsed_json={
                    "challenge_id": "click-1",
                    "objects": [],
                    "target_prediction": {"x": 10, "y": 10, "width": 80, "height": 80},
                    "click_points": [{"x": 50, "y": 50}],
                    "confidence": 0.9,
                    "uncertainties": [],
                },
                objects=[],
                target_prediction={"x": 10.0, "y": 10.0, "width": 80.0, "height": 80.0},
                click_points=[{"x": 50.0, "y": 50.0}],
                confidence=0.9,
                reasoning_summary="",
                latency_ms=1.0,
            )

    class _Mouse:
        def __init__(self, page):
            self._page = page

        def click(self, x, y):
            self._page.clicks.append((x, y))
            if (x, y) == (200.0, 200.0):
                self._page.present = False

    class _Page:
        def __init__(self):
            self.present = True
            self.clicks = []
            self.mouse = _Mouse(self)

        def evaluate(self, script, *_args):
            if "geetest_btn" in script:
                return {"x": 200, "y": 200, "width": 60, "height": 40}
            if "customSelectors" in script:
                return {"found": True, "is_pre_captcha_prompt": False,
                        "challenge_id": "click-1", "prompt_text": "请点击"}
            return self.present

        def wait_for_timeout(self, _ms):
            pass

    with tempfile.TemporaryDirectory() as td:
        evaluator = eval_mod.CaptchaEvaluator(
            eval_dir=Path(td) / "eval",
            client=_FakeClient(),
            gt_fetcher=lambda _cid: None,
        )
        capture = {
            "challenge_id": "click-1",
            "prompt_text": "请点击",
            "image_width": 100,
            "image_height": 100,
            "rect": {"x": 100, "y": 100, "width": 100, "height": 100},
            "clip": {"x": 100, "y": 100, "width": 100, "height": 100},
            "dpr": 1,
        }
        page = _Page()
        record = evaluator.evaluate_challenge(
            challenge_id="click-1",
            prompt_text="请点击",
            image_bytes=_make_png(100, 100),
            page=page,
            capture=capture,
        )
        assert record["status"] == "evaluated"
        assert record["click_points"] == [{"x": 50.0, "y": 50.0}]
        assert record["auto_click"]["status"] == "solved"
        assert page.clicks == [(150.0, 150.0), (200.0, 200.0)]
        assert (Path(td) / "eval" / "records.jsonl").is_file()


def test_captcha_disappears_mid_screenshot_and_collect_degrades_gracefully():
    class _VanishingPage:
        def evaluate(self, script, *_args):
            if "CAPTURE_META_JS" in script or "customSelectors" in script:
                return {
                    "found": True,
                    "challenge_id": "vanish-1",
                    "prompt_text": "请点击",
                    "rect": {"x": 0, "y": 0, "width": 200, "height": 150},
                    "dpr": 1,
                }
            return False

        def screenshot(self, **_kwargs):
            raise RuntimeError("Target closed or element detached")

    assert eval_mod.capture_captcha_challenge(_VanishingPage()) is None

    # Verify collect.require_human_captcha_resolution still completes human wait
    # even if evaluate_captcha_on_page raises an unexpected exception.
    class _CaptchaThenSolvedPage:
        def __init__(self) -> None:
            self.checks = 0
            self.waits = 0

        def evaluate(self, _script, *_args):
            self.checks += 1
            return self.checks <= 2  # True on initial check + first loop check, then solved

        def wait_for_timeout(self, _ms):
            self.waits += 1

    orig_hook = collect_mod.evaluate_captcha_on_page
    orig_notify = collect_mod.notify_captcha
    orig_pause = collect_mod.pause
    try:
        def exploding_hook(_page):
            raise RuntimeError("boom")

        # collect.py wraps via evaluate_captcha_on_page, so also verify direct
        # CaptchaEvaluator error fallback via evaluate_captcha_on_page.
        collect_mod.notify_captcha = lambda: None
        collect_mod.pause = lambda page=None: 0.0
        page = _CaptchaThenSolvedPage()

        # Simulate evaluate_captcha_on_page catching an internal evaluator crash.
        orig_get_eval = eval_mod.get_default_evaluator
        try:
            eval_mod.get_default_evaluator = exploding_hook  # type: ignore
            collect_mod.evaluate_captcha_on_page = eval_mod.evaluate_captcha_on_page
            collect_mod.require_human_captcha_resolution(page)
        finally:
            eval_mod.get_default_evaluator = orig_get_eval
        assert page.checks >= 3  # human wait loop ran to completion
    finally:
        collect_mod.evaluate_captcha_on_page = orig_hook
        collect_mod.notify_captcha = orig_notify
        collect_mod.pause = orig_pause


def test_pre_captcha_expiry_dialog_waits_for_reverify_before_ai_eval():
    """Do not screenshot/call AI on '验证已过期' prompt; evaluate once real captcha appears."""
    with tempfile.TemporaryDirectory() as td:
        png = _make_png(260, 180)
        ai_calls: list[str] = []

        def fake_urlopen(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            ai_calls.append(payload["messages"][1]["content"][0]["text"])
            return _FakeHTTPResponse({
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "challenge_id": "real-001",
                            "objects": [],
                            "target_prediction": {"x": 50, "y": 40, "width": 60, "height": 50},
                            "confidence": 0.9,
                            "reasoning_summary": "识别到真实验证码目标",
                            "uncertainties": [],
                        })
                    }
                }]
            })

        cfg = ai_mod.AIConfig(api_base="http://127.0.0.1:12345/v1", model="deepseek-v4.1")
        evaluator = eval_mod.CaptchaEvaluator(
            eval_dir=Path(td) / "eval",
            client=ai_mod.AICaptchaClient(cfg, urlopen=fake_urlopen),
            gt_fetcher=lambda _cid: None,
        )

        # Phase 1: expiry prompt ("验证已过期，是否重新进行验证或停留在当前页面？")
        #          -> click_reverify_button_if_present auto-clicks "重新验证" (stage -> 2)
        # Phase 2: real captcha is shown, AI evaluates once, human solves it (stage -> 4)
        class _TwoStageCaptchaPage:
            def __init__(self) -> None:
                self.stage = 0
                self.screenshots = 0
                self.reverify_clicks = 0

            def evaluate(self, script, *args):
                if "shouldClick" in script:
                    should_click = bool(args[0]) if args else True
                    if self.stage < 2:
                        if should_click:
                            self.reverify_clicks += 1
                            self.stage = 2
                            return {"present": True, "clicked": True}
                        return {"present": True, "clicked": False}
                    return {"present": False, "clicked": False}
                if "customSelectors" in script:
                    if self.stage < 2:
                        return {
                            "found": True,
                            "is_pre_captcha_prompt": True,
                            "images_pending": False,
                            "challenge_id": "",
                            "prompt_text": "验证已过期，是否重新进行验证或停留在当前页面？",
                            "rect": {"x": 10, "y": 10, "width": 260, "height": 180},
                            "dpr": 1,
                        }
                    if self.stage < 4:
                        return {
                            "found": True,
                            "is_pre_captcha_prompt": False,
                            "images_pending": False,
                            "challenge_id": "real-001",
                            "prompt_text": "请点击图中的红色圆形",
                            "rect": {"x": 10, "y": 10, "width": 260, "height": 180},
                            "dpr": 1,
                        }
                    return {"found": False}
                # _page_still_has_captcha vs CAPTCHA_JS
                if "sels.some" in script:
                    return self.stage < 4
                # CAPTCHA_JS poll: real captcha stays visible until human solves it after screenshot
                present = self.stage < 4
                if self.screenshots >= 1:
                    self.stage += 1
                return present

            def screenshot(self, **_kwargs):
                self.screenshots += 1
                return png

            def wait_for_timeout(self, _ms):
                pass

        orig_hook = collect_mod.evaluate_captcha_on_page
        orig_notify = collect_mod.notify_captcha
        orig_pause = collect_mod.pause
        try:
            collect_mod.notify_captcha = lambda: None
            collect_mod.pause = lambda page=None: 0.0
            collect_mod.evaluate_captcha_on_page = evaluator.evaluate_page
            page = _TwoStageCaptchaPage()
            collect_mod.require_human_captcha_resolution(page)

            # Reverify button was clicked automatically once, AI was NOT called on the
            # pre-captcha expiry prompt, and WAS called once after the real captcha appeared.
            assert page.reverify_clicks == 1
            assert page.screenshots == 1
            assert len(ai_calls) == 1
            assert "real-001" in ai_calls[0]
            assert "验证已过期" not in ai_calls[0]
            assert (Path(td) / "eval" / "latest.png").is_file()
        finally:
            collect_mod.evaluate_captcha_on_page = orig_hook
            collect_mod.notify_captcha = orig_notify
            collect_mod.pause = orig_pause


def test_geetest_loading_state_skipped_until_challenge_ready():
    """Skip '智能验证检测中' loading state and capture once Geetest challenge renders."""
    with tempfile.TemporaryDirectory() as td:
        png = _make_png(300, 360)
        ai_calls: list[str] = []

        def fake_urlopen(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            ai_calls.append(payload["messages"][1]["content"][0]["text"])
            return _FakeHTTPResponse({
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "challenge_id": "geetest-001",
                            "objects": [],
                            "target_prediction": {"x": 20, "y": 110, "width": 90, "height": 90},
                            "confidence": 0.88,
                            "reasoning_summary": "选中九宫格对应图标",
                            "uncertainties": [],
                        })
                    }
                }]
            })

        cfg = ai_mod.AIConfig(api_base="http://127.0.0.1:12345/v1", model="deepseek-v4.1")
        evaluator = eval_mod.CaptchaEvaluator(
            eval_dir=Path(td) / "eval",
            client=ai_mod.AICaptchaClient(cfg, urlopen=fake_urlopen),
            gt_fetcher=lambda _cid: None,
        )

        class _GeetestLoadingThenReadyPage:
            def __init__(self) -> None:
                self.tick = 0
                self.screenshots = 0

            def evaluate(self, script, *_args):
                if "shouldClick" in script:
                    return {"present": False, "clicked": False}
                if "customSelectors" in script:
                    if self.tick < 2:
                        return {
                            "found": True,
                            "is_pre_captcha_prompt": True,
                            "pre_captcha_reason": "loading",
                            "images_pending": False,
                            "challenge_id": "",
                            "prompt_text": "智能验证检测中 由极验提供技术支持",
                            "rect": {"x": 570, "y": 300, "width": 300, "height": 200},
                            "dpr": 1,
                        }
                    if self.tick < 4:
                        return {
                            "found": True,
                            "is_pre_captcha_prompt": False,
                            "pre_captcha_reason": "",
                            "images_pending": False,
                            "challenge_id": "geetest-001",
                            "prompt_text": "请选中下图中所有的：",
                            "rect": {"x": 570, "y": 260, "width": 300, "height": 360},
                            "dpr": 1,
                        }
                    return {"found": False}
                if "sels.some" in script:
                    return self.tick < 4
                present = self.tick < 4
                self.tick += 1
                return present

            def screenshot(self, **_kwargs):
                self.screenshots += 1
                return png

            def wait_for_timeout(self, _ms):
                pass

        orig_hook = collect_mod.evaluate_captcha_on_page
        orig_notify = collect_mod.notify_captcha
        orig_pause = collect_mod.pause
        try:
            collect_mod.notify_captcha = lambda: None
            collect_mod.pause = lambda page=None: 0.0
            collect_mod.evaluate_captcha_on_page = evaluator.evaluate_page
            page = _GeetestLoadingThenReadyPage()
            collect_mod.require_human_captcha_resolution(page)
            assert page.screenshots == 1
            assert len(ai_calls) == 1
            assert "请选中下图中所有的：" in ai_calls[0]
            assert "智能验证检测中" not in ai_calls[0]
        finally:
            collect_mod.evaluate_captcha_on_page = orig_hook
            collect_mod.notify_captcha = orig_notify
            collect_mod.pause = orig_pause


def test_geetest_retry_stops_after_three_and_alerts_human(monkeypatch):
    """A reloading Geetest banner must not be clicked forever: 3 tries, then human."""

    class _Clock:
        def __init__(self):
            self.now = 0.0

        def monotonic(self):
            self.now += 6.0
            return self.now

        def sleep(self, _seconds):
            pass

    class _Locator:
        def __init__(self, page):
            self._page = page

        @property
        def first(self):
            return self

        def count(self):
            return 1

        def is_visible(self):
            return True

        def click(self, **_kwargs):
            self._page.retries += 1
            self._page.checks += 1

    class _Page:
        def __init__(self):
            self.retries = 0
            self.checks = 0

        def locator(self, selector):
            if "geetest_panel_error" in selector:
                return _Locator(self)
            raise AssertionError(f"unexpected selector: {selector}")

        def evaluate(self, script, *_args):
            if "shouldClick" in script:
                return {"present": False, "clicked": False}
            # CAPTCHA_JS: stay visible long enough to see several loop turns.
            self.checks += 1
            return self.checks < 10

        def wait_for_timeout(self, _ms):
            pass

    notifications: list[int] = []
    monkeypatch.setattr(collect_mod, "evaluate_captcha_on_page", None)
    monkeypatch.setattr(collect_mod, "notify_captcha", lambda: notifications.append(1))
    monkeypatch.setattr(collect_mod, "pause", lambda page=None: 0.0)
    monkeypatch.setattr(collect_mod, "time", _Clock())

    page = _Page()
    collect_mod.require_human_captcha_resolution(page)

    assert page.retries == collect_mod.GEETEST_MAX_RETRIES == 3
    # One alert when AI/human fallback starts, one when retries are exhausted.
    assert len(notifications) == 2


def test_qualification_dialog_waits_for_slow_pages_and_finds_later_name():
    """Slow renders must not make the qualification walk skip a page."""
    pages = [
        ["资质A-1", "资质A-2"],
        ["资质B-1", "资质B-2"],
        ["资质C-1", "资质C-2"],
    ]

    class _Page:
        def __init__(self):
            self.page_no = 0
            self.displayed = 0
            self.pending = 0
            self.initial_delay = 2
            self.selected = None

        def wait_for_timeout(self, _ms):
            pass

        def keyboard_press(self, _key):
            pass

    class _Input:
        def __init__(self, page, index):
            self._page = page
            self._index = index

        def count(self):
            return 1

        @property
        def first(self):
            return self

        def is_checked(self):
            return self._page.selected == self._index

    class _Radio:
        def __init__(self, page, index):
            self._page = page
            self._index = index

        def locator(self, _selector):
            return _Input(self._page, self._index)

        def wait_for(self, **_kwargs):
            pass

        def scroll_into_view_if_needed(self, **_kwargs):
            pass

        def click(self, **_kwargs):
            self._page.selected = self._index

        def get_attribute(self, _name):
            return ""

    class _Radios:
        def __init__(self, page):
            self._page = page

        @property
        def first(self):
            return _Radio(self._page, 0)

        def nth(self, index):
            return _Radio(self._page, index)

        def all_inner_texts(self):
            page = self._page
            if page.initial_delay > 0:
                page.initial_delay -= 1
                return []
            if page.pending > 0:
                page.pending -= 1
                return pages[page.displayed]
            page.displayed = page.page_no
            return pages[page.displayed]

    class _Next:
        def __init__(self, page):
            self._page = page

        def count(self):
            return 1

        def is_disabled(self):
            return self._page.page_no >= len(pages) - 1

        def scroll_into_view_if_needed(self, **_kwargs):
            pass

        def click(self, **_kwargs):
            self._page.page_no += 1
            self._page.pending = 5

    class _Dialog:
        def __init__(self, page):
            self._page = page

        def locator(self, selector):
            if selector == ".el-radio":
                return _Radios(self._page)
            if selector == ".btn-next":
                return _Next(self._page)
            raise AssertionError(selector)

        def is_visible(self):
            return True

    page = _Page()
    dialog = _Dialog(page)
    collect_mod._select_dialog_qualification(page, dialog, "资质C-2")
    assert page.page_no == 2
    assert page.displayed == 2
    assert page.selected == 1


def test_stuck_reverify_triggers_reload_recovery():
    """If clicking '重新验证' does not open captcha on detail page, reload once and retry."""
    class _FakeLocator:
        def __init__(self, page: "_StuckThenReloadedPage") -> None:
            self._page = page

        def filter(self, **_kwargs):
            return self

        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1 if self._page.prompt_present else 0

        def is_visible(self) -> bool:
            return self._page.prompt_present

        def click(self, **_kwargs) -> None:
            self._page.locator_clicks += 1
            if self._page.reloads == 0:
                # First run before reload: dialog closes without Geetest appearing!
                self._page.prompt_present = False
                self._page.captcha_visible = False
            else:
                # After reload: clicking '重新验证' opens Geetest!
                self._page.prompt_present = False
                self._page.captcha_visible = True

    class _StuckThenReloadedPage:
        url = "https://jzsc.mohurd.gov.cn/data/company/detail/123"

        def __init__(self) -> None:
            self.prompt_present = True
            self.captcha_visible = False
            self.reloads = 0
            self.locator_clicks = 0

        def locator(self, _selector):
            return _FakeLocator(self)

        def evaluate(self, script, *args):
            if "shouldClick" in script:
                return {"present": self.prompt_present, "clicked": False}
            return self.captcha_visible

        def reload(self, **_kwargs):
            self.reloads += 1
            self.prompt_present = True

        def wait_for_timeout(self, _ms):
            pass

    old_wait = collect_mod.REVERIFY_WAIT_SECONDS
    old_retry = collect_mod.REVERIFY_RETRY_WAIT_SECONDS
    collect_mod.REVERIFY_WAIT_SECONDS = 0.05
    collect_mod.REVERIFY_RETRY_WAIT_SECONDS = 0.05
    try:
        page = _StuckThenReloadedPage()
        assert collect_mod.click_reverify_button_if_present(page, allow_reload=True) is True
        assert page.reloads == 1
        assert page.locator_clicks == 2
        assert page.captcha_visible is True
    finally:
        collect_mod.REVERIFY_WAIT_SECONDS = old_wait
        collect_mod.REVERIFY_RETRY_WAIT_SECONDS = old_retry


def test_ai_precheck_checks_models_and_tiny_inference():
    """Preflight must resolve the model and make one tiny completion."""
    seen: list[str] = []

    def fake_urlopen(req, timeout=None):
        seen.append(req.full_url)
        if req.full_url.endswith("/models"):
            return _FakeHTTPResponse({"data": [{"id": "deepseek-v4.1"}]})
        body = json.loads(req.data.decode("utf-8"))
        assert body["model"] == "deepseek-v4.1"
        assert body["max_tokens"] == 8
        return _FakeHTTPResponse({"choices": [{"message": {"content": "OK"}}]})

    cfg = ai_mod.AIConfig(api_base="http://127.0.0.1:12345/v1", model="auto")
    result = ai_mod.AICaptchaClient(cfg, urlopen=fake_urlopen).precheck()

    assert result["ok"] is True
    assert result["skipped"] is False
    assert result["model"] == "deepseek-v4.1"
    assert seen == [
        "http://127.0.0.1:12345/v1/models",
        "http://127.0.0.1:12345/v1/chat/completions",
    ]


def test_ai_precheck_reports_unreachable_service():
    def conn_fail(_req, timeout=None):
        raise urllib.error.URLError("connection refused")

    cfg = ai_mod.AIConfig(api_base="http://127.0.0.1:1/v1", model="deepseek-v4.1")
    with pytest.raises(ai_mod.AIConnectionError):
        ai_mod.AICaptchaClient(cfg, urlopen=conn_fail).precheck()


def test_precheck_failure_alerts_bark_and_blocks_run(monkeypatch):
    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        collect_mod,
        "precheck_ai_service",
        lambda: {"ok": False, "error_type": "timeout", "reason": "AI 预检超时"},
    )
    monkeypatch.setattr(
        collect_mod, "notify_bark", lambda title, body: alerts.append((title, body))
    )

    assert collect_mod.precheck_ai_or_alert() is False
    assert len(alerts) == 1
    assert "未就绪" in alerts[0][0]
    assert "AI 预检超时" in alerts[0][1]


def test_precheck_skips_bark_when_service_ready(monkeypatch):
    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        collect_mod,
        "precheck_ai_service",
        lambda: {"ok": True, "model": "deepseek-v4.1", "latency_ms": 12.0},
    )
    monkeypatch.setattr(
        collect_mod, "notify_bark", lambda title, body: alerts.append((title, body))
    )

    assert collect_mod.precheck_ai_or_alert() is True
    assert alerts == []


def test_ai_captcha_retries_three_times_then_falls_back(monkeypatch, capsys):
    """A failing AI solve gets 3 retries (4 attempts total) before human mode."""
    calls: list[int] = []

    def failing_hook(_page):
        calls.append(1)
        return {
            "status": "evaluated",
            "challenge_id": f"retry-{len(calls)}",
            "auto_click": {"status": "failed", "reason": "captcha_still_visible"},
        }

    class _Clock:
        def __init__(self):
            self.now = 0.0

        def monotonic(self):
            self.now += 6.0
            return self.now

    class _Page:
        def __init__(self):
            self.checks = 0

        def evaluate(self, script, *_args):
            if "shouldClick" in script:
                return {"present": False, "clicked": False}
            self.checks += 1
            return self.checks < 40

        def wait_for_timeout(self, _ms):
            pass

    monkeypatch.setattr(collect_mod, "evaluate_captcha_on_page", failing_hook)
    monkeypatch.setattr(collect_mod, "notify_captcha", lambda: None)
    monkeypatch.setattr(collect_mod, "pause", lambda page=None: 0.0)
    monkeypatch.setattr(collect_mod, "time", _Clock())
    monkeypatch.setattr(collect_mod, "CAPTCHA_GRACE_SECONDS", None)

    collect_mod.require_human_captcha_resolution(_Page())

    assert len(calls) == 1 + collect_mod.AI_CAPTCHA_MAX_RETRIES
    assert "已重试 3 次仍未通过" in capsys.readouterr().out


def test_ai_captcha_retry_recovers_before_human_fallback(monkeypatch):
    calls: list[int] = []

    class _Clock:
        def __init__(self):
            self.now = 0.0

        def monotonic(self):
            self.now += 6.0
            return self.now

    class _Page:
        def __init__(self):
            self.present = True

        def evaluate(self, script, *_args):
            if "shouldClick" in script:
                return {"present": False, "clicked": False}
            return self.present

        def wait_for_timeout(self, _ms):
            pass

    def flaky_hook(page):
        calls.append(1)
        if len(calls) >= 3:
            page.present = False
            return {"status": "evaluated", "auto_click": {"status": "solved"}}
        return {"status": "evaluated", "auto_click": {"status": "failed"}}

    monkeypatch.setattr(collect_mod, "evaluate_captcha_on_page", flaky_hook)
    monkeypatch.setattr(collect_mod, "notify_captcha", lambda: None)
    monkeypatch.setattr(collect_mod, "pause", lambda page=None: 0.0)
    monkeypatch.setattr(collect_mod, "time", _Clock())
    monkeypatch.setattr(collect_mod, "CAPTCHA_GRACE_SECONDS", None)

    collect_mod.require_human_captcha_resolution(_Page())

    assert len(calls) == 3


def test_pre_captcha_then_ai_failure_alerts_human_once(monkeypatch):
    """A loading state must not swallow the later real failure alert."""
    calls: list[int] = []
    notifications: list[int] = []

    class _Clock:
        def __init__(self):
            self.now = 0.0

        def monotonic(self):
            self.now += 6.0
            return self.now

    class _Page:
        def __init__(self):
            self.checks = 0

        def evaluate(self, script, *_args):
            if "shouldClick" in script:
                return {"present": False, "clicked": False}
            self.checks += 1
            return self.checks < 60

        def wait_for_timeout(self, _ms):
            pass

    def hook(_page):
        calls.append(1)
        if len(calls) == 1:
            return {"status": "pre_captcha"}
        return {"status": "evaluated", "auto_click": {"status": "failed"}}

    monkeypatch.setattr(collect_mod, "evaluate_captcha_on_page", hook)
    monkeypatch.setattr(collect_mod, "notify_captcha", lambda: notifications.append(1))
    monkeypatch.setattr(collect_mod, "pause", lambda page=None: 0.0)
    monkeypatch.setattr(collect_mod, "time", _Clock())
    monkeypatch.setattr(collect_mod, "CAPTCHA_GRACE_SECONDS", None)

    collect_mod.require_human_captcha_resolution(_Page())

    assert notifications == [1]
    assert len(calls) == 1 + 1 + collect_mod.AI_CAPTCHA_MAX_RETRIES


def test_precheck_can_be_skipped_with_env(monkeypatch):
    monkeypatch.setenv("AI_PRECHECK", "0")
    result = collect_mod.precheck_ai_service()
    assert result["ok"] is True
    assert result["skipped"] is True
