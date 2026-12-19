"""Project phase and action eligibility from bounded, session-bound evidence."""

from collections import Counter
from dataclasses import dataclass


@dataclass(frozen=True)
class ProjectRunIdentity:
    """Identity pinned by a trusted caller before evaluating an in-memory run."""

    project: str
    fixture_sha256: str
    native_root: str


def is_generation(row):
    return not row.get("path", "").endswith("/count_tokens")


def provider_settled(row, client):
    return (
        row.get("status") == 200
        and row.get("provider_complete") is True
        and row.get("provider_tail") == "clean_eof"
        and row.get("provider_terminal") == (
            "response.completed" if client == "codex" else "message_stop"
        )
        and not any(row.get(key) for key in ("max_tokens_reached", "error_event", "unknown"))
        and not (row.get("native_wire") or {}).get("rejection")
    )


def successful_terminal(row, client):
    return provider_settled(row, client) and not row.get("tool_calls")


def registration_counts(reader, report, requests, root):
    """Count observed registrations and spawn intents, including inconclusive ones."""
    tool = "spawn_agent" if report["client"] == "codex" else "Agent"
    announced = sum(
        call.get("name") == tool
        for row in requests.values() if row["scope"] == "parent"
        for call in row.get("tool_calls") or []
    )
    if not root:
        return {}, announced, False
    if report["client"] == "codex":
        jobs = reader.codex_jobs(report, root)
        dispatches = [
            row for row in report.get("native_collaboration", [])
            if row.get("sender") == root and row.get("tool") == tool
        ]
        repeated_role = any(count > 1 for count in Counter(
            row["assigned_role"] for row in dispatches if row.get("assigned_role") in reader.ROLES
        ).values())
        return jobs, max(announced, len(dispatches)), repeated_role
    jobs, registered = reader.claude_jobs(report, root, requests)
    calls = [
        row for row in report.get("native_tool_events", [])
        if row.get("session") == root and row.get("parent") is None
        and row.get("kind") == "call" and row.get("tool") == tool
    ]
    starts = [
        row for row in report.get("native_job_events", [])
        if row.get("session") == root and row.get("kind") == "task_started"
    ]
    repeated = any(
        count > 1 for key in ("call", "task")
        for count in Counter(row.get(key) for row in starts if row.get(key)).values()
    )
    return jobs, max(announced, len(calls), len(starts), registered), repeated



def claude_message_witness(reader, report, row, root, parent):
    response = reader.fingerprint(row.get("response_id"))
    mark = (row.get("native_wire") or {}).get("text_mark")
    return bool(response and mark) and {
        (event.get("session"), event.get("parent"), event.get("text_mark"))
        for event in report.get("native_messages", []) if event.get("response") == response
    } == {(root, parent, mark)}


def child_terminal_witness(reader, report, row, root, role, job):
    kind = (row.get("native_ack") or {}).get("kind")
    binding = job["binding"]
    if report["client"] == "codex":
        return kind == "native_codex_wait" and reader.wire_scope(row) == binding
    proof = (report.get("native_job_proof") or {}).get(role, {})
    mark = (row.get("native_wire") or {}).get("text_mark")
    delivered, finished = row.get("terminal_write_started_ms"), proof.get("completion_ms")
    if not (
        reader.wire_scope(row) == root and mark and proof.get("verified") is True
        and type(delivered) in (int, float) and type(finished) in (int, float)
        and delivered <= finished
    ):
        return False
    if kind == "native_claude_child":
        return claude_message_witness(reader, report, row, root, binding)
    if kind == "native_claude_child_text_and_job":
        return any(
            event.get("session") == root and event.get("parent_tool") == binding
            and event.get("kind") == "assistant" and event.get("text_mark") == mark
            for event in report.get("native_child_events", [])
        )
    return kind == "native_claude_foreground_result_and_job" and proof.get("background") is False and sum(
        event.get("session") == root and event.get("call") == binding
        and event.get("position") == proof.get("registration_result_position")
        and mark in event.get("terminal_text_marks", []) + event.get("terminal_line_marks", [])
        for event in report.get("native_agent_results", [])
    ) == 1


