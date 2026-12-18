"""生成基线报告 —— 记录代码版本、模型、数据快照、逐项结果与失败样本。

用法：
    PYTHONPATH=$PWD python -m backend.scripts.baseline
    PYTHONPATH=$PWD python -m backend.scripts.baseline --out reports/baseline_20261216.json
    PYTHONPATH=$PWD python -m backend.scripts.baseline --level full --out reports/baseline_full.json

级别：
    structural（默认）  全部取用例固定值，不打 LLM、不走网络，结果确定。
    full                路由与 Agent 走真实 LLM，消耗 token；只固定编排器预加载的数据，
                        Agent 自己调用的工具仍访问真实数据源。

full 级的运行方式：
    每条用例在独立子进程里跑，带硬超时（默认 900 秒）。工具调用没有超时保护，
    卡死的用例只会拖垮整轮；隔离后只记该条失败，其余继续。
    结果写入缓存文件（默认 reports/baseline_full_cache.jsonl），中断后重跑只补没跑完的用例。

    缓存键覆盖：相关代码、提示词、模型配置、数据夹具、记忆开关、用例文件与 full 级预期文件。
    任何一项变化，旧缓存自动失效。开关用环境变量 F1_MEMORY_* 或 --switch K=V 传入，
    开关不同的两组结果各自成组、互不命中。
    --no-cache 不读也不写缓存（局部复测用）；--only 限定用例；--force 按用例强制重跑。

报告内容：
- code           代码版本（git commit、是否有未提交改动、改动文件清单）
- models         路由与 Agent 使用的模型
- data_fixed     本次运行固定了哪些数据
- data_snapshot  轨迹/会话数量与清单、用例与夹具文件的 sha256
- regression     回归集逐项结果、要点通过率、禁止项违规数、失败用例明细
- trace_eval     本地轨迹的自洽分、可验证覆盖率、证据覆盖率、R9 三态分布、预测准确率
- tokens         本次基线运行消耗的 token
- failures       失败样本（回归失败项 + 低分/冲突轨迹），供后续对照

要点通过率在 structural 级只说明「固定答案能原样穿过管线」，
不代表模型的关键事实正确率；full 级才反映模型答案质量。报告里写明了 measures。
"""

import argparse
import hashlib
import importlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from backend.config import BASE_DIR, LLM_BASE_URL, LLM_MODEL, TRACE_DIR  # noqa: E402
from backend.eval import consistency as cons  # noqa: E402
from backend.eval.regression import (  # noqa: E402
    CASES_PATH, FULL_EXPECT_PATH, LEVEL_FULL, LEVEL_STRUCTURAL, check_scoring_determinism,
    load_cases, load_full_expectations, run_all, validate_cases, validate_full_expectations,
)
from backend.harness.logger import token_tracker  # noqa: E402
from backend.memory import session_store, trace_store  # noqa: E402

REPORTS_DIR = BASE_DIR / "reports"
FIXTURES_DIR = BASE_DIR / "backend" / "eval" / "fixtures"
DEFAULT_FULL_CACHE = REPORTS_DIR / "baseline_full_cache.jsonl"


def _git(*args: str) -> str:
    try:
        out = subprocess.run(
            ["git", *args], cwd=BASE_DIR, capture_output=True, text=True, timeout=15,
        )
        return out.stdout.strip()
    except Exception as e:  # noqa: BLE001
        return f"<git 不可用: {e}>"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _relative(path: Path) -> str:
    """报告里只写相对项目根的路径，避免把本机绝对路径（带用户名）带进可共享的报告。"""
    try:
        return str(Path(path).resolve().relative_to(BASE_DIR))
    except (ValueError, OSError):
        return str(path)


def collect_code() -> dict:
    status = [line for line in _git("status", "--porcelain").splitlines() if line.strip()]
    return {
        "git_commit": _git("rev-parse", "HEAD"),
        "git_commit_short": _git("rev-parse", "--short", "HEAD"),
        "git_dirty": bool(status),
        "git_status": status,
        "python": sys.version.split()[0],
    }


def collect_models(level: str) -> dict:
    return {
        "router": LLM_MODEL,
        "agents": "deepseek-chat（AgentConfig 默认值）",
        "used_in_this_run": level == LEVEL_FULL,
        "note": "structural 级不调用模型；full 级才真实调用" if level != LEVEL_FULL else "本次为 full 级，路由与 Agent 均真实调用",
    }


