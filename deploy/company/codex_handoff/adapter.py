"""Local Codex stdio adapter. Never retries a turn or modifies the source rollout."""

import base64
import copy
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading

# Windows embedded Python uses an isolated search path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from history_view import History, HistoryError

PREFIX = "aurelis/"
GATEWAY = "aurelis"
# Only enable attachments on a model with a verified Responses vision path.
VISION = frozenset({"gpt-6.3-astra"})
THREAD_ACTIONS = frozenset({"thread/compact/start", "review/start", "turn/steer"})


def attachment(item):
    # Use Codex's own attachment reader. Do not fetch external URLs or read files here.
    if item.get("type") == "localImage":
        name = item.get("path")
        if not isinstance(name, str) or not name or "\x00" in name:
            return False
        path = Path(name)
        # Avoid network paths, alternate data streams and filesystem redirects.
        if (not path.is_absolute() or ".." in path.parts or name.startswith(("//", "\\\\"))
                or (os.name == "nt" and ":" in name[2:])):
            return False
        try:
            return (path.suffix.lower() in (".jpg", ".jpeg", ".png", ".gif", ".webp")
                    and path.resolve(strict=True) == path and path.is_file())
        except (OSError, RuntimeError, ValueError):
            return False
    if item.get("type") == "image":
        url = item.get("url")
        if not isinstance(url, str) or not url.startswith("data:image/"):
            return False
        kind, _, data = url.partition(";base64,")
        try:
            header = base64.b64decode(data[:16], validate=True)
        except ValueError:
            return False
        return (
            (kind == "data:image/png" and header.startswith(b"\x89PNG\r\n\x1a\n"))
            or (kind == "data:image/jpeg" and header.startswith(b"\xff\xd8\xff"))
            or (kind == "data:image/gif" and header.startswith((b"GIF87a", b"GIF89a")))
            or (kind == "data:image/webp" and header[:4] == b"RIFF" and header[8:] == b"WEBP")
        )
    return False


class Refused(Exception):
    pass


def output_cutoff(turn):
    """Recognize the terminal Responses error, never an arbitrary partial turn."""
    error = turn.get("error") or {}
    if (
        turn.get("status") != "failed"
        or error.get("codexErrorInfo") != "other"
        or error.get("message")
        != "Incomplete response returned, reason: max_output_tokens"
    ):
        return False
    # Preserve the complete failed turn locally. No item or tool call from it
    # goes to the other provider. Never switch past a pending tool or approval.
    items = turn.get("items") or []
    if not any(i.get("type") == "userMessage" for i in items):
        return False
    for item in items:
        if item.get("type") in ("userMessage", "agentMessage", "reasoning", "plan"):
            continue
        if item.get("type") not in (
            "commandExecution",
            "fileChange",
            "mcpToolCall",
            "dynamicToolCall",
        ):
            return False
        if item.get("status") not in ("completed", "failed", "declined"):
            return False
    return True


def boundary(thread):
    """Only carry turns through the last completed boundary."""
    if thread["status"]["type"] not in ("idle", "systemError", "notLoaded"):
        raise Refused("当前任务还在执行，请等它结束后再切换。")
    turns = thread["turns"]
    end = len(turns)
    while end and turns[end - 1]["status"] == "failed":
        last = turns[end - 1]
        quota = (
            (last.get("error") or {}).get("codexErrorInfo") == "usageLimitExceeded"
            and last.get("items")
            and all(i["type"] == "userMessage" for i in last["items"])
        )
        if not quota and not output_cutoff(last):
            raise Refused("上一轮结果不确定，已停止切换。")
        end -= 1
    if not end and turns:
        # There is no completed history to carry. Start clean on the target.
        return None
    if not end or turns[end - 1]["status"] != "completed":
        raise Refused("没有可安全接续的已完成对话。")
    return turns[end - 1]["id"]


def read_lines(stream, dest, side):
    try:
        for line in stream:
            dest.put((side, json.loads(line)))
    finally:
        dest.put((side, None))


def write(stream, obj):
    stream.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
    stream.flush()


