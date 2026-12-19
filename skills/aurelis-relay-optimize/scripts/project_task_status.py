"""Show local Codex/Claude project state and guide deliberate native continuation."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from uuid import UUID

ROLES = ("read", "edit", "test")
STEPS = {
    "parent": ("baseline", "integrate"),
    "read": ("review",),
    "edit": ("review", "write"),
    "test": ("review", "write", "check"),
}
ARTIFACTS = {
    "candidate_measure.py": ("edit", "write"),
    "test_percentile_regression.py": ("test", "write"),
    "integration.json": ("parent", "integrate"),
}
KNOWN_TERMINALS = {
    "response.completed",
    "response.incomplete",
    "response.failed",
    "message_stop",
}
PROJECT_TOOLS = {"project_step", "mcp__project__project_step"}
NATIVE_STATES = {"pending_init", "running", "completed", "failed", "errored", "stopped"}
CODE = re.compile(r"[A-Za-z0-9_.:-]{1,100}")
HEX24 = re.compile(r"[0-9a-f]{24}")
HEX64 = re.compile(r"[0-9a-f]{64}")
MAX_REPORT = 2 * 1024 * 1024
MAX_SESSION = 32 * 1024 * 1024
STOP_LABELS = {
    "client receipt after terminal remains unconfirmed": "CLIENT_RECEIPT_UNCONFIRMED",
    "downstream closed before a terminal was sent": "CLIENT_CLOSED_BEFORE_TERMINAL",
    "upstream transport or framing failed before terminal": "UPSTREAM_TERMINAL_UNVERIFIED",
    "stated cumulative fee ceiling exceeded": "CUMULATIVE_BUDGET_EXCEEDED",
}


def fingerprint(value):
    return (
        hashlib.sha256(value.encode()).hexdigest()[:24]
        if isinstance(value, str) and value
        else None
    )


def safe_code(value):
    if (
        isinstance(value, str)
        and CODE.fullmatch(value)
        and (
            value.isupper()
            or value
            in {
                "response.incomplete",
                "response.failed",
                "max_tokens",
                "max_output_tokens",
            }
        )
    ):
        return value
    return None


def bounded_file(path, limit):
    """Read only a regular current-user file, with no final symbolic link."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        details = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(details.st_mode)
            or details.st_uid != os.getuid()
            or not 0 <= details.st_size <= limit
        ):
            raise ValueError("invalid local evidence file")
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError("local evidence exceeds its size limit")
    return value


def request_index(report):
    indexed = {}
    for row in report.get("requests", []):
        attempt = row["attempt"]
        if type(attempt) is not int or attempt < 1 or attempt in indexed:
            raise ValueError("invalid physical attempt binding")
        if row["scope"] not in STEPS:
            raise ValueError("unknown role scope")
        indexed[attempt] = row
    if sorted(indexed) != list(range(1, len(indexed) + 1)):
        raise ValueError("incomplete physical attempt sequence")
    return indexed


def wire_scope(row):
    wire = row.get("native_wire") or {}
    if wire.get("scope") != row.get("scope"):
        return None
    parent = wire.get("session")
    return parent if isinstance(parent, str) and HEX24.fullmatch(parent) else None


def native_scope(requests):
    roots = {
        s
        for row in requests.values()
        if row["scope"] == "parent" and (s := wire_scope(row))
    }
    return next(iter(roots)) if len(roots) == 1 else None


def codex_jobs(report, root):
    grouped = {role: [] for role in ROLES}
    waits = {}
    if not root:
        return {}
    for event in report.get("native_collaboration", []):
        if event.get("sender") != root:
            continue
        role = event.get("assigned_role")
        receivers = event.get("receivers", [])
        if (
            event.get("tool") == "spawn_agent"
            and event.get("status") == "completed"
            and role in grouped
            and len(receivers) == 1
            and isinstance(receivers[0], str)
            and HEX24.fullmatch(receivers[0])
            and receivers[0] != root
        ):
            grouped[role].append(receivers[0])
        if event.get("tool") in {"wait", "wait_agent"}:
            for receiver in receivers:
                value = event.get("agent_states", {}).get(receiver)
                if value in NATIVE_STATES:
                    waits.setdefault(receiver, []).append(value)
    results = {}
    for role, ids in grouped.items():
        if len(ids) != 1 or sum(ids[0] in peers for peers in grouped.values()) != 1:
            continue
        history = waits.get(ids[0], [])
        ends = {
            state
            for state in history
            if state in {"completed", "failed", "errored", "stopped"}
        }
        state = (
            next(iter(ends))
            if len(ends) == 1
            else "unconfirmed"
            if ends
            else "registered"
        )
        results[role] = {"binding": ids[0], "scheduler": state}
    return results