def collect_data_fixed(level: str) -> dict:
    return {
        "scope": (
            "路由结果、Agent 输出、工具证据、编排器预加载数据全部取用例固定值"
            if level != LEVEL_FULL
            else "只固定编排器预加载的数据（赛历、比赛数据、实际结果、阵容）；"
                 "Agent 自己调用的工具仍访问真实数据源，结果会随线上数据变化"
        ),
        "network": level != LEVEL_FULL,
    }


def collect_data_snapshot() -> dict:
    traces = []
    for path in sorted(TRACE_DIR.glob("*.jsonl")):
        try:
            record = json.loads(path.read_text(encoding="utf-8").strip().splitlines()[-1])
        except (OSError, json.JSONDecodeError, IndexError):
            continue
        traces.append({
            "trace_id": record.get("trace_id"),
            "season": record.get("season"),
            "round": record.get("round"),
            "timestamp": record.get("timestamp"),
            "reward": record.get("reward"),
            "has_actual_outcome": record.get("actual_outcome") is not None,
            "evidence_records": len(record.get("evidence") or []),
        })

    fixtures = [
        {"path": str(p.relative_to(BASE_DIR)), "sha256": _sha256(p)}
        for p in sorted(FIXTURES_DIR.glob("*.jsonl"))
    ]
    return {
        "traces": {"count": len(traces), "items": traces},
        "sessions": {"count": len(session_store.list_sessions())},
        "cases_file": {
            "path": str(CASES_PATH.relative_to(BASE_DIR)),
            "sha256": _sha256(CASES_PATH),
        },
        "full_expectations_file": {
            "path": str(FULL_EXPECT_PATH.relative_to(BASE_DIR)),
            "sha256": _sha256(FULL_EXPECT_PATH) if FULL_EXPECT_PATH.exists() else None,
        },
        "fixtures": fixtures,
    }


# ---------------------------------------------------------------- 缓存指纹（M0-7）

# 影响评测结果的代码：编排、Agent、记忆、工具、数据客户端、评分器与子进程入口。
# 不含 backend/scripts/baseline.py（驱动脚本，改缓存逻辑不该让结果失效）
# 与 backend/tests（测试不影响被测系统）。
_CODE_PATTERNS = (
    "backend/agents/*.py",
    "backend/harness/*.py",
    "backend/memory/*.py",
    "backend/models/*.py",
    "backend/tools/*.py",
    "backend/data/*.py",
    "backend/eval/*.py",
    "backend/scripts/regression_run.py",
    "backend/config.py",
    "backend/llm_client.py",
    "backend/main.py",
)
_AGENT_MODULES = ("race_context", "tire_strategist", "competitor_analyst", "synthesis", "intake")
MEMORY_SWITCH_PREFIX = "F1_MEMORY_"


def _files_sha(patterns: tuple[str, ...]) -> dict:
    files = {}
    for pattern in patterns:
        for path in sorted(BASE_DIR.glob(pattern)):
            if path.is_file():
                files[str(path.relative_to(BASE_DIR))] = _sha256(path)
    return files


def _text_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def collect_prompts_and_models() -> tuple[dict, dict]:
    """提示词与模型配置指纹。

    提示词内嵌在 router 与各 Agent 模块里，这里直接读模块级配置对象，不构造 Agent
    （构造会创建模型客户端，干净环境下没有密钥会失败）。
    """
    from backend.harness import router as router_mod

    prompts = {"router": _text_sha(router_mod.ROUTER_SYSTEM_PROMPT)}
    models = {
        "router": {
            "model": LLM_MODEL,
            "base_url": LLM_BASE_URL,
            "max_tokens": 128,
            "temperature": None if "reasoner" in LLM_MODEL else 0,
        },
    }
    for name in _AGENT_MODULES:
        module = importlib.import_module(f"backend.agents.{name}")
        cfg = getattr(module, "agent_config", None)
        if cfg is None:
            continue
        prompts[f"agent:{name}"] = _text_sha(cfg.system_prompt)
        models[f"agent:{name}"] = {
            "model": cfg.model,
            "max_tokens": cfg.max_tokens,
            "force_first_tool_call": cfg.force_first_tool_call,
            "tools": sorted(cfg.tools or []),
        }
    return prompts, models


