"""A stand-in for Claude Code for the editor self-test (api.selftest_agent): reads the plot's file
from the prompt, "edits" its script (writes make_<plot>.R beside it) and saves the plot again,
wider, as `claude -p --output-format stream-json` would report it. Never used outside the tests."""
import json
import os
import re
import sys

args = sys.argv[1:]
prompt = args[args.index("-p") + 1] if "-p" in args else ""
out = lambda e: print(json.dumps(e), flush=True)   # noqa: E731
sid = "selftest-session"
out({"type": "system", "subtype": "init", "session_id": sid, "cwd": os.getcwd()})
m = re.search(r"Its files \(mosaic reloads them when they change\): ([^\n,]+)", prompt)
if "--resume" in args or not m:
    reply = "Nothing more to change.\nMOSAIC-SCRIPT: unknown"
else:
    plot = m.group(1).strip()
    script = os.path.join(os.path.dirname(plot), "make_" + os.path.splitext(os.path.basename(plot))[0] + ".R")
    out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": script}}]}})
    with open(script, "w") as fh:
        fh.write(f'ggsave("{os.path.basename(plot)}", width = 130, units = "pt")\n')
    out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
                                                       "input": {"command": f"Rscript {os.path.basename(script)}"}}]}})
    if "Only find the script" not in prompt:
        with open(plot, "w") as fh:
            fh.write('<svg xmlns="http://www.w3.org/2000/svg" width="130pt" height="50pt" viewBox="0 0 130 50">'
                     '<rect x="5" y="5" width="120" height="30" fill="#993333"/></svg>')
    reply = f"Made it wider and saved the plot again.\nMOSAIC-SCRIPT: {script}"
out({"type": "assistant", "message": {"content": [{"type": "text", "text": reply}]}})
out({"type": "result", "subtype": "success", "is_error": False, "result": reply, "session_id": sid, "total_cost_usd": 0.01})
