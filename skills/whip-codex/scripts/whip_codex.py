#!/usr/bin/env python3
"""Whip Codex: event-driven bridge between Antigravity (AGY) and Codex CLI / Desktop.

Supports three execution transports:
- `app-server`: Starts or resumes a Desktop-visible thread (`source='vscode'`)
  via `codex app-server --stdio` JSON-RPC.
- `queue`: Pushes a task into an existing Codex Desktop thread via `codex queue`
  and waits via macOS `kqueue` (zero polling) for Codex to invoke `reply`.
- `exec`: Runs `codex exec --json` (new thread) or
  `codex exec resume <thread_id> --json` (existing thread).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

CLIENT_VERSION = "1.5.1"
DEFAULT_RUN_ROOT = "/tmp/whip-codex-runs"
DEFAULT_TIMEOUT_SECONDS = 1800
DEFAULT_WATCH_TIMEOUT = 3600
DEFAULT_DESKTOP_LOCK_TIMEOUT = 4.0
DEFAULT_MAX_STDOUT_CHARS = 4000
DEFAULT_MAX_GIT_LINES = 25
MAX_GIT_CHARS = 8000


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_run_root(explicit: str | None = None) -> str:
    """Resolve the root directory used to store bridge run folders."""
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    env_root = os.environ.get("WHIP_CODEX_RUN_ROOT")
    if env_root:
        return os.path.abspath(os.path.expanduser(env_root))
    return DEFAULT_RUN_ROOT


def atomic_write_text(path: str, content: str) -> None:
    """Atomically write UTF-8 text to `path` via a sibling temp file."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp_path, path)


def atomic_write_json(path: str, data: Any) -> None:
    """Atomically write JSON data to `path`."""
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_text_if_exists(path: str) -> str:
    """Read UTF-8 text from `path` if it exists, else return empty string."""
    if not path or not os.path.exists(path):
        return ""
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def read_json_if_exists(path: str) -> dict[str, Any] | None:
    """Read a JSON object from `path` if valid, else return None."""
    raw = read_text_if_exists(path).strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return None


def tail_text(text: str, max_chars: int = 2000) -> str:
    """Return the trailing slice of `text` bounded by `max_chars`."""
    if len(text) <= max_chars:
        return text
    return "...(truncated)...\n" + text[-max_chars:]


def truncate_head_tail(
    text: str, max_chars: int, full_path: str | None = None
) -> tuple[str, bool, int]:
    """Bound `text` to `max_chars` preserving head (~65%) + tail (~35%)."""
    full_chars = len(text)
    if max_chars <= 0 or full_chars <= max_chars:
        return text, False, full_chars
    if max_chars < 120:
        return text[:max_chars], True, full_chars

    ref = (
        f"full text ({full_chars} chars) in {full_path}"
        if full_path
        else f"full_chars={full_chars}"
    )
    marker_tmpl = f"\n\n... [truncated {{omitted}} chars; {ref}] ...\n\n"
    est_marker_len = len(marker_tmpl.format(omitted=full_chars))
    avail = max(40, max_chars - est_marker_len)
    head_len = max(20, int(avail * 0.65))
    tail_len = max(10, avail - head_len)
    omitted = max(0, full_chars - head_len - tail_len)
    marker = marker_tmpl.format(omitted=omitted)
    return f"{text[:head_len]}{marker}{text[-tail_len:]}", True, full_chars


def select_stdout_reply(
    full_reply: str,
    summary: str,
    max_chars: int,
    reply_file: str | None,
    full: bool,
) -> tuple[str, bool, int]:
    """Choose compact stdout reply text, preferring `--summary` when full reply exceeds limit."""
    full_chars = len(full_reply)
    if full or max_chars <= 0 or full_chars <= max_chars:
        return full_reply, False, full_chars

    clean_summary = (summary or "").strip()
    if len(clean_summary) >= 30:
        note = (
            f"\n\n... [详细报告共 {full_chars} 字符，完整内容见 {reply_file}]"
            if reply_file
            else f"\n\n... [full_chars={full_chars}]"
        )
        summary_budget = max(80, max_chars - len(note)) if max_chars > len(note) + 80 else max_chars
        bounded_summary, _, _ = truncate_head_tail(clean_summary, summary_budget, reply_file)
        if max_chars > len(note) + 80:
            return f"{bounded_summary}{note}", True, full_chars
        return bounded_summary, True, full_chars

    return truncate_head_tail(full_reply, max_chars, reply_file)