def follow_up_observed(reader, report, parent, parent_requests, root):
    """Return attempted and confirmed, without inspecting an answer's wording."""
    record = report.get("native_final_ack_follow_up") or {}
    result = report.get("follow_up") or {}
    latest = parent_requests[-1] if parent_requests else {}
    ack = latest.get("native_ack") or {}
    attempted = bool(record or result or ack.get("phase") == "follow_up" or (
        parent and latest["attempt"] > parent["attempt"]
    ))
    saved = record.get("parent") or {}
    confirmed = bool(
        parent and latest and parent["attempt"] < latest["attempt"]
        and saved.get("verified") is True and saved.get("attempt") == latest["attempt"]
        and saved.get("kind") == ack.get("kind") == "native_root_final"
        and ack.get("phase") == "follow_up" and ack.get("scope") == "parent"
        and root and ack.get("session") == reader.wire_scope(latest) == root
        and successful_terminal(latest, report["client"])
        and result.get("same_session") is True and result.get("completed") is True
    )
    return attempted, confirmed


def inspect_project(raw_report, artifact_dir, *, runtime_identity=None, reader=None):
    """Return (local status, phase) without dispatching work or granting authority.

    A filesystem/report consumer must omit runtime_identity. Only a trusted
    orchestrator may supply its pinned in-memory identity and use allowed_actions
    under its run lock after rechecking its dispatch and accounting state.
    """
    if reader is None:
        import project_task_status as reader

    report = raw_report
    digest = report.get("fixture_sha256")
    valid_digest = isinstance(digest, str) and bool(reader.HEX64.fullmatch(digest))
    project = report.get("project")
    if not project and valid_digest and "native_final_ack_initial" in report and "signed_role_proofs" in report:
        # Early V7 reports wrote a fixture digest before adding the named-project field.
        project = "fixture:" + digest
        report = {**report, "project": project}
    status = reader.summarize(report, artifact_dir)
    requests = reader.request_index(report)
    root = reader.native_scope(requests)
    jobs, dispatches, repeated_registration = registration_counts(reader, report, requests, root)

    failures = []
    pending = []
    missing_roles = [role for role in reader.ROLES if role not in jobs]
    unconfirmed_roles = [
        role for role in reader.ROLES if role in jobs and status["roles"][role]["state"] != "completed"
    ]
    registration_closed = dispatches >= len(reader.ROLES) or len(jobs) == len(reader.ROLES)
    if dispatches > len(reader.ROLES) or repeated_registration:
        failures.append("REPEATED_REGISTRATION")
    if any(
        call.get("name") in {"Agent", "spawn_agent"}
        for row in requests.values() if row["scope"] != "parent"
        for call in row.get("tool_calls") or []
    ):
        failures.append("UNAUTHORIZED_REGISTRATION")

    generation = [row for row in requests.values() if is_generation(row)]
    identifiers = Counter(row["response_id"] for row in generation if row.get("response_id"))
    tool_ids = Counter(
        tool["id"] for row in generation for tool in row.get("tool_calls") or [] if tool.get("id")
    )
    if max(identifiers.values(), default=0) > 1 or max(tool_ids.values(), default=0) > 1:
        failures.append("REPEATED_ATTEMPT")
    actions = Counter((row["role"], row["step"]) for row in report.get("actions", []))
    if max(actions.values(), default=0) > 1:
        failures.append("REPEATED_PROJECT_STEP")
    if any(step not in reader.STEPS.get(role, ()) for role, step in actions):
        failures.append("UNRECOGNIZED_PROJECT_STEP")
    if status["stop_code"]:
        failures.append(status["stop_code"])
    for role in (*reader.ROLES, "parent"):
        observed = status["parent"] if role == "parent" else status["roles"][role]
        failures.extend(observed["signed_failures"])
        if observed.get("state") == "failed" and not observed["signed_failures"]:
            failures.append("NATIVE_ROLE_FAILED")

    if not isinstance(project, str) or not project or not valid_digest:
        pending.append("PROJECT_IDENTITY_UNVERIFIED")
    if not root or any(
        reader.wire_scope(row) != (
            jobs.get(row["scope"], {}).get("binding")
            if report["client"] == "codex" and row["scope"] != "parent"
            else root
        )
        or not reader.wire_scope(row)
        for row in generation
    ):
        pending.append("SESSION_SCOPE_UNVERIFIED")
    if status["usage"]["usage_unknown_attempts"] or any(
        not row.get("response_id") or not provider_settled(row, report["client"])
        for row in generation
    ) or any(
        row.get("status") != 200 or row.get("unknown")
        for row in requests.values() if not is_generation(row)
    ):
        pending.append("OUTBOUND_UNSETTLED")
    if status["pending_tool_attempts"]:
        pending.append("TOOLS_UNSETTLED")

    parent = reader.final_receipt(report, requests, root, "parent")
    parent_rows = sorted((row for row in generation if row["scope"] == "parent"), key=lambda r: r["attempt"])
    followed, follow_verified = follow_up_observed(reader, report, parent, parent_rows, root)
    parent_valid = (
        parent and parent_rows and successful_terminal(parent, report["client"])
        and (parent.get("native_ack") or {}).get("kind") == "native_root_final"
        and report.get("native_cli_terminal") is True
        and (report["client"] != "claude" or claude_message_witness(reader, report, parent, root, None))
        and (followed or parent is parent_rows[-1])
    )
    if not parent_valid:
        pending.append("PARENT_TERMINAL_UNVERIFIED")
    if "baseline" not in status["parent"]["signed_steps"]:
        pending.append("BASELINE_RECEIPT_UNVERIFIED")

    role_terminals = {}
    for role in reader.ROLES:
        row = reader.final_receipt(report, requests, root, role)
        scopes = [request["attempt"] for request in generation if request["scope"] == role]
        if (
            row and scopes and row["attempt"] == max(scopes)
            and role in jobs and jobs[role]["scheduler"] == "completed"
            and successful_terminal(row, report["client"])
            and (report.get("native_role_proofs") or {}).get(role, {}).get("verified") is True
            and child_terminal_witness(reader, report, row, root, role, jobs[role])
        ):
            role_terminals[role] = row["attempt"]
    if len(role_terminals) != len(reader.ROLES):
        pending.append("ROLE_TERMINALS_UNVERIFIED")
    if not any(
        row.get("role") == "test" and row.get("step") == "check"
        and row.get("error") is False and row.get("pass") is True
        for row in report.get("actions", [])
    ):
        pending.append("TEST_CHECK_UNVERIFIED")
    if any(
        set(status["roles"][role]["signed_steps"]) != set(reader.STEPS[role])
        or (report.get("signed_role_proofs") or {}).get(role, {}).get("verified") is not True
        for role in reader.ROLES
    ):
        pending.append("ROLE_RECEIPTS_UNVERIFIED")

    artifacts = status["artifacts"]
    for name in ("candidate_measure.py", "test_percentile_regression.py"):
        if [item["status"] for item in artifacts if item["name"] == name] != ["retained"]:
            pending.append("ROLE_ARTIFACTS_UNVERIFIED")
            break

    integration_rows = [
        row for row in parent_rows
        if any(call.get("step") == "integrate" for call in row.get("exact_project_schema") or [])
    ]
    integration_artifacts = [item["status"] for item in artifacts if item["name"] == "integration.json"]
    started_integration = bool(integration_rows or integration_artifacts or followed or
                               actions[("parent", "integrate")] or report.get("independent_integration_passed"))
    integrated = bool(
        status["state"] == "integrated" and integration_artifacts == ["retained"]
        and len(integration_rows) == 1 and parent_valid
        and len(role_terminals) == len(reader.ROLES)
        and max(role_terminals.values()) < integration_rows[0]["attempt"] < parent["attempt"]
    )
    if started_integration and not integrated:
        pending.append("INTEGRATION_UNVERIFIED")
    if followed and not follow_verified:
        pending.append("FOLLOW_UP_UNVERIFIED")

    next_action = None
    if failures:
        state = "failed"
    elif pending:
        if followed and report.get("ended"):
            state = "failed"
        elif not report.get("ended") and jobs and len(role_terminals) != len(reader.ROLES):
            state = "waiting"
        else:
            state = "pending"
    elif integrated:
        state = "complete" if follow_verified else "integrated_awaiting_follow_up"
        if not follow_verified:
            next_action = "follow_up"
    else:
        state, next_action = "ready_to_integrate", "integrate"
    runtime_matches = (
        isinstance(runtime_identity, ProjectRunIdentity)
        and runtime_identity == ProjectRunIdentity(project, digest, root)
        and not report.get("ended")
        and bool(root) and valid_digest and isinstance(project, str) and not project.startswith("fixture:")
    )
    return status, {
        "state": state,
        "blockers": list(dict.fromkeys((*failures, *pending))),
        "missing_roles": missing_roles,
        "unconfirmed_roles": unconfirmed_roles,
        "registration_closed": registration_closed,
        "next_action": next_action,
        "allowed_actions": [next_action] if next_action and runtime_matches else [],
    }
