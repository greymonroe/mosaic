"""Claude edits the script that makes a placed plot and runs it again; the plot's linked file
changes and the editor reads it again as it does any linked file (main.js refreshLinks).

mosaic doesn't talk to Claude itself: it starts Claude Code (`claude -p`, the person's own
installation and sign-in) in the plot's project folder, reads what it does as it goes
(--output-format stream-json) and passes that to the editor, which asks a few times a second
(api.agent_poll). A follow-up continues the same conversation (--resume). Claude may read, edit
and write files and run R, Python and Quarto; any other command only with "Let Claude run any
command" (the agent_any_command preference).

Claude ends its last message with a line `MOSAIC-SCRIPT: <path>` naming the script that makes
the plot (or `unknown`); the editor keeps it on the picture as found by Claude (sources.py).
`MOSAIC_CLAUDE` names the program to run instead of `claude` (the tests' stand-in).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

SCRIPT_LINE = re.compile(r"^\s*MOSAIC-SCRIPT:\s*(.+?)\s*$", re.M)

# What Claude may do without asking (it can't ask: it runs without a terminal)
READ_TOOLS = ["Read", "Glob", "Grep"]
EDIT_TOOLS = READ_TOOLS + ["Edit", "Write", "NotebookEdit", "TodoWrite"]
RUN_COMMANDS = ["Rscript", "R", "python", "python3", "quarto", "jupyter", "julia", "ls", "head", "wc", "file"]

SYSTEM = """You are working for the person through mosaic, an app that lays out multi-panel scientific \
figures from plots saved by scripts. They selected one placed plot and asked for something. mosaic \
keeps the plot linked to its file and reloads it by itself as soon as the file is written again, so \
to change the plot: edit the script that makes it, then run the script (or just the part that makes \
this plot) so it saves the plot again to the same path, in the same formats.