def claude_jobs(report, root, requests, assigned=None):
    if not root:
        return {}, 0
    events = report.get("native_tool_events", [])
    jobs = report.get("native_job_events", [])
    native_agents = {
        row.get("id")
        for row in events
        if row.get("session") == root
        and row.get("parent") is None
        and row.get("kind") == "call"
        and row.get("tool") == "Agent"
    }
    registration = {
        row.get("id")
        for row in events
        if row.get("session") == root
        and row.get("parent") is None
        and row.get("kind") == "result"
        and row.get("error") is False
    }
    starts = {}
    for job in jobs:
        call, task = job.get("call"), job.get("task")
        if (
            job.get("session") == root
            and job.get("kind") == "task_started"
            and isinstance(call, str)
            and HEX24.fullmatch(call)
            and isinstance(task, str)
            and HEX24.fullmatch(task)
            and call in native_agents
            and (call in registration or not job.get("background"))
        ):
            starts.setdefault(call, []).append(job)
    registered = {
        call: items[0]
        for call, items in starts.items()
        if len(items) == 1
        and sum(
            any(item["task"] == items[0]["task"] for item in peer)
            for peer in starts.values()
        )
        == 1
    }
    role_candidates = {role: set() for role in ROLES}
    if assigned:
        for role, call in assigned.items():
            if role in role_candidates:
                role_candidates[role].add(fingerprint(call))
    tool_scope = {}
    for row in requests.values():
        role = row["scope"]
        if role in role_candidates and wire_scope(row) == root:
            for tool in row.get("tool_calls") or []:
                if tool.get("name") in PROJECT_TOOLS and (
                    ident := fingerprint(tool.get("id"))
                ):
                    tool_scope.setdefault(ident, set()).add(role)
    for row in events:
        call = row.get("parent")
        scopes = tool_scope.get(row.get("id"), set())
        if (
            len(scopes) == 1
            and call in registered
            and row.get("session") == root
            and row.get("kind") == "call"
            and row.get("tool") in PROJECT_TOOLS
        ):
            role_candidates[next(iter(scopes))].add(call)
    bound = {}
    for role, matches in role_candidates.items():
        if len(matches) != 1:
            continue
        call = next(iter(matches))
        if (
            call not in registered
            or sum(call in peers for peers in role_candidates.values()) != 1
        ):
            continue
        start = registered[call]
        ended = [
            row
            for row in jobs
            if row.get("session") == root
            and row.get("call") == call
            and row.get("task") == start["task"]
            and row.get("kind") == "task_notification"
            and type(row.get("position")) is int
            and type(start.get("position")) is int
            and row["position"] > start["position"]
        ]
        state = "registered"
        if ended:
            state = (
                ended[0]["status"]
                if len(ended) == 1 and ended[0].get("status") in NATIVE_STATES
                else "unconfirmed"
            )
        bound[role] = {"binding": call, "scheduler": state}
    return bound, len(registered)


def acknowledged_tool(row, requests):
    assigned = {tool.get("id") for tool in row.get("tool_calls") or []}
    if (
        not assigned
        or None in assigned
        or row.get("delivery") != "confirmed_by_tool_result"
    ):
        return False
    after = row.get("acknowledged_by_attempt")
    result = (
        requests.get(after) if type(after) is int and after > row["attempt"] else None
    )
    return bool(
        result
        and row["scope"] == result["scope"]
        and wire_scope(row)
        and wire_scope(row) == wire_scope(result)
        and assigned <= set(result.get("returned_tool_ids", []))
    )


def scope_matches(report, row, root, role, role_binding):
    if not root:
        return False
    if role == "parent":
        return wire_scope(row) == root
    if not role_binding:
        return False
    if report["client"] == "codex":
        return wire_scope(row) == role_binding
    if wire_scope(row) != root:
        return False
    ids = {
        fingerprint(tool.get("id"))
        for tool in row.get("tool_calls") or []
        if tool.get("name") in PROJECT_TOOLS
    }
    if not ids or None in ids:
        return False
    for ident in ids:
        scopes = {
            event.get("parent")
            for event in report.get("native_tool_events", [])
            if (
                event.get("id") == ident
                and event.get("session") == root
                and event.get("kind") == "call"
            )
        }
        if scopes != {role_binding}:
            return False
    return True


