"""Read-only local native project status in the Linux access assistant."""
from functools import cache
import importlib.util
import json
from pathlib import Path
from zipimport import zipimporter


ROLE_LABELS = {"parent": "父代理", "read": "诊断", "edit": "编辑", "test": "测试"}
CLIENT_LABELS = {"codex": "Codex", "claude": "Claude Code"}
ARTIFACT_LABELS = {
    "retained": "已校验",
    "unverified": "归属未确认",
    "digest_mismatch": "与留存摘要不一致",
    "unavailable": "文件不可读",
}


PHASE_LABELS = {
    "pending": "尚有步骤待核验",
    "waiting": "等待现有角色",
    "failed": "阶段失败",
    "ready_to_integrate": "满足集成前置证据",
    "integrated_awaiting_follow_up": "已集成，待原会话追问",
    "complete": "已集成，原会话追问已确认",
}
PHASE_BLOCKERS = {
    "PROJECT_IDENTITY_UNVERIFIED": "项目身份未确认",
    "SESSION_SCOPE_UNVERIFIED": "父子会话归属未确认",
    "OUTBOUND_UNSETTLED": "出站请求未结",
    "TOOLS_UNSETTLED": "工具回执未结",
    "PARENT_TERMINAL_UNVERIFIED": "父代理终态未确认",
    "BASELINE_RECEIPT_UNVERIFIED": "基线回执未确认",
    "ROLE_TERMINALS_UNVERIFIED": "子代理终态未确认",
    "ROLE_RECEIPTS_UNVERIFIED": "角色签名回执不齐",
    "ROLE_ARTIFACTS_UNVERIFIED": "工件未齐或摘要未通过",
    "TEST_CHECK_UNVERIFIED": "测试验收未确认",
    "REPEATED_REGISTRATION": "重复注册",
    "UNAUTHORIZED_REGISTRATION": "不允许的注册",
    "REPEATED_ATTEMPT": "重复出站或工具尝试",
    "REPEATED_PROJECT_STEP": "重复项目步骤",
    "UNRECOGNIZED_PROJECT_STEP": "未识别的项目步骤",
    "INTEGRATION_UNVERIFIED": "集成回执未确认",
    "FOLLOW_UP_UNVERIFIED": "原会话追问未确认",
}
CONTINUOUS_REVIEW_LABELS = {
    "no_overlap": "三方连续执行区间没有共同交集",
    "unverified": "三方连续执行证据待核验",
    "overlap_observed": "已观测到三方连续执行重叠",
}


def archived_continuous_review(report):
    if "continuous_review" not in report:
        return None
    review = report["continuous_review"]
    assessment = review.get("assessment") if isinstance(review, dict) else None
    if isinstance(assessment, dict) and assessment.get("version") == "linux-thread-continuity-v1":
        state = assessment.get("status")
        if isinstance(state, str) and state in CONTINUOUS_REVIEW_LABELS:
            return state
    return "unverified"


def project_status_source(name="project_task_status"):
    """Find the canonical reader in the repo checkout or enclosing platform workspace."""
    here = Path(__file__).resolve()
    for depth in (3, 5):
        if len(here.parents) > depth:
            path = here.parents[depth] / "skills/aurelis-relay-optimize/scripts" / f"{name}.py"
            if path.is_file():
                return path
    return None


@cache
def status_reader():
    return _status_module("project_task_status")


@cache
def phase_reader():
    return _status_module("project_task_phase")


def _status_module(name):
    # Installed assistants load the reader bundled in the application archive.
    try:
        if isinstance(__loader__, zipimporter):
            spec = __loader__.find_spec(name)
        elif (source := project_status_source(name)) is not None:
            spec = importlib.util.spec_from_file_location(name, source)
        else:
            spec = None
        if spec is None or spec.loader is None:
            raise ImportError("project status reader is missing")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except (ImportError, OSError, SyntaxError) as error:
        raise ValueError("无法读取所选项目报告。此安装的项目状态读取器不可用。") from error
    return module