def display_text(text):
    """Keep the local memory hook's trailing record out of the chat bubble."""
    before, sep, tail = text.rstrip().rpartition("<project-memory>")
    if not sep or not before.endswith("\n") or not tail.endswith("</project-memory>"):
        return text
    try:
        record = json.loads(tail.removesuffix("</project-memory>"))
    except (ValueError, RecursionError):
        return text
    if (
        isinstance(record, dict)
        and set(record) == {"summary", "changes"}
        and isinstance(record["summary"], str)
        and isinstance(record["changes"], list)
    ):
        return before.rstrip()
    return text


def visible_history(turns, last):
    """Build portable Responses messages from completed, user-visible text."""
    messages = []
    if last is None:
        return messages
    for turn in turns:
        if turn["status"] == "completed":
            for item in turn["items"]:
                kind = item["type"]
                if kind == "userMessage":
                    role, content_type = "user", "input_text"
                    texts = [part["text"] for part in item["content"] if part["type"] == "text"]
                elif kind == "agentMessage":
                    role, content_type = "assistant", "output_text"
                    texts = [item["text"]]
                else:
                    continue
                if any(not isinstance(text, str) for text in texts):
                    raise Refused("对话文字无法核对，未发送消息。")
                if role == "assistant":
                    texts = [display_text(texts[0])]
                content = [dict(type=content_type, text=text) for text in texts if text]
                if content:
                    messages.append(dict(type="message", role=role, content=content))
        if turn["id"] == last:
            return messages
    raise Refused("接续的历史边界未通过核对，未发送消息。")


def format_agent_item(item):
    if (
        isinstance(item, dict)
        and item.get("type") == "agentMessage"
        and isinstance(item.get("text"), str)
    ):
        item["text"] = display_text(item["text"])