def signed_steps(report, requests, role, root, role_binding=None):
    proof = (report.get("signed_role_proofs") or {}).get(role, {})
    claimed = proof.get("acknowledged_steps", {})
    actions = report.get("actions", [])
    confirmed = []
    for step in STEPS[role]:
        matches = [
            event
            for event in actions
            if event.get("role") == role
            and event.get("step") == step
            and event.get("error") is False
            and event.get("pass") is not False
        ]
        paths = [
            row
            for row in requests.values()
            if row["scope"] == role
            and acknowledged_tool(row, requests)
            and scope_matches(report, row, root, role, role_binding)
            and any(
                item.get("step") == step for item in row.get("exact_project_schema", [])
            )
        ]
        if claimed.get(step) == 1 and len(matches) == 1 and len(paths) == 1:
            confirmed.append(step)
    broken = [code for value in proof.get("failures", []) if (code := safe_code(value))]
    return confirmed, broken


def final_receipt(report, requests, root, role):
    item = (report.get("native_final_ack_initial") or {}).get(role, {})
    row = (
        requests.get(item.get("attempt")) if type(item.get("attempt")) is int else None
    )
    ack = (row or {}).get("native_ack") or {}
    if (
        item.get("verified") is True
        and row
        and row["scope"] == role
        and ack.get("scope") == role
        and ack.get("phase") == "initial"
        and ack.get("session") == wire_scope(row)
        and ack.get("kind") == item.get("kind")
        and bool(wire_scope(row))
        and (role != "parent" or wire_scope(row) == root)
        and row.get("provider_complete") is True
    ):
        return row
    return None


def attempts_usage(report, requests):
    diagnostics = set()
    known = {}
    unresolved = []
    bounded = []
    for attempt, row in requests.items():
        if row.get("path", "").endswith("/count_tokens"):
            continue
        wire = row.get("native_wire") or {}
        matched_tail = (
            wire.get("rejected_upstream") or wire.get("detached_upstream") or {}
        )
        tail_observed = (
            matched_tail.get("state") == "observed"
            and matched_tail.get("model_verified") is True
            and matched_tail.get("clean_eof") is True
        )
        meta = matched_tail if tail_observed else row
        terminal = meta.get("provider_terminal")
        count = meta.get("usage") or {}
        exact = all(
            type(count.get(k)) is int and count[k] >= 0
            for k in ("input_tokens", "output_tokens")
        )
        if (
            terminal in KNOWN_TERMINALS
            and exact
            and wire_scope(row)
            and (meta is matched_tail or row.get("provider_tail") == "clean_eof")
        ):
            known[attempt] = {k: count[k] for k in ("input_tokens", "output_tokens")}
            cache = count.get("cache_read_input_tokens", count.get("cached_tokens"))
            if type(cache) is int and cache >= 0:
                known[attempt]["cache_read"] = cache
        else:
            unresolved.append(attempt)
        if blocked := safe_code(wire.get("rejection")):
            diagnostics.add((attempt, row["scope"], blocked))
        if meta.get("max_tokens_reached") or terminal == "response.incomplete":
            diagnostics.add((attempt, row["scope"], "OUTPUT_INCOMPLETE"))
        if (
            row.get("tool_calls")
            and not acknowledged_tool(row, requests)
            and not wire.get("rejection")
        ):
            bounded.append(attempt)
    return (
        {
            "attempts_with_usage": len(known),
            "usage_unknown_attempts": unresolved,
            "observed_input_tokens": sum(row["input_tokens"] for row in known.values())
            if known
            else None,
            "observed_output_tokens": sum(
                row["output_tokens"] for row in known.values()
            )
            if known
            else None,
            "cache_reported_attempts": sum(
                "cache_read" in row for row in known.values()
            ),
            "observed_cache_read_tokens": (
                sum(row["cache_read"] for row in known.values() if "cache_read" in row)
                if any("cache_read" in row for row in known.values())
                else None
            ),
            "accounting": "synthetic"
            if report.get("evidence") == "mock"
            else "not_verified_by_this_command",
        },
        [
            {"attempt": number, "role": role, "code": code}
            for number, role, code in sorted(diagnostics)
        ],
        bounded,
    )