def read_project_report(path):
    """Read a selected redacted runner report and its same-run artifacts."""
    path = Path(path).absolute()
    if path.suffix.lower() != ".json":
        raise ValueError("无法读取所选项目报告。请选择脱敏的 JSON 项目报告。")
    reader = status_reader()
    phases = phase_reader()
    try:
        report = json.loads(reader.bounded_file(path, reader.MAX_REPORT))
        if not isinstance(report, dict) or report.get("evidence") not in ("mock", "production"):
            raise ValueError("unexpected report type")
        artifacts = path.with_name(path.stem + "-artifacts")
        status, phase = phases.inspect_project(report, artifacts, reader=reader)
        status["phase"] = phase
        status["evidence"] = report["evidence"]
        status["continuous_review"] = archived_continuous_review(report)
        return status
    except (OSError, AttributeError, KeyError, TypeError, ValueError, RecursionError) as error:
        raise ValueError("无法读取所选项目报告。请选择未损坏的本机脱敏项目报告。") from error


def open_project_report(parent):
    """Open a local report viewer. Opening the window alone reads no report."""
    import tkinter as tk
    from tkinter import filedialog, ttk
    import ui_theme

    window = tk.Toplevel(parent)
    ui_theme.apply_window_chrome(window)
    window.title("本地项目状态")
    window.transient(parent)

    header, _ = ui_theme.build_header(
        window,
        product="本地项目状态",
        badge="只读视图",
        badge_tone="neutral",
    )
    header.pack(fill="x")

    content = ttk.Frame(window, style="Aurelis.Table.TFrame", padding=(18, 14))
    content.pack(fill="both", expand=True, padx=14, pady=12)
    selected = None
    paths = {}

    def label(text="", *, style="Aurelis.Card.TLabel"):
        item = ttk.Label(content, text=text, wraplength=570, justify="left", style=style)
        item.pack(fill="x", pady=3)
        return item

    def table(columns, height):
        grid = ttk.Treeview(
            content, columns=list(columns), show="headings", height=height, style="Aurelis.Treeview"
        )
        for key, (heading, width) in columns.items():
            grid.heading(key, text=heading)
            grid.column(key, width=width, minwidth=80, anchor="w")
        grid.pack(fill="x", pady=(3, 10))
        return grid

    def load(path):
        nonlocal selected
        selected = path
        report_name.configure(text="")
        refresh.state(["!disabled"])
        for grid in (roles, files):
            rows = grid.get_children()
            if rows:
                grid.delete(*rows)
        paths.clear()
        artifact_path.set("")
        for field in (headline, parent_state, stage, reason, usage, continuation):
            field.configure(text="")
        try:
            status = read_project_report(path)
        except ValueError as error:
            headline.configure(text=str(error))
            return

        evidence = "本地模拟" if status["evidence"] == "mock" else "实测脱敏归档"
        report_name.configure(text=f"{Path(path).name} · 报告标记为{evidence}")
        state = status_reader().STATE_LABELS
        headline.configure(text=f"{CLIENT_LABELS[status['client']]} · {state[status['state']]}"
                                f" · 已注册 {status['registered_roles']}/3")
        for role, row in status["roles"].items():
            role_state = state[row["state"]]
            if row["state"] == "result_unconfirmed" and row["native_final_verified"]:
                role_state = "末答已确认，步骤待核验"
            receipts = ", ".join(row["signed_steps"]) or "无"
            if row["signed_failures"]:
                receipts += " · 失败 " + ", ".join(row["signed_failures"])
            roles.insert("", "end", values=(ROLE_LABELS[role], role_state, receipts))
        confirmed = "已确认" if status["parent"]["native_final_verified"] else "未确认"
        parent_state.configure(text=f"父代理末答 · {confirmed}")

        phase = status["phase"]
        review = status["continuous_review"]
        phase_label = PHASE_LABELS[phase["state"]]
        gate_blocked = phase["state"] == "ready_to_integrate" and review in {"no_overlap", "unverified"}
        if gate_blocked:
            phase_label = "集成未启动"
        elif phase["state"] == "ready_to_integrate" and review == "overlap_observed":
            phase_label = "原会话集成尚未确认"
        stage_lines = ["项目阶段 · " + phase_label]
        if review is not None:
            stage_lines.append("连续审查 · 归档记录显示" + CONTINUOUS_REVIEW_LABELS[review])
            stage_lines.append("可用操作 · 查看与重新读取归档")
        if phase["registration_closed"] and (phase["state"] in {"pending", "waiting", "failed"} or gate_blocked):
            stage_lines.append("角色派发已关闭。请查看现有任务。")
        blocked = [PHASE_BLOCKERS[code] for code in phase["blockers"] if code in PHASE_BLOCKERS]
        if blocked:
            stage_lines.append("待核验 · " + "、".join(blocked))
        if phase["next_action"] and review is None:
            stage_lines.append("这里只显示阶段证据，触发操作需要原运行环境。")
        stage.configure(text="\n".join(stage_lines))

        diagnostics = []
        if status["stop_code"]:
            diagnostics.append("停止原因 · " + status["stop_code"])
        for row in status["attempt_diagnostics"][:8]:
            diagnostics.append(f"第 {row['attempt']} 笔 · {ROLE_LABELS[row['role']]} · {row['code']}")
        omitted = len(status["attempt_diagnostics"]) - 8
        if omitted > 0:
            diagnostics.append(f"另有 {omitted} 条请求诊断")
        if status["pending_tool_attempts"]:
            diagnostics.append(f"工具回执未确认 · {len(status['pending_tool_attempts'])} 笔")
        reason.configure(text="\n".join(diagnostics))

        for item in status["artifacts"]:
            key = files.insert("", "end", values=(
                item["name"], ROLE_LABELS[item["role"]], ARTIFACT_LABELS[item["status"]],
            ))
            if item["path"]:
                paths[key] = item["path"]

        counts = status["usage"]
        rows = []
        if counts["attempts_with_usage"]:
            rows.append(f"已观测 {counts['attempts_with_usage']} 笔 · 输入 {counts['observed_input_tokens']}"
                        f" · 输出 {counts['observed_output_tokens']} tokens")
        if counts["usage_unknown_attempts"]:
            rows.append(f"用量未决 · {len(counts['usage_unknown_attempts'])} 笔")
        rows.append("用量来源 · 合成" if counts["accounting"] == "synthetic" else "账务 · 本视图未核对")
        usage.configure(text="\n".join(rows))
        message = "无法在原会话继续 · 本视图没有经核验的持久原生会话。"
        if status["state"] == "stopped" and paths:
            message += "\n可选择已校验的工件查看其留存路径。"
        continuation.configure(text=message)

    def choose():
        path = filedialog.askopenfilename(parent=window, title="选择脱敏项目报告",
                                          filetypes=(("JSON 项目报告", "*.json"),))
        if path:
            load(path)

    toolbar = ttk.Frame(content, style="Aurelis.Card.TFrame")
    toolbar.pack(fill="x", pady=(0, 8))
    ui_theme.make_ttk_button(toolbar, "选择脱敏项目报告", choose, variant="primary").pack(side="left")
    refresh = ui_theme.make_ttk_button(toolbar, "重新读取报告", lambda: load(selected), variant="secondary")
    refresh.state(["disabled"])
    refresh.pack(side="left", padx=8)
    report_name = label("请选择已保存的脱敏项目报告。", style="Aurelis.Sub.TLabel")
    headline = label()
    roles = table({"role": ("角色", 80), "state": ("状态", 158), "receipts": ("已验证步骤与失败", 340)}, 3)
    parent_state = label()
    stage = label()
    reason = label()
    label("留存工件", style="Aurelis.Field.TLabel")
    files = table({"name": ("文件", 285), "role": ("角色", 80), "status": ("留存状态", 213)}, 3)
    artifact_path = tk.StringVar(master=window)
    ttk.Entry(content, textvariable=artifact_path, state="readonly", style="Aurelis.TEntry").pack(fill="x", pady=(0, 6))
    def select_artifact(_event):
        selection = files.selection()
        artifact_path.set(paths.get(selection[0], "") if selection else "")

    files.bind("<<TreeviewSelect>>", select_artifact)
    usage = label(style="Aurelis.Sub.TLabel")
    continuation = label(style="Aurelis.Sub.TLabel")
    ui_theme.center_window(window, parent)
    return window