def compact_turns_for_stdout(
    turns: list[dict[str, Any]],
    max_chars: int,
    full: bool,
    dedupe_reply_turn_id: str | None = None,
    turns_file: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Deduplicate and bound `turns` for compact stdout output."""
    if full:
        return turns, False

    compact_list: list[dict[str, Any]] = []
    any_truncated = False

    for turn in turns:
        entry: dict[str, Any] = {
            "turn_id": turn.get("turn_id"),
            "trigger": turn.get("trigger"),
            "status": turn.get("status"),
            "started_at": turn.get("started_at"),
            "ended_at": turn.get("ended_at"),
        }
        if turn.get("abort_reason"):
            entry["abort_reason"] = turn["abort_reason"]

        raw_user_msgs = list(turn.get("user_messages") or [])
        if turn.get("trigger") == "queue" and raw_user_msgs:
            # Drop index 0 (the queued prompt AGY itself sent); keep mid-turn steering.
            raw_user_msgs = raw_user_msgs[1:]

        kept_user_msgs: list[str] = []
        for msg in raw_user_msgs:
            bounded, trunc, _ = truncate_head_tail(str(msg), max_chars, turns_file)
            any_truncated = any_truncated or trunc
            kept_user_msgs.append(bounded)
        if kept_user_msgs:
            entry["user_messages"] = kept_user_msgs

        turn_id = turn.get("turn_id")
        if dedupe_reply_turn_id and turn_id == dedupe_reply_turn_id:
            pass
        elif turn.get("last_agent_message"):
            bounded, trunc, _ = truncate_head_tail(
                str(turn["last_agent_message"]), max_chars, turns_file
            )
            any_truncated = any_truncated or trunc
            entry["last_agent_message"] = bounded
        elif turn.get("status") in ("interrupted", "aborted", "running") and turn.get(
            "agent_messages"
        ):
            bounded, trunc, _ = truncate_head_tail(
                str(turn["agent_messages"][-1]), max_chars, turns_file
            )
            any_truncated = any_truncated or trunc
            entry["last_progress"] = bounded

        compact_list.append(entry)

    return compact_list, any_truncated


def _version_sort_key(path: str) -> tuple[int, ...]:
    """Extract numeric version segments from an nvm path for descending sort."""
    match = re.search(r"/v(\d+(?:\.\d+)*)/", path)
    if not match:
        return (0,)
    return tuple(int(part) for part in match.group(1).split("."))


def resolve_codex_bin() -> str:
    """Locate the `codex` executable across env, PATH, nvm, and Homebrew."""
    override = os.environ.get("CODEX_BIN")
    if override:
        expanded = os.path.abspath(os.path.expanduser(override))
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
        raise FileNotFoundError(f"CODEX_BIN is not executable: {expanded}")

    found = shutil.which("codex")
    if found:
        return found

    nvm_pattern = os.path.expanduser("~/.nvm/versions/node/*/bin/codex")
    nvm_candidates = sorted(
        (p for p in glob.glob(nvm_pattern) if os.path.isfile(p) and os.access(p, os.X_OK)),
        key=_version_sort_key,
        reverse=True,
    )
    if nvm_candidates:
        return nvm_candidates[0]

    for candidate in ("/opt/homebrew/bin/codex", "/usr/local/bin/codex"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate

    raise FileNotFoundError(
        "Could not locate `codex` CLI. Set CODEX_BIN or add codex to PATH."
    )


def _run_git(cwd: str, *args: str) -> subprocess.CompletedProcess[str] | None:
    """Run a git command in `cwd`, returning None if git fails to launch."""
    try:
        return subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def is_git_repo(cwd: str) -> bool:
    """Return True if `cwd` is inside a git work tree."""
    res = _run_git(cwd, "rev-parse", "--is-inside-work-tree")
    return bool(res and res.returncode == 0 and res.stdout.strip() == "true")


def collect_git_summary(
    cwd: str, max_lines: int = DEFAULT_MAX_GIT_LINES, full: bool = False
) -> dict[str, str] | None:
    """Collect concise `git status --short` and `git diff --stat` for `cwd`."""
    if not is_git_repo(cwd):
        return None
    status_res = _run_git(cwd, "status", "--short")
    diff_res = _run_git(cwd, "diff", "--stat")
    status_out = (status_res.stdout if status_res else "").strip()
    diff_out = (diff_res.stdout if diff_res else "").strip()
    if not full:
        if status_out:
            s_lines = status_out.splitlines()
            if max_lines > 0 and len(s_lines) > max_lines:
                extra = len(s_lines) - max_lines
                status_out = "\n".join(s_lines[:max_lines]) + f"\n... (+{extra} more files)"
        if diff_out:
            d_lines = diff_out.splitlines()
            if max_lines > 1 and len(d_lines) > max_lines:
                extra = len(d_lines) - max_lines
                head = "\n".join(d_lines[: max_lines - 1])
                diff_out = f"{head}\n... (+{extra} more files)\n{d_lines[-1]}"
        if len(status_out) > MAX_GIT_CHARS:
            status_out = status_out[:MAX_GIT_CHARS] + "\n...(truncated)"
        if len(diff_out) > MAX_GIT_CHARS:
            diff_out = diff_out[:MAX_GIT_CHARS] + "\n...(truncated)"
    return {"status": status_out, "diff_stat": diff_out}


def create_run_dir(run_root: str) -> tuple[str, str]:
    """Create a fresh run directory and return `(run_id, run_dir)`."""
    os.makedirs(run_root, mode=0o755, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_id = f"{stamp}-{uuid.uuid4().hex[:8]}"
    run_dir = os.path.join(run_root, run_id)
    os.makedirs(run_dir, mode=0o755, exist_ok=True)
    return run_id, run_dir


def resolve_prompt(args: argparse.Namespace) -> str:
    """Load the task prompt from `--prompt`, `--prompt-file`, or stdin."""
    if args.prompt_file:
        with open(os.path.abspath(os.path.expanduser(args.prompt_file)), "r", encoding="utf-8") as fh:
            text = fh.read()
    elif args.prompt is not None:
        if args.prompt == "-":
            text = sys.stdin.read()
        else:
            text = args.prompt
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        raise ValueError("A prompt is required via --prompt, --prompt-file, or stdin.")

    text = text.strip()
    if not text:
        raise ValueError("Prompt cannot be empty.")
    return text


def _extract_agent_text(event: dict[str, Any]) -> str | None:
    """Best-effort extraction of assistant message text from a Codex JSONL event."""
    if event.get("type") == "item.completed":
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") in ("agent_message", "assistant_message", "message"):
            if isinstance(item.get("text"), str) and item["text"].strip():
                return item["text"].strip()
            content = item.get("content")
            if isinstance(content, list):
                parts: list[str] = []
                for block in content:
                    if isinstance(block, dict) and isinstance(block.get("text"), str):
                        parts.append(block["text"])
                joined = "\n".join(p for p in parts if p).strip()
                if joined:
                    return joined
    if isinstance(event.get("message"), str) and event["message"].strip():
        return event["message"].strip()
    return None


def run_exec_transport(
    codex_bin: str,
    cwd: str,
    prompt: str,
    thread_id: str | None,
    sandbox: str,
    model: str | None,
    timeout: int,
    run_id: str,
    run_dir: str,
    meta: dict[str, Any],
    max_stdout_chars: int = DEFAULT_MAX_STDOUT_CHARS,
    full_output: bool = False,
) -> int:
    """Run Codex via `codex exec` (new thread) or `codex exec resume`."""
    reply_md_path = os.path.join(run_dir, "reply.md")
    reply_json_path = os.path.join(run_dir, "reply.json")
    events_path = os.path.join(run_dir, "events.jsonl")
    stderr_path = os.path.join(run_dir, "exec_stderr.txt")
    meta_path = os.path.join(run_dir, "meta.json")

    extra: list[str] = []
    if model:
        extra.extend(["-m", model])
    if not is_git_repo(cwd):
        extra.append("--skip-git-repo-check")

    is_new_thread = thread_id is None
    if is_new_thread:
        cmd = [
            codex_bin,
            "exec",
            "--json",
            "-C",
            cwd,
            "-s",
            sandbox,
            "-o",
            reply_md_path,
            *extra,
            "-",
        ]
    else:
        # `codex exec resume` does not accept -C or -s; pass cwd via Popen.
        cmd = [
            codex_bin,
            "exec",
            "resume",
            thread_id,
            "--json",
            "-o",
            reply_md_path,
            *extra,
            "-",
        ]

    meta.update({"command": cmd, "status": "running", "is_new_thread": is_new_thread})
    atomic_write_json(meta_path, meta)

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    stderr_chunks: list[str] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        with open(stderr_path, "w", encoding="utf-8") as err_fh:
            for chunk in proc.stderr:
                stderr_chunks.append(chunk)
                err_fh.write(chunk)
                err_fh.flush()

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        if proc.poll() is None:
            proc.terminate()
            time.sleep(2)
            if proc.poll() is None:
                proc.kill()

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True
    timer.start()

    captured_thread_id = thread_id
    fallback_message = ""

    try:
        assert proc.stdin is not None
        proc.stdin.write(prompt)
        if not prompt.endswith("\n"):
            proc.stdin.write("\n")
        proc.stdin.close()

        assert proc.stdout is not None
        with open(events_path, "w", encoding="utf-8") as ev_fh:
            for line in proc.stdout:
                ev_fh.write(line)
                ev_fh.flush()
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    event = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue

                if event.get("type") == "thread.started" and event.get("thread_id"):
                    captured_thread_id = str(event["thread_id"])
                    meta["thread_id"] = captured_thread_id
                    atomic_write_json(meta_path, meta)
                    print(
                        f"[whip-codex] thread_id={captured_thread_id}",
                        file=sys.stderr,
                        flush=True,
                    )

                extracted = _extract_agent_text(event)
                if extracted:
                    fallback_message = extracted

        exit_code = proc.wait()
    finally:
        timer.cancel()
        stderr_thread.join(timeout=5)

    reply_text = read_text_if_exists(reply_md_path).strip()
    if not reply_text and fallback_message:
        reply_text = fallback_message
        atomic_write_text(reply_md_path, reply_text + "\n")

    stderr_text = "".join(stderr_chunks)
    if timed_out.is_set():
        status = "timeout"
        ok = False
    elif exit_code == 0:
        status = "done"
        ok = True
    else:
        status = "failed"
        ok = False

    git_summary = collect_git_summary(cwd, full=full_output)
    full_chars = len(reply_text)
    if full_output or max_stdout_chars <= 0:
        stdout_reply, reply_truncated = reply_text, False
    else:
        stdout_reply, reply_truncated, full_chars = truncate_head_tail(
            reply_text, max_stdout_chars, reply_md_path
        )

    result = {
        "ok": ok,
        "status": status,
        "transport": "exec",
        "run_id": run_id,
        "thread_id": captured_thread_id,
        "is_new_thread": is_new_thread,
        "cwd": cwd,
        "run_dir": run_dir,
        "reply": stdout_reply,
        "truncated": reply_truncated,
        "full_chars": full_chars,
        "reply_file": reply_md_path,
        "exit_code": exit_code,
        "stderr_tail": tail_text(stderr_text),
        "git": git_summary,
    }
    full_result = dict(result, reply=reply_text, truncated=False)
    atomic_write_json(reply_json_path, full_result)
    meta.update(
        {
            "status": status,
            "thread_id": captured_thread_id,
            "exit_code": exit_code,
            "finished_at": utc_now_iso(),
        }
    )
    atomic_write_json(meta_path, meta)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if timed_out.is_set():
        return 2
    return 0 if ok else 1


def _rpc_send(proc: subprocess.Popen[str], ev_fh: Any, payload: dict[str, Any]) -> None:
    """Send a newline-delimited JSON-RPC payload to `app-server` stdin."""
    assert proc.stdin is not None
    line = json.dumps(payload, ensure_ascii=False)
    ev_fh.write(f">>> {line}\n")
    ev_fh.flush()
    proc.stdin.write(line + "\n")
    proc.stdin.flush()


def _respond_server_request(
    proc: subprocess.Popen[str], ev_fh: Any, req_id: Any, method: str
) -> None:
    """Reply to unexpected server-to-client requests so the stream never stalls."""
    if method in (
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "execCommandApproval",
        "applyPatchApproval",
    ):
        _rpc_send(proc, ev_fh, {"id": req_id, "result": {"decision": "decline"}})
    else:
        _rpc_send(
            proc,
            ev_fh,
            {
                "id": req_id,
                "error": {
                    "code": -32601,
                    "message": f"Unsupported interactive server request in bridge: {method}",
                },
            },
        )


def _extract_app_server_reply(
    completed_messages: list[str],
    deltas_by_item: dict[str, list[str]],
    turn_items: list[dict[str, Any]],
) -> str:
    """Pick the final assistant message from completed items or streamed deltas."""
    if completed_messages:
        return completed_messages[-1].strip()
    for item in reversed(turn_items):
        if isinstance(item, dict) and item.get("type") == "agentMessage":
            txt = str(item.get("text") or "").strip()
            if txt:
                return txt
    if deltas_by_item:
        last_item_id = next(reversed(deltas_by_item))
        return "".join(deltas_by_item[last_item_id]).strip()
    return ""


def is_cjk_text(text: str) -> bool:
    """Return True when `text` contains Chinese/CJK characters."""
    return bool(re.search(r"[\u4e00-\u9fff]", text))


def derive_thread_title(prompt: str, explicit_title: str | None = None) -> str:
    """Derive a concise display title for a newly created Codex thread."""
    if explicit_title and explicit_title.strip():
        return " ".join(explicit_title.strip().split())[:80]
    for raw_line in prompt.splitlines():
        cleaned = raw_line.strip().lstrip("#>-* ").strip()
        if cleaned:
            collapsed = " ".join(cleaned.split())
            return collapsed[:57] + "..." if len(collapsed) > 60 else collapsed
    return "Whip Codex 任务" if is_cjk_text(prompt) else "Whip Codex Task"


def _codex_locks_dir() -> str:
    """Return the path to Codex's thread-writer-locks directory."""
    codex_home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    return os.path.join(os.path.abspath(os.path.expanduser(codex_home)), "thread-writer-locks")


def _app_server_handshake_and_open(
    proc: subprocess.Popen[str],
    ev_fh: Any,
    read_until_fn: Any,
    cwd: str,
    thread_id: str | None,
    sandbox: str,
    approval_policy: str,
    model: str | None,
    title: str | None,
    prompt: str,
) -> tuple[str, Any, str | None, int]:
    """Run `initialize`, `thread/start` or `thread/resume`, and `thread/name/set`."""
    _rpc_send(
        proc,
        ev_fh,
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {
                    "name": "whip-codex",
                    "title": "Whip Codex",
                    "version": CLIENT_VERSION,
                },
                "capabilities": {"experimentalApi": True},
            },
        },
    )
    read_until_fn(ev_fh, 1)
    _rpc_send(proc, ev_fh, {"method": "initialized"})

    is_new_thread = thread_id is None
    if is_new_thread:
        thread_params: dict[str, Any] = {
            "cwd": cwd,
            "sandbox": sandbox,
            "approvalPolicy": approval_policy,
            "ephemeral": False,
            "threadSource": "user",
            "sessionStartSource": "startup",
        }
        if model:
            thread_params["model"] = model
        _rpc_send(proc, ev_fh, {"id": 2, "method": "thread/start", "params": thread_params})
    else:
        resume_params: dict[str, Any] = {
            "threadId": thread_id,
            "cwd": cwd,
            "sandbox": sandbox,
            "approvalPolicy": approval_policy,
        }
        if model:
            resume_params["model"] = model
        _rpc_send(proc, ev_fh, {"id": 2, "method": "thread/resume", "params": resume_params})

    t_res = read_until_fn(ev_fh, 2)
    t_obj = t_res.get("thread")
    captured_thread_id = thread_id
    thread_source: Any = None
    if isinstance(t_obj, dict) and t_obj.get("id"):
        captured_thread_id = str(t_obj["id"])
        thread_source = t_obj.get("source")
    if not captured_thread_id:
        raise RuntimeError("app-server did not return a thread id.")

    next_req_id = 3
    thread_name: str | None = None
    if is_new_thread:
        candidate_name = derive_thread_title(prompt, title)
        try:
            _rpc_send(
                proc,
                ev_fh,
                {
                    "id": next_req_id,
                    "method": "thread/name/set",
                    "params": {"threadId": captured_thread_id, "name": candidate_name},
                },
            )
            read_until_fn(ev_fh, next_req_id)
            thread_name = candidate_name
        except Exception as name_exc:
            print(
                f"[whip-codex] warning: thread/name/set skipped: {name_exc}",
                file=sys.stderr,
                flush=True,
            )
        next_req_id += 1

    return captured_thread_id, thread_source, thread_name, next_req_id