def retained_artifacts(report, base, role_bindings):
    root = Path(base)
    statuses = []
    for item in report.get("artifacts", []):
        name, sha = item.get("name"), item.get("sha256")
        if name not in ARTIFACTS:
            continue
        role, step = ARTIFACTS[name]
        found = root / name
        owner = any(
            row.get("role") == role
            and row.get("step") == step
            and row.get("sha256") == sha
            for row in report.get("actions", [])
        )
        if name == "integration.json":
            owner = report.get("independent_integration_passed") is True and any(
                row.get("role") == role
                and row.get("step") == step
                and row.get("pass") is True
                for row in report.get("actions", [])
            )
        owner = owner and role in role_bindings
        status = "unverified"
        try:
            if (
                owner
                and not root.is_symlink()
                and isinstance(sha, str)
                and HEX64.fullmatch(sha)
            ):
                blob = bounded_file(found, MAX_REPORT)
                status = (
                    "retained"
                    if hashlib.sha256(blob).hexdigest() == sha
                    else "digest_mismatch"
                )
        except (OSError, ValueError):
            status = "unavailable"
        statuses.append(
            {
                "name": name,
                "role": role,
                "status": status,
                "path": str(found) if status == "retained" else None,
            }
        )
    return statuses


def native_profile_proof(report, root, matched, profile, session_file):
    if not (root and matched and profile and session_file):
        return None
    profile, session_file = Path(profile), Path(session_file)
    folder = "sessions" if report["client"] == "codex" else "projects"
    if profile.is_symlink() or session_file.is_symlink():
        return None
    profile = profile.resolve(strict=True)
    relative = session_file.resolve(strict=True).relative_to(profile)
    if relative.parts[0] != folder or relative.suffix != ".jsonl":
        return None
    if not (profile / folder).is_dir():
        return None
    events = [
        json.loads(line)
        for line in bounded_file(session_file, MAX_SESSION).splitlines()
        if line.strip()
    ]
    identities = set()
    answers = []
    for event in events:
        payload = event.get("payload") or {}
        if report["client"] == "codex":
            if event.get("type") == "session_meta" and payload.get("id"):
                identities.add(payload["id"])
            if (
                event.get("type") == "response_item"
                and payload.get("type") == "message"
                and payload.get("role") == "assistant"
            ):
                blocks = payload.get("content") or []
                text = "".join(
                    block["text"]
                    for block in blocks
                    if isinstance(block.get("text"), str)
                    and block.get("type") in {"text", "output_text"}
                )
                if text:
                    answers.append(fingerprint(" ".join(text.split())))
        else:
            if event.get("sessionId"):
                identities.add(event["sessionId"])
            if event.get("type") == "assistant" and not event.get("isSidechain"):
                message = event.get("message") or {}
                blocks = message.get("content") or []
                text = "".join(
                    block["text"]
                    for block in blocks
                    if isinstance(block.get("text"), str)
                    and block.get("type") == "text"
                )
                if text:
                    answers.append(fingerprint(" ".join(text.split())))
    if len(identities) != 1:
        return None
    sid = str(UUID(next(iter(identities))))
    if not (
        fingerprint(sid) == root
        and sid in session_file.stem
        and answers
        and answers[-1] == matched["native_wire"].get("text_mark")
    ):
        return None
    binary = "codex" if report["client"] == "codex" else "claude"
    flag = "resume" if binary == "codex" else "--resume"
    profile_variable = "CODEX_HOME" if binary == "codex" else "CLAUDE_CONFIG_DIR"
    return ["env", f"{profile_variable}={profile}", binary, flag, sid]