class Adapter:
    def __init__(self, proc, models, source):
        self.proc = proc
        self.models = models
        self.source = source
        self.switches = {}
        self.active = set()
        self.starting = {}
        self.reads = {}
        self.switch_restore = {}
        self.picks = {}
        self.waiting_pick = {}
        # Provider identity is scoped to the open backend thread, never the
        # displayed model name (both providers can offer the same model).
        self.providers = {}
        self.opening = set()
        self.events = queue.Queue()
        self.pending = {}
        self.branch = {}
        self.owner = {}
        # Injected items are model-visible but are absent from thread/read turns.
        # Keep the text prefix while the UI owns the branch for later switches.
        self.inherited = {}
        self.history = None
        if (os.getenv("HANDOFF_MANAGED") == "1" or
                (os.getenv("HANDOFF_FIXTURE") == "1" and os.getenv("HANDOFF_HISTORY_TEST") == "1")):
            self.history = History(self, visible_history)
        self.serial = 0
        self.delta_tails = {}
        self.memory_ui = (
            os.environ.get("HANDOFF_MEMORY_UI") == "1"
            or os.environ.get("HANDOFF_FIXTURE") == "1"
        )
        self.trace = (
            os.getenv("HANDOFF_TRACE") if os.getenv("HANDOFF_FIXTURE") == "1" else None
        )

    def history_reply(self, key, result):
        msg = dict(id=key, result=result)
        self.desktop_labels(msg)
        if self.memory_ui:
            self.format_bubble(msg)
        write(sys.stdout.buffer, msg)

    def configure_thread(self, params):
        if params.get("modelProvider") != GATEWAY or os.getenv("HANDOFF_MANAGED") != "1":
            return
        # The fixed tool prefix alone can exceed Codex's soft limit. Summarizing
        # history cannot shrink it. Keep the native full-context guard and any
        # explicit threshold/scope supplied with the RPC.
        config = dict(params.get("config") or {})
        if "model_auto_compact_token_limit" not in config:
            config.setdefault("model_auto_compact_token_limit_scope", "body_after_prefix")
            params["config"] = config
        self.image_tool(params)

    def image_tool(self, params):
        # A process-wide -c override would also expose the paid tool to official threads.
        # Only a verified AURELIS thread gets the per-thread override.
        if (params.get("modelProvider") != GATEWAY or os.getenv("HANDOFF_MANAGED") != "1"
                or not os.getenv("HANDOFF_IMAGE_MCP")):
            return
        config = dict(params.get("config") or {})
        if "mcp_servers.aurelis_image" in config or "aurelis_image" in (config.get("mcp_servers") or {}):
            raise Refused("图片工具与当前配置冲突，未发送消息。")
        config["mcp_servers.aurelis_image"] = json.loads(os.environ["HANDOFF_IMAGE_MCP"])
        params["config"] = config
        guide = os.getenv("HANDOFF_IMAGE_GUIDE")
        existing = params.get("developerInstructions") or config.get("developer_instructions") or ""
        if guide and isinstance(existing, str) and guide not in existing:
            params["developerInstructions"] = existing + "\n\n" + guide if existing else guide

    def log(self, line):
        if self.trace:
            with open(self.trace, "a", encoding="utf-8") as out:
                print(line, file=out)

    def call(self, method, params, callback, client_id):
        self.serial += 1
        key = f"handoff-{self.serial}"
        self.pending[key] = (callback, client_id)
        write(self.proc.stdin, dict(id=key, method=method, params=params))

    def menu(self, result):
        if not result["data"]:
            return
        rows = result["data"]
        managed = []
        for model in self.models:
            origin = next((r for r in rows if r["model"] == model), None)
            item = (
                copy.deepcopy(origin)
                if origin
                else dict(
                    supportedReasoningEfforts=[],
                    defaultReasoningEffort="medium",
                    inputModalities=["text"],
                    supportsPersonality=False,
                )
            )
            modalities = item.get("inputModalities") or []
            item["inputModalities"] = ["text"]
            if model in VISION and (not origin or "image" in modalities):
                item["inputModalities"].append("image")
            item.update(
                id=PREFIX + model,
                model=PREFIX + model,
                hidden=False,
                isDefault=False,
                displayName="AURELIS · " + model,
                upgrade=None,
                upgradeInfo=None,
                description="发送时将已完成对话中的文字交给 AURELIS，使用 AURELIS 额度。",
            )
            # Only the unified gateway has a verified non-streaming-only MT route.
            # Keep its authorized ID visible. Retire this hint when the directory
            # advertises streaming qualification alongside the endpoint types.
            if (model == "tencent/Hunyuan-MT-7B"
                    and os.getenv("HANDOFF_MANAGED") == "1"
                    and os.getenv("HANDOFF_BASE") == "https://aurelisapi.com/v1"):
                item["displayName"] += "（仅非流式翻译）"
                item["description"] = (
                    "此模型仅支持纯文本翻译，无法在 Codex 中流式对话。"
                    "请在支持 Chat Completions 的客户端关闭流式输出和工具。"
                )
            managed.append(item)
        # Show the two funding sources together without changing the default.
        if managed:
            first = next((i for i, row in enumerate(rows) if not row.get("hidden")), 0)
            rows[first + 1 : first + 1] = managed[:3]
            rows.extend(managed[3:])

    def expire_pick(self, msg):
        view = msg["params"]["threadId"]
        waiting = self.waiting_pick.get(view)
        if waiting and waiting[0] is msg:
            self.cancel_switch(view, "请在模型菜单中选择目标渠道，再发送消息。")

    def start(self, msg, *, wait_for_pick=False):
        params = msg["params"]
        view = params["threadId"]
        if self.history:
            self.history.guard(view)
        if params.get("turnTrigger") == "thread_title":
            # The native title helper otherwise forwards the first message to a
            # separate subscription model, even when the user picked AURELIS.
            raise Refused("此窗口使用本地对话标题。")
        current = self.branch.get(view, view)
        if (
            view in self.waiting_pick
            or view in self.switches.values()
            or current in self.active
        ):
            raise Refused("正在处理上一条消息，未重复发送。")
        settings = (params.get("collaborationMode") or {}).get("settings") or {}
        selected = settings.get("model") or params.get("model")
        if self.trace:
            self.log(
                "turn model="
                + str(params.get("model"))
                + " mode="
                + str(settings.get("model"))
            )
        if (
            params.get("model")
            and settings.get("model")
            and params["model"] != settings["model"]
        ):
            raise Refused("模型选择冲突，未发送消息。")
        known = self.providers.get(current)
        if not selected:
            if view in self.picks or view in self.branch or known != self.source:
                raise Refused("请重新选择模型，未发送消息。")
            return self.forward(msg)
        gateway = selected.startswith(PREFIX)
        model = selected.removeprefix(PREFIX)
        if gateway and model not in self.models:
            raise Refused("此模型不在 AURELIS 目录中。")
        target = GATEWAY if gateway else self.source
        if (target != known or view in self.picks) and self.picks.get(view) != selected:
            # Windows can deliver Enter before the matching settings RPC.
            # Wait only for a known provider with a missing or stale pick. Never
            # infer a choice from the requested model or retry a rejected RPC.
            if wait_for_pick and known in (GATEWAY, self.source):
                self.waiting_pick[view] = (msg, selected)
                alarm = threading.Timer(
                    1.5, self.events.put, args=(("expire_pick", msg),)
                )
                alarm.daemon = True
                alarm.start()
                return
            raise Refused("请在模型菜单中选择目标渠道，再发送消息。")
        if not gateway and view not in self.branch and known == self.source:
            return self.forward(msg)
        if known != target:
            if not params.get("input") or any(
                not isinstance(i, dict) or (i.get("type") != "text"
                    and not (model in VISION and attachment(i)))
                for i in params["input"]
            ):
                raise Refused("当前模型无法在切换时接收此附件，未发送消息。")
            if (
                params.get("toolOutput")
                or params.get("parentTurnId")
                or params.get("rootTurnId")
            ):
                raise Refused("工具或子任务尚未结束。")
        self.log("selected " + target)

        self.switches[msg["id"]] = view

        def send(thread_id):
            self.active.add(thread_id)
            self.starting[msg["id"]] = thread_id
            self.switches.pop(msg["id"], None)
            params.update(threadId=thread_id, model=model)
            if settings:
                settings["model"] = model
            write(self.proc.stdin, msg)

        if known == target:
            self.log("same provider, no history read")
            return send(current)

        def checked(result):
            if msg["id"] not in self.switches:
                return
            thread = result["thread"]
            if thread["id"] != current or thread["modelProvider"] not in (
                self.source,
                GATEWAY,
            ):
                raise Refused("当前对话来源不匹配。")
            if thread["status"]["type"] not in ("idle", "systemError", "notLoaded"):
                raise Refused("当前任务还在执行，请等它结束后再切换。")
            if known is not None and thread["modelProvider"] != known:
                self.providers.pop(current, None)
                raise Refused("渠道状态已变化，请重新打开对话。")
            if thread["modelProvider"] == target:
                self.providers[current] = target
                return send(current)
            empty = thread.get("turns") == [] and thread["status"]["type"] == "idle"
            last = None if empty else boundary(thread)
            history = self.inherited.get(view, []) + visible_history(thread["turns"], last)
            options = dict(
                modelProvider=target, model=model, cwd=thread["cwd"],
                allowProviderModelFallback=False,
            )
            self.configure_thread(options)

            def created(result):
                if msg["id"] not in self.switches:
                    return
                branch = result["thread"]
                thread_id = branch["id"]
                if (
                    result["modelProvider"] != target
                    or branch["modelProvider"] != target
                    or result["model"] != model
                    or branch["cwd"] != thread["cwd"]
                    or branch["turns"] != []
                    or branch["status"]["type"] != "idle"
                    or branch.get("forkedFromId") is not None
                    or not isinstance(thread_id, str)
                    or not thread_id
                    or thread_id in (current, view)
                    or thread_id in self.providers
                    or thread_id in self.owner
                ):
                    raise Refused("服务商或新对话核验失败，未发送消息。")

                def ready(result):
                    if msg["id"] not in self.switches:
                        return
                    if result != {} or thread_id in self.active:
                        raise Refused("对话历史接续未确认，未发送消息。")
                    if self.history:
                        self.history.stage(msg["id"], view, thread, branch)
                        self.switch_restore[msg["id"]] = (
                            view, current, thread["modelProvider"], self.inherited.get(view, []))
                    self.providers[thread_id] = target
                    self.providers.pop(current, None)
                    self.owner.pop(current, None)
                    self.branch[view] = thread_id
                    self.owner[thread_id] = view
                    self.inherited[view] = history
                    send(thread_id)

                if history:
                    # A provider change starts a new funding session. Raw forks
                    # carry provider-owned reasoning and tool state into it.
                    self.call("thread/inject_items", dict(threadId=thread_id, items=history),
                              ready, msg["id"])
                else:
                    ready({})

            self.call("thread/start", options, created, msg["id"])

        self.log("checking history before switch")
        self.call(
            "thread/read", dict(threadId=current, includeTurns=True), checked, msg["id"]
        )

    def cancel_switch(self, view, reason):
        waiting = self.waiting_pick.pop(view, None)
        if waiting:
            self.reject(waiting[0]["id"], Refused(reason))
        for client_id, pending_view in list(self.switches.items()):
            if pending_view == view:
                # A late history operation must not send if a client reuses the ID.
                for key, (_, waiting) in list(self.pending.items()):
                    if waiting == client_id:
                        self.pending[key] = (None, None)
                self.reject(client_id, Refused(reason))

    def forward(self, msg):
        method = msg.get("method")
        params = msg.get("params") or {}
        view = params.get("threadId")
        if self.history and view and method in (
                "thread/resume", "thread/read", "thread/turns/list",
                "thread/images/read", "thread/items/read", "thread/items/list"):
            if self.history.handle(msg):
                return
        if method == "thread/settings/update":
            mode = (params.get("collaborationMode") or {}).get("settings") or {}
            pick = mode.get("model") or params.get("model")
            waiting = self.waiting_pick.get(view)
            matching = waiting and pick == waiting[1]
            if pick and not matching and (waiting or self.picks.get(view) != pick):
                self.cancel_switch(view, "已更换模型，取消上一条发送。")
            if pick and (
                view in self.branch
                or view in self.picks
                or self.providers.get(view) != self.source
                or pick.startswith(PREFIX)
            ):
                if (
                    pick.startswith(PREFIX)
                    and pick.removeprefix(PREFIX) not in self.models
                ):
                    raise Refused("模型不在 AURELIS 目录中。")
                # A picker change is local until the user actually sends a message.
                self.picks[view] = pick
                self.log("picker " + pick)
                write(sys.stdout.buffer, dict(id=msg["id"], result={}))
                if matching:
                    queued, _ = self.waiting_pick.pop(view)
                    try:
                        self.start(queued)
                    except HistoryError:
                        self.reject(queued["id"], Refused("历史关联已变化，请重新打开原对话。"))
                    except Refused as err:
                        self.reject(queued["id"], err)
                return
        if method == "thread/unsubscribe":
            if self.history:
                self.history.close(view)
            self.picks.pop(view, None)
            self.inherited.pop(view, None)
            self.providers.pop(self.branch.get(view, view), None)
            self.providers.pop(view, None)
        if method in ("config/batchWrite", "config/value/write"):
            edits = params.get("edits", [params])
            if any(
                e.get("keyPath") == "model_provider" and e.get("value") == GATEWAY
                for e in edits
            ):
                raise Refused("不能将 AURELIS 设为全局服务商。")
            if any(
                e.get("keyPath") == "model" and str(e.get("value")).startswith(PREFIX)
                for e in edits
            ):
                if any(
                    e.get("keyPath")
                    not in ("model", "model_reasoning_effort", "service_tier")
                    for e in edits
                ):
                    raise Refused("模型切换不能同时修改其他设置。")

                def overridden(result):
                    for layer in result.get("layers") or []:
                        if layer["name"]["type"] == "user":
                            return write(
                                sys.stdout.buffer,
                                dict(
                                    id=msg["id"],
                                    result=dict(
                                        filePath=layer["name"]["file"],
                                        version=layer["version"],
                                        status="okOverridden",
                                    ),
                                ),
                            )
                    raise Refused("未找到用户配置，已保留原默认模型。")

                return self.call(
                    "config/read", dict(includeLayers=True), overridden, msg["id"]
                )
        if method in ("thread/unsubscribe", "turn/interrupt"):
            self.cancel_switch(view, "已取消切换，未发送消息。")
        if method in THREAD_ACTIONS:
            if self.history:
                self.history.guard(view)
            # These RPCs have no provider picker. Never run one on the previous
            # provider while a picker change or history transfer is still pending.
            current = self.branch.get(view, view)
            pick = self.picks.get(view)
            target = GATEWAY if pick and pick.startswith(PREFIX) else self.source
            if (view in self.waiting_pick or view in self.switches.values()
                    or (pick and self.providers.get(current) != target)
                    or (view in self.branch and (self.owner.get(current) != view
                        or self.providers.get(current) not in (self.source, GATEWAY)))):
                raise Refused("请先在所选渠道发送消息，等切换完成后再操作。")
        if view in self.branch:
            if method not in THREAD_ACTIONS and method not in (
                "thread/read",
                "thread/turns/list",
                "turn/interrupt",
                "thread/unsubscribe",
                "thread/readState/update",
                "thread/name/set",
                "thread/settings/update",
            ):
                raise Refused("切换后的分支请从历史记录打开。")
            params["threadId"] = self.branch[view]
            if method == "thread/read":
                self.reads[msg["id"]] = view
            if method == "thread/unsubscribe":
                self.owner.pop(self.branch.pop(view), None)
        if method == "model/list":

            def listed(result):
                # The Store app refreshes the visible catalog for the new
                # provider after a switch. Keep both choices on the first page.
                if self.trace:
                    self.log("catalog " + str(params.get("modelProvider")))
                if not params.get("cursor") and params.get("modelProvider") in (
                    None,
                    self.source,
                    GATEWAY,
                ):
                    self.menu(result)
                write(sys.stdout.buffer, dict(id=msg["id"], result=result))

            return self.call(method, params, listed, msg["id"])
        if method in ("thread/start", "thread/resume", "thread/fork") and str(
            params.get("model")
        ).startswith(PREFIX):
            chosen = params["model"].removeprefix(PREFIX)
            if method != "thread/start" or chosen not in self.models:
                raise Refused("请在聊天中重新选择 AURELIS 模型。")
            if params.get("modelProvider") not in (None, self.source, GATEWAY):
                raise Refused("新会话来源不匹配，未发送消息。")
            params.update(model=chosen, modelProvider=GATEWAY)
            self.configure_thread(params)

            def created(result):
                thread = result["thread"]
                if (
                    result["modelProvider"] != GATEWAY
                    or thread["modelProvider"] != GATEWAY
                    or result["model"] != chosen
                ):
                    raise Refused("新会话的服务商不匹配，未发送消息。")
                self.providers[thread["id"]] = GATEWAY
                self.picks[thread["id"]] = PREFIX + chosen
                result["model"] = PREFIX + chosen
                if thread.get("model"):
                    thread["model"] = PREFIX + chosen
                write(sys.stdout.buffer, dict(id=msg["id"], result=result))

            return self.call(method, params, created, msg["id"])
        if (method in ("thread/resume", "thread/fork") and view
                and params.get("modelProvider") is None and params.get("path") is None
                and params.get("history") is None and os.getenv("HANDOFF_MANAGED") == "1"
                and (self.models or os.getenv("HANDOFF_IMAGE_MCP"))):
            # Direct threads have no cross-provider history chain. Native metadata
            # identifies their provider before the backend constructs its tools.
            def identified(result):
                thread = result["thread"]
                if thread["id"] != view:
                    raise Refused("原对话来源核验失败，未发送消息。")
                if (thread.get("modelProvider") == GATEWAY
                        and params.get("cwd") in (None, thread.get("cwd"))
                        and not (params.get("config") or {}).get("model_provider")):
                    params["modelProvider"] = GATEWAY
                    if (method == "thread/resume" and not params.get("model")
                            and thread.get("model") in self.models):
                        params["model"] = thread["model"]
                    self.configure_thread(params)
                self.opening.add(msg["id"])
                write(self.proc.stdin, msg)

            return self.call("thread/read", dict(threadId=view, includeTurns=False),
                             identified, msg["id"])
        if method in ("thread/start", "thread/resume", "thread/fork"):
            self.configure_thread(params)
            self.opening.add(msg["id"])
        write(self.proc.stdin, msg)

    def server(self, msg):
        key = msg.get("id")
        if "method" not in msg:
            if key in self.opening:
                self.opening.discard(key)
                thread = (msg.get("result") or {}).get("thread") or {}
                if thread.get("id"):
                    self.providers.pop(thread["id"], None)
                    provider = thread.get("modelProvider")
                    if (
                        provider in (self.source, GATEWAY)
                        and (msg["result"].get("modelProvider") or provider) == provider
                    ):
                        self.providers[thread["id"]] = provider
            if key in self.starting:
                tid = self.starting.pop(key)
                if key in self.switch_restore:
                    view, previous, provider, prefix = self.switch_restore.pop(key)
                    accepted = "error" not in msg and bool((msg.get("result") or {}).get("turn"))
                    try:
                        self.history.settle(key, accepted)
                    except HistoryError:
                        # The native request may already be running. Never cause a retry.
                        self.log("history commit failed; preserve native turn")
                    if not accepted and self.branch.get(view) == tid:
                        self.branch.pop(view)
                        self.owner.pop(tid, None)
                        self.providers.pop(tid, None)
                        self.providers[previous] = provider
                        self.inherited[view] = prefix
                        if previous != view:
                            self.branch[view] = previous
                            self.owner[previous] = view
                if "error" in msg:
                    self.active.discard(tid)
            if key in self.reads:
                view = self.reads.pop(key)
                thread = (msg.get("result") or {}).get("thread")
                if thread and self.owner.get(thread["id"]) == view:
                    thread["id"] = view
        if key in self.pending and "method" not in msg:
            cb, client_id = self.pending.pop(key)
            if cb is None:
                return
            try:
                if "error" in msg:
                    raise Refused("Codex 无法完成操作，未自动重试。")
                cb(msg["result"])
            except HistoryError:
                self.reject(client_id, Refused("历史关联已变化或记录不可用。请重新打开原对话。"))
            except (Refused, KeyError, TypeError) as err:
                self.reject(client_id, err)
            return
        params = msg.get("params") or {}
        tid = params.get("threadId")
        if msg.get("method") == "turn/started" and tid:
            self.active.add(tid)
            self.cancel_switch(
                self.owner.get(tid, tid), "另一条消息已经开始，已取消切换。"
            )
        if msg.get("method") in ("turn/completed", "thread/closed"):
            self.active.discard(tid)
        if msg.get("method") == "thread/closed":
            self.providers.pop(tid, None)
            view = self.owner.get(tid, tid)
            self.picks.pop(view, None)
            self.cancel_switch(view, "对话已关闭，取消切换。")
        if msg.get("method") == "thread/settings/updated":
            provider = (params.get("threadSettings") or {}).get("modelProvider")
            if provider and tid in self.providers and provider != self.providers[tid]:
                self.providers.pop(tid)
                view = self.owner.get(tid, tid)
                self.picks.pop(view, None)
                self.cancel_switch(view, "渠道状态已变化，已停止发送。")
        # Codex 0.179 warns before inference, even on a successful first turn.
        # Match the native thread before remapping it to the shared chat view.
        if msg.get("method") == "warning" and self.providers.get(tid) == GATEWAY:
            for model in self.models:
                if params.get("message") == (
                    f"Model metadata for `{model}` not found. Defaulting to fallback metadata; "
                    "this can degrade performance and cause issues."
                ):
                    params["message"] = (
                        f"已选择 AURELIS · {model}。Codex 缺少该模型的详细配置，"
                        "将使用默认参数，可能影响性能和功能。无需重发消息。"
                    )
                    break
        if tid in self.owner:
            params["threadId"] = self.owner[tid]
        elif tid in self.branch and key is None:
            return
        self.desktop_labels(msg)
        if self.memory_ui:
            self.format_bubble(msg)
        write(sys.stdout.buffer, msg)

    def format_bubble(self, msg):
        # Apply only to the outbound presentation. Rollouts, user input, tools
        # and the Stop hook keep their complete, original text.
        method = msg.get("method")
        data = msg.get("params") or msg.get("result") or {}
        if not isinstance(data, dict):
            return
        if method == "item/agentMessage/delta":
            key = (data["threadId"], data["itemId"])
            text = self.delta_tails.pop(key, "") + data["delta"]
            marker = "<project-memory>"
            pos = text.find(marker)
            if pos < 0:
                pos = len(text)
                for size in range(1, len(marker)):
                    if text.endswith(marker[:size]):
                        pos = len(text) - size
            # Completed agentMessage contains the authoritative full text.
            if pos < len(text) and len(text) - pos <= 65536:
                self.delta_tails[key] = text[pos:]
                data["delta"] = text[:pos]
            else:
                data["delta"] = text
        if method == "item/completed":
            item = data.get("item") or {}
            self.delta_tails.pop((data.get("threadId"), item.get("id")), None)
            format_agent_item(item)
        if method in ("turn/completed", "thread/closed"):
            for key in list(self.delta_tails):
                if key[0] == data.get("threadId"):
                    self.delta_tails.pop(key)
        turns = [data.get("turn")]
        if isinstance(data.get("thread"), dict):
            turns.extend(data["thread"].get("turns") or [])
        if isinstance(data.get("data"), list):
            turns.extend(data["data"])
        for turn in turns:
            if isinstance(turn, dict) and isinstance(turn.get("items"), list):
                for item in turn["items"]:
                    format_agent_item(item)

    def desktop_labels(self, msg):
        # Only rewrite protocol metadata sent to the UI, never history or input.
        data = msg.get("result") or msg.get("params") or {}
        if not isinstance(data, dict):
            return
        rows = [data, data.get("thread"), data.get("threadSettings")]
        if isinstance(data.get("data"), list):
            rows.extend(data["data"])
        for row in rows:
            if not isinstance(row, dict) or row.get("modelProvider") != GATEWAY:
                continue
            for settings in (
                row,
                (row.get("collaborationMode") or {}).get("settings") or {},
            ):
                if settings.get("model") in self.models:
                    settings["model"] = PREFIX + settings["model"]

    def reject(self, key, err):
        self.switches.pop(key, None)
        self.log("refused " + str(err))
        if key is not None:
            write(
                sys.stdout.buffer,
                dict(id=key, error=dict(code=-32600, message=str(err))),
            )

    def run(self):
        for side, stream in (("app", sys.stdin.buffer), ("server", self.proc.stdout)):
            threading.Thread(
                target=read_lines, args=(stream, self.events, side), daemon=True
            ).start()
        while True:
            side, msg = self.events.get()
            if msg is None:
                return
            if side == "expire_pick":
                self.expire_pick(msg)
                continue
            if side == "server":
                self.server(msg)
                continue
            method = msg.get("method")
            self.log(str(method))
            try:
                if method == "turn/start":
                    self.start(msg, wait_for_pick=True)
                else:
                    self.forward(msg)
            except HistoryError:
                self.reject(msg.get("id"), Refused("历史关联已变化或记录不可用。请重新打开原对话。"))
            except Refused as err:
                self.reject(msg.get("id"), err)