Rules:
- Change only what was asked. Keep the plot's output file names, formats and folder.
- Keep the plot's saved width and height unless asked, or unless a size problem is the request: \
mosaic places plots at true size, so the size in the script is the size in the figure.
- Run only what is needed to remake this plot. If that would mean running something slow \
(fitting models, reading large data), or deleting or overwriting anything other than the plot \
files, say so and stop instead of doing it, so the person can decide.
- No git commands that change anything.
- You run without a terminal: nobody can answer a question during the run. If something is \
unclear, stop and ask in your reply; the person can answer in a follow-up.
- Reply briefly: what you changed and whether the plot was saved again.
- End your final message with one line, exactly: MOSAIC-SCRIPT: <absolute path of the script \
that makes this plot> (or MOSAIC-SCRIPT: unknown)."""


def find_claude() -> str | None:
    """Claude Code's program: MOSAIC_CLAUDE, the PATH, or where its installers put it (an app
    started from the Finder or the Start menu has a short PATH)."""
    env = os.environ.get("MOSAIC_CLAUDE")
    if env:
        return env if os.path.exists(env) else shutil.which(env)
    found = shutil.which("claude")
    if found:
        return found
    home = os.path.expanduser("~")
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        cands = [os.path.join(home, ".local", "bin", "claude.exe"), os.path.join(appdata, "npm", "claude.cmd"),
                 os.path.join(home, ".claude", "local", "claude.exe")]
    else:
        cands = [os.path.join(home, ".local", "bin", "claude"), os.path.join(home, ".claude", "local", "claude"),
                 "/opt/homebrew/bin/claude", "/usr/local/bin/claude", os.path.join(home, ".npm-global", "bin", "claude"),
                 os.path.join(home, ".bun", "bin", "claude")]
    return next((c for c in cands if os.path.isfile(c) and os.access(c, os.X_OK)), None)


def tool_env(program: str) -> dict:
    """The environment Claude runs in: the PATH with where R, Quarto and the like usually are,
    and Claude's own folder (an app's PATH has none of them)."""
    env = dict(os.environ)
    extra = [os.path.dirname(program)]
    if sys.platform == "darwin":
        extra += ["/opt/homebrew/bin", "/usr/local/bin", "/Library/Frameworks/R.framework/Resources/bin",
                  "/Applications/quarto/bin", os.path.expanduser("~/.local/bin")]
    elif os.name != "nt":
        extra += ["/usr/local/bin", "/usr/bin", os.path.expanduser("~/.local/bin")]
    have = env.get("PATH", "").split(os.pathsep)
    env["PATH"] = os.pathsep.join(have + [d for d in extra if d and d not in have and os.path.isdir(d)])
    env.pop("CLAUDECODE", None)   # (mosaic started from inside a Claude Code session)
    return env


def allowed_tools(mode: str, any_command: bool) -> list[str]:
    if mode == "find":
        return list(READ_TOOLS)
    if any_command:
        return EDIT_TOOLS + ["Bash"]
    return EDIT_TOOLS + [f"Bash({c}:*)" for c in RUN_COMMANDS]


def work_dir(script: str | None, plots: list[str], doc_dir: str | None) -> str:
    """Where Claude starts: the project the script (else the plot) is in, else its folder."""
    from ..sources import _project_root
    home = os.path.abspath(os.path.expanduser("~"))
    for p in [script, *plots]:
        if p:
            d = os.path.dirname(os.path.abspath(p))
            proj = _project_root(d, home)
            return proj if proj and proj != home else d
    return doc_dir or home


def describe_tool(name: str, inp: dict) -> str:
    """One line for what a tool call does, as the panel shows it."""
    base = lambda k: os.path.basename(str(inp.get(k, "")))   # noqa: E731
    if name in ("Edit", "MultiEdit"):
        return f"Edited {base('file_path')}"
    if name == "Write":
        return f"Wrote {base('file_path')}"
    if name == "NotebookEdit":
        return f"Edited {base('notebook_path')}"
    if name == "Read":
        return f"Read {base('file_path')}"
    if name == "Bash":
        cmd = " ".join(str(inp.get("command", "")).split())
        return f"Ran {cmd[:117] + '…' if len(cmd) > 120 else cmd}"
    if name in ("Glob", "Grep"):
        return f"Searched for {inp.get('pattern', '')}"
    if name == "TodoWrite":
        return "Planned the steps"
    return name


def split_script(text: str) -> tuple[str, str | None]:
    """The reply without its MOSAIC-SCRIPT line, and the path it gives (None: none or unknown)."""
    found = None
    for m in SCRIPT_LINE.finditer(text or ""):
        v = m.group(1).strip().strip("`'\"")
        found = None if v.lower() in ("unknown", "none", "") else v
    return SCRIPT_LINE.sub("", text or "").rstrip(), found


def build_prompt(ctx: dict, request: str, mode: str) -> str:
    """The first message: the plot, its files, its script, its size in the figure, what Check
    found, and the request."""
    lines = [f"The plot: {ctx.get('name') or 'a placed plot'}"]
    if ctx.get("files"):
        lines.append("Its files (mosaic reloads them when they change): " + ", ".join(ctx["files"]))
    else:
        lines.append("It isn't linked to a file any more (only a copy is stored in the figure), so a new save "
                     "won't reach the figure; say so.")
    src, by = ctx.get("script"), ctx.get("script_by")
    if src and by == "you":
        lines.append(f"The script that makes it: {src}")
    elif src:
        lines.append(f"The script that makes it, as found before (not confirmed; check it): {src}")
    else:
        lines.append("The script that makes it isn't known: find it first (look for code that saves a file of "
                     "this name; the folders near the plot and the project are the likely places).")
        if ctx.get("guesses"):
            lines.append("Scripts that name the file: " + ", ".join(g["path"] for g in ctx["guesses"]))
    if ctx.get("size_mm"):
        w, h = ctx["size_mm"]
        lines.append(f"The plot file's own size: {w:.1f} × {h:.1f} mm.")
    if ctx.get("placed_mm"):
        w, h = ctx["placed_mm"]
        sc = ctx.get("scale_pct", 100)
        lines.append(f"Placed in the figure at {w:.1f} × {h:.1f} mm, " + ("true size (100%)." if abs(sc - 100) < 0.05 else
                     f"scaled to {sc:.1f}%, so its text and lines print at {sc:.1f}% of the sizes in the script."))
    if ctx.get("journal"):
        lines.append(f"The figure is for {ctx['journal']}.")
    if ctx.get("check"):
        lines.append("mosaic's Check found, for this plot:\n" + "\n".join(f"- {m}" for m in ctx["check"]))
    if mode == "find":
        lines.append("\nOnly find the script that makes this plot. Don't change or run anything. Say in one "
                     "sentence how you know.")
    else:
        lines.append(f"\nThe request: {request.strip()}")
    return "\n".join(lines)


class AgentRun:
    """One `claude -p` run, read as it goes. state(since) gives what happened after event `since`."""

    def __init__(self, cmd: list[str], cwd: str, env: dict, mode: str):
        self.id = uuid.uuid4().hex[:12]
        self.mode = mode
        self.events: list[dict] = []
        self.status = "running"      # running, done, error, stopped
        self.session_id: str | None = None
        self.script: str | None = None
        self.cost: float | None = None
        self.cwd = cwd
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)   # (a new step, or the end: agent_poll waits for it)
        self._stderr: list[str] = []
        self._replied = False
        kw: dict = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kw["start_new_session"] = True   # (Stop ends the R it started too)
        self.proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1, **kw)
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _add(self, kind: str, text: str) -> None:
        with self._lock:
            self.events.append({"kind": kind, "text": text, "t": time.time()})
            self._changed.notify_all()

    def _read_err(self) -> None:
        for line in self.proc.stderr:
            self._stderr.append(line)
            del self._stderr[:-40]

    def _read(self) -> None:
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            try:
                self._take(ev)
            except Exception as exc:   # noqa: BLE001 (an event of a shape not known: shown, not fatal)
                self._add("note", f"(couldn't read a step: {exc})")
        code = self.proc.wait()
        with self._lock:
            self._changed.notify_all()
            if self.status == "running":
                if code == 0 and self._replied:
                    self.status = "done"
                else:
                    self.status = "error"
                    said = "".join(self._stderr).strip()
                    self.events.append({"kind": "error", "t": time.time(),
                                        "text": said.splitlines()[-1] if said else f"Claude stopped (exit code {code})"})

    def _take(self, ev: dict) -> None:
        t = ev.get("type")
        if ev.get("session_id"):
            self.session_id = ev["session_id"]
        if t == "assistant":
            for c in ev.get("message", {}).get("content", []):
                if c.get("type") == "text" and c.get("text", "").strip():
                    text, script = split_script(c["text"])
                    if script:
                        self.script = script
                    if text.strip():
                        self._add("text", text)
                elif c.get("type") == "tool_use":
                    self._add("tool", describe_tool(c.get("name", ""), c.get("input") or {}))
        elif t == "user":
            for c in ev.get("message", {}).get("content", []):
                if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("is_error"):
                    body = c.get("content")
                    if isinstance(body, list):
                        body = " ".join(x.get("text", "") for x in body if isinstance(x, dict))
                    first = str(body or "").strip().splitlines()
                    self._add("note", f"That didn't work: {first[0][:200]}" if first else "That didn't work")
        elif t == "result":
            self._replied = True
            self.cost = ev.get("total_cost_usd")
            _, script = split_script(ev.get("result") or "")
            if script:
                self.script = script
            for d in ev.get("permission_denials") or []:
                name = d.get("tool_name", "")
                self._add("note", f"Not allowed: {describe_tool(name, d.get('tool_input') or {})}"
                          + (" (Settings ▸ Claude ▸ Let Claude run any command)" if name == "Bash" else ""))
            if ev.get("is_error"):
                with self._lock:
                    self.status = "error"
                self._add("error", str(ev.get("result") or ev.get("subtype") or "Claude stopped with an error"))

    def stop(self) -> None:
        with self._lock:
            if self.status != "running":
                return
            self.status = "stopped"
            self._changed.notify_all()
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True)
            else:
                os.killpg(self.proc.pid, signal.SIGTERM)
        except (OSError, subprocess.SubprocessError):
            self.proc.terminate()

    def state(self, since: int = 0, wait: float = 0.0) -> dict:
        """What happened after event `since`; wait: up to that many seconds for something to."""
        with self._lock:
            if wait > 0:
                self._changed.wait_for(lambda: len(self.events) > since or self.status != "running", timeout=wait)
            script = self.script
            if script and not os.path.isabs(script):
                script = os.path.normpath(os.path.join(self.cwd, script))
            return {"status": self.status, "events": self.events[since:], "next": len(self.events),
                    "session_id": self.session_id, "script": script, "cost": self.cost, "mode": self.mode}


def start(ctx: dict, request: str, mode: str = "edit", session_id: str | None = None,
          any_command: bool = False, model: str = "") -> AgentRun:
    """Start Claude on a plot. ctx: from api.agent_context. A session_id continues that
    conversation (the request alone is sent)."""
    program = find_claude()
    if not program:
        raise RuntimeError("Claude Code isn't installed (or mosaic can't find it)")
    prompt = request.strip() if session_id else build_prompt(ctx, request, mode)
    if prompt.startswith("-"):
        prompt = "The request: " + prompt   # (not taken for an option)
    cmd = [program, "-p", prompt, "--output-format", "stream-json", "--verbose",
           "--permission-mode", "acceptEdits", "--append-system-prompt", SYSTEM,
           "--allowedTools", *allowed_tools(mode, any_command)]
    if mode == "find":
        cmd += ["--disallowedTools", "Edit", "Write", "NotebookEdit", "Bash"]
    if session_id:
        cmd += ["--resume", session_id]
    if model:
        cmd += ["--model", model]
    cwd = ctx.get("cwd") or work_dir(ctx.get("script"), ctx.get("files") or [], ctx.get("doc_dir"))
    others = {os.path.dirname(p) for p in (ctx.get("files") or []) + ([ctx["script"]] if ctx.get("script") else [])}
    others = sorted(d for d in others if d and not (d == cwd or d.startswith(cwd.rstrip(os.sep) + os.sep)))
    if others:
        cmd += ["--add-dir", *others]
    return AgentRun(cmd, cwd, tool_env(program), mode)