def summarize(report, artifact_dir, profile=None, session_file=None):
    if report.get("client") not in {"codex", "claude"}:
        raise ValueError("unsupported native client report")
    if not report.get("project") or not isinstance(report.get("requests"), list):
        raise ValueError("expected an existing native project report")
    requests = request_index(report)
    root = native_scope(requests)
    if report["client"] == "codex":
        jobs = codex_jobs(report, root)
        registered = len(jobs)
    else:
        jobs, registered = claude_jobs(report, root, requests)
    roles, elapsed = {}, report.get("ended")
    for role in ROLES:
        job = jobs.get(role, {})
        native_end = final_receipt(report, requests, root, role)
        if (
            native_end
            and report["client"] == "codex"
            and wire_scope(native_end) != job.get("binding")
        ):
            native_end = None
        role_steps, failures = (
            signed_steps(report, requests, role, root, job.get("binding"))
            if root
            else ([], [])
        )
        required = set(STEPS[role])
        if failures or job.get("scheduler") in {"failed", "errored", "stopped"}:
            state = "failed"
        elif (
            native_end
            and set(role_steps) == required
            and job.get("scheduler") == "completed"
        ):
            state = "completed"
        elif elapsed and job.get("scheduler") == "completed":
            state = "result_unconfirmed"
        elif elapsed:
            state = "incomplete"
        else:
            state = "waiting" if job else "unconfirmed"
        roles[role] = {
            "state": state,
            "scheduler": job.get("scheduler", "unconfirmed"),
            "signed_steps": role_steps,
            "signed_failures": failures,
            "native_final_verified": bool(native_end),
        }
    usage, problems, pending = attempts_usage(report, requests)
    retained = retained_artifacts(
        report, artifact_dir, {*jobs, "parent"} if root else set()
    )
    parent = final_receipt(report, requests, root, "parent")
    parent_steps, parent_failures = (
        signed_steps(report, requests, "parent", root) if root else ([], [])
    )
    integrated = (
        report.get("independent_integration_passed") is True
        and "integrate" in parent_steps
        and any(
            row["name"] == "integration.json" and row["status"] == "retained"
            for row in retained
        )
    )
    command, why = None, "original_session_unavailable"
    try:
        matched = native_profile_proof(report, root, parent, profile, session_file)
    except (ValueError, OSError, AttributeError, TypeError):
        matched = None
    if profile and session_file and not matched:
        why = "session_binding_unverified"
    if matched:
        if usage["usage_unknown_attempts"] or pending or not elapsed:
            why = "unsettled_requests_or_tools"
        elif any(job["scheduler"] == "registered" for job in jobs.values()):
            why = "registered_jobs_still_pending"
        elif integrated:
            why = "project_already_integrated"
        else:
            command, why = matched, "user_may_open_original_session"
    if integrated:
        state = "integrated"
    elif (
        not elapsed
        and registered == 3
        and not any(role["state"] == "failed" for role in roles.values())
    ):
        state = "waiting_for_existing_agents"
    elif not elapsed:
        state = "in_progress"
    else:
        state = "stopped"
    stopped = report.get("stopped")
    stop = safe_code(stopped) or (
        STOP_LABELS.get(stopped) if isinstance(stopped, str) else None
    )
    if not stop and isinstance(report.get("stopped"), str):
        stop = "CLIENT_STOP_UNCONFIRMED" if not parent else "RUN_STOPPED"
    if stop is None and not integrated:
        stop = (
            "ROLE_FAILURE"
            if any(r["signed_failures"] for r in roles.values())
            else None
        )
    return {
        "client": report["client"],
        "state": state,
        "registered_roles": registered,
        "roles": roles,
        "parent": {
            "native_final_verified": bool(parent),
            "signed_steps": parent_steps,
            "signed_failures": parent_failures,
        },
        "stop_code": stop,
        "attempt_diagnostics": problems,
        "pending_tool_attempts": pending,
        "artifacts": retained,
        "usage": usage,
        "continuation": {
            "available": command is not None,
            "reason": why,
            "native_command": command,
        },
    }


STATE_LABELS = {
    "integrated": "已集成",
    "waiting_for_existing_agents": "已有三名子代理，等待现有任务",
    "in_progress": "任务进行中",
    "stopped": "任务已停止",
    "completed": "已完成",
    "failed": "失败",
    "incomplete": "未完成",
    "result_unconfirmed": "调度已完成，末答未确认",
    "waiting": "等待现有任务",
    "unconfirmed": "未确认",
}
CONTINUATION_LABELS = {
    "original_session_unavailable": "缺少原生会话",
    "session_binding_unverified": "原会话归属或末答未核实",
    "unsettled_requests_or_tools": "有未决请求或工具回执",
    "registered_jobs_still_pending": "仍有已注册的任务",
    "project_already_integrated": "项目已集成",
}