def collect_memory_switches(extra: dict | None = None) -> dict:
    """记忆开关：环境变量 F1_MEMORY_* 与 --switch k=v，归一化成 {名称: 值}。

    Phase 0 还没有记忆开关，这里通常为空；Phase 1 引入开关后自动纳入缓存键，
    开关不同的两组结果各自成组、互不命中。
    """
    switches = {
        key[len(MEMORY_SWITCH_PREFIX):].lower(): value
        for key, value in sorted(os.environ.items())
        if key.startswith(MEMORY_SWITCH_PREFIX)
    }
    for key, value in (extra or {}).items():
        switches[str(key).lower()] = str(value)
    return switches


def collect_fingerprint(switches: dict | None = None) -> dict:
    """缓存键的全部组成：代码、提示词、模型配置、数据夹具、记忆开关、用例与预期文件。"""
    prompts, models = collect_prompts_and_models()
    return {
        "code": _files_sha(_CODE_PATTERNS),
        "prompts": prompts,
        "models": models,
        "fixtures": _files_sha(("backend/eval/fixtures/*",)),
        "memory_switches": collect_memory_switches(switches),
        "cases": _sha256(CASES_PATH),
        "full_expectations": _sha256(FULL_EXPECT_PATH) if FULL_EXPECT_PATH.exists() else None,
    }