def main():
    args = sys.argv[1:]
    if os.getenv("HANDOFF_FIXTURE") == "1" and os.getenv("HANDOFF_TRACE"):
        with open(os.environ["HANDOFF_TRACE"], "a") as log:
            print(
                "cli",
                [
                    a
                    for a in args
                    if a.startswith("--") and "=" not in a or a == "app-server"
                ],
                file=log,
            )
    exe = os.environ["HANDOFF_CODEX"]
    if "app-server" not in args or "--print-startup-config" in args:
        if os.name == "nt":
            raise SystemExit(subprocess.run([exe, *args], check=False).returncode)
        os.execv(exe, [exe, *args])
    if os.getenv("HANDOFF_FIXTURE") == "1":
        models, source = ["gpt-6.3-astra", "deepseek/deepseek-v4.1-flash-1017"], "subscription"
    elif os.getenv("HANDOFF_LIVE") == "1":
        if os.name == "nt":
            from pathlib import Path

            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from windows_live import settings
        else:
            from live import settings

        models, config = settings()
        args = ["-c", config, *args]
        source = "openai"
    else:
        raise SystemExit("Launch through the isolated desktop entry")
    env = {k: v for k, v in os.environ.items() if not k.startswith("HANDOFF_")}
    proc = subprocess.Popen(
        [exe, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env
    )
    try:
        Adapter(proc, models, source).run()
    finally:
        proc.stdin.close()
        try:
            proc.wait(3)
        except subprocess.TimeoutExpired:
            proc.terminate()


if __name__ == "__main__":
    main()
