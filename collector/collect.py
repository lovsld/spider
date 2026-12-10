#!/usr/bin/env python3
"""Human-supervised collector for publicly disclosed MOHURD company records.

Opens https://jzsc.mohurd.gov.cn/data/company, applies the public filters
(default: 建筑工程施工总承包一级, 企业注册属地 山东; see --qualification /
--city / --county / --traverse for the full Shandong traversal in
docs/COLLECTOR.md), then opens each result and reads the detail sections.
Verification dialogs are never solved or bypassed; the script waits until
a person finishes them in the visible browser.

Detail tables use rowspan. Cells are mapped by Element UI column class and
rowspan is carried forward, so a qualification name on a later row keeps the
certificate number and dates from the merged cells above it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright
except ModuleNotFoundError:  # --plan-only and unit tests must work without it
    Locator = Page = object  # type: ignore
    class PlaywrightTimeoutError(Exception):  # type: ignore
        pass
    sync_playwright = None  # type: ignore

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

TARGET_URL = "https://jzsc.mohurd.gov.cn/data/company"
DATA_DIR = Path(__file__).resolve().parent / "data"
DEFAULT_OUTPUT = DATA_DIR / "mohurd_shandong_level1.json"
DEFAULT_STATE = DATA_DIR / "mohurd_shandong_level1.state.json"
DEFAULT_PROFILE = Path(__file__).resolve().parents[1] / "playwright_profile"
BARK_URL_FILE = Path(__file__).resolve().parents[1] / "bark.url"
WAIT_MIN_SECONDS = 0.5
WAIT_MAX_SECONDS = 0.8
QUALIFICATION_NAME = "建筑工程施工总承包一级"
REGION_NAME = "山东"

# Traversal support (see filters.py / docs/COLLECTOR.md). The current combo
# is set by collect() before a run; scrape_detail stamps it on each record.
try:
    from filters import QueryCombo
except ImportError:  # when imported as a package/module from repo root
    from collector.filters import QueryCombo  # type: ignore

try:
    from captcha_eval import evaluate_captcha_on_page
except ImportError:
    try:
        from collector.captcha_eval import evaluate_captcha_on_page  # type: ignore
    except Exception:
        evaluate_captcha_on_page = None  # type: ignore
CURRENT_COMBO: QueryCombo | None = None

SECTIONS = (
    "企业资质资格",
    "注册人员",
    "工程项目",
    "业绩技术指标",
    "不良行为",
    "黑名单记录",
    "失信联合惩戒记录",
    "变更记录",
)
CREDIT_CODE_RE = re.compile(r"^[0-9A-Z]{15,18}$")

CAPTCHA_JS = """
() => {
  function shown(el) {
    let node = el;
    while (node && node !== document.documentElement) {
      const style = getComputedStyle(node);
      if (style.display === 'none' || style.visibility === 'hidden') return false;
      node = node.parentElement;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 8 && rect.height > 8;
  }
  const dialog = document.querySelector('.captchaDilaog');
  const wrap = dialog && dialog.closest('.el-dialog__wrapper');
  if (wrap && shown(wrap)) return true;
  const geetest = document.querySelector('.geetest_panel_box, .geetest_panel, .nc_wrapper');
  return !!(geetest && shown(geetest));
}
"""

REVERIFY_PROMPT_JS = """
(shouldClick) => {
  function shown(el) {
    let node = el;
    while (node && node !== document.documentElement) {
      const style = getComputedStyle(node);
      if (style.display === 'none' || style.visibility === 'hidden') return false;
      node = node.parentElement;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 8 && rect.height > 8;
  }
  const geetest = document.querySelector('.geetest_panel_box, .geetest_panel, .nc_wrapper');
  if (geetest && shown(geetest)) return {present: false, clicked: false};
  for (const wrap of document.querySelectorAll('.el-dialog__wrapper, .captchaDilaog, .el-message-box__wrapper')) {
    if (!shown(wrap)) continue;
    const text = (wrap.innerText || '').replace(/\\s+/g, ' ').trim();
    if (!(/验证已过期|停留在当前页面/.test(text) || (/重新.*验证/.test(text) && /当前页面/.test(text)))) continue;
    const hasVisual = [...wrap.querySelectorAll('canvas, img, iframe')].some((el) => {
      if (!shown(el)) return false;
      const r = el.getBoundingClientRect();
      return r.width > 40 && r.height > 40;
    });
    if (hasVisual) continue;
    if (!shouldClick) return {present: true, clicked: false};
    const candidates = [...wrap.querySelectorAll('button, [role="button"], a, span')];
    const exact = candidates.find(
      (el) => shown(el) && /^\\s*重新\\s*验证\\s*$/.test((el.innerText || el.textContent || '').trim())
    );
    const fallback = exact || candidates.find(
      (el) => shown(el) && /重新\\s*验证/.test((el.innerText || el.textContent || '').trim())
    );
    if (fallback) {
      fallback.click();
      return {present: true, clicked: true};
    }
    return {present: true, clicked: false};
  }
  return {present: false, clicked: false};
}
"""

EXTRACT_TABLE_JS = """
(paneId) => {
  const pane = document.getElementById(paneId);
  if (!pane) return {headers: [], rows: [], loading: false};
  const mask = pane.querySelector('.el-loading-mask');
  const loading = !!(mask && getComputedStyle(mask).display !== 'none');
  const table = pane.querySelector('.el-table');
  if (!table) return {headers: [], rows: [], loading};
  const headers = {};
  for (const th of table.querySelectorAll('.el-table__header-wrapper thead th')) {
    if (th.classList.contains('gutter')) continue;
    const match = (th.className || '').match(/column_(\\d+)/);
    if (!match) continue;
    headers[match[1]] = (th.innerText || '').replace(/\\s+/g, ' ').trim();
  }
  const headerList = Object.keys(headers).sort((a, b) => Number(a) - Number(b)).map((key) => headers[key]);
  const pending = {};
  const rows = [];
  for (const tr of table.querySelectorAll('.el-table__body-wrapper tbody tr')) {
    if (tr.querySelector('.el-table__empty-block, .el-table__empty-text')) continue;
    const cells = [...tr.querySelectorAll('td')].filter((td) => !td.classList.contains('gutter'));
    if (!cells.length) continue;
    const record = {};
    const seen = new Set();
    for (const td of cells) {
      const match = (td.className || '').match(/column_(\\d+)/);
      if (!match) continue;
      const key = match[1];
      const label = headers[key] || ('column_' + key);
      const text = ((td.querySelector('.cell') || td).innerText || '').replace(/\\s+/g, ' ').trim();
      record[label] = text;
      seen.add(key);
      const span = parseInt(td.getAttribute('rowspan') || '1', 10);
      if (span > 1) pending[key] = {label, text, left: span - 1};
    }
    for (const key of Object.keys(pending)) {
      if (seen.has(key)) continue;
      record[pending[key].label] = pending[key].text;
      pending[key].left -= 1;
      if (pending[key].left <= 0) delete pending[key];
    }
    if (Object.values(record).some((value) => value && value !== '无数据')) rows.push(record);
  }
  return {headers: headerList, rows, loading};
}
"""

BASIC_INFO_JS = """
() => {
  const root = document.querySelector('.detaile-header');
  if (!root) return {};
  const info = {};
  const name = root.querySelector('.name');
  if (name && name.innerText.trim()) info['企业名称'] = name.innerText.trim();
  for (const col of root.querySelectorAll('.el-col')) {
    const label = col.querySelector('.label');
    const value = col.querySelector('.value');
    if (!label) continue;
    info[label.innerText.trim()] = value ? value.innerText.replace(/\\s+/g, ' ').trim() : '';
  }
  return info;
}
"""

LIST_ROWS_JS = """
() => {
  const table = [...document.querySelectorAll('.el-table')].find((item) =>
    (item.innerText || '').includes('统一社会信用代码') && item.querySelector('span.link')
  );
  if (!table) return [];
  const headers = [...table.querySelectorAll('.el-table__header-wrapper thead th')]
    .filter((th) => !th.classList.contains('gutter'))
    .map((th) => (th.innerText || '').replace(/\\s+/g, ' ').trim());
  return [...table.querySelectorAll('.el-table__body-wrapper tbody tr')].map((tr) => {
    const cells = [...tr.querySelectorAll('td')].filter((td) => !td.classList.contains('gutter'));
    const record = {};
    cells.forEach((td, index) => {
      const label = headers[index] || ('column_' + (index + 1));
      record[label] = ((td.querySelector('.cell') || td).innerText || '').replace(/\\s+/g, ' ').trim();
    });
    return record;
  }).filter((row) => row['企业名称']);
}
"""

PERFORMANCE_DIALOG_TITLE = "业绩技术指标详情"

# Footer「关 闭」is more stable than the header X when the table repaints or paginates.

OPEN_PERFORMANCE_ROW_JS = """
({paneId, recordId}) => {
  const pane = document.getElementById(paneId);
  if (!pane) return false;
  const trs = [...pane.querySelectorAll('.el-table__body-wrapper tbody tr')];
  const openIn = (tr) => {
    const hit = [...tr.querySelectorAll('button, a, span')].find((el) =>
      /查看|详情/.test((el.innerText || '').trim())
    );
    if (hit) {
      hit.click();
      return true;
    }
    return false;
  };
  if (recordId) {
    for (const tr of trs) {
      if ((tr.innerText || '').includes(recordId) && openIn(tr)) return true;
    }
  }
  for (const tr of trs) {
    if (openIn(tr)) return true;
  }
  return false;
}
"""

PERFORMANCE_DIALOG_STATE_JS = """
(recordId) => {
  function shown(wrap) {
    if (!wrap) return false;
    const style = getComputedStyle(wrap);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    const rect = wrap.getBoundingClientRect();
    return rect.width > 8 && rect.height > 8;
  }
  let wrap = null;
  for (const candidate of document.querySelectorAll('.el-dialog__wrapper')) {
    if (candidate.querySelector('.captchaDilaog')) continue;
    if (!shown(candidate)) continue;
    const title = (candidate.querySelector('.el-dialog__title')?.innerText || '')
      .replace(/\\s+/g, '');
    if (title.includes('业绩技术指标详情')) wrap = candidate;
  }
  if (!wrap) return {visible: false, loading: false, text: '', recordMatch: !recordId};
  const loading = [...wrap.querySelectorAll('.el-loading-mask')].some((mask) =>
    getComputedStyle(mask).display !== 'none'
  );
  const text = (wrap.innerText || '').replace(/[ \\t]+/g, ' ').trim();
  const recordMatch = !recordId || text.includes(recordId);
  return {visible: true, loading, text, recordMatch};
}
"""

EXTRACT_PERFORMANCE_DIALOG_JS = """
() => {
  function shown(wrap) {
    if (!wrap) return false;
    const style = getComputedStyle(wrap);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    const rect = wrap.getBoundingClientRect();
    return rect.width > 8 && rect.height > 8;
  }
  let wrap = null;
  for (const candidate of document.querySelectorAll('.el-dialog__wrapper')) {
    if (candidate.querySelector('.captchaDilaog')) continue;
    if (!shown(candidate)) continue;
    const title = (candidate.querySelector('.el-dialog__title')?.innerText || '')
      .replace(/\\s+/g, '');
    if (title.includes('业绩技术指标详情')) wrap = candidate;
  }
  if (!wrap) return null;
  const tables = [...wrap.querySelectorAll('.el-table')].map((table) => {
    const headers = [...table.querySelectorAll('.el-table__header-wrapper th')]
      .map((th) => (th.innerText || '').replace(/\\s+/g, ' ').trim())
      .filter(Boolean);
    const body = [...table.querySelectorAll('.el-table__body-wrapper tbody tr')].map((tr) =>
      [...tr.querySelectorAll('td .cell')].map((cell) => cell.innerText.replace(/\\s+/g, ' ').trim())
    );
    return {headers, body};
  });
  const text = (wrap.innerText || '').replace(/[ \\t]+/g, ' ').trim();
  return {title: wrap.querySelector('.el-dialog__title')?.innerText.trim() || '', tables, text};
}
"""

CLOSE_PERFORMANCE_DIALOG_JS = """
() => {
  function shown(wrap) {
    if (!wrap) return false;
    const style = getComputedStyle(wrap);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    const rect = wrap.getBoundingClientRect();
    return rect.width > 8 && rect.height > 8;
  }
  let wrap = null;
  for (const candidate of document.querySelectorAll('.el-dialog__wrapper')) {
    if (candidate.querySelector('.captchaDilaog')) continue;
    if (!shown(candidate)) continue;
    const title = (candidate.querySelector('.el-dialog__title')?.innerText || '')
      .replace(/\\s+/g, '');
    if (title.includes('业绩技术指标详情')) wrap = candidate;
  }
  if (!wrap) return {present: false, method: 'absent'};
  const pick = [...wrap.querySelectorAll(
    '.el-dialog__footer button, .dialog-footer button, .el-dialog__body button, button'
  )].find((btn) => /关\\s*闭/.test((btn.innerText || '').trim()));
  if (pick) {
    pick.click();
    return {present: true, method: 'footer'};
  }
  const header = wrap.querySelector('.el-dialog__headerbtn');
  if (header) {
    header.click();
    return {present: true, method: 'header'};
  }
  return {present: true, method: 'none'};
}
"""

PERFORMANCE_DIALOG_OPEN_JS = """
() => {
  for (const wrap of document.querySelectorAll('.el-dialog__wrapper')) {
    const style = getComputedStyle(wrap);
    if (style.display === 'none' || style.visibility === 'hidden') continue;
    if (wrap.querySelector('.captchaDilaog')) continue;
    const title = (wrap.querySelector('.el-dialog__title')?.innerText || '')
      .replace(/\\s+/g, '');
    if (title.includes('业绩技术指标详情')) return true;
  }
  return false;
}
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def atomic_json_write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def read_json_list(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, list):
        raise ValueError(f"{path} must contain a JSON array")
    return value


def captcha_present(page: Page) -> bool:
    try:
        return bool(page.evaluate(CAPTCHA_JS))
    except Exception:
        return False


def pause(page: Page | None = None) -> float:
    """Short pause in the 0.5–0.8s range. Does not interact with verification."""
    seconds = random.uniform(WAIT_MIN_SECONDS, WAIT_MAX_SECONDS)
    if page is None:
        time.sleep(seconds)
    else:
        page.wait_for_timeout(int(seconds * 1000))
    return seconds


def bark_endpoint() -> str | None:
    configured = os.environ.get("BARK_URL", "").strip()
    if not configured and BARK_URL_FILE.exists():
        configured = BARK_URL_FILE.read_text(encoding="utf-8").strip()
    if not configured:
        return None
    parts = urllib.parse.urlsplit(configured)
    path = urllib.parse.quote(urllib.parse.unquote(parts.path), safe="/")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def notify_captcha() -> None:
    endpoint = bark_endpoint()
    if not endpoint:
        print("[bark] 未配置 Bark 地址，跳过通知。")
        return
    try:
        with urllib.request.urlopen(endpoint, timeout=10) as response:
            print(f"[bark] 已发送验证码提醒，状态 {response.status}。")
    except urllib.error.URLError as exc:
        print(f"[bark] 发送失败: {exc}")


def notify_bark(title: str, body: str) -> None:
    """Send a titled Bark notification (path form /:title/:body)."""
    endpoint = bark_endpoint()
    if not endpoint:
        print(f"[bark] 未配置 Bark 地址，跳过通知：{title}")
        return
    parts = urllib.parse.urlsplit(endpoint)
    path = (
        f"{parts.path.rstrip('/')}/"
        f"{urllib.parse.quote(title, safe='')}/"
        f"{urllib.parse.quote(body, safe='')}"
    )
    url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            print(f"[bark] 已发送通知「{title}」，状态 {response.status}。")
    except urllib.error.URLError as exc:
        print(f"[bark] 发送失败: {exc}")


def precheck_ai_service() -> dict[str, Any]:
    """Check the CAPTCHA AI endpoint before a real collection run starts."""
    try:
        from ai_captcha_client import AICaptchaClient, load_dotenv
    except ImportError:
        try:
            from collector.ai_captcha_client import AICaptchaClient, load_dotenv  # type: ignore
        except Exception as exc:  # pragma: no cover - import guard
            return {"ok": False, "error_type": "import_error", "reason": f"无法加载 AI 客户端: {exc}"}
    load_dotenv()
    if os.environ.get("AI_PRECHECK", "1").strip().lower() in {"0", "false", "no", "off"}:
        return {"ok": True, "skipped": True, "reason": "AI_PRECHECK 已关闭"}
    try:
        return AICaptchaClient().precheck()
    except Exception as exc:
        error_type = getattr(exc, "error_type", type(exc).__name__)
        return {"ok": False, "error_type": error_type, "reason": str(exc)}


def precheck_ai_or_alert() -> bool:
    """Return True when collection may start; Bark once when AI is not ready."""
    result = precheck_ai_service()
    if result.get("ok"):
        if result.get("skipped"):
            print(f"[ai-precheck] 跳过 AI 服务预检：{result.get('reason')}")
        else:
            print(
                f"[ai-precheck] AI 服务已就绪：model={result.get('model')} "
                f"耗时={result.get('latency_ms')}ms"
            )
        return True
    reason = str(result.get("reason") or "未知错误")
    print(f"[ai-precheck] AI 服务未就绪（{result.get('error_type', 'error')}）：{reason}")
    notify_bark("采集未启动：验证码 AI 服务未就绪", reason[:180])
    return False


class CaptchaBlocked(Exception):
    """A captcha stayed unresolved past the grace period. The combo is
    parked into the human queue (state flag needs_human) instead of
    blocking its worker; a person clears the queue later via --attend.
    AI may attempt the predicted clicks first; any failure falls back
    to human resolution."""


# Seconds a worker waits for a human to clear a captcha before parking
# the combo. None = wait forever (single-combo mode and --attend).
CAPTCHA_GRACE_SECONDS: float | None = None
REVERIFY_WAIT_SECONDS = 6.0
REVERIFY_RETRY_WAIT_SECONDS = 5.0
REVERIFY_POPUP_DELAY_SECONDS = 2.0
GEETEST_MAX_RETRIES = 3
AI_CAPTCHA_MAX_RETRIES = 3
AI_CAPTCHA_MAX_ATTEMPTS = 1 + AI_CAPTCHA_MAX_RETRIES
AI_CAPTCHA_RETRY_INTERVAL_SECONDS = 2.0
QUALIFICATION_DIALOG_TIMEOUT_MS = 30_000
QUALIFICATION_PAGE_TURN_TIMEOUT_SECONDS = 30.0
QUALIFICATION_MAX_PAGES = 120


def _click_reverify_button_once(page: Page) -> bool:
    """Trigger '重新验证' using a real Playwright click (trusted mouse event),
    falling back to JS click only when locator API is unavailable."""
    try:
        prompt_state = page.evaluate(REVERIFY_PROMPT_JS, False)
    except Exception:
        return False
    if not (isinstance(prompt_state, dict) and prompt_state.get("present")):
        return False

    if hasattr(page, "locator"):
        try:
            page.wait_for_timeout(250)
        except Exception:
            pass
        for selector in (
            ".el-dialog__wrapper:visible button",
            ".captchaDilaog button",
            ".el-message-box__wrapper:visible button",
            ".el-dialog__wrapper:visible [role='button']",
            ".el-dialog__wrapper:visible span",
        ):
            for pattern in (re.compile(r"^\s*重新\s*验证\s*$"), re.compile(r"重新\s*验证")):
                try:
                    btn = page.locator(selector).filter(has_text=pattern).first
                    if btn.count() > 0 and btn.is_visible():
                        btn.click(timeout=3_000)
                        return True
                except Exception:
                    continue

    try:
        res = page.evaluate(REVERIFY_PROMPT_JS, True)
    except Exception:
        return False
    return bool(isinstance(res, dict) and res.get("clicked"))


def _wait_for_captcha_after_reverify(page: Page, timeout_seconds: float = 6.0) -> str:
    """Wait after clicking '重新验证'. Returns 'captcha' | 'still_prompt' | 'none'."""
    # Give the dialog two seconds to open before polling, so the click and the
    # first check do not happen back-to-back on slow machines.
    try:
        page.wait_for_timeout(int(REVERIFY_POPUP_DELAY_SECONDS * 1000))
    except Exception:
        time.sleep(REVERIFY_POPUP_DELAY_SECONDS)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            page.wait_for_timeout(250)
        except Exception:
            time.sleep(0.25)
        try:
            still_prompt = page.evaluate(REVERIFY_PROMPT_JS, False)
        except Exception:
            still_prompt = None
        if isinstance(still_prompt, dict) and still_prompt.get("present"):
            continue
        if captcha_present(page):
            return "captcha"
    try:
        still_prompt = page.evaluate(REVERIFY_PROMPT_JS, False)
    except Exception:
        still_prompt = None
    if isinstance(still_prompt, dict) and still_prompt.get("present"):
        return "still_prompt"
    return "captcha" if captcha_present(page) else "none"


def _retry_geetest_error_if_present(page: Page) -> bool:
    """Click Geetest's '网络超时 / 请点击此处重试' banner if it appears."""
    if not hasattr(page, "locator"):
        return False
    try:
        err = page.locator(".geetest_panel_error:visible").first
        if err.count() > 0 and err.is_visible():
            err.click(timeout=2_000)
            print("[verification] 极验加载超时，已自动点击“重试”。")
            return True
    except Exception:
        pass
    return False


def click_reverify_button_if_present(page: Page, *, allow_reload: bool = False) -> bool:
    """Click the session-expired '重新验证' confirmation button so the actual
    verification dialog opens without manual clicking. Never clicks or solves
    the verification challenge itself."""
    if not _click_reverify_button_once(page):
        return False
    print("[verification] 检测到“验证已过期”确认弹窗，已自动点击“重新验证”，等待验证码弹窗出现...")
    outcome = _wait_for_captcha_after_reverify(page, timeout_seconds=REVERIFY_WAIT_SECONDS)
    if outcome == "captcha":
        return True

    if outcome == "still_prompt" and _click_reverify_button_once(page):
        print("[verification] “重新验证”弹窗未跳转，再次自动点击...")
        outcome = _wait_for_captcha_after_reverify(page, timeout_seconds=REVERIFY_RETRY_WAIT_SECONDS)
        if outcome == "captcha":
            return True

    page_url = str(getattr(page, "url", "") or "")
    should_reload = allow_reload and hasattr(page, "reload") and (
        outcome == "still_prompt" or "/detail" in page_url
    )
    if should_reload:
        print("[verification] 点击“重新验证”后未弹出验证码，尝试刷新页面恢复...")
        try:
            page.reload(wait_until="commit", timeout=30_000)
            wait_deadline = time.monotonic() + REVERIFY_RETRY_WAIT_SECONDS
            while time.monotonic() < wait_deadline:
                try:
                    page.wait_for_timeout(300)
                except Exception:
                    time.sleep(0.3)
                if _click_reverify_button_once(page):
                    print("[verification] 刷新后再次自动点击“重新验证”，等待验证码弹窗出现...")
                    if _wait_for_captcha_after_reverify(page, timeout_seconds=REVERIFY_WAIT_SECONDS) == "captcha":
                        return True
                    break
                if captcha_present(page):
                    return True
        except Exception as exc:
            print(f"[verification] 刷新页面恢复失败，继续原有流程: {exc}")
    return True


def require_human_captcha_resolution(page: Page) -> None:
    reverify_clicked_at = 0.0
    geetest_retry_at = 0.0
    geetest_retry_count = 0
    geetest_retries_exhausted = False
    ai_attempts = 0
    ai_retry_at = 0.0
    ai_exhausted = evaluate_captcha_on_page is None
    human_notified = False

    def ai_attempt() -> bool:
        """Run one AI attempt. Returns True when the CAPTCHA is gone."""
        nonlocal ai_attempts, ai_retry_at, ai_exhausted, human_notified
        if ai_exhausted:
            return not captcha_present(page)

        result = evaluate_captcha_on_page(page)  # type: ignore[misc]
        status = result.get("status") if isinstance(result, dict) else None
        if status == "pre_captcha":
            # Still loading / expiry prompt: wait for the real challenge,
            # this is not counted as a failed attempt. Poll again next turn.
            ai_retry_at = float("-inf")
            return False
        if status == "disabled":
            ai_exhausted = True
            return not captcha_present(page)

        auto_click = result.get("auto_click") if isinstance(result, dict) else None
        if not captcha_present(page) or (
            isinstance(auto_click, dict) and auto_click.get("status") == "solved"
        ):
            return True
        if isinstance(auto_click, dict) and auto_click.get("status") == "disabled":
            # Auto-clicking is intentionally switched off; retrying cannot help.
            ai_exhausted = True
            return False

        ai_attempts += 1
        ai_retry_at = time.monotonic()
        if ai_attempts >= AI_CAPTCHA_MAX_ATTEMPTS:
            ai_exhausted = True
            if not human_notified:
                human_notified = True
                print("AI 未能自动完成验证，请在可见浏览器中人工完成验证，完成后会自动继续。")
                notify_captcha()
            print(
                f"[verification] AI 解验证码首次失败后已重试 "
                f"{AI_CAPTCHA_MAX_RETRIES} 次仍未通过，停止自动尝试，降级为人工处理。"
            )
        else:
            print(
                f"[verification] AI 解验证码未通过，"
                f"{AI_CAPTCHA_RETRY_INTERVAL_SECONDS:.0f} 秒后进行"
                f"第 {ai_attempts}/{AI_CAPTCHA_MAX_RETRIES} 次重试。"
            )
        return False

    if click_reverify_button_if_present(page, allow_reload=True):
        reverify_clicked_at = time.monotonic()
    if not captcha_present(page):
        return
    print("\n[verification] 验证已过期或安全验证已出现。")
    if ai_attempt():
        print("[verification] 验证已自动完成，继续。")
        pause(page)
        return
    if ai_attempts == 0 and not ai_exhausted:
        print("[verification] 验证码尚未加载完成，等待真实题目出现后自动识别...")
    elif ai_exhausted and not human_notified:
        print("AI 未能自动完成验证，请在可见浏览器中人工完成验证，完成后会自动继续。")
        notify_captcha()
    deadline = (
        None
        if CAPTCHA_GRACE_SECONDS is None
        else time.monotonic() + CAPTCHA_GRACE_SECONDS
    )
    while captcha_present(page):
        now = time.monotonic()
        if now - reverify_clicked_at >= 5.0:
            if click_reverify_button_if_present(page, allow_reload=False):
                reverify_clicked_at = time.monotonic()
        if not geetest_retries_exhausted and now - geetest_retry_at >= 5.0:
            if _retry_geetest_error_if_present(page):
                geetest_retry_count += 1
                geetest_retry_at = time.monotonic()
                if geetest_retry_count >= GEETEST_MAX_RETRIES:
                    geetest_retries_exhausted = True
                    print(
                        f"[verification] 极验已连续重试 {GEETEST_MAX_RETRIES} 次仍未恢复，"
                        "停止自动重试，等待人工处理。"
                    )
                    notify_captcha()
        if (
            not ai_exhausted
            and now - ai_retry_at >= AI_CAPTCHA_RETRY_INTERVAL_SECONDS
            and ai_attempt()
        ):
            break
        if deadline is not None and time.monotonic() >= deadline:
            raise CaptchaBlocked(
                f"验证码在 {CAPTCHA_GRACE_SECONDS:.0f} 秒宽限期内未被人工处理"
            )
        pause()
    print("[verification] 验证界面已关闭，继续。")
    pause(page)


SETTLE_POLL_SECONDS = 0.2
SETTLE_TIMEOUT_SECONDS = 20


def settle(page: Page, reason: str) -> None:
    """Wait until the loading mask disappears — condition-based, no
    blind fixed sleep. Polls every SETTLE_POLL_SECONDS and returns the
    moment rendering finishes; gives up after SETTLE_TIMEOUT_SECONDS
    and lets the caller proceed (its reads will surface any problem)."""
    require_human_captcha_resolution(page)
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECONDS
    while True:
        try:
            loading = page.evaluate(
                """() => [...document.querySelectorAll('.el-loading-mask')]
                  .some((mask) => {
                    const pane = mask.closest('.el-tab-pane');
                    const active = !pane || pane.getAttribute('aria-hidden') !== 'true';
                    return active && getComputedStyle(mask).display !== 'none';
                  })"""
            )
        except Exception:
            loading = False
        if not loading:
            return
        if time.monotonic() >= deadline:
            print(f"[wait] {reason} 加载超时（{SETTLE_TIMEOUT_SECONDS}s），按当前页面继续。")
            return
        page.wait_for_timeout(int(SETTLE_POLL_SECONDS * 1000))
        require_human_captcha_resolution(page)


class RateLimiter:
    def wait(self, reason: str) -> None:
        seconds = pause()
        print(f"[rate-limit] Waiting {seconds:.1f}s before {reason}.")


def active_pane_id(page: Page) -> str:
    pane_id = page.locator(".el-tabs__item.is-active").first.get_attribute("aria-controls")
    if not pane_id:
        raise RuntimeError("Could not find the active detail tab")
    return pane_id


def read_active_table(page: Page) -> dict[str, Any]:
    return page.evaluate(EXTRACT_TABLE_JS, active_pane_id(page))


def read_basic_info(page: Page) -> dict[str, str]:
    info = page.evaluate(BASIC_INFO_JS)
    return info if isinstance(info, dict) else {}


def collect_section(page: Page, section: str, limiter: RateLimiter) -> dict[str, Any]:
    tab = page.get_by_role("tab", name=section, exact=True)
    if tab.count() == 0:
        print(f"[warning] tab not found: {section}")
        return {"headers": [], "rows": []}
    if "is-active" not in (tab.first.get_attribute("class") or ""):
        limiter.wait(f"opening detail tab {section}")
        tab.first.click()
    settle(page, f"the {section} table")
    collected: list[dict[str, str]] = []
    headers: list[str] = []
    seen: set[str] = set()
    for _ in range(100):
        require_human_captcha_resolution(page)
        payload = read_active_table(page)
        headers = payload.get("headers") or headers
        rows = payload.get("rows") or []
        fingerprint = json.dumps(rows, ensure_ascii=False, sort_keys=True)
        if fingerprint in seen:
            break
        seen.add(fingerprint)
        if section == "业绩技术指标":
            rows = attach_performance_details(page, rows, limiter)
        collected.extend(rows)
        pane_id = active_pane_id(page)
        has_next = page.evaluate(
            """(paneId) => {
              const button = document.querySelector('#' + paneId + ' .btn-next');
              return !!button && !button.disabled && !button.classList.contains('disabled');
            }""",
            pane_id,
        )
        if not has_next:
            break
        if section == "业绩技术指标":
            ensure_performance_dialog_closed(page)
        limiter.wait(f"opening the next {section} page")
        page.locator(f"#{pane_id} .btn-next").click()
        settle(page, f"the next {section} page")
    return {"headers": headers, "rows": collected}


def performance_dialog_open(page: Page) -> bool:
    try:
        return bool(page.evaluate(PERFORMANCE_DIALOG_OPEN_JS))
    except Exception:
        return False


def wait_performance_dialog_ready(page: Page, record_id: str = "") -> None:
    """Wait until the detail dialog is visible, loaded, and text-stable."""
    deadline = time.monotonic() + 20.0
    last_text: str | None = None
    stable_passes = 0
    while time.monotonic() < deadline:
        require_human_captcha_resolution(page)
        state = page.evaluate(PERFORMANCE_DIALOG_STATE_JS, record_id or "")
        if not state.get("visible"):
            pause(page)
            continue
        if state.get("loading"):
            stable_passes = 0
            pause(page)
            continue
        if record_id and not state.get("recordMatch"):
            stable_passes = 0
            pause(page)
            continue
        text = str(state.get("text") or "")
        if text and text == last_text:
            stable_passes += 1
            if stable_passes >= 2:
                return
        else:
            stable_passes = 0
            last_text = text
        pause(page)
    print("[warning] 业绩技术指标详情弹窗未在时限内稳定，仍尝试读取并关闭。")


def close_performance_dialog(page: Page) -> bool:
    """Close the performance dialog; return True when it is no longer open."""
    for attempt in range(10):
        if not performance_dialog_open(page):
            return True
        try:
            outcome = page.evaluate(CLOSE_PERFORMANCE_DIALOG_JS)
        except Exception:
            outcome = {"present": True, "method": "error"}
        if outcome.get("method") == "none":
            page.keyboard.press("Escape")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if not performance_dialog_open(page):
                return True
            pause(page)
    if performance_dialog_open(page):
        print("[warning] 业绩技术指标详情未能自动关闭，请人工点「关闭」；脚本将等待。")
        while performance_dialog_open(page):
            require_human_captcha_resolution(page)
            pause(page)
        return True
    return not performance_dialog_open(page)


def ensure_performance_dialog_closed(page: Page) -> None:
    while performance_dialog_open(page):
        close_performance_dialog(page)


def attach_performance_details(page: Page, rows: list[dict[str, str]], limiter: RateLimiter) -> list[dict[str, str]]:
    """Open 业绩技术指标 row dialogs when the table only summarizes the record."""
    pane_id = active_pane_id(page)
    detailed: list[dict[str, str]] = []
    ensure_performance_dialog_closed(page)
    for row in rows:
        item = dict(row)
        record_id = str(row.get("业绩记录编号") or "").strip()
        limiter.wait("opening a performance-detail dialog")
        opened = page.evaluate(
            OPEN_PERFORMANCE_ROW_JS,
            {"paneId": pane_id, "recordId": record_id},
        )
        if not opened:
            detailed.append(item)
            continue
        wait_performance_dialog_ready(page, record_id)
        dialog = page.evaluate(EXTRACT_PERFORMANCE_DIALOG_JS)
        if dialog:
            item["详情"] = dialog
        if not close_performance_dialog(page):
            ensure_performance_dialog_closed(page)
        detailed.append(item)
    ensure_performance_dialog_closed(page)
    return detailed


def list_rows(page: Page) -> list[dict[str, str]]:
    rows = page.evaluate(LIST_ROWS_JS)
    return rows if isinstance(rows, list) else []


def expected_region() -> str:
    if CURRENT_COMBO is not None:
        if CURRENT_COMBO.city:
            try:
                try:
                    from filters import region_fullname
                except ImportError:
                    from collector.filters import region_fullname  # type: ignore
                return region_fullname(CURRENT_COMBO)
            except Exception:
                pass
        return CURRENT_COMBO.region_label
    return REGION_NAME


def results_are_shandong(page: Page) -> bool:
    rows = list_rows(page)
    if not rows:
        return False
    expected = expected_region()
    return all(expected in str(row.get("企业注册属地", "")) for row in rows)


def _select_region_level(page: Page, placeholder: str, name: str) -> bool:
    """Pick one level of the region cascade. Returns False if the platform
    does not offer this level (scouting must confirm which levels exist;
    a missing level is reported, never silently skipped)."""
    locator = page.locator(f".region-select input[placeholder='{placeholder}']")
    try:
        locator.first.wait_for(state="visible", timeout=10_000)
    except Exception:
        return False
    locator.first.click()
    pause(page)
    page.locator(".el-select-dropdown:visible .el-select-dropdown__item").filter(
        has_text=re.compile(rf"^{re.escape(name)}$")
    ).first.click()
    pause(page)
    return True


def _qualification_radio_texts(radios: Any) -> list[str]:
    try:
        return [str(text).strip() for text in radios.all_inner_texts()]
    except Exception:
        return []


def _wait_for_qualification_options(
    page: Page,
    radios: Any,
    timeout_seconds: float,
) -> list[str]:
    """Wait until the dialog has rendered real radio options.

    Slow machines can take well over 10 seconds before the first page of
    qualification names appears; reading too early used to mean "not found".
    """
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        texts = _qualification_radio_texts(radios)
        if texts:
            return texts
        try:
            page.wait_for_timeout(250)
        except Exception:
            time.sleep(0.25)
    return []


def _wait_for_qualification_page_turn(
    page: Page,
    radios: Any,
    previous_texts: tuple[str, ...],
    timeout_seconds: float,
) -> list[str] | None:
    """Wait until the option list really changed after clicking next page.

    Comparing the whole list (not just the first item) and giving slow renders
    time to finish prevents the walk from clicking "next" twice for one page
    and skipping the page that contained the requested qualification.
    """
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            page.wait_for_timeout(250)
        except Exception:
            time.sleep(0.25)
        texts = _qualification_radio_texts(radios)
        if texts and tuple(texts) != previous_texts:
            return texts
    return None


def _qualification_radio_selected(radio: Any) -> bool:
    try:
        inputs = radio.locator("input")
        if inputs.count() > 0:
            return bool(inputs.first.is_checked())
    except Exception:
        pass
    try:
        classes = str(radio.get_attribute("class") or "")
        return "is-checked" in classes
    except Exception:
        return False


def _click_qualification_radio(page: Page, radio: Any, name: str) -> None:
    """Click a radio and verify it actually became selected (slow PCs)."""
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            if hasattr(radio, "scroll_into_view_if_needed"):
                radio.scroll_into_view_if_needed(timeout=5_000)
            radio.click(timeout=10_000)
        except Exception as exc:
            last_error = exc
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
            continue

        for _ in range(25):
            if _qualification_radio_selected(radio):
                pause(page)
                return
            try:
                page.wait_for_timeout(200)
            except Exception:
                time.sleep(0.2)
        last_error = RuntimeError("点击后单选框仍未选中")
    raise RuntimeError(f"点击资质「{name}」失败: {last_error}")


def _close_qualification_dialog(page: Page, dialog: Any) -> None:
    """Leave the selection modal cleanly so a failure does not block the page."""
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    try:
        if dialog.is_visible():
            close = dialog.locator(".el-dialog__headerbtn, .el-dialog__close").first
            if close.count() > 0:
                close.click(timeout=2_000)
    except Exception:
        pass


def _select_dialog_qualification(page: Page, dialog: Any, name: str) -> None:
    """Pick one qualification radio inside the selection dialog.

    The dialog paginates its options. Both the initial render and every page
    turn are waited for by polling the actual option list, so a slow machine
    cannot make the walk read stale pages and skip the requested name. Matching
    is by exact option text; on failure the options actually read are reported
    so a platform wording change is diagnosable from the log.
    """
    radios = dialog.locator(".el-radio")
    try:
        radios.first.wait_for(state="visible", timeout=QUALIFICATION_DIALOG_TIMEOUT_MS)
    except Exception:
        raise RuntimeError("资质弹窗的选项列表没有加载出来，已停止该组合。")

    texts = _wait_for_qualification_options(
        page, radios, QUALIFICATION_PAGE_TURN_TIMEOUT_SECONDS
    )
    if not texts:
        raise RuntimeError("资质弹窗的选项列表为空（等待超时），已停止该组合。")

    seen: list[str] = []
    for _ in range(QUALIFICATION_MAX_PAGES):
        for text in texts:
            if text and text not in seen:
                seen.append(text)
        for idx, text in enumerate(texts):
            if text == name:
                _click_qualification_radio(page, radios.nth(idx), name)
                return
        nxt = dialog.locator(".btn-next")
        try:
            if nxt.count() == 0 or nxt.is_disabled():
                break
        except Exception:
            break
        before = tuple(texts)
        try:
            nxt.scroll_into_view_if_needed(timeout=5_000)
        except Exception:
            pass
        try:
            nxt.click(timeout=10_000)
        except Exception as exc:
            raise RuntimeError(f"资质弹窗翻页点击失败: {exc}，已停止该组合。") from exc

        next_texts = _wait_for_qualification_page_turn(
            page, radios, before, QUALIFICATION_PAGE_TURN_TIMEOUT_SECONDS
        )
        if next_texts is None:
            try:
                finished = nxt.count() == 0 or nxt.is_disabled()
            except Exception:
                finished = False
            if finished:
                break
            raise RuntimeError(
                f"资质弹窗翻页超时（{QUALIFICATION_PAGE_TURN_TIMEOUT_SECONDS:.0f} 秒内选项未变化），"
                f"已停止该组合。已读到的选项（共 {len(seen)} 个）: {seen[:25]}"
            )
        texts = next_texts

    raise RuntimeError(
        f"资质弹窗中翻完所有页也没有找到「{name}」，已停止该组合。"
        f"弹窗里实际读到的选项（共 {len(seen)} 个）: {seen[:25]}"
    )


def apply_public_filters(page: Page) -> None:
    """Use the public filter controls. Any verification still stops for a person."""
    require_human_captcha_resolution(page)
    combo = CURRENT_COMBO or QueryCombo(qualification=QUALIFICATION_NAME)
    print(f"[filter] 资质类别: {combo.ui_category}；资质名称: {combo.qualification}；企业注册属地: {combo.province} {combo.city} {combo.county}".rstrip())
    category_label = page.locator(".labelInPutRadio span", has_text=combo.ui_category)
    try:
        # The filter bar renders asynchronously; wait for the label to
        # appear before concluding the platform does not offer it.
        category_label.first.wait_for(state="visible", timeout=15_000)
    except Exception:
        available: list[str] = []
        try:
            available = page.locator(".labelInPutRadio").all_inner_texts()
        except Exception:
            pass
        raise RuntimeError(
            f"平台未提供资质类别「{combo.ui_category}」，已停止该组合。"
            f"页面上实际读到的类别区域文本: {available}"
        )
    category_label.first.click()
    pause(page)
    page.locator(".quality-button .popAlert").click()
    dialog = page.locator(".quality-button-dialog")
    dialog.wait_for(state="visible", timeout=10_000)
    try:
        _select_dialog_qualification(page, dialog, combo.qualification)
    except Exception:
        _close_qualification_dialog(page, dialog)
        raise
    confirm = dialog.get_by_role("button", name="确 定")
    if confirm.count() == 0:
        confirm = dialog.locator("button", has_text="确定")
    confirm.first.click()
    try:
        dialog.wait_for(state="hidden", timeout=10_000)
    except Exception:
        # Slow render: click confirm once more, then require the dialog to close.
        try:
            confirm.first.click(timeout=5_000)
        except Exception:
            pass
        try:
            dialog.wait_for(state="hidden", timeout=10_000)
        except Exception as exc:
            _close_qualification_dialog(page, dialog)
            raise RuntimeError(f"资质弹窗点击“确定”后未关闭: {exc}") from exc
    pause(page)
    if not _select_region_level(page, "请选择省级", combo.province):
        raise RuntimeError("省级属地选择器未找到，已停止。")
    if combo.city and not _select_region_level(page, "请选择市级", combo.city):
        raise RuntimeError(f"平台未提供市级属地选择器，无法按地市细化「{combo.city}」，已停止该组合（见 docs/COLLECTOR.md）。")
    if combo.county and not _select_region_level(page, "请选择区县级", combo.county):
        raise RuntimeError(f"平台未提供区县级属地选择器，无法按区县细化「{combo.county}」，已停止该组合（见 docs/COLLECTOR.md）。")
    page.locator("span.ssButton", has_text="查询").click()
    settle(page, "the filtered company list")


def company_key(record: dict[str, Any]) -> str:
    info = record.get("企业基础信息") if isinstance(record.get("企业基础信息"), dict) else {}
    credit = str(info.get("统一社会信用代码") or record.get("统一社会信用代码") or "")
    if CREDIT_CODE_RE.match(credit):
        return credit
    return re.sub(r"\s+", "", str(record.get("企业名称") or record.get("company_name") or ""))


def record_is_complete(record: dict[str, Any]) -> bool:
    info = record.get("企业基础信息")
    if not isinstance(info, dict) or not CREDIT_CODE_RE.match(str(info.get("统一社会信用代码", ""))):
        return False
    return all(isinstance(record.get(section), dict) and "rows" in record[section] for section in SECTIONS)


def scrape_detail(page: Page, seed: dict[str, Any], limiter: RateLimiter) -> dict[str, Any]:
    settle(page, "the company detail page")
    deadline = time.monotonic() + 30
    info: dict[str, str] = {}
    while time.monotonic() < deadline:
        require_human_captcha_resolution(page)
        info = read_basic_info(page)
        if CREDIT_CODE_RE.match(str(info.get("统一社会信用代码", ""))):
            break
        pause(page)
    else:
        raise TimeoutError("企业基础信息 did not finish loading")
    for field in ("企业名称", "统一社会信用代码", "企业法定代表人", "企业注册属地"):
        if not info.get(field) and seed.get(field):
            info[field] = str(seed[field])
    record: dict[str, Any] = {
        "company_name": info.get("企业名称") or seed.get("企业名称") or "",
        "detail_url": page.url,
        "企业基础信息": info,
        "collected_at_utc": utc_now(),
        "source_query": (CURRENT_COMBO or QueryCombo(qualification=QUALIFICATION_NAME)).as_dict(),
    }
    for section in SECTIONS:
        record[section] = collect_section(page, section, limiter)
        print(f"  [section] {section}: {len(record[section]['rows'])} rows")
    record["collected_at_utc"] = utc_now()
    return record


def open_detail(list_page: Page, row_index: int) -> tuple[Page, bool]:
    link = list_page.locator(".el-table__body-wrapper span.link").nth(row_index)
    try:
        with list_page.context.expect_page(timeout=12_000) as popup_info:
            link.click()
        detail = popup_info.value
        detail.wait_for_load_state("commit", timeout=30_000)
        return detail, True
    except PlaywrightTimeoutError:
        pause(list_page)
        return list_page, False


def next_list_page(page: Page, limiter: RateLimiter) -> bool:
    button = page.locator(".el-pagination .btn-next:visible").first
    try:
        if button.count() == 0 or button.is_disabled():
            return False
    except Exception:
        return False
    limiter.wait("opening the next results page")
    button.click()
    settle(page, "the next results page")
    if not results_are_shandong(page):
        raise RuntimeError(f"结果页出现了非「{expected_region()}」企业，已停止，避免采到未筛选列表。")
    return True


def start_browser_watchdog() -> None:
    """Exit the process if the Playwright driver disappears.

    Playwright's sync API spins at 100% CPU inside ``_sync`` when the driver
    connection dies (e.g. the visible browser is closed or crashes) while a
    call is pending: the task never completes and its greenlet switch loops
    forever. A daemon thread detects the missing driver child and terminates
    the process; per-company files/state are already written atomically.
    """
    parent_pid = os.getpid()
    started_at = time.monotonic()

    def _watch() -> None:
        while True:
            time.sleep(2.0)
            if time.monotonic() - started_at < 5.0:
                continue
            try:
                result = subprocess.run(
                    ["pgrep", "-P", str(parent_pid)],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                children = [line for line in result.stdout.splitlines() if line.strip()]
            except Exception:
                continue
            if not children:
                print(
                    "\n[browser] 浏览器驱动已退出（窗口被关闭或崩溃），"
                    "进程卡住前自动停止；已完成的企业均已落盘，重跑会续上。",
                    flush=True,
                )
                os._exit(1)

    threading.Thread(target=_watch, name="browser-watchdog", daemon=True).start()


def open_browser(playwright: Any, profile: Path):
    profile.mkdir(parents=True, exist_ok=True)
    context = playwright.chromium.launch_persistent_context(
        user_data_dir=str(profile),
        headless=False,
        viewport={"width": 1440, "height": 960},
        locale="zh-CN",
    )
    start_browser_watchdog()
    return context


def wait_for_filtered_results(page: Page, ready_flag: Path) -> None:
    combo = CURRENT_COMBO or QueryCombo(qualification=QUALIFICATION_NAME)
    try:
        apply_public_filters(page)
    except CaptchaBlocked:
        raise
    except Exception as exc:
        print(f"[filter] 自动设置筛选未完成: {exc}")
        print("请在可见浏览器中手动设置后点击查询：")
        print(f"  资质名称: {combo.qualification}")
        print(f"  企业注册属地: {combo.province} {combo.city} {combo.county}".rstrip())
    print(f"[filter] 等待结果列表中的企业注册属地全部包含“{expected_region()}”。验证码出现时请人工处理。")
    while not results_are_shandong(page):
        require_human_captcha_resolution(page)
        if ready_flag.exists():
            ready_flag.unlink()
            settle(page, "the results list")
        pause()
    rows = list_rows(page)
    print(f"[ready] {len(rows)} rows on this page, all registered in {expected_region()}.")


def upsert(records: list[dict[str, Any]], record: dict[str, Any]) -> list[dict[str, Any]]:
    key = company_key(record)
    for index, existing in enumerate(records):
        if company_key(existing) == key:
            records[index] = record
            return records
    records.append(record)
    return records


def resolve_combo(args: argparse.Namespace) -> QueryCombo:
    """Build the active combo, enriching it with the platform dictionary
    entry (code + category) for the requested qualification when known."""
    qualification = getattr(args, "qualification", QUALIFICATION_NAME) or QUALIFICATION_NAME
    code = getattr(args, "code", "") or ""
    category = getattr(args, "category", "") or ""
    if not code:
        try:
            try:
                from filters import load_qualification_entries
            except ImportError:
                from collector.filters import load_qualification_entries  # type: ignore
            for entry in load_qualification_entries():
                if entry["name"] == qualification:
                    code, category = entry["code"], entry["category"]
                    break
        except Exception:
            pass
    return QueryCombo(
        qualification=qualification,
        city=getattr(args, "city", "") or "",
        county=getattr(args, "county", "") or "",
        code=code,
        category=category,
    )


def collect(args: argparse.Namespace, limiter: RateLimiter) -> int:
    global CURRENT_COMBO
    CURRENT_COMBO = resolve_combo(args)
    if sync_playwright is None:
        raise SystemExit("playwright 未安装：先 pip install -r collector/requirements.txt && playwright install chromium")
    pages_seen = 0
    records = read_json_list(args.output)
    completed = {company_key(item) for item in records if record_is_complete(item)}
    # Collection-time dedup: keys already collected in full by a parent
    # combo (set by run_traversal for drill-down county combos).
    dedup_keys: set[str] = set(getattr(args, "dedup_keys", None) or set())
    dedup_skipped = 0
    if dedup_keys:
        print(f"[dedup] 父级组合已完整采集 {len(dedup_keys)} 家，本组合遇到将跳过、不重开详情。")
    # Refresh mode (P3): list-fingerprint fast path + missing tracking.
    refresh = bool(getattr(args, "refresh", False))
    initial_completed = set(completed)
    refresh_fp: str = ""
    refresh_rows: list[dict[str, Any]] = []
    pending_missing: set[str] = set()
    try:
        with sync_playwright() as playwright:
            context = open_browser(playwright, args.profile)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                limiter.wait("opening the public company search page")
                page.goto(TARGET_URL, wait_until="commit", timeout=60_000)
                settle(page, "the company search page")
                wait_for_filtered_results(page, args.ready_flag)
                if refresh:
                    prior_state = read_state(args.state)
                    if prior_state.get("list_fingerprint"):
                        _scan_pages, refresh_rows = scan_list_pages(page, limiter, args.max_pages)
                        refresh_fp = list_fingerprint(refresh_rows)
                        if refresh_fp == prior_state["list_fingerprint"]:
                            prior_state.update({
                                "last_checked_at": utc_now(),
                                "list_fingerprint": refresh_fp,
                                "refresh_result": "unchanged",
                            })
                            atomic_json_write(args.state, prior_state)
                            print(f"[refresh] 列表指纹未变（{len(refresh_rows)} 家），跳过详情采集。")
                            return 0
                        seen_keys = {
                            company_key({"企业基础信息": row, "企业名称": row.get("企业名称", "")})
                            for row in refresh_rows
                        }
                        pending_missing = initial_completed - seen_keys
                        print(f"[refresh] 列表有变化：现 {len(refresh_rows)} 家，新出现/变化将采详情，消失 {len(pending_missing)} 家。")
                        page.goto(TARGET_URL, wait_until="commit", timeout=60_000)
                        settle(page, "the company search page")
                        wait_for_filtered_results(page, args.ready_flag)
                for page_number in range(1, args.max_pages + 1):
                    if stop_requested(DATA_DIR, getattr(args, "worker", "") or ""):
                        raise KeyboardInterrupt(f"STOP file present for worker {getattr(args, 'worker', '')}")
                    pages_seen = page_number
                    rows = list_rows(page)
                    if refresh and not refresh_fp:
                        refresh_rows.extend(rows)
                    print(f"\n[page {page_number}/{args.max_pages}] {len(rows)} companies")
                    for index, seed in enumerate(rows):
                        key = company_key({"企业基础信息": seed, "企业名称": seed.get("企业名称", "")})
                        name = seed.get("企业名称", "")
                        if key in completed:
                            print(f"[skip] {name}")
                            continue
                        if key in dedup_keys:
                            dedup_skipped += 1
                            print(f"[skip-dedup] {name}（父级已采，去重跳过）")
                            continue
                        print(f"[collect] {name}")
                        limiter.wait(f"opening company detail: {name}")
                        listing_url = page.url
                        detail, popup = open_detail(page, index)
                        record = None
                        scrape_error: Exception | None = None
                        cleanup_error: Exception | None = None
                        try:
                            require_human_captcha_resolution(detail)
                            record = scrape_detail(detail, seed, limiter)
                        except CaptchaBlocked:
                            raise
                        except Exception as exc:
                            scrape_error = exc
                        try:
                            if popup:
                                detail.close()
                            elif page.url != listing_url:
                                limiter.wait("returning to the results list")
                                page.go_back(wait_until="commit", timeout=30_000)
                                settle(page, "the results list")
                        except Exception as exc:
                            cleanup_error = exc
                        if scrape_error is not None:
                            print(f"[warning] {name}: {scrape_error}（已跳过，下次运行会重试）")
                            if cleanup_error is not None:
                                raise RuntimeError(f"列表页恢复失败，停止本组合: {cleanup_error}") from cleanup_error
                            continue
                        records = upsert(records, record)
                        if record_is_complete(record):
                            completed.add(company_key(record))
                        atomic_json_write(args.output, records)
                        claim_fields = {}
                        if getattr(args, "worker", ""):
                            import time as _time

                            claim_fields = {
                                "claimed_by": args.worker,
                                "heartbeat_at": utc_now(),
                                "heartbeat_ts": _time.time(),
                            }
                        atomic_json_write(args.state, {
                            "updated_at_utc": utc_now(),
                            "records": len(records),
                            "complete": len(completed),
                            "last_company": record.get("company_name"),
                            "source_query": CURRENT_COMBO.as_dict() if CURRENT_COMBO else {},
                            "pages_seen": pages_seen,
                            **claim_fields,
                        })
                        info = record["企业基础信息"]
                        print(
                            f"[saved] {info.get('企业名称')} | {info.get('统一社会信用代码')} | "
                            f"资质 {len(record['企业资质资格']['rows'])}"
                        )
                        if cleanup_error is not None:
                            raise RuntimeError(
                                f"记录已保存，但列表页恢复失败，停止本组合（重跑会续上）: {cleanup_error}"
                            ) from cleanup_error
                    if page_number == args.max_pages or not next_list_page(page, limiter):
                        break
            except KeyboardInterrupt:
                print("\n已停止。已完成的企业都已写入文件。")
            except Exception as exc:
                if "has been closed" in str(exc) or "Target closed" in str(exc):
                    print("\n浏览器已关闭。已完成的企业都已写入文件，重新运行会从断点继续。")
                    sys.stdout.flush()
                    # Playwright's sync context.close() can spin forever once the
                    # driver is gone; exit without cleanup instead of hanging.
                    os._exit(1)
                raise
            finally:
                try:
                    context.close()
                except Exception:
                    pass
    except CaptchaBlocked:
        mark_needs_human(
            args.state,
            worker=getattr(args, "worker", "") or "",
            profile=str(args.profile),
            records=len(records),
            complete=len(completed),
            source_query=CURRENT_COMBO.as_dict() if CURRENT_COMBO else {},
        )
        print(
            f"[needs-human] 本组合撞验证码且宽限期内无人处理，已停泊进人工队列"
            f"（已采 {len(records)} 条不丢，断点保留）。处理队列: python collector/collect.py --attend"
        )
        return 0
    # Overflow is a first-class outcome, never a silent truncation.
    try:
        from filters import is_overflow
    except ImportError:
        from collector.filters import is_overflow  # type: ignore
    # Overflow is judged on every company the list showed, including
    # dedup-skipped ones — they were displayed by the platform too.
    overflow = is_overflow(pages_seen, len(records) + dedup_skipped, args.max_pages)
    final_state: dict[str, Any] = {
        "updated_at_utc": utc_now(),
        "records": len(records),
        "complete": len(completed),
        "dedup_skipped": dedup_skipped,
        "last_company": records[-1].get("company_name") if records else None,
        "source_query": CURRENT_COMBO.as_dict() if CURRENT_COMBO else {},
        "pages_seen": pages_seen,
        "overflow": overflow,
        "status": "OVERFLOW" if overflow else "complete",
    }
    if refresh:
        if not refresh_fp:
            refresh_fp = list_fingerprint(refresh_rows)
            seen_keys = {
                company_key({"企业基础信息": row, "企业名称": row.get("企业名称", "")})
                for row in refresh_rows
            }
            pending_missing = initial_completed - seen_keys
        prior_state = read_state(args.state)
        missing_sorted = sorted(pending_missing)
        final_state.update({
            "list_fingerprint": refresh_fp,
            "last_checked_at": utc_now(),
            "refresh_result": "changed" if prior_state.get("list_fingerprint") else "baseline",
            "missing_codes": missing_sorted,
            # missing_since sticks while the same set stays missing.
            "missing_since": (
                prior_state.get("missing_since") or utc_now()
            ) if missing_sorted else "",
        })
        if missing_sorted:
            print(f"[refresh] {len(missing_sorted)} 家此前已采企业本次列表未出现，已记 missing_codes（不删数据）。")
    atomic_json_write(args.state, final_state)
    if overflow:
        print(f"[overflow] 该组合已跑满 {args.max_pages} 页（平台 450 条上限），结果不完整，必须下钻更细条件，见 docs/COLLECTOR.md。")
    print(f"Saved {len(records)} records to {args.output}")
    return 0


def combo_paths(combo: QueryCombo) -> tuple[Path, Path]:
    name = combo.output_name()
    output = DATA_DIR / name
    return output, DATA_DIR / (Path(name).stem + ".state.json")


CLAIM_TTL_SECONDS = 1800  # a claim/heartbeat older than this is stale


def read_state(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def mark_needs_human(
    state_path: Path,
    *,
    worker: str = "",
    profile: str = "",
    records: int = 0,
    complete: int = 0,
    source_query: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Park a combo into the human queue after an unresolved captcha.

    Progress fields are refreshed, the claim is released so --attend (or
    a later run) can take the combo over, and needs_human marks it as
    waiting for a person. A later successful collect() rewrites the
    state wholesale, which clears the flag."""
    state = read_state(state_path)
    state.update({
        "needs_human": True,
        "blocked_reason": "captcha",
        "blocked_at": utc_now(),
        "blocked_by_worker": worker,
        "blocked_profile": profile,
        "records": records,
        "complete": complete,
        "source_query": source_query or state.get("source_query") or {},
        "claimed_by": "",
        "heartbeat_ts": 0,
    })
    atomic_json_write(state_path, state)
    return state


def human_queue_entries(data_dir: Path) -> list[dict[str, Any]]:
    """All parked (needs_human) combos, oldest block first."""
    entries: list[dict[str, Any]] = []
    for path in sorted(data_dir.glob("*.state.json")):
        state = read_state(path)
        if state.get("needs_human"):
            entries.append({
                "state_path": path,
                "source_query": state.get("source_query") or {},
                "blocked_at": state.get("blocked_at") or "",
                "blocked_by_worker": state.get("blocked_by_worker") or "",
                "blocked_profile": state.get("blocked_profile") or "",
                "records": int(state.get("records") or 0),
            })
    entries.sort(key=lambda e: e["blocked_at"])
    return entries


def print_human_queue(data_dir: Path) -> int:
    entries = human_queue_entries(data_dir)
    if not entries:
        print("人工队列为空：没有因验证码停泊的组合。")
        return 0
    print(f"人工队列共 {len(entries)} 个组合（按停泊时间排序）：")
    for idx, entry in enumerate(entries, 1):
        sq = entry["source_query"]
        label = " ".join(
            str(sq.get(k) or "") for k in ("qualification", "city", "county")
        ).strip() or entry["state_path"].stem
        print(
            f"  {idx}. {label} | 停泊于 {entry['blocked_at']} | "
            f"已采 {entry['records']} 条 | worker {entry['blocked_by_worker'] or '-'}"
        )
    print("集中处理: python collector/collect.py --attend")
    return 0


def run_attend(args: argparse.Namespace, limiter: RateLimiter) -> int:
    """Work through the human queue in one sitting.

    Each parked combo is re-run with its original browser profile (the
    captcha challenge belongs to that session) and an unlimited wait:
    the person is present, clears each captcha in the visible browser,
    and the script carries on automatically. A combo whose captcha does
    not reappear simply runs through."""
    global CAPTCHA_GRACE_SECONDS
    CAPTCHA_GRACE_SECONDS = None
    entries = human_queue_entries(DATA_DIR)
    if not entries:
        print("人工队列为空：没有因验证码停泊的组合。")
        return 0
    print(f"[attend] 人工队列共 {len(entries)} 个组合，逐个处理。验证码出现时请在可见浏览器中人工完成。")
    worker = getattr(args, "worker", "") or "attend"
    cleared = 0
    for idx, entry in enumerate(entries, 1):
        sq = entry["source_query"]
        combo = QueryCombo(
            qualification=str(sq.get("qualification") or QUALIFICATION_NAME),
            city=str(sq.get("city") or ""),
            county=str(sq.get("county") or ""),
            code=str(sq.get("code") or ""),
            category=str(sq.get("category") or ""),
        )
        output, state = combo_paths(combo)
        combo_args = argparse.Namespace(**vars(args))
        combo_args.worker = worker
        combo_args.qualification, combo_args.city, combo_args.county = (
            combo.qualification, combo.city, combo.county,
        )
        combo_args.code, combo_args.category = combo.code, combo.category
        combo_args.output, combo_args.state = output, state
        combo_args.dedup_keys = set()
        if entry["blocked_profile"]:
            combo_args.profile = Path(entry["blocked_profile"])
        if combo.level == "county":
            parent = QueryCombo(
                qualification=combo.qualification, city=combo.city,
                code=combo.code, category=combo.category,
            )
            parent_output, _ = combo_paths(parent)
            combo_args.dedup_keys = completed_keys_from(parent_output)
        print(f"\n[attend {idx}/{len(entries)}] {combo.as_dict()} -> {output}")
        collect(combo_args, limiter)
        if not read_state(state).get("needs_human"):
            cleared += 1
    print(f"[attend] 处理完毕：{cleared}/{len(entries)} 个组合已完成或脱离队列，其余仍在人工队列中。")
    return 0


def claim_is_fresh(state: dict[str, Any], now_ts: float | None = None) -> bool:
    """True when another worker holds a live claim on this combo."""
    import time as _time

    now = now_ts if now_ts is not None else _time.time()
    heartbeat = state.get("heartbeat_ts") or state.get("claimed_ts") or 0
    return bool(state.get("claimed_by")) and (now - float(heartbeat)) < CLAIM_TTL_SECONDS


def try_claim(state_path: Path, worker: str, now_ts: float | None = None) -> bool:
    """Claim a combo for `worker` in its state file. False if a live
    claim by someone else exists. Preserves all other state fields."""
    import time as _time

    now = now_ts if now_ts is not None else _time.time()
    state = read_state(state_path)
    if claim_is_fresh(state, now) and state.get("claimed_by") != worker:
        return False
    state.update({
        "claimed_by": worker,
        "claimed_at": utc_now(),
        "claimed_ts": now,
        "heartbeat_at": utc_now(),
        "heartbeat_ts": now,
    })
    atomic_json_write(state_path, state)
    return True


def acquire_combo_lock(state_path: Path, ttl: int = CLAIM_TTL_SECONDS) -> Path | None:
    """Create <state>.lock exclusively; steal it when older than ttl."""
    import time as _time

    lock = state_path.with_suffix(state_path.suffix + ".lock")
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {_time.time()}".encode())
            os.close(fd)
            return lock
        except FileExistsError:
            try:
                if _time.time() - lock.stat().st_mtime < ttl:
                    return None
                lock.unlink()
            except FileNotFoundError:
                continue
    return None


def release_combo_lock(lock: Path | None) -> None:
    if lock is not None:
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


def stop_requested(data_dir: Path, worker: str = "") -> bool:
    if (data_dir / "STOP").exists():
        return True
    return bool(worker) and (data_dir / f"STOP.{worker}").exists()


def summarize_states(data_dir: Path, now_ts: float | None = None) -> dict[str, Any]:
    """Aggregate every combo state file into a progress summary."""
    import time as _time

    now = now_ts if now_ts is not None else _time.time()
    summary: dict[str, Any] = {
        "combos": 0, "complete": 0, "overflow": 0, "running": 0,
        "pending": 0, "records": 0, "dedup_skipped": 0, "needs_human": 0,
    }
    for path in sorted(data_dir.glob("*.state.json")):
        state = read_state(path)
        summary["combos"] += 1
        summary["records"] += int(state.get("records") or 0)
        summary["dedup_skipped"] += int(state.get("dedup_skipped") or 0)
        if state.get("status") == "complete":
            summary["complete"] += 1
        elif state.get("status") == "OVERFLOW":
            summary["overflow"] += 1
        elif state.get("needs_human"):
            summary["needs_human"] += 1
        elif claim_is_fresh(state, now):
            summary["running"] += 1
        else:
            summary["pending"] += 1
    return summary


def print_status(data_dir: Path) -> int:
    s = summarize_states(data_dir)
    print(f"组合总数 {s['combos']}：complete {s['complete']} / OVERFLOW {s['overflow']} / "
          f"运行中 {s['running']} / 待跑 {s['pending']} / 待人工 {s['needs_human']}")
    print(f"已采记录 {s['records']} 条（去重跳过 {s['dedup_skipped']} 条）")
    if s["needs_human"]:
        print("有组合在人工队列中：--human-queue 查看，--attend 集中处理。")
    return 0


def list_fingerprint(rows: list[dict[str, Any]]) -> str:
    """Stable hash of what a combo's list pages show (refresh fast-path).

    Built from list-visible fields only, order-insensitive. Equal
    fingerprint => the platform shows nothing new for this combo, so a
    refresh can skip every detail page.
    """
    lines = sorted(
        "|".join(
            str(row.get(field, "") or "")
            for field in ("统一社会信用代码", "企业名称", "企业法定代表人", "企业注册属地")
        )
        for row in rows
    )
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def scan_list_pages(page: Page, limiter: RateLimiter, max_pages: int) -> tuple[int, list[dict[str, Any]]]:
    """Walk the (already filtered) list without opening any detail."""
    rows: list[dict[str, Any]] = []
    pages = 0
    for page_number in range(1, max_pages + 1):
        pages = page_number
        rows.extend(list_rows(page))
        if page_number == max_pages or not next_list_page(page, limiter):
            break
    return pages, rows


def completed_keys_from(path: Path) -> set[str]:
    """Company keys of COMPLETE records in an output file (dedup source).

    Used at collection time: a drill-down county combo skips companies
    the parent city combo already collected in full, so no detail page
    is opened twice and the record is not written into a second file
    (ingest unions all files and dedupes by credit code anyway).
    """
    return {company_key(item) for item in read_json_list(path) if record_is_complete(item)}


def run_traversal(args: argparse.Namespace, limiter: RateLimiter) -> int:
    """Traverse qualification x city; drill OVERFLOW cities down to counties.

    Each combo gets its own output+state files. A combo whose state already
    says complete is skipped. County lists come from filters.load_counties()
    (enumerated from the platform); a city that overflows without county
    data is reported in needs_county_data, not treated as done.
    """
    global CAPTCHA_GRACE_SECONDS
    grace = getattr(args, "captcha_grace", None)
    CAPTCHA_GRACE_SECONDS = 120.0 if grace is None else grace
    try:
        from filters import county_combos, drill_down, entry_combos, load_counties, load_qualification_entries
    except ImportError:
        from collector.filters import county_combos, drill_down, entry_combos, load_counties, load_qualification_entries  # type: ignore
    entries = load_qualification_entries()
    if args.qualification:
        entries = [e for e in entries if e["name"] == args.qualification] or [
            {"name": args.qualification, "code": "", "category": "", "group": ""}
        ]
    counties = load_counties()
    category = getattr(args, "category", "") or ""
    if (getattr(args, "level", "city") or "city") == "county":
        # Direct county-level filtering (opt-in): county combos are
        # disjoint, but companies registered only at city level would
        # be missed — Hu confirmed those exist, so city is the default.
        queue: list[QueryCombo] = county_combos(entries, counties, category=category)
    else:
        queue = entry_combos(entries, category=category)
    if args.city:
        queue = [c for c in queue if c.city == args.city]
    if getattr(args, "county", ""):
        queue = [c for c in queue if c.county == args.county]
    worker = getattr(args, "worker", "") or f"{os.uname().nodename}-{os.getpid()}"
    seen: set[tuple[str, str, str]] = set()
    while queue:
        if stop_requested(DATA_DIR, worker):
            print(f"[stop] 收到停止信号（STOP 文件），worker {worker} 收尾退出。已完成组合均已落盘。")
            break
        combo = queue.pop(0)
        key = (combo.qualification, combo.city, combo.county)
        if key in seen:
            continue
        seen.add(key)
        output, state = combo_paths(combo)
        if state.exists():
            try:
                prior = json.loads(state.read_text(encoding="utf-8"))
            except Exception:
                prior = {}
            if prior.get("status") == "complete":
                print(f"[traverse-skip] 已完成 {combo.as_dict()}")
                continue
            if prior.get("needs_human"):
                print(f"[needs-human] {combo.as_dict()} 在人工队列中（{prior.get('blocked_at', '')} 撞验证码停泊），跳过；--attend 集中处理。")
                continue
            if prior.get("overflow") and combo.level == "city":
                queue.extend(drill_down(combo, counties) or [])
                if not counties.get(combo.city):
                    print(f"[needs-county-data] {combo.city} 已 OVERFLOW 但尚无区县枚举数据，跳过下钻并保留标记。")
                continue
            if prior.get("overflow") and combo.level == "county":
                print(f"[overflow-county] {combo.as_dict()} 此前已标记 OVERFLOW，跳过重跑，待人工决定。")
                continue
        prior_state = read_state(state)
        if claim_is_fresh(prior_state) and prior_state.get("claimed_by") != worker:
            print(f"[claimed] {combo.as_dict()} 已被 {prior_state.get('claimed_by')} 认领且心跳新鲜，跳过。")
            continue
        lock = acquire_combo_lock(state)
        if lock is None:
            print(f"[locked] {combo.as_dict()} 已被其他 worker 锁定，跳过。")
            continue
        if not try_claim(state, worker):
            release_combo_lock(lock)
            print(f"[claimed] {combo.as_dict()} 认领失败（已被认领），跳过。")
            continue
        print(f"\n[traverse] {combo.as_dict()} -> {output}")
        combo_args = argparse.Namespace(**vars(args))
        combo_args.worker = worker
        combo_args.qualification, combo_args.city, combo_args.county = combo.qualification, combo.city, combo.county
        combo_args.code, combo_args.category = combo.code, combo.category
        combo_args.output, combo_args.state = output, state
        combo_args.dedup_keys = set()
        if combo.level == "county":
            # Collection-time dedup: skip companies the parent city
            # combo already collected in full (its truncated OVERFLOW
            # run) — do not reopen their detail pages.
            parent = QueryCombo(
                qualification=combo.qualification, city=combo.city,
                code=combo.code, category=combo.category,
            )
            parent_output, _ = combo_paths(parent)
            combo_args.dedup_keys = completed_keys_from(parent_output)
            if combo_args.dedup_keys:
                print(f"[dedup] 父级市级组合已采 {len(combo_args.dedup_keys)} 家完整的，本组合将去重跳过。")
        try:
            collect(combo_args, limiter)
        finally:
            release_combo_lock(lock)
        try:
            after = json.loads(state.read_text(encoding="utf-8"))
        except Exception:
            after = {}
        if after.get("overflow"):
            if combo.level == "city":
                children = drill_down(combo, counties)
                if children:
                    queue.extend(children)
                else:
                    print(f"[needs-county-data] {combo.city} OVERFLOW 且无区县数据，需先探路枚举。")
            elif combo.level == "county":
                print(f"[overflow-county] {combo.as_dict()} 区县级仍 OVERFLOW，需人工定下一步。")
    return 0


def print_plan(args: argparse.Namespace) -> int:
    """Print the traversal plan without opening a browser / collecting."""
    try:
        from filters import city_combos, load_counties, load_qualifications
    except ImportError:
        from collector.filters import city_combos, load_counties, load_qualifications  # type: ignore
    counties = load_counties()
    category = getattr(args, "category", "") or ""
    level = getattr(args, "level", "city") or "city"
    try:
        from filters import county_combos, entry_combos, load_qualification_entries
    except ImportError:
        from collector.filters import county_combos, entry_combos, load_qualification_entries  # type: ignore
    entries = load_qualification_entries()
    if level == "city":
        combos = entry_combos(entries, category=category)
        scope = f"山东 {len(counties)} 地市"
        unit = "市级组合"
    else:
        combos = county_combos(entries, counties, category=category)
        scope = f"山东 {sum(len(v) for v in counties.values())} 区县"
        unit = "区县级组合"
    qualifications = sorted({c.qualification for c in combos})
    print(f"资质 {len(qualifications)} 个 x {scope} = {len(combos)} 个{unit}")
    for q in qualifications:
        print(f"  - {q}")
    county_total = sum(len(v) for v in counties.values())
    print(f"区县数据: {len(counties)} 市 / {county_total} 区县（仅 OVERFLOW 时下钻）")
    if not counties:
        print("  区县尚未枚举（collector/shandong_counties.json 不存在），OVERFLOW 时会标记 needs-county-data。")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--ready-flag", type=Path, default=Path("start_collect.flag"))
    parser.add_argument("--max-pages", type=int, default=30)
    parser.add_argument("--qualification", default="", help="资质名称（原文）；默认沿用历史单组合")
    parser.add_argument("--city", default="", help="山东地市，如 济南；默认省级单组合")
    parser.add_argument("--county", default="", help="区县，如 历下区；需同时给 --city")
    parser.add_argument("--traverse", action="store_true", help="遍历全部资质 x 山东各地市，OVERFLOW 自动下钻区县（下钻时采集去重，不重复采父级已采企业）")
    parser.add_argument("--level", choices=["county", "city"], default="city", help="遍历粒度：city=按地市筛选、OVERFLOW 下钻区县（默认，因平台确有只登记到市级的企业）；county=直接按区县筛选")
    parser.add_argument("--category", default="", help="只遍历一个资质类别：工程设计/工程勘察/建筑业企业资质/工程监理，或代码前缀 A/B/D/E")
    parser.add_argument("--worker", default="", help="worker 标识（分组并行时区分认领/心跳/STOP 文件）；默认主机名-PID")
    parser.add_argument("--refresh", action="store_true", help="增量刷新：先比列表指纹，未变跳过详情；变了只采新企业并记录消失企业")
    parser.add_argument("--wait-min", type=float, default=WAIT_MIN_SECONDS, help="每步礼貌间隔下限秒（默认 0.5；调小更快但更容易触发平台验证）")
    parser.add_argument("--wait-max", type=float, default=WAIT_MAX_SECONDS, help="每步礼貌间隔上限秒（默认 0.8）")
    parser.add_argument("--captcha-grace", type=float, default=None, help="撞验证码后等人工处理的宽限秒数，超时把组合停泊进人工队列不阻塞（遍历模式默认 120；单组合模式默认一直等；--attend 模式恒为一直等）")
    parser.add_argument("--human-queue", action="store_true", help="只列出因验证码停泊、等待人工处理的组合队列，不采集")
    parser.add_argument("--attend", action="store_true", help="集中处理人工队列：逐个打开停泊组合（用其原浏览器 profile），人工过验证码后自动续采")
    parser.add_argument("--status", action="store_true", help="只打印全部组合的进度总览（扫 state 文件），不采集")
    parser.add_argument("--plan-only", action="store_true", help="只打印遍历计划，不打开浏览器、不采集")
    return parser.parse_args()


def apply_worker_isolation(args: argparse.Namespace) -> argparse.Namespace:
    """Grouped parallel runs: a named worker gets its own browser
    profile directory and its own ready-flag file (both would otherwise
    collide between processes). Explicit --profile/--ready-flag win."""
    worker = getattr(args, "worker", "") or ""
    if worker:
        if args.profile == DEFAULT_PROFILE:
            args.profile = Path(f"{DEFAULT_PROFILE}_{worker}")
        if args.ready_flag == Path("start_collect.flag"):
            args.ready_flag = Path(f"start_collect.{worker}.flag")
    return args


def main() -> int:
    args = apply_worker_isolation(parse_args())
    if args.max_pages < 1:
        raise SystemExit("--max-pages must be positive")
    if args.wait_min < 0 or args.wait_max < args.wait_min:
        raise SystemExit("--wait-min/--wait-max 不合法（需 0 <= min <= max）")
    global WAIT_MIN_SECONDS, WAIT_MAX_SECONDS
    WAIT_MIN_SECONDS, WAIT_MAX_SECONDS = args.wait_min, args.wait_max
    if args.status:
        return print_status(DATA_DIR)
    if args.human_queue:
        return print_human_queue(DATA_DIR)
    if args.plan_only:
        return print_plan(args)
    if args.attend:
        return run_attend(args, RateLimiter())
    if args.traverse:
        if not precheck_ai_or_alert():
            return 2
        return run_traversal(args, RateLimiter())
    global CAPTCHA_GRACE_SECONDS
    CAPTCHA_GRACE_SECONDS = getattr(args, "captcha_grace", None)
    # Single-combo mode: honour explicit --output/--state, otherwise derive
    # per-combo paths when a non-legacy combo was requested.
    if (args.city or args.county or (args.qualification and args.qualification != QUALIFICATION_NAME)) \
            and args.output == DEFAULT_OUTPUT:
        combo = QueryCombo(qualification=args.qualification or QUALIFICATION_NAME,
                             city=args.city or "", county=args.county or "")
        args.output, args.state = combo_paths(combo)
    if not precheck_ai_or_alert():
        return 2
    return collect(args, RateLimiter())


if __name__ == "__main__":
    sys.exit(main())