def cache_key(fingerprint: dict) -> str:
    payload = json.dumps(fingerprint, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- full 级：隔离 + 续跑


def _failure_result(case_id: str, category: str, reason: str) -> dict:
    return {
        "id": case_id,
        "category": category,
        "description": "",
        "passed": False,
        "turns": [{
            "turn": 1,
            "prompt": "",
            "passed": False,
            "checks": [{"name": "用例未能完成", "ok": False, "detail": reason}],
        }],
    }


def run_case_isolated(
    case_id: str,
    category: str,
    level: str,
    timeout: int,
    switches: dict | None = None,
) -> dict:
    """在子进程里跑单条用例；超时或崩溃都记为失败，不影响其他用例。"""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "result.json"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(BASE_DIR)
        for key, value in (switches or {}).items():
            env[f"{MEMORY_SWITCH_PREFIX}{str(key).upper()}"] = str(value)
        cmd = [
            sys.executable, "-m", "backend.scripts.regression_run",
            "--level", level, "--only", case_id, "--json", str(out),
        ]
        try:
            proc = subprocess.run(
                cmd, cwd=BASE_DIR, env=env, capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return _failure_result(case_id, category, f"超过 {timeout} 秒未完成（疑似工具或模型调用卡住）")
        if not out.exists():
            tail = (proc.stderr or proc.stdout or "")[-400:]
            return _failure_result(case_id, category, f"子进程未产出结果，退出码 {proc.returncode}：{tail}")
        try:
            report = json.loads(out.read_text(encoding="utf-8"))
            return report["cases"][0]
        except (json.JSONDecodeError, KeyError, IndexError) as e:
            return _failure_result(case_id, category, f"结果解析失败：{e}")


def load_cache(path: Path, level: str, key: str) -> dict[str, dict]:
    cached: dict[str, dict] = {}
    if not path.exists():
        return cached
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("level") == level and entry.get("cache_key") == key:
            cached[entry["id"]] = entry["result"]
    return cached


def append_cache(path: Path, level: str, key: str, case_id: str, result: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(
            {"id": case_id, "level": level, "cache_key": key, "result": result},
            ensure_ascii=False,
        ) + "\n")


def run_regression_isolated(
    level: str,
    cache_path: Path,
    case_timeout: int,
    *,
    no_cache: bool = False,
    only: list[str] | None = None,
    force: list[str] | None = None,
    switches: dict | None = None,
) -> dict:
    """full 级：逐条隔离运行 + 断点续跑。

    no_cache：既不读也不写缓存，全部实际执行（局部复测用）。
    only：只跑指定用例；force：忽略这些用例的缓存强制重跑（其余仍命中）。
    缓存键覆盖代码、提示词、模型配置、数据夹具、记忆开关、用例与预期文件，
    任何一项变了，旧结果自动失效。
    """
    bundle = load_cases()
    all_cases = bundle.get("cases") or []
    all_ids = {c["id"] for c in all_cases}
    unknown = sorted((set(only or []) | set(force or [])) - all_ids)
    if unknown:
        raise SystemExit(f"未知用例 id：{unknown}")
    cases = [c for c in all_cases if not only or c["id"] in set(only)]

    fingerprint = collect_fingerprint(switches)
    key = cache_key(fingerprint)
    cached = {} if no_cache else load_cache(cache_path, level, key)
    forced = set(force or [])

    results: list[dict] = []
    hits = executed = 0
    for index, case in enumerate(cases, 1):
        case_id = case["id"]
        if case_id in cached and case_id not in forced:
            hits += 1
            print(f"[{index}/{len(cases)}] {case_id}: 命中缓存，跳过", flush=True)
            result = dict(cached[case_id])
            result["from_cache"] = True
            results.append(result)
            continue
        print(f"[{index}/{len(cases)}] {case_id}: 运行中（超时 {case_timeout}s）…", flush=True)
        result = run_case_isolated(
            case_id, case.get("category", ""), level, case_timeout, switches
        )
        result["from_cache"] = False
        executed += 1
        if not no_cache:
            append_cache(
                cache_path, level, key, case_id,
                {k: v for k, v in result.items() if k != "from_cache"},
            )
        results.append(result)
        print(f"[{index}/{len(cases)}] {case_id}: {'PASS' if result['passed'] else 'FAIL'}", flush=True)

    categories: dict[str, int] = {}
    for case in cases:
        categories[case.get("category", "未分类")] = categories.get(case.get("category", "未分类"), 0) + 1

    return {
        "cases": results,
        "total": len(results),
        "passed": sum(1 for r in results if r["passed"]),
        "failed": sum(1 for r in results if not r["passed"]),
        "categories": categories,
        "scoring_determinism": check_scoring_determinism(),
        "validation_problems": validate_cases(bundle),
        "full_expect_problems": validate_full_expectations(bundle, load_full_expectations()),
        "cache": {
            "enabled": not no_cache,
            "path": _relative(cache_path),
            "key": key,
            "fingerprint": fingerprint,
            "hits": hits,
            "executed": executed,
            "forced": sorted(forced & {c["id"] for c in cases}),
            "only": sorted({c["id"] for c in cases}) if only else [],
        },
    }


# ---------------------------------------------------------------- 汇总


def summarize_regression(report: dict, level: str) -> dict:
    key_total = key_passed = 0
    forbidden_total = forbidden_violations = 0
    failed_cases = []
    tokens_in = tokens_out = tokens_missing = 0
    cached_tokens_in = cached_tokens_out = 0

    for case in report["cases"]:
        failed_checks = []
        tok = case.get("tokens") or {}
        if tok:
            if case.get("from_cache"):
                cached_tokens_in += tok.get("input", 0)
                cached_tokens_out += tok.get("output", 0)
            else:
                tokens_in += tok.get("input", 0)
                tokens_out += tok.get("output", 0)
        else:
            tokens_missing += 1
        for turn in case["turns"]:
            for check in turn["checks"]:
                name = check["name"]
                if name.startswith("要点 "):
                    key_total += 1
                    key_passed += int(check["ok"])
                elif name.startswith("禁止 "):
                    forbidden_total += 1
                    forbidden_violations += int(not check["ok"])
                if not check["ok"]:
                    failed_checks.append({"turn": turn["turn"], "check": name, "detail": check["detail"]})
        if failed_checks:
            failed_cases.append({"id": case["id"], "category": case["category"], "failed_checks": failed_checks})

    return {
        "level": level,
        "total": report["total"],
        "passed": report["passed"],
        "failed": report["failed"],
        "categories": report["categories"],
        "scoring_determinism": report["scoring_determinism"],
        "validation_problems": report["validation_problems"],
        "full_expect_problems": report.get("full_expect_problems", []),
        "cache": report.get("cache", {"enabled": False, "hits": 0, "executed": report["total"]}),
        "tokens": {
            "input": tokens_in,
            "output": tokens_out,
            "cached_input": cached_tokens_in,
            "cached_output": cached_tokens_out,
            "cases_without_token_data": tokens_missing,
            "measures": "input/output 是本次实际执行新增；cached_* 是命中缓存带来的历史用量",
        },
        "key_points": {
            "total": key_total,
            "passed": key_passed,
            "pass_rate": round(key_passed / key_total, 4) if key_total else None,
            "measures": (
                "固定答案能否原样穿过管线（structural 级，不代表模型的关键事实正确率）"
                if level != LEVEL_FULL
                else "真实模型答案是否包含预期要点（full 级）"
            ),
        },
        "forbidden": {
            "total": forbidden_total,
            "violations": forbidden_violations,
            "measures": "禁止出现的内容是否确实没有出现",
        },
        "cases": [
            {
                "id": c["id"],
                "category": c["category"],
                "passed": c["passed"],
                "tokens": c.get("tokens"),
                "from_cache": c.get("from_cache"),
                "turns": [
                    {
                        "turn": t["turn"],
                        "prompt": t["prompt"],
                        "passed": t["passed"],
                        "router": t.get("router"),
                        "checks": t["checks"],
                        "answer_chars": t.get("answer_chars"),
                        "answer_excerpt": t.get("answer_excerpt"),
                    }
                    for t in c["turns"]
                ],
            }
            for c in report["cases"]
        ],
        "failed_cases": failed_cases,
    }


def evaluate_traces() -> dict:
    items = []
    for path in sorted(TRACE_DIR.glob("*.jsonl")):
        try:
            record = json.loads(path.read_text(encoding="utf-8").strip().splitlines()[-1])
        except (OSError, json.JSONDecodeError, IndexError):
            continue
        report = cons.evaluate_trace(record)
        r9 = next((r for r in report.results if r.rule_id == "R9"), None)
        items.append({
            "trace_id": report.trace_id,
            "score": report.score,
            "coverage": report.coverage,
            "evidence_records": len(record.get("evidence") or []),
            "r9_status": r9.status if r9 else None,
            "r9_counts": (r9.evidence.get("counts") if r9 else None),
        })

    scores = [i["score"] for i in items]
    with_evidence = sum(1 for i in items if i["evidence_records"] > 0)
    r9_dist: dict[str, int] = {}
    for item in items:
        status = item["r9_status"] or "missing"
        r9_dist[status] = r9_dist.get(status, 0) + 1

    return {
        "count": len(items),
        "avg_score": round(sum(scores) / len(scores), 2) if scores else None,
        "min_score": min(scores) if scores else None,
        "max_score": max(scores) if scores else None,
        "avg_verifiable_coverage": round(sum(i["coverage"] for i in items) / len(items), 3) if items else None,
        "evidence_coverage": {
            "with_evidence": with_evidence,
            "total": len(items),
            "rate": round(with_evidence / len(items), 3) if items else None,
            "measures": "带工具证据的轨迹占比",
        },
        "r9_distribution": r9_dist,
        "prediction_accuracy": trace_store.compute_accuracy(),
        "items": items,
    }


def collect_failures(regression: dict, trace_eval: dict) -> dict:
    low_traces = [
        {"trace_id": i["trace_id"], "score": i["score"], "r9_status": i["r9_status"], "r9_counts": i["r9_counts"]}
        for i in trace_eval["items"]
        if i["score"] < 100 or i["r9_status"] in (cons.FAIL, cons.WARN)
    ]
    return {
        "regression_failed_cases": regression["failed_cases"],
        "traces_below_full_score_or_with_r9_findings": low_traces,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="生成基线报告")
    parser.add_argument("--level", choices=[LEVEL_STRUCTURAL, LEVEL_FULL], default=LEVEL_STRUCTURAL)
    parser.add_argument("--out", type=str, default=None, help="输出路径（默认 reports/baseline_<时间>.json）")
    parser.add_argument("--cache", type=str, default=None, help="full 级断点续跑缓存（默认 reports/baseline_full_cache.jsonl）")
    parser.add_argument("--case-timeout", type=int, default=900, help="full 级单条用例超时秒数（默认 900）")
    parser.add_argument("--no-cache", action="store_true", help="full 级不读也不写缓存，全部实际执行（局部复测用）")
    parser.add_argument("--only", type=str, default=None, help="只跑指定用例 id，逗号分隔")
    parser.add_argument("--force", type=str, default=None, help="忽略这些用例的缓存强制重跑，逗号分隔（其余仍命中）")
    parser.add_argument("--switch", action="append", default=[], metavar="K=V",
                        help="记忆开关：纳入缓存键并透传给子进程，可重复")
    parser.add_argument("--print-cache-key", action="store_true", help="只打印缓存键与指纹组成，不运行用例")
    args = parser.parse_args()

    switches: dict = {}
    for item in args.switch:
        if "=" not in item:
            parser.error(f"--switch 需要 K=V 形式：{item}")
        name, value = item.split("=", 1)
        switches[name.strip()] = value.strip()

    if args.print_cache_key:
        fingerprint = collect_fingerprint(switches)
        print(json.dumps({"cache_key": cache_key(fingerprint), "fingerprint": fingerprint},
                         ensure_ascii=False, indent=2))
        return

    start_in, start_out = token_tracker.total_input, token_tracker.total_output

    if args.level == LEVEL_FULL:
        cache_path = Path(args.cache) if args.cache else DEFAULT_FULL_CACHE
        regression_raw = run_regression_isolated(
            args.level, cache_path, args.case_timeout,
            no_cache=args.no_cache,
            only=[s.strip() for s in args.only.split(",") if s.strip()] if args.only else None,
            force=[s.strip() for s in args.force.split(",") if s.strip()] if args.force else None,
            switches=switches,
        )
    else:
        regression_raw = run_all(level=args.level)

    regression = summarize_regression(regression_raw, args.level)
    trace_eval = evaluate_traces()

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "level": args.level,
        "scope": {
            "partial": bool(args.only),
            "cases_run": [c["id"] for c in regression_raw["cases"]],
            "note": (
                "局部复测：只运行了 --only 指定的用例，通过率不代表全量，不要据此推算全量结果"
                if args.only
                else "全量运行"
            ),
        },
        "code": collect_code(),
        "models": collect_models(args.level),
        "data_fixed": collect_data_fixed(args.level),
        "data_snapshot": collect_data_snapshot(),
        "regression": regression,
        "trace_eval": trace_eval,
        "tokens": (
            {
                "input": regression["tokens"]["input"],
                "output": regression["tokens"]["output"],
                "cached_input": regression["tokens"]["cached_input"],
                "cached_output": regression["tokens"]["cached_output"],
                "cases_without_token_data": regression["tokens"]["cases_without_token_data"],
                "measures": "input/output 是本次实际执行新增；cached_* 是命中缓存带来的历史用量",
            }
            if args.level == LEVEL_FULL
            else {
                "input": token_tracker.total_input - start_in,
                "output": token_tracker.total_output - start_out,
                "measures": "本次进程内消耗的 token",
            }
        ),
        "failures": collect_failures(regression, trace_eval),
    }

    out = Path(args.out) if args.out else REPORTS_DIR / f"baseline_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    kp = regression["key_points"]
    print(f"基线报告已写入: {out}")
    print(f"代码版本: {report['code']['git_commit_short']} "
          f"({'有未提交改动' if report['code']['git_dirty'] else '工作区干净'})")
    print(f"模型: router={report['models']['router']} agents={report['models']['agents']}")
    print(f"回归集({args.level}): {regression['passed']}/{regression['total']} 通过，"
          f"要点 {kp['passed']}/{kp['total']}，禁止项违规 {regression['forbidden']['violations']}")
    print(f"轨迹评估: {trace_eval['count']} 条，平均自洽分 {trace_eval['avg_score']}，"
          f"证据覆盖率 {trace_eval['evidence_coverage']['with_evidence']}/{trace_eval['evidence_coverage']['total']}，"
          f"R9 分布 {trace_eval['r9_distribution']}")
    if args.level == LEVEL_FULL:
        cache_info = regression.get("cache") or {}
        print(f"缓存: 命中 {cache_info.get('hits', 0)} / 实际执行 {cache_info.get('executed', 0)}"
              f"{'（本次已禁用缓存）' if not cache_info.get('enabled', True) else ''}")
        print(f"本次新增 token: input={report['tokens']['input']} output={report['tokens']['output']}"
              f"（缓存带入 input={report['tokens'].get('cached_input', 0)}"
              f" output={report['tokens'].get('cached_output', 0)}）")
    else:
        print(f"token: input={report['tokens']['input']} output={report['tokens']['output']}")
    print(f"失败样本: 回归 {len(report['failures']['regression_failed_cases'])} 条，"
          f"轨迹 {len(report['failures']['traces_below_full_score_or_with_r9_findings'])} 条")

    ok = (
        regression["failed"] == 0
        and not regression["validation_problems"]
        and not regression.get("full_expect_problems")
        and regression["scoring_determinism"]["ok"]
    )
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