def _close_proc_cleanly(
    proc: subprocess.Popen[str], timer: threading.Timer, stderr_thread: threading.Thread
) -> int:
    """Close stdin, wait/terminate app-server, and join stderr thread."""
    timer.cancel()
    if proc.stdin and not proc.stdin.closed:
        try:
            proc.stdin.close()
        except OSError:
            pass
    try:
        exit_code = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            exit_code = proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            exit_code = proc.wait()
    stderr_thread.join(timeout=5)
    return exit_code


def _spawn_app_server(
    codex_bin: str, cwd: str, stderr_path: str, timeout: int
) -> tuple[subprocess.Popen[str], list[str], threading.Thread, threading.Event, threading.Timer]:
    """Spawn `codex app-server --stdio` with stderr drain thread and timeout watchdog."""
    proc = subprocess.Popen(
        [codex_bin, "app-server", "--stdio"],
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    stderr_chunks: list[str] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        with open(stderr_path, "w", encoding="utf-8") as err_fh:
            for chunk in proc.stderr:
                stderr_chunks.append(chunk)
                err_fh.write(chunk)
                err_fh.flush()

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        if proc.poll() is None:
            proc.terminate()
            time.sleep(2)
            if proc.poll() is None:
                proc.kill()

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True
    timer.start()
    return proc, stderr_chunks, stderr_thread, timed_out, timer


def run_app_server_transport(
    codex_bin: str,
    cwd: str,
    prompt: str,
    thread_id: str | None,
    sandbox: str,
    approval_policy: str,
    model: str | None,
    title: str | None,
    timeout: int,
    run_id: str,
    run_dir: str,
    meta: dict[str, Any],
    fallback_from: str | None = None,
    is_new_thread_override: bool | None = None,
    thread_name_override: str | None = None,
    max_stdout_chars: int = DEFAULT_MAX_STDOUT_CHARS,
    full_output: bool = False,
) -> int:
    """Run Codex via `codex app-server --stdio`."""
    reply_md_path = os.path.join(run_dir, "reply.md")
    reply_json_path = os.path.join(run_dir, "reply.json")
    events_path = os.path.join(run_dir, "events.jsonl")
    stderr_path = os.path.join(run_dir, "app_server_stderr.txt")
    meta_path = os.path.join(run_dir, "meta.json")

    cmd = [codex_bin, "app-server", "--stdio"]
    is_new_thread = (
        is_new_thread_override if is_new_thread_override is not None else (thread_id is None)
    )
    meta.update({"command": cmd, "status": "running", "is_new_thread": is_new_thread})
    if fallback_from:
        meta["fallback_from"] = fallback_from
    atomic_write_json(meta_path, meta)

    proc, stderr_chunks, stderr_thread, timed_out, timer = _spawn_app_server(
        codex_bin, cwd, stderr_path, timeout
    )

    captured_thread_id = thread_id
    thread_source: Any = None
    thread_name: str | None = thread_name_override
    active_turn_id: str | None = None
    turn_status = "failed"
    turn_error = ""
    turn_items: list[dict[str, Any]] = []
    completed_messages: list[str] = []
    deltas_by_item: dict[str, list[str]] = {}
    rpc_error = ""

    def _handle_notification(method: str, params: dict[str, Any]) -> bool:
        """Process one app-server notification; return True if target turn completed."""
        nonlocal captured_thread_id, thread_source, turn_status, turn_error, turn_items
        if method == "thread/started":
            thread_obj = params.get("thread")
            if isinstance(thread_obj, dict) and thread_obj.get("id"):
                captured_thread_id = str(thread_obj["id"])
                thread_source = thread_obj.get("source")
        elif method == "item/agentMessage/delta":
            item_id = str(params.get("itemId") or "")
            delta = str(params.get("delta") or "")
            if item_id and delta:
                deltas_by_item.setdefault(item_id, []).append(delta)
        elif method == "item/completed":
            item = params.get("item")
            if isinstance(item, dict) and item.get("type") == "agentMessage":
                txt = str(item.get("text") or "").strip()
                if txt:
                    completed_messages.append(txt)
        elif method == "turn/completed":
            turn = params.get("turn")
            if isinstance(turn, dict):
                t_id = str(turn.get("id") or "")
                if active_turn_id is None or not t_id or t_id == active_turn_id:
                    turn_status = str(turn.get("status") or "completed")
                    err_obj = turn.get("error")
                    if isinstance(err_obj, dict):
                        turn_error = str(err_obj.get("message") or "")
                    items = turn.get("items")
                    if isinstance(items, list):
                        turn_items = [x for x in items if isinstance(x, dict)]
                    return True
        return False

    def _read_until_response(ev_fh: Any, expected_id: int) -> dict[str, Any]:
        """Read stdout lines until JSON-RPC response `expected_id` arrives."""
        assert proc.stdout is not None
        for line in proc.stdout:
            ev_fh.write(line)
            ev_fh.flush()
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if "id" in msg and "method" in msg:
                _respond_server_request(proc, ev_fh, msg["id"], str(msg["method"]))
                continue
            if "method" in msg and "id" not in msg:
                params = msg.get("params")
                _handle_notification(
                    str(msg["method"]), params if isinstance(params, dict) else {}
                )
                continue
            if msg.get("id") == expected_id:
                if "error" in msg and msg["error"] is not None:
                    raise RuntimeError(
                        f"app-server RPC error for id={expected_id}: {msg['error']}"
                    )
                res = msg.get("result")
                return res if isinstance(res, dict) else {}
        raise RuntimeError(f"app-server closed stdout before responding to id={expected_id}")

    try:
        assert proc.stdout is not None
        with open(events_path, "w", encoding="utf-8") as ev_fh:
            captured_thread_id, new_source, opened_name, next_req_id = _app_server_handshake_and_open(
                proc=proc,
                ev_fh=ev_fh,
                read_until_fn=_read_until_response,
                cwd=cwd,
                thread_id=thread_id,
                sandbox=sandbox,
                approval_policy=approval_policy,
                model=model,
                title=title,
                prompt=prompt,
            )
            if new_source is not None:
                thread_source = new_source
            if opened_name:
                thread_name = opened_name

            meta["thread_id"] = captured_thread_id
            if thread_source is not None:
                meta["thread_source"] = thread_source
            if thread_name:
                meta["thread_name"] = thread_name
            atomic_write_json(meta_path, meta)
            print(f"[whip-codex] thread_id={captured_thread_id}", file=sys.stderr, flush=True)

            _rpc_send(
                proc,
                ev_fh,
                {
                    "id": next_req_id,
                    "method": "turn/start",
                    "params": {
                        "threadId": captured_thread_id,
                        "input": [{"type": "text", "text": prompt}],
                    },
                },
            )
            turn_res = _read_until_response(ev_fh, next_req_id)
            turn_obj = turn_res.get("turn")
            if isinstance(turn_obj, dict) and turn_obj.get("id"):
                active_turn_id = str(turn_obj["id"])

            already_completed = isinstance(turn_obj, dict) and turn_obj.get("status") in (
                "completed",
                "failed",
                "interrupted",
            )
            if not already_completed:
                for line in proc.stdout:
                    ev_fh.write(line)
                    ev_fh.flush()
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        msg = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    if "id" in msg and "method" in msg:
                        _respond_server_request(proc, ev_fh, msg["id"], str(msg["method"]))
                        continue
                    if "method" in msg:
                        params = msg.get("params")
                        if _handle_notification(
                            str(msg["method"]), params if isinstance(params, dict) else {}
                        ):
                            break
    except Exception as exc:
        rpc_error = str(exc)
    finally:
        exit_code = _close_proc_cleanly(proc, timer, stderr_thread)

    reply_text = _extract_app_server_reply(completed_messages, deltas_by_item, turn_items)
    if reply_text:
        atomic_write_text(reply_md_path, reply_text + "\n")

    stderr_text = "".join(stderr_chunks)
    if rpc_error and not stderr_text:
        stderr_text = rpc_error
    elif rpc_error:
        stderr_text = f"{stderr_text.rstrip()}\n{rpc_error}"
    elif turn_error:
        stderr_text = f"{stderr_text.rstrip()}\n{turn_error}".strip()

    if timed_out.is_set():
        status = "timeout"
        ok = False
    elif not rpc_error and turn_status == "completed":
        status = "done"
        ok = True
    else:
        status = "failed"
        ok = False

    git_summary = collect_git_summary(cwd, full=full_output)
    app_rollout_path = resolve_rollout_path(captured_thread_id) if captured_thread_id else None
    app_rollout_offset = (
        os.path.getsize(app_rollout_path)
        if app_rollout_path and os.path.exists(app_rollout_path)
        else 0
    )
    full_chars = len(reply_text)
    if full_output or max_stdout_chars <= 0:
        stdout_reply, reply_truncated = reply_text, False
    else:
        stdout_reply, reply_truncated, full_chars = truncate_head_tail(
            reply_text, max_stdout_chars, reply_md_path
        )

    result: dict[str, Any] = {
        "ok": ok,
        "status": status,
        "transport": "app-server",
        "run_id": run_id,
        "thread_id": captured_thread_id,
        "thread_source": thread_source,
        "is_new_thread": is_new_thread,
        "cwd": cwd,
        "run_dir": run_dir,
        "rollout_path": app_rollout_path,
        "rollout_offset": app_rollout_offset,
        "reply": stdout_reply,
        "truncated": reply_truncated,
        "full_chars": full_chars,
        "reply_file": reply_md_path,
        "exit_code": 0 if ok else (2 if timed_out.is_set() else (exit_code or 1)),
        "stderr_tail": tail_text(stderr_text),
        "git": git_summary,
    }
    if captured_thread_id:
        result["deep_link"] = f"codex://threads/{captured_thread_id}"
    if thread_name:
        result["thread_name"] = thread_name
    if fallback_from:
        result["fallback_from"] = fallback_from
    if is_new_thread:
        result["desktop_refresh_hint"] = (
            "Codex Desktop did not hot-load this thread; press Cmd+R (or open the deep_link) "
            "and clear sidebar filters if it does not appear immediately."
        )
    full_result = dict(result, reply=reply_text, truncated=False)
    atomic_write_json(reply_json_path, full_result)
    meta.update(
        {
            "transport": "app-server",
            "status": status,
            "thread_id": captured_thread_id,
            "thread_source": thread_source,
            "exit_code": result["exit_code"],
            "finished_at": utc_now_iso(),
        }
    )
    atomic_write_json(meta_path, meta)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if timed_out.is_set():
        return 2
    return 0 if ok else 1


def create_empty_desktop_thread(
    codex_bin: str,
    cwd: str,
    sandbox: str,
    approval_policy: str,
    model: str | None,
    title: str | None,
    prompt: str,
    run_dir: str,
    timeout: int = 30,
) -> tuple[str, Any, str | None]:
    """Create a Desktop-compatible empty thread via `app-server` and release its writer lock."""
    seed_events_path = os.path.join(run_dir, "seed_events.jsonl")
    seed_stderr_path = os.path.join(run_dir, "seed_stderr.txt")
    proc, _, stderr_thread, timed_out, timer = _spawn_app_server(
        codex_bin, cwd, seed_stderr_path, timeout
    )

    def _read_until(ev_fh: Any, expected_id: int) -> dict[str, Any]:
        assert proc.stdout is not None
        for line in proc.stdout:
            ev_fh.write(line)
            ev_fh.flush()
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if "id" in msg and "method" in msg:
                _respond_server_request(proc, ev_fh, msg["id"], str(msg["method"]))
                continue
            if msg.get("id") == expected_id:
                if "error" in msg and msg["error"] is not None:
                    raise RuntimeError(
                        f"app-server seed error for id={expected_id}: {msg['error']}"
                    )
                res = msg.get("result")
                return res if isinstance(res, dict) else {}
        raise RuntimeError(f"app-server seed closed stdout before id={expected_id}")

    try:
        with open(seed_events_path, "w", encoding="utf-8") as ev_fh:
            thread_id, thread_source, thread_name, _ = _app_server_handshake_and_open(
                proc=proc,
                ev_fh=ev_fh,
                read_until_fn=_read_until,
                cwd=cwd,
                thread_id=None,
                sandbox=sandbox,
                approval_policy=approval_policy,
                model=model,
                title=title,
                prompt=prompt,
            )
    finally:
        exit_code = _close_proc_cleanly(proc, timer, stderr_thread)

    if timed_out.is_set():
        raise RuntimeError(f"Timed out seeding empty thread after {timeout}s.")
    if exit_code not in (0, None):
        raise RuntimeError(f"app-server seed exited with code {exit_code}")
    return thread_id, thread_source, thread_name


def wait_for_desktop_lock(thread_id: str, timeout_seconds: float) -> bool:
    """Wait via kqueue on thread-writer-locks until Codex Desktop claims `<thread_id>.lock`."""
    locks_dir = _codex_locks_dir()
    os.makedirs(locks_dir, exist_ok=True)
    lock_path = os.path.join(locks_dir, f"{thread_id}.lock")
    if os.path.exists(lock_path):
        time.sleep(0.3)
        return True

    deadline = time.monotonic() + max(0.0, timeout_seconds)
    fd = os.open(locks_dir, os.O_RDONLY)
    kq = select.kqueue()
    try:
        ev = select.kevent(
            fd,
            filter=select.KQ_FILTER_VNODE,
            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
            fflags=(
                select.KQ_NOTE_WRITE
                | select.KQ_NOTE_RENAME
                | select.KQ_NOTE_EXTEND
                | select.KQ_NOTE_ATTRIB
            ),
        )
        kq.control([ev], 0, 0)
        while True:
            if os.path.exists(lock_path):
                time.sleep(0.3)
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return os.path.exists(lock_path)
            kq.control(None, 1, remaining)
    finally:
        kq.close()
        os.close(fd)


def build_queued_message(prompt: str, run_dir: str, script_path: str) -> str:
    """Wrap the task prompt with concise callback instructions matching prompt language."""
    reply_md_path = os.path.join(run_dir, "reply.md")
    if is_cjk_text(prompt):
        return (
            f"{prompt}\n\n"
            "---\n"
            "[Whip Codex 回传] 完成或阻塞后请执行以下其一唤醒 AGY（`--summary` 写清「结论 / 关键改动与文件路径 / 验证结果或卡点」，长日志写 `--reply-file`）：\n"
            f"- 完成：`python3 \"{script_path}\" reply --run-dir \"{run_dir}\" --status done --summary \"<摘要>\"`（附报告可加 `--reply-file \"{reply_md_path}\"`）\n"
            f"- 阻塞：`python3 \"{script_path}\" reply --run-dir \"{run_dir}\" --status blocked --summary \"<卡点与问题>\"`\n"
        )
    return (
        f"{prompt}\n\n"
        "---\n"
        "[Whip Codex Callback] Run one when done or blocked to wake AGY (`--summary`: conclusion / key changes & paths / verification or blocker; put long logs in `--reply-file`):\n"
        f"- Done: `python3 \"{script_path}\" reply --run-dir \"{run_dir}\" --status done --summary \"<summary>\"` (add `--reply-file \"{reply_md_path}\"` if needed)\n"
        f"- Blocked: `python3 \"{script_path}\" reply --run-dir \"{run_dir}\" --status blocked --summary \"<blocker & question>\"`\n"
    )


def _codex_home_dir() -> str:
    """Return resolved CODEX_HOME directory."""
    return os.path.abspath(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex"))


def resolve_rollout_path(thread_id: str) -> str | None:
    """Locate the rollout JSONL file for `thread_id` via state_5.sqlite or sessions glob."""
    codex_home = _codex_home_dir()
    db_path = os.path.join(codex_home, "state_5.sqlite")
    if os.path.isfile(db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            try:
                row = conn.execute(
                    "SELECT rollout_path FROM threads WHERE id = ? LIMIT 1", (thread_id,)
                ).fetchone()
                if row and row[0] and os.path.isfile(row[0]):
                    return str(row[0])
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    pattern = os.path.join(codex_home, "sessions", "*", "*", "*", f"rollout-*-{thread_id}.jsonl")
    candidates = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return None


def _extract_rollout_item_text(item: dict[str, Any]) -> str:
    """Extract text content from a rollout `UserMessage` or `AgentMessage` item."""
    if isinstance(item.get("text"), str) and item["text"].strip():
        return item["text"].strip()
    content = item.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(p for p in parts if p).strip()
    return ""


def parse_rollout_delta(rollout_path: str, since_offset: int) -> tuple[dict[str, Any], int]:
    """Parse complete JSONL lines from `rollout_path` starting at `since_offset`."""
    empty: dict[str, Any] = {
        "turns": [],
        "completed_turns": [],
        "aborted_turns": [],
        "has_active_turn": False,
        "latest_terminal_turn": None,
    }
    if not rollout_path or not os.path.isfile(rollout_path):
        return empty, 0

    file_size = os.path.getsize(rollout_path)
    offset = 0 if since_offset < 0 or since_offset > file_size else since_offset
    with open(rollout_path, "rb") as fh:
        fh.seek(offset)
        raw_bytes = fh.read()

    last_nl = raw_bytes.rfind(b"\n")
    if last_nl < 0:
        return empty, offset

    consumed_bytes = raw_bytes[: last_nl + 1]
    new_offset = offset + len(consumed_bytes)

    turns_by_id: dict[str, dict[str, Any]] = {}
    turn_order: list[str] = []

    def _ensure_turn(turn_id: str) -> dict[str, Any]:
        if turn_id not in turns_by_id:
            turns_by_id[turn_id] = {
                "turn_id": turn_id,
                "trigger": None,
                "status": "running",
                "started_at": None,
                "ended_at": None,
                "user_messages": [],
                "agent_messages": [],
                "last_agent_message": "",
                "abort_reason": None,
            }
            turn_order.append(turn_id)
        return turns_by_id[turn_id]

    for raw_line in consumed_bytes.decode("utf-8", errors="replace").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "event_msg":
            continue
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue

        ptype = payload.get("type")
        ts = obj.get("timestamp")
        turn_id = str(payload.get("turn_id") or "")

        if ptype == "task_started" and turn_id:
            turn = _ensure_turn(turn_id)
            attr = payload.get("turn_attribution")
            if isinstance(attr, dict) and attr.get("turn_trigger"):
                turn["trigger"] = str(attr["turn_trigger"])
            turn["started_at"] = ts
            turn["status"] = "running"
        elif ptype == "item_completed" and turn_id:
            item = payload.get("item")
            if isinstance(item, dict):
                itype = item.get("type")
                text = _extract_rollout_item_text(item)
                if text:
                    turn = _ensure_turn(turn_id)
                    if itype == "UserMessage":
                        turn["user_messages"].append(text)
                    elif itype == "AgentMessage":
                        turn["agent_messages"].append(text)
        elif ptype == "task_complete" and turn_id:
            turn = _ensure_turn(turn_id)
            turn["status"] = "completed"
            turn["ended_at"] = ts
            last_msg = payload.get("last_agent_message")
            if isinstance(last_msg, str) and last_msg.strip():
                turn["last_agent_message"] = last_msg.strip()
        elif ptype == "turn_aborted" and turn_id:
            turn = _ensure_turn(turn_id)
            reason = str(payload.get("reason") or "aborted")
            turn["status"] = "interrupted" if reason == "interrupted" else "aborted"
            turn["abort_reason"] = reason
            turn["ended_at"] = ts

    turns = [turns_by_id[tid] for tid in turn_order]
    completed_turns = [t for t in turns if t["status"] == "completed"]
    aborted_turns = [t for t in turns if t["status"] in ("interrupted", "aborted")]
    has_active_turn = any(t["status"] == "running" for t in turns)
    terminal = [t for t in turns if t["status"] != "running"]
    latest_terminal = terminal[-1] if terminal else None

    return (
        {
            "turns": turns,
            "completed_turns": completed_turns,
            "aborted_turns": aborted_turns,
            "has_active_turn": has_active_turn,
            "latest_terminal_turn": latest_terminal,
        },
        new_offset,
    )


def _write_watcher_pid(run_dir: str) -> None:
    """Record current process PID in `run_dir/watcher.pid` while watching."""
    if not run_dir:
        return
    atomic_write_text(os.path.join(run_dir, "watcher.pid"), f"{os.getpid()}\n")


def _clear_watcher_pid(run_dir: str) -> None:
    """Remove `run_dir/watcher.pid` if it still points to the current process."""
    if not run_dir:
        return
    pid_path = os.path.join(run_dir, "watcher.pid")
    try:
        if read_text_if_exists(pid_path).strip() == str(os.getpid()):
            os.remove(pid_path)
    except OSError:
        pass


def _is_watcher_alive(run_dir: str) -> bool:
    """Return True if an active `dispatch` or `watch` process is watching `run_dir`."""
    raw = read_text_if_exists(os.path.join(run_dir, "watcher.pid")).strip()
    if not raw.isdigit():
        return False
    pid = int(raw)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _build_rollout_reply_text(parsed: dict[str, Any]) -> str:
    """Pick the best assistant message text from parsed rollout turns."""
    latest = parsed.get("latest_terminal_turn")
    if isinstance(latest, dict):
        if latest.get("last_agent_message"):
            return str(latest["last_agent_message"]).strip()
        if latest.get("agent_messages"):
            return str(latest["agent_messages"][-1]).strip()
    for turn in reversed(parsed.get("turns") or []):
        if turn.get("last_agent_message"):
            return str(turn["last_agent_message"]).strip()
        if turn.get("agent_messages"):
            return str(turn["agent_messages"][-1]).strip()
    return ""


def _new_reply_payload(run_dir: str | None, baseline_seq: int) -> dict[str, Any] | None:
    """Return `reply.json` dict if its `seq` is strictly greater than `baseline_seq`."""
    if not run_dir:
        return None
    payload = read_json_if_exists(os.path.join(run_dir, "reply.json"))
    if not payload:
        return None
    seq = int(payload.get("seq") or 0)
    if seq > baseline_seq:
        return payload
    return None


def _watch_dual_kqueue(
    thread_id: str,
    rollout_path: str | None,
    since_offset: int,
    run_dir: str | None,
    baseline_seq: int,
    timeout: int,
    pre_hook: Any = None,
) -> dict[str, Any]:
    """Wait via single kqueue on `rollout_path` and/or `run_dir` with zero polling."""
    kq = select.kqueue()
    fds: list[int] = []
    rollout_fd: int | None = None
    vnode_flags = (
        select.KQ_NOTE_WRITE
        | select.KQ_NOTE_RENAME
        | select.KQ_NOTE_EXTEND
        | select.KQ_NOTE_ATTRIB
    )

    def _register_fd(path: str) -> int:
        fd = os.open(path, os.O_RDONLY)
        fds.append(fd)
        ev = select.kevent(
            fd,
            filter=select.KQ_FILTER_VNODE,
            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
            fflags=vnode_flags,
        )
        kq.control([ev], 0, 0)
        return fd

    def _ensure_rollout_registered() -> None:
        nonlocal rollout_path, rollout_fd
        if rollout_fd is not None:
            return
        if not rollout_path or not os.path.isfile(rollout_path):
            rollout_path = resolve_rollout_path(thread_id)
        if rollout_path and os.path.isfile(rollout_path):
            rollout_fd = _register_fd(rollout_path)

    if run_dir:
        _write_watcher_pid(run_dir)

    try:
        if run_dir and os.path.isdir(run_dir):
            _register_fd(run_dir)
        _ensure_rollout_registered()

        if pre_hook is not None:
            hook_res = pre_hook()
            if hook_res is not None:
                return hook_res

        deadline = time.monotonic() + max(0, timeout)
        grace_deadline: float | None = None

        while True:
            _ensure_rollout_registered()
            reply_payload = _new_reply_payload(run_dir, baseline_seq)
            if reply_payload is not None:
                # Brief kqueue settle so rollout's trailing `task_complete` flushes cleanly.
                settle_end = min(deadline, time.monotonic() + 0.5)
                while time.monotonic() < settle_end:
                    parsed_now, _ = parse_rollout_delta(rollout_path or "", since_offset)
                    if parsed_now["completed_turns"] and not parsed_now["has_active_turn"]:
                        break
                    kq.control(None, 1, max(0.01, settle_end - time.monotonic()))
                parsed_final, new_offset = parse_rollout_delta(rollout_path or "", since_offset)
                return {
                    "trigger": "reply",
                    "reply_payload": reply_payload,
                    "parsed": parsed_final,
                    "rollout_path": rollout_path,
                    "rollout_offset": new_offset,
                }

            parsed, new_offset = parse_rollout_delta(rollout_path or "", since_offset)
            if parsed["aborted_turns"]:
                return {
                    "trigger": "turn_aborted",
                    "reply_payload": None,
                    "parsed": parsed,
                    "rollout_path": rollout_path,
                    "rollout_offset": new_offset,
                }

            if parsed["completed_turns"] and not parsed["has_active_turn"]:
                if not run_dir:
                    return {
                        "trigger": "task_complete",
                        "reply_payload": None,
                        "parsed": parsed,
                        "rollout_path": rollout_path,
                        "rollout_offset": new_offset,
                    }
                if grace_deadline is None:
                    grace_deadline = min(deadline, time.monotonic() + 0.8)
                if time.monotonic() >= grace_deadline:
                    return {
                        "trigger": "task_complete",
                        "reply_payload": None,
                        "parsed": parsed,
                        "rollout_path": rollout_path,
                        "rollout_offset": new_offset,
                    }
            else:
                grace_deadline = None

            now = time.monotonic()
            if now >= deadline:
                parsed_final, new_offset = parse_rollout_delta(rollout_path or "", since_offset)
                return {
                    "trigger": "timeout",
                    "reply_payload": None,
                    "parsed": parsed_final,
                    "rollout_path": rollout_path,
                    "rollout_offset": new_offset,
                }

            wait_until = deadline if grace_deadline is None else min(deadline, grace_deadline)
            kq.control(None, 1, max(0.01, wait_until - now))
    finally:
        if run_dir:
            _clear_watcher_pid(run_dir)
        kq.close()
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass


def run_queue_transport(
    codex_bin: str,
    cwd: str,
    prompt: str,
    thread_id: str,
    timeout: int,
    resume: bool,
    run_id: str,
    run_dir: str,
    meta: dict[str, Any],
    is_new_thread: bool = False,
    transport_label: str = "queue",
    thread_name: str | None = None,
    thread_source: Any = None,
    max_stdout_chars: int = DEFAULT_MAX_STDOUT_CHARS,
    full_output: bool = False,
) -> int:
    """Push task to an existing thread via `codex queue` and watch reply + rollout via kqueue."""
    script_path = os.path.abspath(__file__)
    queued_message = build_queued_message(prompt, run_dir, script_path)
    atomic_write_text(os.path.join(run_dir, "queued_message.md"), queued_message + "\n")

    reply_md_path = os.path.join(run_dir, "reply.md")
    reply_json_path = os.path.join(run_dir, "reply.json")
    meta_path = os.path.join(run_dir, "meta.json")

    cmd = [codex_bin, "queue", "--thread", thread_id, "--message", queued_message, "-C", cwd]
    if resume:
        cmd.append("--resume")

    rollout_path = resolve_rollout_path(thread_id)
    baseline_offset = (
        os.path.getsize(rollout_path) if rollout_path and os.path.isfile(rollout_path) else 0
    )
    baseline_seq = int((read_json_if_exists(reply_json_path) or {}).get("seq") or 0)

    meta.update(
        {
            "transport": transport_label,
            "command": cmd,
            "status": "queueing",
            "is_new_thread": is_new_thread,
            "rollout_path": rollout_path,
            "baseline_offset": baseline_offset,
        }
    )
    atomic_write_json(meta_path, meta)

    def _enqueue() -> dict[str, Any] | None:
        q_res = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        atomic_write_text(os.path.join(run_dir, "queue_stdout.txt"), q_res.stdout or "")
        atomic_write_text(os.path.join(run_dir, "queue_stderr.txt"), q_res.stderr or "")
        if q_res.returncode != 0:
            return {
                "trigger": "enqueue_failed",
                "exit_code": q_res.returncode,
                "stderr_tail": tail_text(q_res.stderr or q_res.stdout or ""),
            }
        meta["status"] = "waiting"
        atomic_write_json(meta_path, meta)
        print(
            f"[whip-codex] queued to thread {thread_id}; waiting via kqueue on {run_dir}",
            file=sys.stderr,
            flush=True,
        )
        return None

    outcome = _watch_dual_kqueue(
        thread_id=thread_id,
        rollout_path=rollout_path,
        since_offset=baseline_offset,
        run_dir=run_dir,
        baseline_seq=baseline_seq,
        timeout=timeout,
        pre_hook=_enqueue,
    )

    git_summary = collect_git_summary(cwd, full=full_output)
    trigger = outcome["trigger"]
    if trigger == "enqueue_failed":
        err_result: dict[str, Any] = {
            "ok": False,
            "status": "failed",
            "completed_via": "enqueue_error",
            "transport": transport_label,
            "run_id": run_id,
            "thread_id": thread_id,
            "is_new_thread": is_new_thread,
            "deep_link": f"codex://threads/{thread_id}",
            "cwd": cwd,
            "run_dir": run_dir,
            "rollout_path": rollout_path,
            "rollout_offset": baseline_offset,
            "reply": "",
            "reply_file": reply_md_path,
            "exit_code": outcome["exit_code"],
            "stderr_tail": outcome["stderr_tail"],
            "git": git_summary,
        }
        if thread_name:
            err_result["thread_name"] = thread_name
        if thread_source is not None:
            err_result["thread_source"] = thread_source
        meta.update({"status": "failed", "exit_code": outcome["exit_code"], "finished_at": utc_now_iso()})
        atomic_write_json(meta_path, meta)
        atomic_write_json(reply_json_path, err_result)
        print(json.dumps(err_result, ensure_ascii=False, indent=2))
        return 1

    final_rollout_path = outcome.get("rollout_path") or rollout_path
    final_offset = int(outcome.get("rollout_offset") or baseline_offset)
    parsed = outcome.get("parsed") or {}
    turns = parsed.get("turns") or []
    turns_json_path = os.path.join(run_dir, "turns.json")
    turns_file: str | None = None
    if turns:
        atomic_write_json(turns_json_path, turns)
        turns_file = turns_json_path

    latest_terminal = parsed.get("latest_terminal_turn")
    dedupe_turn_id: str | None = None
    if isinstance(latest_terminal, dict) and latest_terminal.get("turn_id"):
        dedupe_turn_id = str(latest_terminal["turn_id"])
    elif turns and turns[-1].get("turn_id"):
        dedupe_turn_id = str(turns[-1]["turn_id"])

    if trigger == "timeout":
        full_timeout_reply = _build_rollout_reply_text(parsed)
        if full_timeout_reply and not os.path.exists(reply_md_path):
            atomic_write_text(reply_md_path, full_timeout_reply + "\n")
        stdout_reply, reply_truncated, full_chars = select_stdout_reply(
            full_timeout_reply, "", max_stdout_chars, reply_md_path, full_output
        )
        stdout_turns, turns_truncated = compact_turns_for_stdout(
            turns,
            max_stdout_chars,
            full_output,
            dedupe_reply_turn_id=dedupe_turn_id if full_timeout_reply else None,
            turns_file=turns_file,
        )
        timeout_result: dict[str, Any] = {
            "ok": False,
            "status": "timeout",
            "completed_via": "timeout",
            "transport": transport_label,
            "run_id": run_id,
            "thread_id": thread_id,
            "is_new_thread": is_new_thread,
            "deep_link": f"codex://threads/{thread_id}",
            "cwd": cwd,
            "run_dir": run_dir,
            "rollout_path": final_rollout_path,
            "rollout_offset": final_offset,
            "turns": stdout_turns,
            "reply": stdout_reply,
            "truncated": bool(reply_truncated or turns_truncated),
            "full_chars": full_chars,
            "reply_file": reply_md_path,
            "exit_code": 2,
            "stderr_tail": (
                f"Timed out after {timeout}s waiting for Codex completion or interruption."
            ),
            "git": git_summary,
        }
        if turns_file:
            timeout_result["turns_file"] = turns_file
        if thread_name:
            timeout_result["thread_name"] = thread_name
        if thread_source is not None:
            timeout_result["thread_source"] = thread_source
        meta.update(
            {"status": "timeout", "rollout_offset": final_offset, "finished_at": utc_now_iso()}
        )
        atomic_write_json(meta_path, meta)
        print(json.dumps(timeout_result, ensure_ascii=False, indent=2))
        return 2

    abort_reason = None
    reply_seq = baseline_seq
    reply_summary = ""
    if trigger == "reply":
        rp = outcome["reply_payload"] or {}
        reply_seq = int(rp.get("seq") or baseline_seq)
        reply_summary = str(rp.get("summary") or "").strip()
        final_status = str(rp.get("status") or "done").strip()
        combined_reply = read_text_if_exists(reply_md_path).strip() or reply_summary
        if combined_reply and not os.path.exists(reply_md_path):
            atomic_write_text(reply_md_path, combined_reply + "\n")
        completed_via = "reply"
    elif trigger == "turn_aborted":
        aborted = (parsed.get("aborted_turns") or [{}])[-1]
        abort_reason = str(aborted.get("abort_reason") or "interrupted")
        final_status = "interrupted" if abort_reason == "interrupted" else "aborted"
        combined_reply = _build_rollout_reply_text(parsed)
        if combined_reply and not os.path.exists(reply_md_path):
            atomic_write_text(reply_md_path, combined_reply + "\n")
        completed_via = "rollout_turn_aborted"
    else:
        final_status = "done"
        combined_reply = _build_rollout_reply_text(parsed)
        if combined_reply and not os.path.exists(reply_md_path):
            atomic_write_text(reply_md_path, combined_reply + "\n")
        completed_via = "rollout_task_complete"

    stdout_reply, reply_truncated, full_chars = select_stdout_reply(
        combined_reply, reply_summary, max_stdout_chars, reply_md_path, full_output
    )
    stdout_turns, turns_truncated = compact_turns_for_stdout(
        turns,
        max_stdout_chars,
        full_output,
        dedupe_reply_turn_id=dedupe_turn_id if combined_reply else None,
        turns_file=turns_file,
    )

    ok = final_status == "done"
    final_result: dict[str, Any] = {
        "ok": ok,
        "status": final_status,
        "completed_via": completed_via,
        "transport": transport_label,
        "run_id": run_id,
        "thread_id": thread_id,
        "is_new_thread": is_new_thread,
        "deep_link": f"codex://threads/{thread_id}",
        "cwd": cwd,
        "run_dir": run_dir,
        "rollout_path": final_rollout_path,
        "rollout_offset": final_offset,
        "reply_seq": reply_seq,
        "turns": stdout_turns,
        "reply": stdout_reply,
        "truncated": bool(reply_truncated or turns_truncated),
        "full_chars": full_chars,
        "reply_file": reply_md_path,
        "exit_code": 0 if ok else 1,
        "stderr_tail": "",
        "git": git_summary,
    }
    if turns_file:
        final_result["turns_file"] = turns_file
    if full_output or (reply_summary and reply_summary not in stdout_reply):
        final_result["summary"] = reply_summary
    if abort_reason:
        final_result["abort_reason"] = abort_reason
    if thread_name:
        final_result["thread_name"] = thread_name
    if thread_source is not None:
        final_result["thread_source"] = thread_source
    meta.update(
        {
            "status": final_status,
            "completed_via": completed_via,
            "rollout_path": final_rollout_path,
            "rollout_offset": final_offset,
            "finished_at": utc_now_iso(),
        }
    )
    atomic_write_json(meta_path, meta)
    print(json.dumps(final_result, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def run_desktop_queue_transport(
    codex_bin: str,
    cwd: str,
    prompt: str,
    sandbox: str,
    approval_policy: str,
    model: str | None,
    title: str | None,
    timeout: int,
    resume: bool,
    no_open: bool,
    foreground: bool,
    desktop_lock_timeout: float,
    allow_fallback: bool,
    run_id: str,
    run_dir: str,
    meta: dict[str, Any],
    max_stdout_chars: int = DEFAULT_MAX_STDOUT_CHARS,
    full_output: bool = False,
) -> int:
    """Create an empty Desktop thread, hot-open it via `codex://`, and drive it via `queue`."""
    meta_path = os.path.join(run_dir, "meta.json")
    thread_id, thread_source, thread_name = create_empty_desktop_thread(
        codex_bin=codex_bin,
        cwd=cwd,
        sandbox=sandbox,
        approval_policy=approval_policy,
        model=model,
        title=title,
        prompt=prompt,
        run_dir=run_dir,
    )
    meta["thread_id"] = thread_id
    meta["is_new_thread"] = True
    if thread_source is not None:
        meta["thread_source"] = thread_source
    if thread_name:
        meta["thread_name"] = thread_name
    atomic_write_json(meta_path, meta)
    print(f"[whip-codex] thread_id={thread_id}", file=sys.stderr, flush=True)

    skip_open = no_open or os.environ.get("WHIP_CODEX_SKIP_OPEN") == "1" or sys.platform != "darwin"
    if not skip_open:
        deep_link = f"codex://threads/{thread_id}"
        open_cmd = ["open", deep_link] if foreground else ["open", "-g", deep_link]
        open_res = subprocess.run(open_cmd, capture_output=True, text=True, timeout=15, check=False)
        claimed = open_res.returncode == 0 and wait_for_desktop_lock(thread_id, desktop_lock_timeout)
        if not claimed:
            if allow_fallback:
                print(
                    f"[whip-codex] Codex Desktop did not claim thread within {desktop_lock_timeout}s; falling back to app-server",
                    file=sys.stderr,
                    flush=True,
                )
                return run_app_server_transport(
                    codex_bin=codex_bin,
                    cwd=cwd,
                    prompt=prompt,
                    thread_id=thread_id,
                    sandbox=sandbox,
                    approval_policy=approval_policy,
                    model=model,
                    title=title,
                    timeout=timeout,
                    run_id=run_id,
                    run_dir=run_dir,
                    meta=meta,
                    fallback_from="desktop-queue",
                    is_new_thread_override=True,
                    thread_name_override=thread_name,
                    max_stdout_chars=max_stdout_chars,
                    full_output=full_output,
                )
            err_msg = (
                f"Codex Desktop did not claim thread {thread_id} within {desktop_lock_timeout}s "
                f"(open exit={open_res.returncode}, stderr={(open_res.stderr or '').strip()})."
            )
            err_result: dict[str, Any] = {
                "ok": False,
                "status": "failed",
                "transport": "desktop-queue",
                "run_id": run_id,
                "thread_id": thread_id,
                "thread_source": thread_source,
                "is_new_thread": True,
                "deep_link": deep_link,
                "cwd": cwd,
                "run_dir": run_dir,
                "reply": "",
                "reply_file": os.path.join(run_dir, "reply.md"),
                "exit_code": 1,
                "stderr_tail": err_msg,
                "git": collect_git_summary(cwd, full=full_output),
            }
            if thread_name:
                err_result["thread_name"] = thread_name
            meta.update({"status": "failed", "exit_code": 1, "finished_at": utc_now_iso()})
            atomic_write_json(meta_path, meta)
            atomic_write_json(os.path.join(run_dir, "reply.json"), err_result)
            print(json.dumps(err_result, ensure_ascii=False, indent=2))
            return 1

    return run_queue_transport(
        codex_bin=codex_bin,
        cwd=cwd,
        prompt=prompt,
        thread_id=thread_id,
        timeout=timeout,
        resume=resume,
        run_id=run_id,
        run_dir=run_dir,
        meta=meta,
        is_new_thread=True,
        transport_label="desktop-queue",
        thread_name=thread_name,
        thread_source=thread_source,
        max_stdout_chars=max_stdout_chars,
        full_output=full_output,
    )


def handle_dispatch(args: argparse.Namespace) -> int:
    """Handle the `dispatch` subcommand."""
    cwd = os.path.abspath(os.path.expanduser(args.cwd))
    if not os.path.isdir(cwd):
        raise FileNotFoundError(f"Working directory does not exist: {cwd}")

    prompt = resolve_prompt(args)
    codex_bin = resolve_codex_bin()
    run_root = default_run_root(args.run_root)

    allow_fallback = args.transport == "auto"
    transport = args.transport
    if transport == "auto":
        transport = "queue" if args.thread else "desktop-queue"

    if transport == "queue" and not args.thread:
        raise ValueError("`--transport queue` requires `--thread <THREAD_ID>`.")
    if transport == "desktop-queue" and args.thread:
        raise ValueError("`--transport desktop-queue` creates a new thread and cannot be combined with `--thread`.")

    run_id, run_dir = create_run_dir(run_root)
    atomic_write_text(os.path.join(run_dir, "request.md"), prompt + "\n")

    full_output = bool(args.full)
    max_stdout_chars = 0 if full_output else max(0, int(args.max_stdout_chars))

    meta: dict[str, Any] = {
        "run_id": run_id,
        "run_dir": run_dir,
        "cwd": cwd,
        "transport": transport,
        "thread_id": args.thread,
        "created_at": utc_now_iso(),
        "status": "starting",
    }
    atomic_write_json(os.path.join(run_dir, "meta.json"), meta)

    if transport == "desktop-queue":
        return run_desktop_queue_transport(
            codex_bin=codex_bin,
            cwd=cwd,
            prompt=prompt,
            sandbox=args.sandbox,
            approval_policy=args.approval_policy,
            model=args.model,
            title=args.title,
            timeout=args.timeout,
            resume=not args.no_resume,
            no_open=args.no_open,
            foreground=args.foreground,
            desktop_lock_timeout=args.desktop_lock_timeout,
            allow_fallback=allow_fallback,
            run_id=run_id,
            run_dir=run_dir,
            meta=meta,
            max_stdout_chars=max_stdout_chars,
            full_output=full_output,
        )

    if transport == "queue":
        assert args.thread is not None
        return run_queue_transport(
            codex_bin=codex_bin,
            cwd=cwd,
            prompt=prompt,
            thread_id=args.thread,
            timeout=args.timeout,
            resume=not args.no_resume,
            run_id=run_id,
            run_dir=run_dir,
            meta=meta,
            max_stdout_chars=max_stdout_chars,
            full_output=full_output,
        )

    if transport == "app-server":
        return run_app_server_transport(
            codex_bin=codex_bin,
            cwd=cwd,
            prompt=prompt,
            thread_id=args.thread,
            sandbox=args.sandbox,
            approval_policy=args.approval_policy,
            model=args.model,
            title=args.title,
            timeout=args.timeout,
            run_id=run_id,
            run_dir=run_dir,
            meta=meta,
            max_stdout_chars=max_stdout_chars,
            full_output=full_output,
        )

    return run_exec_transport(
        codex_bin=codex_bin,
        cwd=cwd,
        prompt=prompt,
        thread_id=args.thread,
        sandbox=args.sandbox,
        model=args.model,
        timeout=args.timeout,
        run_id=run_id,
        run_dir=run_dir,
        meta=meta,
        max_stdout_chars=max_stdout_chars,
        full_output=full_output,
    )


def handle_reply(args: argparse.Namespace) -> int:
    """Handle the `reply` subcommand invoked by Codex upon finishing a queued task."""
    run_dir = os.path.abspath(os.path.expanduser(args.run_dir))
    if not os.path.isdir(run_dir):
        raise FileNotFoundError(f"Run directory does not exist: {run_dir}")

    summary = (args.summary or "").strip()
    file_text = ""
    if args.reply_file:
        reply_src = os.path.abspath(os.path.expanduser(args.reply_file))
        file_text = read_text_if_exists(reply_src).strip()

    sections = [part for part in (file_text, summary) if part]
    reply_md_content = "\n\n".join(sections)
    reply_md_path = os.path.join(run_dir, "reply.md")
    if reply_md_content:
        atomic_write_text(reply_md_path, reply_md_content + "\n")

    reply_json_path = os.path.join(run_dir, "reply.json")
    prev = read_json_if_exists(reply_json_path) or {}
    seq = int(prev.get("seq") or 0) + 1

    payload = {
        "seq": seq,
        "status": args.status,
        "summary": summary,
        "reply_file": reply_md_path if reply_md_content else "",
        "replied_at": utc_now_iso(),
    }
    atomic_write_json(reply_json_path, payload)

    # Atomic rename of done.signal guarantees kqueue wakes only after reply files exist.
    done_signal_path = os.path.join(run_dir, "done.signal")
    atomic_write_text(done_signal_path, f"{seq} {args.status} {utc_now_iso()}\n")

    watcher_active = _is_watcher_alive(run_dir)
    if watcher_active:
        print(
            f"[whip-codex] reply recorded (seq={seq}, status={args.status}, watcher_active=true) in {run_dir}"
        )
    else:
        print(
            f"[whip-codex] reply recorded (seq={seq}, status={args.status}, "
            f"watcher_active=false — no active AGY watcher on this run_dir) in {run_dir}"
        )
    return 0


def handle_watch(args: argparse.Namespace) -> int:
    """Watch a Codex thread rollout (and optional run_dir) via kqueue for future activity."""
    thread_id = args.thread
    cwd = os.path.abspath(os.path.expanduser(args.cwd))
    rollout_path = resolve_rollout_path(thread_id)
    if not rollout_path:
        raise FileNotFoundError(f"Could not locate rollout file for thread: {thread_id}")

    file_size = os.path.getsize(rollout_path)
    since_offset = file_size if args.since_offset is None else args.since_offset

    run_dir: str | None = None
    baseline_seq = 0
    if args.run_dir:
        run_dir = os.path.abspath(os.path.expanduser(args.run_dir))
        if not os.path.isdir(run_dir):
            raise FileNotFoundError(f"Run directory does not exist: {run_dir}")
        if args.since_seq is not None:
            baseline_seq = args.since_seq
        else:
            existing = read_json_if_exists(os.path.join(run_dir, "reply.json")) or {}
            baseline_seq = int(existing.get("seq") or 0)

    print(
        f"[whip-codex] watching thread {thread_id} from offset={since_offset} via kqueue",
        file=sys.stderr,
        flush=True,
    )
    outcome = _watch_dual_kqueue(
        thread_id=thread_id,
        rollout_path=rollout_path,
        since_offset=since_offset,
        run_dir=run_dir,
        baseline_seq=baseline_seq,
        timeout=args.timeout,
    )

    full_output = bool(args.full)
    max_stdout_chars = 0 if full_output else max(0, int(args.max_stdout_chars))

    trigger = outcome["trigger"]
    parsed = outcome.get("parsed") or {}
    turns = parsed.get("turns") or []
    new_offset = int(outcome.get("rollout_offset") or since_offset)
    git_summary = collect_git_summary(cwd, full=full_output) if os.path.isdir(cwd) else None

    abort_reason = None
    reply_seq = baseline_seq
    reply_summary = ""
    reply_text = ""

    if trigger == "reply":
        rp = outcome["reply_payload"] or {}
        reply_seq = int(rp.get("seq") or baseline_seq)
        reply_summary = str(rp.get("summary") or "").strip()
        status = str(rp.get("status") or "done").strip()
        event_name = "reply"
        if run_dir:
            reply_text = read_text_if_exists(os.path.join(run_dir, "reply.md")).strip()
        if not reply_text:
            reply_text = reply_summary or _build_rollout_reply_text(parsed)
    elif trigger == "turn_aborted":
        aborted = (parsed.get("aborted_turns") or [{}])[-1]
        abort_reason = str(aborted.get("abort_reason") or "interrupted")
        status = "interrupted" if abort_reason == "interrupted" else "aborted"
        event_name = "turn_interrupted" if status == "interrupted" else "turn_aborted"
        reply_text = _build_rollout_reply_text(parsed)
    elif trigger == "task_complete":
        status = "done"
        event_name = "turn_completed"
        reply_text = _build_rollout_reply_text(parsed)
    else:
        status = "timeout"
        event_name = "timeout"
        reply_text = _build_rollout_reply_text(parsed)

    turns_file: str | None = None
    reply_file: str | None = None
    artifact_dir = run_dir
    if artifact_dir is None and (turns or reply_text):
        run_root = default_run_root(args.run_root)
        os.makedirs(run_root, mode=0o755, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        artifact_dir = os.path.join(run_root, f"watch-{stamp}-{uuid.uuid4().hex[:8]}")
        os.makedirs(artifact_dir, mode=0o755, exist_ok=True)

    if artifact_dir:
        if turns:
            turns_file = os.path.join(artifact_dir, "turns.json")
            atomic_write_json(turns_file, turns)
        if run_dir is not None:
            if trigger == "reply":
                cand_reply = os.path.join(artifact_dir, "reply.md")
                if reply_text and not os.path.exists(cand_reply):
                    atomic_write_text(cand_reply, reply_text + "\n")
                if os.path.exists(cand_reply):
                    reply_file = cand_reply
            elif reply_text:
                reply_file = os.path.join(artifact_dir, "watch_reply.md")
                atomic_write_text(reply_file, reply_text + "\n")
        elif reply_text:
            reply_file = os.path.join(artifact_dir, "reply.md")
            atomic_write_text(reply_file, reply_text + "\n")

    latest_terminal = parsed.get("latest_terminal_turn")
    dedupe_turn_id: str | None = None
    if isinstance(latest_terminal, dict) and latest_terminal.get("turn_id"):
        dedupe_turn_id = str(latest_terminal["turn_id"])
    elif turns and turns[-1].get("turn_id"):
        dedupe_turn_id = str(turns[-1]["turn_id"])

    stdout_reply, reply_truncated, full_chars = select_stdout_reply(
        reply_text, reply_summary, max_stdout_chars, reply_file, full_output
    )
    stdout_turns, turns_truncated = compact_turns_for_stdout(
        turns,
        max_stdout_chars,
        full_output,
        dedupe_reply_turn_id=dedupe_turn_id if reply_text else None,
        turns_file=turns_file,
    )

    ok = status == "done"
    out: dict[str, Any] = {
        "ok": ok,
        "event": event_name,
        "status": status,
        "thread_id": thread_id,
        "deep_link": f"codex://threads/{thread_id}",
        "rollout_path": outcome.get("rollout_path") or rollout_path,
        "since_offset": since_offset,
        "rollout_offset": new_offset,
        "reply_seq": reply_seq,
        "turns": stdout_turns,
        "reply": stdout_reply,
        "truncated": bool(reply_truncated or turns_truncated),
        "full_chars": full_chars,
        "abort_reason": abort_reason,
        "git": git_summary,
    }
    if reply_file:
        out["reply_file"] = reply_file
    if turns_file:
        out["turns_file"] = turns_file
    if full_output or (reply_summary and reply_summary not in stdout_reply):
        out["summary"] = reply_summary
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if trigger == "timeout":
        return 2
    return 0 if ok else 1


def handle_sync(args: argparse.Namespace) -> int:
    """Read-only snapshot of turns in a Codex thread rollout since `--since-offset`."""
    thread_id = args.thread
    rollout_path = resolve_rollout_path(thread_id)
    if not rollout_path:
        raise FileNotFoundError(f"Could not locate rollout file for thread: {thread_id}")

    full_output = bool(args.full)
    max_stdout_chars = 0 if full_output else max(0, int(args.max_stdout_chars))

    since_offset = max(0, int(args.since_offset))
    parsed, new_offset = parse_rollout_delta(rollout_path, since_offset)
    turns = parsed["turns"]
    if since_offset == 0 and args.limit > 0 and len(turns) > args.limit:
        turns = turns[-args.limit :]

    stdout_turns, turns_truncated = compact_turns_for_stdout(
        turns,
        max_stdout_chars,
        full_output,
        dedupe_reply_turn_id=None,
        turns_file=rollout_path,
    )

    out = {
        "ok": True,
        "thread_id": thread_id,
        "deep_link": f"codex://threads/{thread_id}",
        "rollout_path": rollout_path,
        "since_offset": since_offset,
        "rollout_offset": new_offset,
        "has_active_turn": parsed["has_active_turn"],
        "truncated": turns_truncated,
        "max_stdout_chars": max_stdout_chars,
        "turns": stdout_turns,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def handle_status(args: argparse.Namespace) -> int:
    """Handle the `status` subcommand."""
    if args.run_dir:
        run_dir = os.path.abspath(os.path.expanduser(args.run_dir))
        meta = read_json_if_exists(os.path.join(run_dir, "meta.json")) or {}
        reply = read_json_if_exists(os.path.join(run_dir, "reply.json"))
        out = {
            "run_dir": run_dir,
            "done_signal": os.path.exists(os.path.join(run_dir, "done.signal")),
            "meta": meta,
            "reply": reply,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    run_root = default_run_root(args.run_root)
    if not os.path.isdir(run_root):
        print(json.dumps({"run_root": run_root, "runs": []}, ensure_ascii=False, indent=2))
        return 0

    entries = sorted(
        (
            os.path.join(run_root, name)
            for name in os.listdir(run_root)
            if os.path.isdir(os.path.join(run_root, name))
        ),
        reverse=True,
    )[: args.limit]

    runs: list[dict[str, Any]] = []
    for path in entries:
        meta = read_json_if_exists(os.path.join(path, "meta.json")) or {}
        runs.append(
            {
                "run_id": meta.get("run_id") or os.path.basename(path),
                "run_dir": path,
                "status": meta.get("status", "unknown"),
                "transport": meta.get("transport"),
                "thread_id": meta.get("thread_id"),
                "cwd": meta.get("cwd"),
                "created_at": meta.get("created_at"),
                "finished_at": meta.get("finished_at"),
            }
        )
    print(json.dumps({"run_root": run_root, "runs": runs}, ensure_ascii=False, indent=2))
    return 0


def _add_compaction_args(parser: argparse.ArgumentParser) -> None:
    """Attach `--max-stdout-chars` and `--full` flags to a subcommand parser."""
    parser.add_argument(
        "--max-stdout-chars",
        type=int,
        default=DEFAULT_MAX_STDOUT_CHARS,
        help=f"Max chars per text block in stdout JSON (default: {DEFAULT_MAX_STDOUT_CHARS}; 0 disables).",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Disable stdout deduplication and truncation for debugging.",
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="whip_codex.py",
        description="Whip Codex: event-driven bridge between Antigravity (AGY) and Codex.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_dispatch = sub.add_parser("dispatch", help="Dispatch a task to Codex and wait for completion.")
    p_dispatch.add_argument("--cwd", default=os.getcwd(), help="Project working directory.")
    p_dispatch.add_argument("--thread", default=None, help="Existing Codex thread UUID or name.")
    p_dispatch.add_argument(
        "--transport",
        choices=["auto", "desktop-queue", "queue", "app-server", "exec"],
        default="auto",
        help="Transport mode: auto uses queue if --thread is set, else desktop-queue (with app-server fallback).",
    )
    prompt_group = p_dispatch.add_mutually_exclusive_group()
    prompt_group.add_argument("--prompt", default=None, help="Prompt text (or '-' for stdin).")
    prompt_group.add_argument("--prompt-file", default=None, help="Path to prompt file.")
    p_dispatch.add_argument(
        "--sandbox",
        choices=["workspace-write", "read-only", "danger-full-access"],
        default="workspace-write",
        help="Sandbox mode for `app-server` and new-thread `codex exec`.",
    )
    p_dispatch.add_argument(
        "--approval-policy",
        choices=["never", "on-request", "untrusted"],
        default="never",
        help="Approval policy for `app-server` transport (default: never).",
    )
    p_dispatch.add_argument("--model", default=None, help="Optional model override for `app-server` / `codex exec`.")
    p_dispatch.add_argument(
        "--title",
        default=None,
        help="Optional display title for a new `desktop-queue` / `app-server` thread.",
    )
    p_dispatch.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="Timeout in seconds (default: 1800).",
    )
    p_dispatch.add_argument(
        "--no-resume",
        action="store_true",
        help="Do not pass --resume when calling `codex queue`.",
    )
    p_dispatch.add_argument(
        "--no-open",
        action="store_true",
        help="Skip launching `open -g codex://threads/<id>` in `desktop-queue` mode.",
    )
    p_dispatch.add_argument(
        "--foreground",
        action="store_true",
        help="Bring Codex Desktop to the foreground (`open` without `-g`) when hot-opening a new thread.",
    )
    p_dispatch.add_argument(
        "--desktop-lock-timeout",
        type=float,
        default=DEFAULT_DESKTOP_LOCK_TIMEOUT,
        help="Seconds to wait for Codex Desktop to claim the new thread lock before falling back (default: 4.0).",
    )
    p_dispatch.add_argument("--run-root", default=None, help="Override run root directory.")
    _add_compaction_args(p_dispatch)

    p_reply = sub.add_parser("reply", help="Signal task completion back to waiting `dispatch`.")
    p_reply.add_argument("--run-dir", required=True, help="Run directory created by `dispatch`.")
    p_reply.add_argument(
        "--status",
        choices=["done", "blocked", "failed"],
        default="done",
        help="Completion status.",
    )
    p_reply.add_argument("--summary", default="", help="Short summary of changes and verification.")
    p_reply.add_argument("--reply-file", default=None, help="Optional detailed report markdown file.")

    p_watch = sub.add_parser(
        "watch", help="Watch a Codex thread rollout (and optional run_dir) via kqueue."
    )
    p_watch.add_argument("--thread", required=True, help="Codex thread UUID to watch.")
    p_watch.add_argument("--cwd", default=os.getcwd(), help="Project working directory.")
    p_watch.add_argument(
        "--since-offset",
        type=int,
        default=None,
        help="Rollout byte offset to watch from (defaults to current end of rollout).",
    )
    p_watch.add_argument(
        "--run-dir",
        default=None,
        help="Optional run_dir to also watch for `whip_codex.py reply` updates.",
    )
    p_watch.add_argument(
        "--since-seq",
        type=int,
        default=None,
        help="Minimum reply sequence to treat as new (defaults to current reply.json seq).",
    )
    p_watch.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_WATCH_TIMEOUT,
        help="Watch timeout in seconds (default: 3600).",
    )
    p_watch.add_argument("--run-root", default=None, help="Override watch artifact root directory.")
    _add_compaction_args(p_watch)

    p_sync = sub.add_parser("sync", help="Read-only snapshot of recent turns in a Codex thread.")
    p_sync.add_argument("--thread", required=True, help="Codex thread UUID.")
    p_sync.add_argument(
        "--since-offset",
        type=int,
        default=0,
        help="Rollout byte offset to read from (default: 0).",
    )
    p_sync.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Max recent turns to return when --since-offset is 0 (default: 5).",
    )
    _add_compaction_args(p_sync)

    p_status = sub.add_parser("status", help="Inspect one run or list recent runs.")
    p_status.add_argument("--run-dir", default=None, help="Inspect a specific run directory.")
    p_status.add_argument("--list", action="store_true", help="List recent runs.")
    p_status.add_argument("--limit", type=int, default=10, help="Max runs to list.")
    p_status.add_argument("--run-root", default=None, help="Override run root directory.")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "dispatch":
            return handle_dispatch(args)
        if args.command == "reply":
            return handle_reply(args)
        if args.command == "watch":
            return handle_watch(args)
        if args.command == "sync":
            return handle_sync(args)
        if args.command == "status":
            return handle_status(args)
        parser.print_help()
        return 2
    except Exception as exc:
        print(json.dumps({"ok": False, "status": "error", "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