def show(status, output=sys.stdout):
    import shlex

    print(
        f"{status['client']} · {STATE_LABELS[status['state']]} · 注册 {status['registered_roles']}/3",
        file=output,
    )
    for role, item in status["roles"].items():
        signed = ", ".join(item["signed_steps"]) or "无已确认步骤"
        failed = " / ".join(item["signed_failures"])
        tail = f" · {failed}" if failed else ""
        print(f"  {role}  {STATE_LABELS[item['state']]} · {signed}{tail}", file=output)
    parent = "已确认" if status["parent"]["native_final_verified"] else "未确认"
    print(f"父代理末答 · {parent}", file=output)
    if code := status["stop_code"]:
        print(f"停止原因 {code}", file=output)
    for row in status["attempt_diagnostics"]:
        print(f"  第 {row['attempt']} 笔 · {row['role']} · {row['code']}", file=output)
    for item in status["artifacts"]:
        print(f"  {item['name']} · {item['path'] or item['status']}", file=output)
    usage = status["usage"]
    if usage["attempts_with_usage"]:
        print(
            f"已观测用量 {usage['attempts_with_usage']} 笔，输入 {usage['observed_input_tokens']}，输出 {usage['observed_output_tokens']}",
            file=output,
        )
    if usage["cache_reported_attempts"]:
        print(
            f"已观测缓存读取 {usage['cache_reported_attempts']} 笔，{usage['observed_cache_read_tokens']} tokens",
            file=output,
        )
    if usage["usage_unknown_attempts"]:
        print(
            "用量未决 " + ", ".join(map(str, usage["usage_unknown_attempts"])),
            file=output,
        )
    print(
        "账务 " + ("合成" if usage["accounting"] == "synthetic" else "本命令未核账"),
        file=output,
    )
    resume = status["continuation"]
    if resume["available"]:
        print(
            "在原工作目录和原客户端配置中手动打开 "
            + shlex.join(resume["native_command"]),
            file=output,
        )
    else:
        print(
            f"同会话续接不可用 · {CONTINUATION_LABELS[resume['reason']]}", file=output
        )
    if status["state"] == "stopped" and any(
        item["status"] == "retained" for item in status["artifacts"]
    ):
        print("可使用已保留工件做离线检查。", file=output)
    elif status["state"] == "stopped":
        print("本轮无可用工件。请先核对上方停因和未决请求。", file=output)


def observe(arguments):
    """Launch the existing runner explicitly and observe its native event reader."""
    from unittest.mock import patch

    import project_trial_coalescer_native as native
    from project_trial_coalescer_v5 import main as runner

    if not arguments or arguments[0] not in {"codex", "claude"}:
        raise ValueError("provide the original runner arguments after --")
    original = native.capture
    received_wait = set()

    def capture(event, result, proof, assign):
        original(event, result, proof, assign)
        root = fingerprint(result.get("session"))
        if not root or root in received_wait:
            return
        if proof.owner.client == "codex":
            jobs = codex_jobs({"native_collaboration": result["collaboration"]}, root)
        else:
            jobs, _ = claude_jobs(
                {
                    "native_tool_events": result["native_tool_events"],
                    "native_job_events": result["native_job_events"],
                },
                root,
                {},
                proof.assigned,
            )
        if set(jobs) == set(ROLES) and all(
            row["scheduler"] in {"registered", "running"} for row in jobs.values()
        ):
            received_wait.add(root)
            print(
                "已有诊断、编辑、测试三名子代理。正在等待现有任务。",
                file=sys.stderr,
                flush=True,
            )

    with (
        patch.object(native, "capture", capture),
        patch.object(sys, "argv", [sys.argv[0], *arguments]),
    ):
        return runner()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    status = commands.add_parser(
        "status", help="inspect an existing local runner report"
    )
    status.add_argument("report", type=Path)
    status.add_argument("--artifact-dir", type=Path)
    status.add_argument("--native-profile", type=Path)
    status.add_argument("--session-file", type=Path)
    status.add_argument("--json", action="store_true")
    watch = commands.add_parser(
        "observe", help="explicitly launch the existing runner with waiting notices"
    )
    watch.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        if args.mode == "observe":
            return observe(args.args[1:] if args.args[:1] == ["--"] else args.args)
        report = json.loads(bounded_file(args.report, MAX_REPORT))
        artifacts = args.artifact_dir or args.report.with_name(
            args.report.stem + "-artifacts"
        )
        if (
            args.artifact_dir
            and args.artifact_dir.resolve().parent != args.report.resolve().parent
        ):
            raise ValueError(
                "artifact directory and report must share the same local run directory"
            )
        result = summarize(report, artifacts, args.native_profile, args.session_file)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            show(result)
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        print(f"无法核实本地项目状态 ({type(error).__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
