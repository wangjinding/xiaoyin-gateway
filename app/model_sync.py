"""模型清单同步（2026-12-07 新增，老板要求：模型与供应商页加「同步模型」，仅管理员）。

把两个既有 CLI 脚本的可执行能力暴露成「管理接口 + 每日定时任务」：

  · `scripts/sync_models.py`   opencode / agnes / dots —— 接口优先 + 官方文档兜底
  · `scripts/sync_onemin.py`   onemin —— 纯接口（OpenAI 兼容 /models），跳过跨供应商重名

为什么**子进程调用**而不是把脚本重构成模块：
  那两个脚本合计 1400+ 行，含抓取、解析、diff、按文本层增删改、写盘回读校验等一整套
  经过长期验证的逻辑。重构成可 import 的模块收益低、风险高（改坏一个缩进就可能写坏线上
  gateway.yaml）。子进程方式：脚本自带备份/原子替换/回读校验，网关只负责调度与展示。

输出解析注意：`sync_models.py --json` 的 stdout 是「一个 JSON 对象 + 后面的人读报告」，
不是纯 JSON —— 用 `JSONDecoder().raw_decode()` 只取第一段对象，忽略尾部文本。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("xiaoyin-gateway.model_sync")

ROOT = Path(__file__).resolve().parent.parent

# 脚本 → 它负责的供应商 key（与 config.SYNCABLE_PROVIDERS 对应）
_SCRIPTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("scripts/sync_models.py", ("opencode", "agnes", "dots")),
    ("scripts/sync_onemin.py", ("onemin",)),
)

# 进程内运行状态（单例；网关单进程部署，够用）
# 同步日志持久化（2026-12-07 老板要求：日志要能查、保留份数可配，默认 30 份）。
#   一次同步 = 一个 JSON 文件，文件名带时间戳（天然可排序），保留份数由 model_sync.keep_logs 控制。
LOG_DIR = ROOT / "data" / "model_sync_logs"


def _log_id(_started: datetime | None = None) -> str:
    """日志 id：用**写入时刻**（含微秒）保证唯一 —— started_at 是秒级精度，
    同一秒内连点两次会生成同名文件、后一份把前一份覆盖掉。"""
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def _write_log(result: dict[str, Any], trigger: str, account: str = "", keep: int = 30) -> str:
    """把一次同步结果落盘成 JSON 日志，并按 keep 清理旧文件。返回日志 id。"""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        started = datetime.fromisoformat(result.get("started_at") or datetime.now().isoformat())
        log_id = _log_id(started)
        payload = dict(result)
        payload["id"] = log_id
        payload["trigger"] = trigger
        payload["account"] = account
        (LOG_DIR / f"{log_id}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        _prune_logs(keep)
        return log_id
    except Exception:  # noqa: BLE001
        log.exception("写同步日志失败（不影响同步本身）")
        return ""


def _prune_logs(keep: int) -> None:
    """只保留最近 keep 份（按文件名时间倒序）。"""
    try:
        files = sorted(LOG_DIR.glob("*.json"), reverse=True)
        for f in files[max(1, int(keep or 30)):]:
            f.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        log.warning("清理同步日志失败", exc_info=True)


def list_logs(limit: int = 50) -> list[dict[str, Any]]:
    """日志列表（新→旧）。只返回摘要，详情走 read_log。"""
    out: list[dict[str, Any]] = []
    try:
        if not LOG_DIR.is_dir():
            return out
        for f in sorted(LOG_DIR.glob("*.json"), reverse=True)[: max(1, limit)]:
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            out.append({
                "id": d.get("id") or f.stem,
                "started_at": d.get("started_at"),
                "ended_at": d.get("ended_at"),
                "trigger": d.get("trigger"),
                "account": d.get("account"),
                "apply": d.get("apply"),
                "ok": d.get("ok"),
                "duration_ms": d.get("duration_ms"),
                "summary": d.get("summary") or {},
                "errors": len(d.get("errors") or []),
            })
    except Exception:  # noqa: BLE001
        log.exception("读取同步日志列表失败")
    return out


def read_log(log_id: str) -> dict[str, Any] | None:
    """读单份日志详情；id 做白名单校验（防路径穿越）。"""
    if not log_id or not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9]{6}", log_id):
        return None
    f = LOG_DIR / f"{log_id}.json"
    if not f.is_file():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


_state: dict[str, Any] = {
    "running": False,
    "last_run_at": None,        # ISO 字符串
    "last_run_date": None,      # date，用于「每天只跑一次」判定
    "last_apply": None,         # 上次是否是落盘模式
    "last_result": None,        # 上次结果（给接口回显）
    "last_error": None,
    "total_runs": 0,
}

# 各供应商结果里「有意义的差异字段」——用于给前端算 summary
_DIFF_KEYS = ("added", "removed", "protocol_drift", "free_drift", "ctx_drift",
              "price_drift", "protected")


def _parse_first_json(text: str) -> Any:
    """脚本 stdout = JSON + 人读报告混合：只解析第一段 JSON。

    解析失败返回 None（调用方按"输出异常"处理），不抛异常——同步失败不该拖垮整个任务。
    """
    s = (text or "").strip()
    if not s:
        return None
    try:
        obj, _end = json.JSONDecoder().raw_decode(s)
        return obj
    except Exception:  # noqa: BLE001
        # 兜底：找出第一个 { 或 [ 再试
        for i, ch in enumerate(s):
            if ch in "{[":
                try:
                    obj, _end = json.JSONDecoder().raw_decode(s[i:])
                    return obj
                except Exception:  # noqa: BLE001
                    break
        return None


def _run_script(rel: str, apply: bool, timeout: int) -> dict[str, Any]:
    """跑一个同步脚本，返回 {ok, code, stdout_tail, stderr, data, duration_ms}。"""
    path = ROOT / rel
    if not path.is_file():
        return {"ok": False, "error": f"脚本不存在: {rel}", "data": None}
    cmd = [sys.executable, str(path), "--json"]
    if apply:
        cmd.append("--apply")
    t0 = time.time()
    try:
        proc = subprocess.run(
            cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"超时（>{timeout}s）: {rel}", "data": None,
                "duration_ms": int((time.time() - t0) * 1000)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"启动失败: {e}", "data": None,
                "duration_ms": int((time.time() - t0) * 1000)}

    data = _parse_first_json(proc.stdout)
    # 退出码语义（脚本自己定义的）：0=无漂移/已同步成功，1=有漂移但未落盘，2=抓取/写盘失败
    code = proc.returncode
    ok = code in (0, 1) and data is not None
    out = {
        "ok": ok,
        "code": code,
        "duration_ms": int((time.time() - t0) * 1000),
        "data": data,
        "stderr": (proc.stderr or "").strip()[-800:],
        "stdout_tail": (proc.stdout or "").strip()[-800:],
    }
    if not ok:
        out["error"] = (
            f"脚本返回 {code}" + ("" if data is not None else "，且输出无法解析为 JSON")
        )
    return out


def run_sync(
    providers: list[str] | None = None,
    apply: bool = True,
    timeout: int = 600,
    trigger: str = "manual",
    account: str = "",
    keep_logs: int = 30,
) -> dict[str, Any]:
    """执行一次同步（同步函数；调用方用 asyncio.to_thread 包，避免阻塞事件循环）。

    providers=None / 空列表 = 全部支持的供应商。
    返回结构化结果，可直接给前端渲染。
    """
    wanted = {p.strip().lower() for p in (providers or []) if isinstance(p, str) and p.strip()}
    started = datetime.now()
    _state["running"] = True
    _state["last_error"] = None
    try:
        merged: dict[str, Any] = {}
        errors: list[str] = []
        script_meta: dict[str, Any] = {}

        for rel, owned in _SCRIPTS:
            # 本次要跑的供应商里，有没有归这个脚本管的
            targets = [p for p in owned if (not wanted or p in wanted)]
            if not targets:
                continue
            res = _run_script(rel, apply=apply, timeout=timeout)
            script_meta[rel] = {
                "ok": res.get("ok"),
                "code": res.get("code"),
                "duration_ms": res.get("duration_ms"),
                "error": res.get("error"),
            }
            if not res.get("ok"):
                detail = (res.get("stderr") or res.get("stdout_tail") or "").strip()
                errors.append(f"{rel}: {res.get('error')}" + (f" | {detail[-300:]}" if detail else ""))
                continue
            data = res.get("data")
            # sync_models.py 返回 {provider: {...}}；sync_onemin.py 返回 {provider: "onemin", ...}
            if rel.endswith("sync_onemin.py"):
                d = data if isinstance(data, dict) else {}
                pk = d.get("provider") or "onemin"
                merged[pk] = d
            elif isinstance(data, dict):
                for pk, pv in data.items():
                    if isinstance(pv, dict):
                        merged[pk] = pv

        # 只保留本次请求的供应商
        if wanted:
            merged = {k: v for k, v in merged.items() if k in wanted}

        summary = {"added": 0, "removed": 0, "changed": 0, "protected": 0}
        for pv in merged.values():
            for k in ("added", "removed"):
                v = pv.get(k)
                if isinstance(v, list):
                    summary[k] += len(v)
            for k in ("protocol_drift", "free_drift", "ctx_drift", "price_drift"):
                v = pv.get(k)
                if isinstance(v, list):
                    summary["changed"] += len(v)
            prot = pv.get("protected")
            if isinstance(prot, dict):
                summary["protected"] += len(prot)

        ended = datetime.now()
        result = {
            "ok": not errors,
            "apply": bool(apply),
            "started_at": started.isoformat(timespec="seconds"),
            "ended_at": ended.isoformat(timespec="seconds"),
            "duration_ms": int((ended - started).total_seconds() * 1000),
            "providers": merged,
            "summary": summary,
            "scripts": script_meta,
            "errors": errors,
        }
        result["log_id"] = _write_log(result, trigger=trigger, account=account, keep=keep_logs)
        _state["last_result"] = result
        _state["last_run_at"] = result["ended_at"]
        _state["last_run_date"] = ended.date()
        _state["last_apply"] = bool(apply)
        _state["total_runs"] += 1
        if errors:
            _state["last_error"] = "; ".join(errors)
            log.warning("模型同步部分失败: %s", _state["last_error"])
        else:
            log.info(
                "模型同步完成（%s）：新增 %d / 下线 %d / 变更 %d / 保护 %d",
                "落盘" if apply else "仅报告",
                summary["added"], summary["removed"], summary["changed"], summary["protected"],
            )
        return result
    except Exception as e:  # noqa: BLE001
        _state["last_error"] = str(e)
        log.exception("模型同步异常")
        err_result = {
            "ok": False, "apply": bool(apply),
            "started_at": started.isoformat(timespec="seconds"),
            "ended_at": datetime.now().isoformat(timespec="seconds"),
            "duration_ms": 0, "providers": {}, "summary": {},
            "scripts": {}, "errors": [str(e)],
        }
        err_result["log_id"] = _write_log(err_result, trigger=trigger, account=account, keep=keep_logs)
        _state["last_result"] = err_result
        return err_result
    finally:
        _state["running"] = False


def status_dict(cfg) -> dict[str, Any]:
    """给 GET /api/models/sync/status 的响应体。"""
    ms = getattr(cfg, "model_sync", None)
    sched = getattr(ms, "schedule", "00:00") if ms else "00:00"
    enabled = bool(getattr(ms, "enabled", False)) if ms else False
    apply = bool(getattr(ms, "apply", True)) if ms else True
    nxt = _next_run_at(sched) if enabled else None
    return {
        "enabled": enabled,
        "schedule": sched,
        "apply_default": apply,
        "providers": list(getattr(ms, "providers", []) or []) if ms else [],
        "keep_logs": int(getattr(ms, "keep_logs", 30) or 30) if ms else 30,
        "next_run_at": nxt.isoformat(timespec="seconds") if nxt else None,
        "running": _state["running"],
        "last_run_at": _state["last_run_at"],
        "last_apply": _state["last_apply"],
        "last_error": _state["last_error"],
        "total_runs": _state["total_runs"],
        "last_result": _state["last_result"],
    }


def _schedule_hm(schedule: str) -> tuple[int, int]:
    try:
        parts = str(schedule or "00:00").split(":")
        hh = max(0, min(23, int(parts[0])))
        mm = max(0, min(59, int(parts[1]))) if len(parts) > 1 else 0
        return hh, mm
    except Exception:  # noqa: BLE001
        return 0, 0


def _next_run_at(schedule: str) -> datetime | None:
    """下一次定时同步的时刻（用于前端展示「下次同步」）。"""
    hh, mm = _schedule_hm(schedule)
    now = datetime.now()
    today = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if today > now:
        return today
    from datetime import timedelta
    return today + timedelta(days=1)


async def model_sync_loop(cfg_getter: Callable[[], Any]) -> None:
    """每日定时同步循环（lifespan 里 create_task 启动）。

    每 20 秒检查一次「是否到了配置的 HH:MM 且今天还没跑过」。设计取舍：
      · 不补跑：进程在目标时刻之后启动时**不**立刻补一次，避免「重启即写盘」的意外；
      · 每天只跑一次：用 last_run_date 兜住，热重载改 schedule 也不会重复触发；
      · 配置每轮重读：页面上关掉开关立即生效（不会因为任务已创建而继续跑）。
    """
    await asyncio.sleep(20)  # 启动后先缓一下，别和启动期的热加载抢
    # ⚠ 修复（2026-12-07 实测发现）：进程若在目标时刻之后启动，原逻辑会**立刻补跑一次**
    #   并直接写盘（apply=true）——「重启网关」就变成了一次意外的配置同步。这里显式跳过：
    #   已经过了今天的点就记成今天已跑，等明天那个点。
    try:
        _ms0 = getattr(cfg_getter(), "model_sync", None)
        if _ms0 is not None and getattr(_ms0, "enabled", False):
            _hh, _mm = _schedule_hm(_ms0.schedule)
            _now0 = datetime.now()
            _target0 = _now0.replace(hour=_hh, minute=_mm, second=0, microsecond=0)
            if _now0 >= _target0:
                _state["last_run_date"] = _now0.date()
                log.info("启动时已过今日同步时刻 %s，跳过今日补跑（明天 %s 再跑）",
                         _ms0.schedule, _ms0.schedule)
    except Exception:  # noqa: BLE001
        log.exception("定时同步初始化检查失败（不影响后续循环）")
    while True:
        try:
            cfg = cfg_getter()
            ms = getattr(cfg, "model_sync", None)
            if ms is None or not ms.enabled:
                await asyncio.sleep(30)
                continue
            now = datetime.now()
            hh, mm = _schedule_hm(ms.schedule)
            target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            due = now >= target and _state["last_run_date"] != now.date()
            if due and not _state["running"]:
                log.info("到达定时同步时刻 %s，开始同步模型（apply=%s）", ms.schedule, ms.apply)
                providers = list(ms.providers or [])
                await asyncio.to_thread(
                    run_sync, providers, ms.apply, ms.timeout,
                    "schedule", "system", int(getattr(ms, "keep_logs", 30) or 30))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("定时同步循环异常（继续运行）")
        await asyncio.sleep(20)
