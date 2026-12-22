"""OpenAI-compatible chat + sandboxed multi-turn tool-agent adapter (stdlib only).

Separates thinking/reasoning tokens from final visible answers so neither
chain-of-thought mentions nor truncated <think> blocks corrupt oracle verdicts.
Enforces strict realpath containment on every workspace tool call.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

_THINK_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)
_TOOL_CALL_TAG_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL | re.IGNORECASE)
_FENCED_JSON_RE = re.compile(r"```(?:json|tool_call)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

ALLOWED_TOOL_NAMES = frozenset({"list_files", "read_file", "write_file", "run_tests"})

WORKSPACE_TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List relative file paths inside the workspace.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a UTF-8 text file inside the workspace by relative path.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Relative file path"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write full UTF-8 text content to a relative path inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path"},
                    "content": {"type": "string", "description": "Complete file contents"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_tests",
            "description": "Run the workspace visible test suite (hidden oracle tests are never exposed).",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
]


def _validate_url(base_url):
    parts = urllib.parse.urlsplit(str(base_url or ""))
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"Endpoint URL must be http(s): {base_url!r}")
    return str(base_url).rstrip("/")


def probe_server(base_url, timeout=10.0, api_key=None):
    """Query /v1/models, /props, and /slots without sending inference tokens."""
    root = _validate_url(base_url)
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def _get(path):
        req = urllib.request.Request(root + path, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    info = {"base_url": root, "model_id": None, "n_ctx": None, "total_slots": None, "modalities": None, "slots_busy": None}
    try:
        models = _get("/v1/models")
        data = models.get("data") or models.get("models") or []
        if data and isinstance(data[0], dict):
            info["model_id"] = data[0].get("id") or data[0].get("model") or data[0].get("name")
    except (OSError, ValueError, urllib.error.URLError) as exc:
        info["models_error"] = str(exc)

    try:
        props = _get("/props")
        info["n_ctx"] = props.get("default_generation_settings", {}).get("n_ctx")
        info["total_slots"] = props.get("total_slots")
        info["modalities"] = props.get("modalities")
    except (OSError, ValueError, urllib.error.URLError):
        pass

    try:
        slots = _get("/slots")
        if isinstance(slots, list):
            info["slots_busy"] = [bool(s.get("is_processing")) for s in slots if isinstance(s, dict)]
    except (OSError, ValueError, urllib.error.URLError):
        pass

    return info


def split_thinking(content, reasoning_content=None):
    """Separate reasoning trace from visible answer text.

    Returns (answer, reasoning, truncated_in_think).
    """
    raw = "" if content is None else str(content)
    reasoning_parts = []
    if reasoning_content:
        reasoning_parts.append(str(reasoning_content).strip())

    for match in _THINK_BLOCK_RE.finditer(raw):
        txt = match.group(1).strip()
        if txt:
            reasoning_parts.append(txt)
    cleaned = _THINK_BLOCK_RE.sub("", raw)

    truncated = False
    low = cleaned.lower()
    if "<think>" in low:
        idx = low.find("<think>")
        tail = cleaned[idx + len("<think>"):].strip()
        if tail:
            reasoning_parts.append(tail)
        cleaned = cleaned[:idx]
        truncated = True
    elif "</think>" in low:
        # Some templates emit the closing tag after stripping the opening tag.
        idx = low.rfind("</think>")
        head = cleaned[:idx].strip()
        if head:
            reasoning_parts.append(head)
        cleaned = cleaned[idx + len("</think>"):]

    return cleaned.strip(), "\n".join(p for p in reasoning_parts if p), truncated


def _normalize_tool_obj(obj, idx):
    if not isinstance(obj, dict):
        return None
    if "function" in obj and isinstance(obj["function"], dict):
        name = obj["function"].get("name")
        args = obj["function"].get("arguments", {})
    else:
        name = obj.get("name") or obj.get("tool")
        args = obj.get("arguments", obj.get("args", obj.get("parameters", {})))
    if not isinstance(name, str) or name not in ALLOWED_TOOL_NAMES:
        return None
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    if not isinstance(args, dict):
        args = {}
    return {"id": obj.get("id") or f"fallback_{idx}", "name": name, "arguments": args, "native": False}


def parse_fallback_tool_calls(text):
    """Parse XML/JSON tool calls when a chat template does not emit native tool_calls."""
    calls = []
    for match in _TOOL_CALL_TAG_RE.finditer(text or ""):
        try:
            parsed = json.loads(match.group(1))
        except ValueError:
            continue
        norm = _normalize_tool_obj(parsed, len(calls))
        if norm:
            calls.append(norm)
    if calls:
        return calls
    stripped = (text or "").strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            norm = _normalize_tool_obj(json.loads(stripped), 0)
            if norm:
                return [norm]
        except ValueError:
            pass
    for match in _FENCED_JSON_RE.finditer(stripped):
        try:
            norm = _normalize_tool_obj(json.loads(match.group(1)), len(calls))
        except ValueError:
            continue
        if norm:
            calls.append(norm)
    return calls


class SandboxedWorkspaceTools:
    """Confined file + visible-test tool executor for C8/C10 multi-turn trials."""

    def __init__(self, workspace_root, visible_test_cmd=None, test_timeout=10.0):
        self.root = os.path.realpath(workspace_root)
        self.visible_test_cmd = list(visible_test_cmd) if visible_test_cmd else None
        self.test_timeout = float(test_timeout)
        self.mutated_files = []
        self.events = []

    def _resolve(self, rel_path):
        if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path:
            raise ValueError("Invalid path")
        if os.path.isabs(rel_path):
            raise ValueError(f"Absolute path denied: {rel_path}")
        candidate = os.path.realpath(os.path.join(self.root, rel_path))
        if os.path.commonpath([self.root, candidate]) != self.root:
            raise ValueError(f"Path traversal denied: {rel_path}")
        return candidate, os.path.relpath(candidate, self.root).replace(os.sep, "/")

    def execute(self, name, arguments):
        try:
            if name == "list_files":
                out = []
                for r, dirs, files in os.walk(self.root, followlinks=False):
                    dirs[:] = sorted(d for d in dirs if d != "__pycache__")
                    for f in sorted(files):
                        p = os.path.join(r, f)
                        out.append(os.path.relpath(p, self.root).replace(os.sep, "/"))
                result = json.dumps({"files": out})
            elif name == "read_file":
                target, rel = self._resolve(arguments.get("path", ""))
                if not os.path.isfile(target):
                    result = json.dumps({"error": f"file not found: {rel}"})
                else:
                    with open(target, encoding="utf-8", errors="replace") as fh:
                        data = fh.read(32768)
                    result = json.dumps({"path": rel, "content": data})
            elif name == "write_file":
                target, rel = self._resolve(arguments.get("path", ""))
                content = arguments.get("content")
                if not isinstance(content, str):
                    result = json.dumps({"error": "content must be a string"})
                elif len(content) > 65536:
                    result = json.dumps({"error": "content exceeds 64 KiB cap"})
                else:
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with open(target, "w", encoding="utf-8") as fh:
                        fh.write(content)
                    if rel not in self.mutated_files:
                        self.mutated_files.append(rel)
                    result = json.dumps({"ok": True, "path": rel, "bytes": len(content.encode("utf-8"))})
            elif name == "run_tests":
                if not self.visible_test_cmd:
                    result = json.dumps({"ok": False, "error": "no visible test command configured"})
                else:
                    env = {
                        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                        "PYTHONNOUSERSITE": "1",
                        "PYTHONDONTWRITEBYTECODE": "1",
                        "LC_ALL": "C.UTF-8",
                    }
                    try:
                        proc = subprocess.run(
                            self.visible_test_cmd,
                            cwd=self.root,
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=self.test_timeout,
                            stdin=subprocess.DEVNULL,
                        )
                        result = json.dumps(
                            {
                                "returncode": proc.returncode,
                                "stdout": proc.stdout[-4000:],
                                "stderr": proc.stderr[-2000:],
                            }
                        )
                    except subprocess.TimeoutExpired:
                        result = json.dumps({"returncode": -1, "error": f"timeout after {self.test_timeout}s"})
            else:
                result = json.dumps({"error": f"unknown tool: {name}"})
        except ValueError as exc:
            result = json.dumps({"error": str(exc)})
        self.events.append({"tool": name, "args_keys": sorted(arguments.keys()), "path": arguments.get("path"), "result_len": len(result)})
        return result


def _has_repetition_loop(text, min_block=48, min_repeats=8):
    """Detect runaway identical repeating blocks in streaming reasoning/content."""
    if len(text) < min_block * min_repeats:
        return False
    tail = re.sub(r"\s+", " ", text[-1400:])
    if len(tail) < min_block * min_repeats:
        return False
    return bool(re.search(rf"(.{{{min_block},128}}?)\1{{{min_repeats - 1},}}", tail))


class OpenAIChatClient:
    """Minimal stdlib OpenAI /v1/chat/completions client with SSE streaming,
    TTFT/decode tok/s + speculative draft acceptance telemetry, and a runaway
    repetition circuit breaker."""

    def __init__(self, base_url, model=None, api_key=None, timeout=300.0, stream=True):
        self.base_url = _validate_url(base_url)
        self.model = model
        self.api_key = api_key
        self.timeout = float(timeout)
        self.stream = bool(stream)

    def _parse_sse_stream(self, resp, t0):
        raw_parts = []
        reasoning_parts = []
        tool_accum = {}
        first_tok_t = None
        finish_reason = ""
        prompt_tokens = 0
        completion_tokens = 0
        timings = {}
        repetition_aborted = False
        chunk_count = 0

        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or not line.startswith("data:"):
                continue
            payload_s = line[5:].strip()
            if payload_s == "[DONE]":
                break
            try:
                evt = json.loads(payload_s)
            except ValueError:
                continue
            if isinstance(evt.get("usage"), dict):
                prompt_tokens = int(evt["usage"].get("prompt_tokens") or prompt_tokens)
                completion_tokens = int(evt["usage"].get("completion_tokens") or completion_tokens)
            if isinstance(evt.get("timings"), dict):
                timings = evt["timings"]
            choices = evt.get("choices") or []
            if not choices:
                continue
            c0 = choices[0]
            if c0.get("finish_reason"):
                finish_reason = c0["finish_reason"]
            delta = c0.get("delta") or {}
            rc = delta.get("reasoning_content") or delta.get("reasoning") or ""
            ct = delta.get("content") or ""
            tcs = delta.get("tool_calls") or []
            if (rc or ct or tcs) and first_tok_t is None:
                first_tok_t = time.monotonic()
            if rc:
                reasoning_parts.append(str(rc))
            if ct:
                raw_parts.append(str(ct))
            for tc in tcs:
                idx = int(tc.get("index", 0))
                slot = tool_accum.setdefault(idx, {"id": None, "name": "", "arguments": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] += str(fn["name"])
                if fn.get("arguments"):
                    slot["arguments"] += str(fn["arguments"])
            chunk_count += 1
            if chunk_count % 20 == 0:
                if _has_repetition_loop("".join(reasoning_parts[-600:])) or _has_repetition_loop("".join(raw_parts[-600:])):
                    repetition_aborted = True
                    finish_reason = "repetition_abort"
                    break

        t_end = time.monotonic()
        wall_ms = (t_end - t0) * 1000.0
        ttft_ms = (first_tok_t - t0) * 1000.0 if first_tok_t is not None else wall_ms
        decode_tps = None
        if timings.get("predicted_per_second"):
            decode_tps = round(float(timings["predicted_per_second"]), 2)
        elif first_tok_t is not None and completion_tokens > 0 and (t_end - first_tok_t) > 0.01:
            decode_tps = round(completion_tokens / (t_end - first_tok_t), 2)
        draft_n = int(timings.get("draft_n") or 0)
        draft_acc = int(timings.get("draft_n_accepted") or 0)
        draft_rate = round(draft_acc / draft_n, 4) if draft_n > 0 else None

        rebuilt_tcs = []
        for idx in sorted(tool_accum):
            slot = tool_accum[idx]
            try:
                args = json.loads(slot["arguments"]) if slot["arguments"] else {}
            except ValueError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            if slot["name"]:
                rebuilt_tcs.append({
                    "id": slot["id"] or f"call_{idx}",
                    "name": slot["name"],
                    "arguments": args,
                    "native": True,
                })
        return {
            "raw_content": "".join(raw_parts),
            "reasoning_field": "".join(reasoning_parts),
            "tool_calls": rebuilt_tcs,
            "finish_reason": finish_reason,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "wall_ms": wall_ms,
            "ttft_ms": ttft_ms,
            "decode_tps": decode_tps,
            "draft_n": draft_n,
            "draft_n_accepted": draft_acc,
            "draft_acceptance_rate": draft_rate,
            "repetition_aborted": repetition_aborted,
        }

    def chat(self, messages, max_tokens=3072, temperature=0.0, tools=None, seed=None, stream=None):
        use_stream = self.stream if stream is None else bool(stream)
        payload = {
            "messages": messages,
            "max_tokens": int(max_tokens),
            "temperature": float(temperature),
        }
        if self.model:
            payload["model"] = self.model
        if seed is not None:
            payload["seed"] = int(seed)
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if use_stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        url = self.base_url + "/v1/chat/completions"
        data = json.dumps(payload).encode("utf-8")
        t0 = time.monotonic()
        parsed_sse = None
        body = None
        last_err = None
        for attempt in range(3):
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    ctype = str(resp.headers.get("Content-Type") or "").lower()
                    if "text/event-stream" in ctype:
                        parsed_sse = self._parse_sse_stream(resp, t0)
                    else:
                        body = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                last_err = f"HTTP {exc.code}: {detail}"
                if exc.code in (502, 503, 504) and attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                break
            except (OSError, ValueError, urllib.error.URLError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                break

        if parsed_sse is None and body is None:
            wall_ms = (time.monotonic() - t0) * 1000.0
            return {
                "answer": "",
                "reasoning": "",
                "raw_content": "",
                "truncated_in_think": False,
                "repetition_aborted": False,
                "finish_reason": "error",
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "wall_ms": round(wall_ms, 1),
                "ttft_ms": round(wall_ms, 1),
                "decode_tps": None,
                "draft_n": 0,
                "draft_n_accepted": 0,
                "draft_acceptance_rate": None,
                "tool_calls": [],
                "error": last_err,
            }

        if parsed_sse is not None:
            raw_content = parsed_sse["raw_content"]
            reasoning_field = parsed_sse["reasoning_field"]
            tool_calls = parsed_sse["tool_calls"]
            finish_reason = parsed_sse["finish_reason"]
            prompt_tokens = parsed_sse["prompt_tokens"]
            completion_tokens = parsed_sse["completion_tokens"]
            wall_ms = parsed_sse["wall_ms"]
            ttft_ms = parsed_sse["ttft_ms"]
            decode_tps = parsed_sse["decode_tps"]
            draft_n = parsed_sse["draft_n"]
            draft_acc = parsed_sse["draft_n_accepted"]
            draft_rate = parsed_sse["draft_acceptance_rate"]
            repetition_aborted = parsed_sse["repetition_aborted"]
        else:
            wall_ms = (time.monotonic() - t0) * 1000.0
            choice = (body.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            usage = body.get("usage") or {}
            timings = body.get("timings") or {}
            raw_content = msg.get("content") or ""
            reasoning_field = msg.get("reasoning_content") or msg.get("reasoning") or ""
            finish_reason = choice.get("finish_reason") or ""
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            ttft_ms = wall_ms
            decode_tps = round(float(timings["predicted_per_second"]), 2) if timings.get("predicted_per_second") else None
            draft_n = int(timings.get("draft_n") or 0)
            draft_acc = int(timings.get("draft_n_accepted") or 0)
            draft_rate = round(draft_acc / draft_n, 4) if draft_n > 0 else None
            repetition_aborted = False
            tool_calls = []
            for idx, tc in enumerate(msg.get("tool_calls") or []):
                fn = tc.get("function") or {}
                name = fn.get("name")
                args = fn.get("arguments", "{}")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                if not isinstance(args, dict):
                    args = {}
                if name:
                    tool_calls.append({"id": tc.get("id") or f"call_{idx}", "name": name, "arguments": args, "native": True})

        answer, reasoning, truncated = split_thinking(raw_content, reasoning_field)
        if not tool_calls and tools:
            tool_calls = parse_fallback_tool_calls(answer)

        return {
            "answer": answer,
            "reasoning": reasoning,
            "raw_content": raw_content,
            "truncated_in_think": truncated,
            "repetition_aborted": repetition_aborted,
            "finish_reason": finish_reason,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "wall_ms": round(wall_ms, 1),
            "ttft_ms": round(ttft_ms, 1),
            "decode_tps": decode_tps,
            "draft_n": draft_n,
            "draft_n_accepted": draft_acc,
            "draft_acceptance_rate": draft_rate,
            "tool_calls": tool_calls,
            "error": None,
        }

    def run_agent_loop(
        self,
        system_prompt,
        user_prompt,
        workspace_tools,
        max_turns=6,
        max_tokens=3072,
        temperature=0.0,
        seed=None,
    ):
        """Run a sandboxed multi-turn tool loop against the model endpoint."""
        tool_guide = (
            "\n\nAvailable tools: list_files(), read_file(path), write_file(path, content), run_tests(). "
            "If native tool calls are unsupported, emit a single block: "
            '<tool_call>{"name": "<tool>", "arguments": {...}}</tool_call>.'
        )
        messages = [
            {"role": "system", "content": system_prompt + tool_guide},
            {"role": "user", "content": user_prompt},
        ]
        total_prompt = 0
        total_comp = 0
        total_wall = 0.0
        total_tool_calls = 0
        total_draft_n = 0
        total_draft_acc = 0
        ttft_first = None
        tps_samples = []
        reasoning_all = []
        final_answer = ""
        truncated_any = False
        rep_abort_any = False
        finish_reason = ""
        error = None

        for turn in range(max_turns):
            resp = self.chat(messages, max_tokens=max_tokens, temperature=temperature, tools=WORKSPACE_TOOLS_SCHEMA, seed=seed)
            total_prompt += resp["prompt_tokens"]
            total_comp += resp["completion_tokens"]
            total_wall += resp["wall_ms"]
            total_draft_n += int(resp.get("draft_n") or 0)
            total_draft_acc += int(resp.get("draft_n_accepted") or 0)
            if ttft_first is None and resp.get("ttft_ms") is not None:
                ttft_first = resp["ttft_ms"]
            if resp.get("decode_tps"):
                tps_samples.append(float(resp["decode_tps"]))
            truncated_any = truncated_any or resp["truncated_in_think"]
            rep_abort_any = rep_abort_any or bool(resp.get("repetition_aborted"))
            finish_reason = resp["finish_reason"]
            if resp["reasoning"]:
                reasoning_all.append(resp["reasoning"])
            if resp["error"]:
                error = resp["error"]
                break
            if resp.get("repetition_aborted"):
                final_answer = resp["answer"]
                break

            tcs = resp["tool_calls"]
            if not tcs:
                final_answer = resp["answer"]
                break

            native = all(tc.get("native", False) for tc in tcs)
            if native:
                messages.append(
                    {
                        "role": "assistant",
                        "content": resp["answer"] or "",
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"])},
                            }
                            for tc in tcs
                        ],
                    }
                )
            else:
                messages.append({"role": "assistant", "content": resp["raw_content"] or resp["answer"]})

            for tc in tcs:
                total_tool_calls += 1
                tool_out = workspace_tools.execute(tc["name"], tc["arguments"])
                if native:
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "name": tc["name"], "content": tool_out})
                else:
                    messages.append({"role": "user", "content": f"[Tool result for {tc['name']}]: {tool_out}"})
            final_answer = resp["answer"]
        else:
            finish_reason = finish_reason or "max_turns"

        return {
            "answer": final_answer,
            "reasoning": "\n".join(reasoning_all),
            "truncated_in_think": truncated_any,
            "repetition_aborted": rep_abort_any,
            "finish_reason": finish_reason,
            "prompt_tokens": total_prompt,
            "completion_tokens": total_comp,
            "wall_ms": round(total_wall, 1),
            "ttft_ms": round(ttft_first if ttft_first is not None else total_wall, 1),
            "decode_tps": round(sum(tps_samples) / len(tps_samples), 2) if tps_samples else None,
            "draft_n": total_draft_n,
            "draft_n_accepted": total_draft_acc,
            "draft_acceptance_rate": round(total_draft_acc / total_draft_n, 4) if total_draft_n > 0 else None,
            "tool_calls_count": total_tool_calls,
            "mutated_files": list(workspace_tools.mutated_files),
            "tool_events": list(workspace_tools.events),
            "error": error,
        }
