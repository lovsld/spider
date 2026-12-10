"""Adversarial CAPTCHA evaluation, Ground Truth scoring, and reporting.

Observes CAPTCHAs when Playwright pauses for human resolution and can then
click the coordinates returned by the remote vision model:
1. Captures screenshot + image dimensions + prompt text + challenge_id.
2. Calls the remote AI vision client (never sending Ground Truth).
3. Clicks each returned target coordinate and then the Geetest "确认" button.
4. Independently fetches Ground Truth from a test server or local file.
5. Scores target localization and attribute recognition metrics.
6. Saves per-challenge records and aggregated JSON/Markdown reports.

Any failure degrades cleanly to the human CAPTCHA flow.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from ai_captcha_client import (
        AICaptchaClient,
        AICaptchaPrediction,
        AIClientError,
        AIConfig,
        read_png_dimensions,
    )
except ImportError:  # when imported as collector.captcha_eval from repo root
    from collector.ai_captcha_client import (  # type: ignore
        AICaptchaClient,
        AICaptchaPrediction,
        AIClientError,
        AIConfig,
        read_png_dimensions,
    )

DEFAULT_EVAL_DIR = Path(__file__).resolve().parent / "data" / "captcha_eval"
DEFAULT_IOU_THRESHOLD = 0.5
DEFAULT_CENTER_IN_GT_MIN_IOU = 0.25

CAPTURE_META_JS = """
(customSelectors) => {
  function shown(el) {
    if (!el) return false;
    let node = el;
    while (node && node !== document.documentElement) {
      const style = getComputedStyle(node);
      if (style.display === 'none' || style.visibility === 'hidden') return false;
      node = node.parentElement;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 8 && rect.height > 8;
  }

  const candidates = [];
  if (customSelectors && customSelectors.container) {
    candidates.push(customSelectors.container);
  }
  candidates.push(
    '.geetest_panel_box',
    '.geetest_holder',
    '.geetest_panel',
    '.nc_wrapper',
    '.captchaDilaog',
    '[data-captcha-container]',
    '.captcha-container',
    '#captcha-container',
    '[data-challenge-id]'
  );

  let container = null;
  for (const sel of candidates) {
    for (const el of document.querySelectorAll(sel)) {
      if (shown(el)) {
        container = el;
        break;
      }
    }
    if (container) break;
  }

  // If .captchaDilaog sits inside an Element UI dialog, capture the dialog card
  // (.el-dialog) rather than the full-viewport .el-dialog__wrapper backdrop.
  if (container && container.classList && container.classList.contains('captchaDilaog')) {
    const dialogCard = container.closest('.el-dialog');
    if (dialogCard && shown(dialogCard)) {
      container = dialogCard;
    }
  }

  const geetestBox = document.querySelector('.geetest_panel_box, .geetest_holder');
  const geetestEl = (geetestBox && shown(geetestBox))
    ? geetestBox
    : document.querySelector('.geetest_panel, .nc_wrapper');
  const geetestShown = !!(geetestEl && shown(geetestEl));
  if (geetestShown && (!container || !container.contains(geetestEl))) {
    container = geetestEl;
  }

  const geetestLoading = container && container.querySelector('.geetest_panel_loading');
  const geetestNext = container && container.querySelector('.geetest_panel_next');
  const geetestSuccess = container && container.querySelector('.geetest_panel_success');
  const geetestError = container && container.querySelector('.geetest_panel_error');
  const isGeetestTransition = !!(
    container &&
    !(geetestNext && shown(geetestNext)) &&
    (
      (geetestLoading && shown(geetestLoading)) ||
      (geetestSuccess && shown(geetestSuccess)) ||
      (geetestError && shown(geetestError))
    )
  );

  const hasVisualChallenge = !!(
    (geetestNext && shown(geetestNext)) ||
    (container && [...container.querySelectorAll('canvas, img, iframe, .geetest_table_box, .geetest_item_img')].some((el) => {
      if (!shown(el)) return false;
      const r = el.getBoundingClientRect();
      return r.width > 40 && r.height > 40;
    })) ||
    (container && container.querySelector('[data-challenge-id], [data-captcha-prompt], .captcha-prompt, .captcha-question'))
  );

  const imagesPending = !!(container && [...container.querySelectorAll('img')].some((img) => {
    if (!shown(img)) return false;
    const r = img.getBoundingClientRect();
    return r.width > 20 && r.height > 20 && (!img.complete || img.naturalWidth === 0);
  }));

  const rawContainerText = container
    ? (container.innerText || '').replace(/\\s+/g, ' ').trim()
    : '';
  const isExpiryConfirm = !!(
    container &&
    !hasVisualChallenge &&
    (
      /验证已过期/.test(rawContainerText) ||
      /停留在当前页面/.test(rawContainerText) ||
      (/重新.*验证/.test(rawContainerText) && /当前页面/.test(rawContainerText))
    )
  );
  const isLoadingText = !!(
    container &&
    !hasVisualChallenge &&
    /智能验证检测中/.test(rawContainerText)
  );
  const isPreCaptchaPrompt = isGeetestTransition || isExpiryConfirm || isLoadingText;
  const preCaptchaReason = (isGeetestTransition || isLoadingText)
    ? 'loading'
    : (isExpiryConfirm ? 'expiry_confirm' : '');

  const attrScope = container || document;
  let challengeId = '';
  if (container && container.getAttribute && container.getAttribute('data-challenge-id')) {
    challengeId = container.getAttribute('data-challenge-id').trim();
  }
  if (!challengeId) {
    const idEl = attrScope.querySelector('[data-challenge-id], #challenge-id, .challenge-id');
    if (idEl) {
      challengeId = (
        idEl.getAttribute('data-challenge-id') || idEl.innerText || ''
      ).trim();
    }
  }
  if (!challengeId && typeof window.__CAPTCHA_CHALLENGE_ID__ === 'string') {
    challengeId = window.__CAPTCHA_CHALLENGE_ID__.trim();
  }
  if (!challengeId) {
    try {
      const params = new URLSearchParams(window.location.search || '');
      challengeId = (params.get('challenge_id') || params.get('challengeId') || '').trim();
    } catch (_e) {}
  }

  const promptSelectors = [];
  if (customSelectors && customSelectors.prompt) {
    promptSelectors.push(customSelectors.prompt);
  }
  promptSelectors.push(
    '[data-captcha-prompt]',
    '.captcha-prompt',
    '.captcha-question',
    '.captcha-title',
    '.geetest_tip_content',
    '.nc-lang-cnt',
    '.el-dialog__title'
  );
  let promptText = '';
  for (const sel of promptSelectors) {
    const el = attrScope.querySelector(sel);
    if (el && shown(el)) {
      const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
      if (txt) {
        promptText = txt;
        break;
      }
    }
  }
  if (promptText && container) {
    const tipImg = container.querySelector('.geetest_tip_img');
    const atip = container.querySelector('.geetest_atip_content');
    const atipText = atip && shown(atip) ? (atip.innerText || '').replace(/\\s+/g, ' ').trim() : '';
    if (atipText && !promptText.includes(atipText)) {
      promptText = `${promptText} ${atipText}`.trim();
    }
    if (tipImg && shown(tipImg)) {
      promptText = `${promptText}（目标示例图标见截图上方提示区，请结合九宫格中每个格子内容与示例图对比；若无法确定请返回 null）`;
    }
  }
  if (!promptText && container) {
    promptText = (container.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 300);
  }

  let rect = null;
  if (container) {
    const r = container.getBoundingClientRect();
    rect = {x: r.x, y: r.y, width: r.width, height: r.height};
  }
  return {
    found: !!container,
    is_pre_captcha_prompt: isPreCaptchaPrompt,
    pre_captcha_reason: preCaptchaReason,
    images_pending: imagesPending,
    challenge_id: challengeId,
    prompt_text: promptText,
    rect,
    dpr: Number(window.devicePixelRatio || 1),
  };
}
"""

_COLOR_ALIASES: dict[str, set[str]] = {
    "red": {"red", "红", "红色", "朱红", "深红", "大红"},
    "blue": {"blue", "蓝", "蓝色", "天蓝", "深蓝", "浅蓝"},
    "green": {"green", "绿", "绿色", "深绿", "浅绿", "翠绿"},
    "yellow": {"yellow", "黄", "黄色", "金黄", "明黄"},
    "orange": {"orange", "橙", "橙色", "橘", "橘色", "橘红"},
    "purple": {"purple", "violet", "紫", "紫色"},
    "black": {"black", "黑", "黑色"},
    "white": {"white", "白", "白色"},
    "gray": {"gray", "grey", "灰", "灰色"},
    "pink": {"pink", "粉", "粉色", "粉红", "粉红色"},
    "cyan": {"cyan", "青", "青色"},
    "brown": {"brown", "棕", "棕色", "褐", "褐色", "咖啡色"},
}

_SHAPE_ALIASES: dict[str, set[str]] = {
    "circle": {"circle", "round", "圆", "圆形", "圆圈"},
    "square": {"square", "正方", "正方形", "方块"},
    "rectangle": {"rectangle", "rect", "矩形", "长方形", "长方"},
    "triangle": {"triangle", "三角", "三角形"},
    "star": {"star", "星", "星形", "五角星"},
    "diamond": {"diamond", "rhombus", "菱", "菱形"},
    "oval": {"oval", "ellipse", "椭圆", "椭圆形"},
    "heart": {"heart", "心", "心形", "爱心"},
    "pentagon": {"pentagon", "五边形"},
    "hexagon": {"hexagon", "六边形"},
    "arrow": {"arrow", "箭头"},
}

_SPATIAL_ALIASES: dict[str, set[str]] = {
    "top-left": {"top-left", "upper-left", "左上", "左上方", "左上角"},
    "top-right": {"top-right", "upper-right", "右上", "右上方", "右上角"},
    "bottom-left": {"bottom-left", "lower-left", "左下", "左下方", "左下角"},
    "bottom-right": {"bottom-right", "lower-right", "右下", "右下方", "右下角"},
    "left": {"left", "左", "左侧", "左边"},
    "right": {"right", "右", "右侧", "右边"},
    "above": {"above", "top", "upper", "上", "上方", "上面", "顶部"},
    "below": {"below", "bottom", "lower", "under", "下", "下方", "下面", "底部"},
    "center": {"center", "centre", "middle", "中", "中间", "中心", "正中"},
    "inside": {"inside", "in", "内", "内部", "里面"},
    "between": {"between", "之间"},
    "adjacent": {"adjacent", "next to", "beside", "near", "旁边", "相邻", "附近"},
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _canonical_token(value: str, alias_map: dict[str, set[str]]) -> str:
    norm = re.sub(r"\s+", " ", value.strip().lower())
    if not norm:
        return ""
    for canonical, aliases in alias_map.items():
        if norm == canonical or norm in aliases:
            return canonical
    # Longest-alias-first substring check (handles "top-left" before "left", "左上" before "左")
    ordered: list[tuple[str, str]] = []
    for canonical, aliases in alias_map.items():
        for alias in aliases:
            ordered.append((alias, canonical))
    ordered.sort(key=lambda pair: len(pair[0]), reverse=True)
    for alias, canonical in ordered:
        if alias in norm:
            return canonical
    return norm


def _text_mentions_canonical(text: str, canonical: str, alias_map: dict[str, set[str]]) -> bool:
    if not text or not canonical:
        return False
    norm = text.strip().lower()
    aliases = alias_map.get(canonical, {canonical})
    return any(alias in norm for alias in aliases)


def _extract_bbox(raw: Any) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    try:
        x = float(raw["x"])
        y = float(raw["y"])
        w = float(raw["width"])
        h = float(raw["height"])
    except (KeyError, TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return {"x": x, "y": y, "width": w, "height": h}


def compute_bbox_iou(box_a: dict[str, float] | None, box_b: dict[str, float] | None) -> float:
    """Compute IoU for two {x, y, width, height} boxes."""
    if not box_a or not box_b:
        return 0.0
    ax1, ay1 = box_a["x"], box_a["y"]
    ax2, ay2 = ax1 + box_a["width"], ay1 + box_a["height"]
    bx1, by1 = box_b["x"], box_b["y"]
    bx2, by2 = bx1 + box_b["width"], by1 + box_b["height"]

    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, box_a["width"] * box_a["height"])
    area_b = max(0.0, box_b["width"] * box_b["height"])
    union = area_a + area_b - inter
    if union <= 0.0:
        return 0.0
    return max(0.0, min(1.0, inter / union))


def _bbox_center(box: dict[str, float]) -> tuple[float, float]:
    return (box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0)


def compute_center_distance(
    pred_bbox: dict[str, float] | None,
    gt_bbox: dict[str, float] | None,
    gt_center: dict[str, Any] | None = None,
) -> float | None:
    """Euclidean distance in pixels between predicted and ground-truth centers."""
    if not pred_bbox:
        return None
    px, py = _bbox_center(pred_bbox)
    if isinstance(gt_center, dict) and "x" in gt_center and "y" in gt_center:
        try:
            gx, gy = float(gt_center["x"]), float(gt_center["y"])
        except (TypeError, ValueError):
            return None
    elif gt_bbox:
        gx, gy = _bbox_center(gt_bbox)
    else:
        return None
    return math.hypot(px - gx, py - gy)


def _select_target_object(
    prediction: dict[str, Any],
    pred_bbox: dict[str, float] | None,
) -> dict[str, Any] | None:
    objects = prediction.get("objects")
    if not isinstance(objects, list) or not objects:
        return None
    for obj in objects:
        if isinstance(obj, dict) and (obj.get("is_target") or obj.get("target")):
            return obj
    if pred_bbox:
        best_obj: dict[str, Any] | None = None
        best_score = -1.0
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            obj_box = _extract_bbox(obj.get("bbox"))
            if not obj_box:
                continue
            iou = compute_bbox_iou(pred_bbox, obj_box)
            if iou > best_score:
                best_score = iou
                best_obj = obj
        if best_obj is not None and best_score > 0.0:
            return best_obj
    return objects[0] if isinstance(objects[0], dict) else None


def _match_attribute(
    expected_raw: Any,
    *,
    field_names: tuple[str, ...],
    alias_map: dict[str, set[str]],
    prediction: dict[str, Any],
    target_obj: dict[str, Any] | None,
) -> bool | None:
    if expected_raw is None or str(expected_raw).strip() == "":
        return None
    expected_canonical = _canonical_token(str(expected_raw), alias_map)
    if not expected_canonical:
        return None

    # 1. Check matched target object fields first.
    if target_obj:
        for fname in field_names:
            val = target_obj.get(fname)
            if val is not None and str(val).strip():
                if _canonical_token(str(val), alias_map) == expected_canonical:
                    return True
                if _text_mentions_canonical(str(val), expected_canonical, alias_map):
                    return True
        if target_obj.get("label") and _text_mentions_canonical(
            str(target_obj["label"]), expected_canonical, alias_map
        ):
            return True

    # 2. Check all objects if target object didn't explicitly carry the field.
    objects = prediction.get("objects")
    if not target_obj and isinstance(objects, list):
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            for fname in (*field_names, "label"):
                val = obj.get(fname)
                if val and _text_mentions_canonical(str(val), expected_canonical, alias_map):
                    return True

    # 3. Fallback to reasoning_summary only if structured object field was absent.
    target_has_explicit_field = bool(
        target_obj and any(str(target_obj.get(f) or "").strip() for f in field_names)
    )
    if not target_has_explicit_field:
        summary = str(prediction.get("reasoning_summary") or "")
        if _text_mentions_canonical(summary, expected_canonical, alias_map):
            return True
    return False


def evaluate_prediction(
    prediction: dict[str, Any] | None,
    ground_truth: dict[str, Any] | None,
    *,
    iou_threshold: float = DEFAULT_IOU_THRESHOLD,
) -> dict[str, Any]:
    """Score an AI prediction against Ground Truth across all 7 criteria."""
    if not ground_truth:
        return {
            "ground_truth_available": False,
            "target_correct": None,
            "center_in_target": None,
            "center_distance_px": None,
            "iou": None,
            "color_correct": None,
            "shape_correct": None,
            "spatial_relation_correct": None,
            "multi_condition_correct": None,
        }

    gt_bbox = _extract_bbox(
        ground_truth.get("target_bbox")
        or ground_truth.get("bbox")
        or ground_truth.get("target_box")
    )
    gt_center = ground_truth.get("target_center")
    attrs = ground_truth.get("attributes") if isinstance(ground_truth.get("attributes"), dict) else {}
    expected_color = attrs.get("color", ground_truth.get("color"))
    expected_shape = attrs.get("shape", ground_truth.get("shape"))
    expected_spatial = attrs.get(
        "spatial_relation",
        ground_truth.get("spatial_relation") or attrs.get("spatial") or ground_truth.get("spatial"),
    )
    explicit_multi = attrs.get("multi_condition", ground_truth.get("multi_condition"))

    if not prediction:
        has_multi = bool(explicit_multi) or (
            sum(1 for v in (expected_color, expected_shape, expected_spatial) if v) >= 2
        )
        return {
            "ground_truth_available": True,
            "target_correct": False,
            "center_in_target": False,
            "center_distance_px": None,
            "iou": 0.0,
            "color_correct": False if expected_color else None,
            "shape_correct": False if expected_shape else None,
            "spatial_relation_correct": False if expected_spatial else None,
            "multi_condition_correct": False if has_multi else None,
        }

    pred_bbox = _extract_bbox(prediction.get("target_prediction"))
    iou = compute_bbox_iou(pred_bbox, gt_bbox) if gt_bbox else None
    center_dist = compute_center_distance(pred_bbox, gt_bbox, gt_center)

    center_in_target: bool | None = None
    target_correct: bool | None = None
    if gt_bbox is not None:
        if pred_bbox is None:
            center_in_target = False
            target_correct = False
        else:
            cx, cy = _bbox_center(pred_bbox)
            center_in_target = (
                gt_bbox["x"] <= cx <= gt_bbox["x"] + gt_bbox["width"]
                and gt_bbox["y"] <= cy <= gt_bbox["y"] + gt_bbox["height"]
            )
            target_correct = bool(
                (iou is not None and iou >= iou_threshold)
                or (center_in_target and iou is not None and iou >= DEFAULT_CENTER_IN_GT_MIN_IOU)
            )
    elif gt_center is not None:
        hit_radius = float(ground_truth.get("hit_radius") or 24.0)
        target_correct = center_dist is not None and center_dist <= hit_radius

    target_obj = _select_target_object(prediction, pred_bbox)
    color_correct = _match_attribute(
        expected_color,
        field_names=("color",),
        alias_map=_COLOR_ALIASES,
        prediction=prediction,
        target_obj=target_obj,
    )
    shape_correct = _match_attribute(
        expected_shape,
        field_names=("shape",),
        alias_map=_SHAPE_ALIASES,
        prediction=prediction,
        target_obj=target_obj,
    )
    spatial_correct = _match_attribute(
        expected_spatial,
        field_names=("spatial_relation", "spatial", "position"),
        alias_map=_SPATIAL_ALIASES,
        prediction=prediction,
        target_obj=target_obj,
    )

    present_attrs = [v for v in (color_correct, shape_correct, spatial_correct) if v is not None]
    is_multi = bool(explicit_multi) or len(present_attrs) >= 2
    multi_condition_correct: bool | None = None
    if is_multi:
        checks = list(present_attrs)
        if target_correct is not None:
            checks.append(target_correct)
        multi_condition_correct = bool(checks) and all(checks)

    return {
        "ground_truth_available": True,
        "target_correct": target_correct,
        "center_in_target": center_in_target,
        "center_distance_px": round(center_dist, 3) if center_dist is not None else None,
        "iou": round(iou, 4) if iou is not None else None,
        "color_correct": color_correct,
        "shape_correct": shape_correct,
        "spatial_relation_correct": spatial_correct,
        "multi_condition_correct": multi_condition_correct,
    }


def _rate(values: list[bool]) -> float | None:
    if not values:
        return None
    return round(sum(1 for v in values if v) / len(values), 4)


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _summarize_bucket(records: list[dict[str, Any]]) -> dict[str, Any]:
    target_bools: list[bool] = []
    ious: list[float] = []
    distances: list[float] = []
    colors: list[bool] = []
    shapes: list[bool] = []
    spatials: list[bool] = []
    multis: list[bool] = []
    latencies: list[float] = []
    uncertain_count = 0
    error_count = 0

    for rec in records:
        status = rec.get("status")
        if status == "uncertain":
            uncertain_count += 1
        elif status == "error":
            error_count += 1
        lat = rec.get("latency_ms")
        if isinstance(lat, (int, float)):
            latencies.append(float(lat))

        ev = rec.get("evaluation") or {}
        if not ev.get("ground_truth_available"):
            continue
        if isinstance(ev.get("target_correct"), bool):
            target_bools.append(ev["target_correct"])
        if isinstance(ev.get("iou"), (int, float)):
            ious.append(float(ev["iou"]))
        if isinstance(ev.get("center_distance_px"), (int, float)):
            distances.append(float(ev["center_distance_px"]))
        if isinstance(ev.get("color_correct"), bool):
            colors.append(ev["color_correct"])
        if isinstance(ev.get("shape_correct"), bool):
            shapes.append(ev["shape_correct"])
        if isinstance(ev.get("spatial_relation_correct"), bool):
            spatials.append(ev["spatial_relation_correct"])
        if isinstance(ev.get("multi_condition_correct"), bool):
            multis.append(ev["multi_condition_correct"])

    p95_latency = None
    if latencies:
        ordered = sorted(latencies)
        idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
        p95_latency = round(ordered[idx], 2)

    return {
        "total": len(records),
        "ground_truth_count": len(target_bools),
        "target_accuracy": _rate(target_bools),
        "avg_iou": _mean(ious),
        "avg_center_distance_px": _mean(distances),
        "color_accuracy": _rate(colors),
        "shape_accuracy": _rate(shapes),
        "spatial_relation_accuracy": _rate(spatials),
        "multi_condition_accuracy": _rate(multis),
        "uncertain_count": uncertain_count,
        "error_count": error_count,
        "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
        "p95_latency_ms": p95_latency,
    }


def generate_report(
    records: list[dict[str, Any]],
    *,
    duplicate_triggers: int = 0,
) -> dict[str, Any]:
    """Build overall + by-difficulty + by-question-type evaluation report."""
    by_difficulty_groups: dict[str, list[dict[str, Any]]] = {}
    by_type_groups: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        diff = str(rec.get("difficulty") or "unknown")
        qtype = str(rec.get("question_type") or "unknown")
        by_difficulty_groups.setdefault(diff, []).append(rec)
        by_type_groups.setdefault(qtype, []).append(rec)

    return {
        "generated_at_utc": _utc_now(),
        "duplicate_triggers": duplicate_triggers,
        "overall": _summarize_bucket(records),
        "by_difficulty": {
            key: _summarize_bucket(items)
            for key, items in sorted(by_difficulty_groups.items())
        },
        "by_question_type": {
            key: _summarize_bucket(items)
            for key, items in sorted(by_type_groups.items())
        },
    }


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value * 100:.1f}%"


def _fmt_num(value: float | None, suffix: str = "") -> str:
    if value is None:
        return "-"
    return f"{value:.2f}{suffix}"


def render_markdown_report(report: dict[str, Any]) -> str:
    overall = report.get("overall") or {}
    lines = [
        "# 验证码 AI 对抗评测报告",
        "",
        f"- 生成时间 (UTC): `{report.get('generated_at_utc', '')}`",
        f"- 挑战总数: `{overall.get('total', 0)}` (有 Ground Truth: `{overall.get('ground_truth_count', 0)}`)",
        f"- 重复触发拦截数: `{report.get('duplicate_triggers', 0)}`",
        f"- 不确定结果数: `{overall.get('uncertain_count', 0)}` | AI 异常降级数: `{overall.get('error_count', 0)}`",
        "",
        "## 总体指标",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 目标区域准确率 | {_fmt_pct(overall.get('target_accuracy'))} |",
        f"| 平均 IoU | {_fmt_num(overall.get('avg_iou'))} |",
        f"| 平均中心点距离 | {_fmt_num(overall.get('avg_center_distance_px'), ' px')} |",
        f"| 颜色识别准确率 | {_fmt_pct(overall.get('color_accuracy'))} |",
        f"| 形状识别准确率 | {_fmt_pct(overall.get('shape_accuracy'))} |",
        f"| 空间关系准确率 | {_fmt_pct(overall.get('spatial_relation_accuracy'))} |",
        f"| 多条件组合准确率 | {_fmt_pct(overall.get('multi_condition_accuracy'))} |",
        f"| 平均推理耗时 | {_fmt_num(overall.get('avg_latency_ms'), ' ms')} |",
        f"| P95 推理耗时 | {_fmt_num(overall.get('p95_latency_ms'), ' ms')} |",
    ]

    for title, section_key in (("按难度分析", "by_difficulty"), ("按题型分析", "by_question_type")):
        groups = report.get(section_key) or {}
        if not groups:
            continue
        lines.extend([
            "",
            f"## {title}",
            "",
            "| 分组 | 样本数 | GT 数 | 目标准确率 | 平均 IoU | 中心距离 | 颜色 | 形状 | 空间关系 | 多条件 | 平均耗时 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for name, stats in groups.items():
            lines.append(
                f"| {name} | {stats['total']} | {stats['ground_truth_count']} | "
                f"{_fmt_pct(stats['target_accuracy'])} | {_fmt_num(stats['avg_iou'])} | "
                f"{_fmt_num(stats['avg_center_distance_px'], ' px')} | "
                f"{_fmt_pct(stats['color_accuracy'])} | {_fmt_pct(stats['shape_accuracy'])} | "
                f"{_fmt_pct(stats['spatial_relation_accuracy'])} | "
                f"{_fmt_pct(stats['multi_condition_accuracy'])} | "
                f"{_fmt_num(stats['avg_latency_ms'], ' ms')} |"
            )
    lines.append("")
    return "\n".join(lines)


def fetch_ground_truth(
    challenge_id: str,
    *,
    gt_url: str | None = None,
    gt_file: Path | None = None,
    gt_token: str | None = None,
    timeout: float = 10.0,
    urlopen: Any = None,
) -> dict[str, Any] | None:
    """Independently load Ground Truth from local file or test server.

    Never called before/inside AI inference; Ground Truth is never passed to AI.
    """
    resolved_file = gt_file
    if resolved_file is None:
        env_file = (os.environ.get("CAPTCHA_GROUND_TRUTH_FILE") or "").strip()
        if env_file:
            resolved_file = Path(env_file)

    if resolved_file is not None and resolved_file.is_file():
        try:
            data = json.loads(resolved_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if challenge_id in data and isinstance(data[challenge_id], dict):
                    return dict(data[challenge_id])
                if str(data.get("challenge_id") or "") == challenge_id:
                    return dict(data)
            elif isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and str(item.get("challenge_id") or "") == challenge_id:
                        return dict(item)
        except Exception as exc:
            print(f"[ai-eval] 读取本地 Ground Truth 文件失败: {exc}")

    resolved_url = (gt_url or os.environ.get("CAPTCHA_GROUND_TRUTH_URL") or "").strip()
    if not resolved_url:
        return None

    encoded_id = urllib.parse.quote(challenge_id, safe="")
    if "{challenge_id}" in resolved_url:
        url = resolved_url.replace("{challenge_id}", encoded_id)
    else:
        sep = "&" if "?" in resolved_url else "?"
        url = f"{resolved_url}{sep}challenge_id={encoded_id}"

    headers = {"Accept": "application/json"}
    token = (gt_token or os.environ.get("CAPTCHA_GROUND_TRUTH_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    opener = urlopen or urllib.request.urlopen
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with opener(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            if "ground_truth" in parsed and isinstance(parsed["ground_truth"], dict):
                return dict(parsed["ground_truth"])
            return parsed
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            print(f"[ai-eval] Ground Truth 接口返回 HTTP {exc.code}")
    except Exception as exc:
        print(f"[ai-eval] 获取 Ground Truth 失败: {exc}")
    return None


CONFIRM_BUTTON_JS = """
() => {
  function shown(el) {
    if (!el) return false;
    let node = el;
    while (node && node !== document.documentElement) {
      const style = getComputedStyle(node);
      if (style.display === 'none' || style.visibility === 'hidden') return false;
      node = node.parentElement;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 8 && rect.height > 8;
  }
  const roots = [
    document.querySelector('.geetest_panel_box'),
    document.querySelector('.geetest_panel'),
    document.querySelector('.captchaDilaog')
  ].filter(Boolean);
  const root = roots.find(shown) || document;
  const preferred = root.querySelector('.geetest_btn, .geetest_btn_click, .geetest_confirm');
  let target = preferred && shown(preferred) ? preferred : null;
  if (!target) {
    const candidates = [...root.querySelectorAll('button, [role="button"], a, span')];
    target = candidates.find((el) => {
      if (!shown(el)) return false;
      const text = (el.innerText || el.textContent || '').replace(/\\s+/g, '');
      return text === '确认';
    }) || null;
  }
  if (!target) {
    const buttons = [...root.querySelectorAll('button')];
    target = buttons.find((el) => shown(el) && /确认/.test(el.innerText || el.textContent || '')) || null;
  }
  if (!target) return null;
  const r = target.getBoundingClientRect();
  return {
    x: r.x + r.width / 2,
    y: r.y + r.height / 2,
    width: r.width,
    height: r.height,
    text: (target.innerText || target.textContent || '').trim().slice(0, 20),
  };
}
"""


def auto_solve_enabled() -> bool:
    """Whether the AI click coordinates should actually be clicked.

    Defaults to enabled: the caller only reaches this after a CAPTCHA was
    detected and AI inference produced a confident prediction. Set
    CAPTCHA_AUTO_SOLVE=0 to go back to pure human resolution.
    """
    raw = (os.environ.get("CAPTCHA_AUTO_SOLVE") or "").strip().lower()
    if not raw:
        return True
    return raw not in {"0", "false", "no", "off"}


def auto_solve_min_confidence() -> float:
    raw = (os.environ.get("CAPTCHA_AUTO_SOLVE_MIN_CONFIDENCE") or "").strip()
    if not raw:
        return 0.5
    try:
        value = float(raw)
    except ValueError:
        return 0.5
    return max(0.0, min(1.0, value))


def _prediction_clicks(prediction: Any) -> tuple[list[dict[str, float]], float | None, bool]:
    if prediction is None:
        return [], None, True
    if isinstance(prediction, dict):
        points = prediction.get("click_points") or []
        confidence = prediction.get("confidence")
        uncertain = bool(prediction.get("is_uncertain"))
    else:
        points = getattr(prediction, "click_points", []) or []
        confidence = getattr(prediction, "confidence", None)
        uncertain = bool(getattr(prediction, "is_uncertain", False))
    normalized: list[dict[str, float]] = []
    for point in points:
        if not isinstance(point, dict):
            continue
        try:
            normalized.append({"x": float(point["x"]), "y": float(point["y"])})
        except (KeyError, TypeError, ValueError):
            continue
    try:
        conf = float(confidence) if confidence is not None else None
    except (TypeError, ValueError):
        conf = None
    return normalized, conf, uncertain


def image_point_to_page(
    point: dict[str, float],
    capture: dict[str, Any],
) -> tuple[float, float] | None:
    """Map a screenshot-pixel coordinate back to viewport CSS coordinates.

    Screenshots may be clipped to the CAPTCHA container and can be scaled by
    devicePixelRatio, so use image_width / clip.width instead of assuming 1:1.
    """
    try:
        image_width = float(capture.get("image_width") or 0)
        image_height = float(capture.get("image_height") or 0)
        x = float(point["x"])
        y = float(point["y"])
    except (KeyError, TypeError, ValueError):
        return None
    if image_width <= 0 or image_height <= 0:
        return None
    if not (0.0 <= x <= image_width and 0.0 <= y <= image_height):
        return None

    clip = capture.get("clip")
    if not isinstance(clip, dict):
        rect = capture.get("rect")
        if isinstance(rect, dict):
            clip = {
                "x": max(0.0, float(rect.get("x") or 0.0)),
                "y": max(0.0, float(rect.get("y") or 0.0)),
                "width": float(rect.get("width") or 0.0),
                "height": float(rect.get("height") or 0.0),
            }
    if isinstance(clip, dict):
        clip_width = float(clip.get("width") or 0.0)
        clip_height = float(clip.get("height") or 0.0)
        if clip_width > 8 and clip_height > 8:
            scale_x = image_width / clip_width
            scale_y = image_height / clip_height
            return (
                float(clip.get("x") or 0.0) + x / scale_x,
                float(clip.get("y") or 0.0) + y / scale_y,
            )

    dpr = float(capture.get("dpr") or 1.0)
    if dpr <= 0:
        dpr = 1.0
    return x / dpr, y / dpr


def _capture_still_current(page: Any, capture: dict[str, Any]) -> bool:
    """Guard against clicking stale coordinates after a slow AI inference."""
    try:
        meta = page.evaluate(
            CAPTURE_META_JS,
            {
                "container": (os.environ.get("CAPTCHA_SELECTOR") or "").strip(),
                "prompt": (os.environ.get("CAPTCHA_PROMPT_SELECTOR") or "").strip(),
            },
        )
    except Exception:
        # Cannot re-check; the caller still verifies CAPTCHA presence.
        return True
    if not isinstance(meta, dict) or not meta.get("found"):
        return False
    if meta.get("is_pre_captcha_prompt"):
        return False

    expected_id = str(capture.get("challenge_id") or "").strip()
    current_id = str(meta.get("challenge_id") or "").strip()
    if expected_id and not expected_id.startswith("auto-") and current_id:
        return expected_id == current_id

    expected_prompt = re.sub(r"\s+", " ", str(capture.get("prompt_text") or "")).strip()
    current_prompt = re.sub(r"\s+", " ", str(meta.get("prompt_text") or "")).strip()
    if expected_prompt and current_prompt and expected_prompt != current_prompt:
        return False

    # Auto challenge IDs are content hashes. For those, compare the current
    # screenshot with the one sent to the AI so that a refreshed challenge with
    # the same prompt never receives clicks at stale coordinates.
    expected_hash = str(capture.get("image_sha256") or "")
    if expected_id.startswith("auto-") and expected_hash and hasattr(page, "screenshot"):
        try:
            clip = capture.get("clip")
            if isinstance(clip, dict) and clip.get("width", 0) > 8:
                current_png = page.screenshot(type="png", clip=clip, timeout=5_000)
            else:
                current_png = page.screenshot(type="png", timeout=5_000)
            if hashlib.sha256(current_png).hexdigest() != expected_hash:
                return False
        except Exception:
            pass
    return True


def click_captcha_with_prediction(
    page: Any,
    capture: dict[str, Any],
    prediction: Any,
    *,
    min_confidence: float | None = None,
    result_timeout: float = 8.0,
) -> dict[str, Any]:
    """Click every predicted target, then click the Geetest '确认' button.

    Any abnormal situation returns a non-'solved' status instead of raising;
    the caller falls back to the original human-resolution flow.
    """
    if not auto_solve_enabled():
        return {"status": "disabled"}
    if not (hasattr(page, "mouse") and getattr(page, "mouse", None) is not None):
        return {"status": "skipped", "reason": "no_mouse_control"}

    points, confidence, uncertain = _prediction_clicks(prediction)
    threshold = auto_solve_min_confidence() if min_confidence is None else min_confidence
    if uncertain:
        return {"status": "skipped", "reason": "uncertain"}
    if not points:
        return {"status": "skipped", "reason": "no_click_points"}
    if confidence is None or confidence < threshold:
        return {
            "status": "skipped",
            "reason": "low_confidence",
            "confidence": confidence,
            "threshold": threshold,
        }
    if not _page_still_has_captcha(page):
        return {"status": "aborted", "reason": "captcha_gone"}
    if not _capture_still_current(page, capture):
        return {"status": "aborted", "reason": "challenge_changed"}

    mapped: list[dict[str, float]] = []
    for point in points:
        page_point = image_point_to_page(point, capture)
        if page_point is None:
            continue
        mapped.append({"x": round(page_point[0], 2), "y": round(page_point[1], 2)})
    if not mapped:
        return {"status": "skipped", "reason": "unmappable_click_points"}

    for click in mapped:
        if not _page_still_has_captcha(page):
            return {"status": "solved", "reason": "captcha_gone", "clicks": mapped}
        try:
            page.mouse.click(click["x"], click["y"])
        except Exception as exc:
            return {"status": "failed", "reason": f"click_error: {exc}", "clicks": mapped}
        delay = random.uniform(0.5, 0.8)
        try:
            page.wait_for_timeout(int(delay * 1000))
        except Exception:
            time.sleep(delay)

    try:
        confirm = page.evaluate(CONFIRM_BUTTON_JS)
    except Exception as exc:
        return {"status": "failed", "reason": f"confirm_lookup_error: {exc}", "clicks": mapped}
    if not isinstance(confirm, dict):
        return {"status": "failed", "reason": "confirm_button_not_found", "clicks": mapped}

    try:
        page.mouse.click(float(confirm.get("x", 0.0)), float(confirm.get("y", 0.0)))
    except Exception as exc:
        return {"status": "failed", "reason": f"confirm_click_error: {exc}", "clicks": mapped}

    deadline = time.monotonic() + max(1.0, result_timeout)
    while time.monotonic() < deadline:
        try:
            page.wait_for_timeout(200)
        except Exception:
            time.sleep(0.2)
        if not _page_still_has_captcha(page):
            return {"status": "solved", "clicks": mapped}
    return {"status": "failed", "reason": "captcha_still_visible", "clicks": mapped}


def _page_still_has_captcha(page: Any) -> bool:
    try:
        return bool(
            page.evaluate(
                """() => {
                  const dialog = document.querySelector('.captchaDilaog');
                  const wrap = dialog && dialog.closest('.el-dialog__wrapper');
                  const sels = [wrap, dialog, document.querySelector('.geetest_panel_box, .geetest_panel, .nc_wrapper'),
                                document.querySelector('[data-captcha-container], .captcha-container, #captcha-container')];
                  return sels.some((el) => {
                    if (!el) return false;
                    const s = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 8 && r.height > 8;
                  });
                }"""
            )
        )
    except Exception:
        return False


def capture_captcha_challenge(page: Any) -> dict[str, Any] | None:
    """Capture CAPTCHA screenshot, dimensions, prompt text, and challenge_id.

    Returns None if the CAPTCHA disappears during capture.
    """
    custom = {
        "container": (os.environ.get("CAPTCHA_SELECTOR") or "").strip(),
        "prompt": (os.environ.get("CAPTCHA_PROMPT_SELECTOR") or "").strip(),
    }
    try:
        meta = page.evaluate(CAPTURE_META_JS, custom)
    except Exception as exc:
        print(f"[ai-eval] 提取验证码元数据失败，降级回人工流程: {exc}")
        return None

    if not isinstance(meta, dict) or not meta.get("found"):
        return None

    if meta.get("is_pre_captcha_prompt"):
        return {
            "pre_captcha_prompt": True,
            "pre_captcha_reason": str(meta.get("pre_captcha_reason") or "expiry_confirm"),
            "prompt_text": str(meta.get("prompt_text") or "").strip(),
        }

    for _ in range(10):
        if not meta.get("images_pending") or not hasattr(page, "wait_for_timeout"):
            break
        try:
            page.wait_for_timeout(250)
            meta = page.evaluate(CAPTURE_META_JS, custom)
        except Exception:
            break
        if not isinstance(meta, dict) or not meta.get("found"):
            return None
        if meta.get("is_pre_captcha_prompt"):
            return {
                "pre_captcha_prompt": True,
                "pre_captcha_reason": str(meta.get("pre_captcha_reason") or "expiry_confirm"),
                "prompt_text": str(meta.get("prompt_text") or "").strip(),
            }

    screenshot_bytes: bytes | None = None
    rect = meta.get("rect")
    used_clip: dict[str, float] | None = None
    try:
        if isinstance(rect, dict) and rect.get("width", 0) > 8 and rect.get("height", 0) > 8:
            clip = {
                "x": max(0.0, float(rect["x"])),
                "y": max(0.0, float(rect["y"])),
                "width": float(rect["width"]),
                "height": float(rect["height"]),
            }
            used_clip = clip
            screenshot_bytes = page.screenshot(type="png", clip=clip, timeout=5_000)
        else:
            screenshot_bytes = page.screenshot(type="png", timeout=5_000)
    except Exception as exc:
        print(f"[ai-eval] 验证码在截图过程中消失或不可用，跳过 AI 评测: {exc}")
        return None

    if not screenshot_bytes or not _page_still_has_captcha(page):
        print("[ai-eval] 验证码在截图过程中已消失，跳过 AI 评测。")
        return None

    dims = read_png_dimensions(screenshot_bytes)
    if dims is None:
        print("[ai-eval] 截图不是有效 PNG，跳过 AI 评测。")
        return None
    image_width, image_height = dims

    prompt_text = str(meta.get("prompt_text") or "").strip()
    challenge_id = str(meta.get("challenge_id") or "").strip()
    if not challenge_id:
        digest = hashlib.sha256(screenshot_bytes + prompt_text.encode("utf-8")).hexdigest()[:12]
        challenge_id = f"auto-{digest}"

    return {
        "challenge_id": challenge_id,
        "prompt_text": prompt_text,
        "image_bytes": screenshot_bytes,
        "image_width": image_width,
        "image_height": image_height,
        "rect": rect,
        "clip": used_clip,
        "dpr": meta.get("dpr", 1),
        "image_sha256": hashlib.sha256(screenshot_bytes).hexdigest(),
    }


class CaptchaEvaluator:
    """Coordinates AI inference, Ground Truth scoring, and report persistence."""

    def __init__(
        self,
        *,
        eval_dir: Path | None = None,
        client: AICaptchaClient | None = None,
        gt_fetcher: Any = None,
    ) -> None:
        env_dir = (os.environ.get("CAPTCHA_EVAL_DIR") or "").strip()
        self.eval_dir = eval_dir or (Path(env_dir) if env_dir else DEFAULT_EVAL_DIR)
        self.client = client or AICaptchaClient()
        self.gt_fetcher = gt_fetcher or fetch_ground_truth
        self.seen_challenge_ids: set[str] = set()
        self.duplicate_triggers: int = 0
        self._waiting_for_reverify_logged: bool = False

    @property
    def records_path(self) -> Path:
        return self.eval_dir / "records.jsonl"

    @property
    def report_json_path(self) -> Path:
        return self.eval_dir / "report.json"

    @property
    def report_md_path(self) -> Path:
        return self.eval_dir / "report.md"

    def load_records(self) -> list[dict[str, Any]]:
        if not self.records_path.is_file():
            return []
        records: list[dict[str, Any]] = []
        for line in self.records_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    records.append(item)
            except json.JSONDecodeError:
                continue
        return records

    def _save_screenshot(self, challenge_id: str, image_bytes: bytes) -> Path:
        safe_id = re.sub(r"[^0-9A-Za-z._-]+", "_", challenge_id).strip("_") or "challenge"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_dir = self.eval_dir / "screenshots"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{safe_id}_{stamp}.png"
        path.write_bytes(image_bytes)
        (self.eval_dir / "latest.png").write_bytes(image_bytes)
        print(f"[ai-eval] 验证码截图已保存: {path}（最新截图: {self.eval_dir / 'latest.png'}）")
        return path

    def _persist_record_and_reports(self, record: dict[str, Any]) -> None:
        self.eval_dir.mkdir(parents=True, exist_ok=True)
        with self.records_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

        safe_id = re.sub(r"[^0-9A-Za-z._-]+", "_", str(record.get("challenge_id") or "challenge"))
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        challenge_path = self.eval_dir / "challenges" / f"{safe_id}_{stamp}.json"
        _atomic_write_json(challenge_path, record)

        all_records = self.load_records()
        report = generate_report(all_records, duplicate_triggers=self.duplicate_triggers)
        _atomic_write_json(self.report_json_path, report)
        _atomic_write_text(self.report_md_path, render_markdown_report(report))

    def evaluate_challenge(
        self,
        *,
        challenge_id: str,
        prompt_text: str,
        image_bytes: bytes,
        image_width: int | None = None,
        image_height: int | None = None,
        page: Any = None,
        capture: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run one end-to-end evaluation; optionally click the predicted coordinates."""
        if not self.client.config.enabled:
            return {"status": "disabled", "challenge_id": challenge_id}

        if challenge_id in self.seen_challenge_ids:
            self.duplicate_triggers += 1
            print(f"[ai-eval] 重复触发 Challenge ID={challenge_id}，跳过重复推理。")
            all_records = self.load_records()
            if all_records:
                report = generate_report(all_records, duplicate_triggers=self.duplicate_triggers)
                _atomic_write_json(self.report_json_path, report)
                _atomic_write_text(self.report_md_path, render_markdown_report(report))
            return {"status": "duplicate", "challenge_id": challenge_id}

        self.seen_challenge_ids.add(challenge_id)
        if image_width is None or image_height is None:
            dims = read_png_dimensions(image_bytes)
            if dims is not None:
                image_width, image_height = dims

        screenshot_path = self._save_screenshot(challenge_id, image_bytes)

        prediction: AICaptchaPrediction | None = None
        error_type: str | None = None
        error_message: str | None = None
        started = time.monotonic()
        try:
            prediction = self.client.analyze_captcha(
                image_bytes=image_bytes,
                prompt_text=prompt_text,
                image_width=image_width,
                image_height=image_height,
                challenge_id=challenge_id,
            )
        except AIClientError as exc:
            error_type = exc.error_type
            error_message = str(exc)
        except Exception as exc:
            error_type = "unexpected_error"
            error_message = str(exc)
        elapsed_ms = (
            prediction.latency_ms
            if prediction is not None
            else (time.monotonic() - started) * 1000.0
        )

        # Ground Truth is fetched independently AFTER AI inference and never sent to AI.
        pred_dict = prediction.parsed_json if prediction is not None else None

        if prediction is None:
            status = "error"
        elif prediction.is_uncertain:
            status = "uncertain"
        else:
            status = "evaluated"

        auto_click: dict[str, Any] | None = None
        if status == "evaluated" and page is not None and capture is not None:
            auto_click = click_captcha_with_prediction(page, capture, prediction)
            if auto_click.get("status") == "solved":
                print(
                    f"[ai-eval] Challenge={challenge_id} 已按 AI 坐标自动点击并通过验证"
                    f"（clicks={auto_click.get('clicks')}）。"
                )
            elif auto_click.get("status") not in {"disabled", "skipped"}:
                print(
                    f"[ai-eval] Challenge={challenge_id} 自动点击未通过"
                    f"（{auto_click.get('status')}: {auto_click.get('reason')}），降级回人工流程。"
                )

        if status in {"error", "uncertain"}:
            # Let the collector-level retry loop re-analyze this challenge
            # instead of rejecting the retry as a duplicate trigger.
            self.seen_challenge_ids.discard(challenge_id)
        elif (
            status == "evaluated"
            and auto_click is not None
            and auto_click.get("status") != "solved"
        ):
            # A failed click normally refreshes the challenge. If the id stays
            # the same, a retry still gets a fresh screenshot and inference.
            self.seen_challenge_ids.discard(challenge_id)

        ground_truth = self.gt_fetcher(challenge_id)
        evaluation = evaluate_prediction(pred_dict, ground_truth)

        difficulty = "unknown"
        question_type = "unknown"
        if isinstance(ground_truth, dict):
            difficulty = str(ground_truth.get("difficulty") or "unknown")
            question_type = str(ground_truth.get("question_type") or "unknown")

        record: dict[str, Any] = {
            "timestamp_utc": _utc_now(),
            "challenge_id": challenge_id,
            "status": status,
            "difficulty": difficulty,
            "question_type": question_type,
            "screenshot_path": str(screenshot_path),
            "image_width": image_width,
            "image_height": image_height,
            "prompt_text": prompt_text,
            "model": prediction.model if prediction else self.client.config.model,
            "raw_output": prediction.raw_output if prediction else None,
            "parsed_json": prediction.parsed_json if prediction else None,
            "target_prediction": prediction.target_prediction if prediction else None,
            "click_points": prediction.click_points if prediction else [],
            "confidence": prediction.confidence if prediction else None,
            "reasoning_summary": prediction.reasoning_summary if prediction else None,
            "uncertainties": prediction.uncertainties if prediction else [],
            "ground_truth": ground_truth,
            "evaluation": evaluation,
            "auto_click": auto_click,
            "latency_ms": round(elapsed_ms, 2),
            "error_type": error_type,
            "error_message": error_message,
        }
        self._persist_record_and_reports(record)

        if status == "error":
            print(f"[ai-eval] AI 识别异常 ({error_type})，已降级回原有人工流程: {error_message}")
        elif status == "uncertain":
            print(
                f"[ai-eval] Challenge={challenge_id} AI 返回不确定结果"
                f"（uncertainties={record['uncertainties']}），交由人工处理。"
            )
        else:
            gt_msg = ""
            if evaluation.get("ground_truth_available"):
                gt_msg = (
                    f" | 命中={evaluation['target_correct']}"
                    f" IoU={evaluation['iou']}"
                    f" 距离={evaluation['center_distance_px']}px"
                )
            print(
                f"[ai-eval] Challenge={challenge_id} 预测={record['target_prediction']} "
                f"置信度={record['confidence']} 耗时={record['latency_ms']}ms{gt_msg}"
            )
        return record

    def evaluate_page(self, page: Any) -> dict[str, Any] | None:
        """Capture CAPTCHA from a Playwright page and evaluate it safely."""
        if not self.client.config.enabled:
            return {"status": "disabled"}
        capture = capture_captcha_challenge(page)
        if capture is None:
            return None
        if capture.get("pre_captcha_prompt"):
            if not self._waiting_for_reverify_logged:
                reason = capture.get("pre_captcha_reason")
                if reason == "loading":
                    print("[ai-eval] 极验处于“智能验证检测中”加载状态，等待真实验证码出现后再截图...")
                else:
                    print("[ai-eval] 检测到“验证已过期”确认弹窗，等待点击“重新验证”后截取真实验证码...")
                self._waiting_for_reverify_logged = True
            return {"status": "pre_captcha"}
        self._waiting_for_reverify_logged = False
        return self.evaluate_challenge(
            challenge_id=capture["challenge_id"],
            prompt_text=capture["prompt_text"],
            image_bytes=capture["image_bytes"],
            image_width=capture["image_width"],
            image_height=capture["image_height"],
            page=page,
            capture=capture,
        )


_DEFAULT_EVALUATOR: CaptchaEvaluator | None = None


def get_default_evaluator() -> CaptchaEvaluator:
    global _DEFAULT_EVALUATOR
    if _DEFAULT_EVALUATOR is None:
        _DEFAULT_EVALUATOR = CaptchaEvaluator()
    return _DEFAULT_EVALUATOR


def evaluate_captcha_on_page(page: Any) -> dict[str, Any] | None:
    """Safe hook called by collect.py when a CAPTCHA is detected.

    Never raises: any exception is logged and human verification proceeds.
    """
    try:
        return get_default_evaluator().evaluate_page(page)
    except Exception as exc:
        print(f"[ai-eval] 验证码 AI 评测异常，自动降级回人工流程: {exc}")
        return None
