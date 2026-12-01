"""The script that makes a plot (sources.py) and Claude working on it (app/claude.py), with a
stand-in for Claude Code that edits a script, "runs" it and names it."""
import json
import os
import stat
import sys
import textwrap
import time

import pytest

from mosaic import docfile, sources
from mosaic.app import claude


def _project(tmp_path):
    proj = tmp_path / "proj"
    (proj / "R").mkdir(parents=True)
    (proj / "figures").mkdir()
    (proj / ".git").mkdir()
    (proj / "R" / "plots.R").write_text('p <- ggplot(d)\nggsave("figures/fig2b.pdf", p, width = 89, units = "mm")\n')
    (proj / "R" / "other.R").write_text('ggsave(paste0("figures/", "fig2b", ".png"))\n')
    (proj / "R" / "unrelated.R").write_text("x <- 1\n")
    (proj / "renv").mkdir()
    (proj / "renv" / "copy.R").write_text('ggsave("fig2b.pdf")\n')   # (a folder never searched)
    plot = proj / "figures" / "fig2b.pdf"
    plot.write_bytes(b"%PDF-1.4\n")
    return proj, plot


def test_guess_scripts_ranks_whole_file_name_first(tmp_path):
    proj, plot = _project(tmp_path)
    got = sources.guess_scripts([str(plot)])
    paths = [g["path"] for g in got]
    assert paths[0] == str(proj / "R" / "plots.R") and got[0]["score"] == 3 and "fig2b.pdf" in got[0]["why"]
    assert str(proj / "R" / "other.R") in paths
    assert str(proj / "R" / "unrelated.R") not in paths
    assert not any("renv" in p for p in paths)


def test_search_roots_stay_in_the_project(tmp_path):
    proj, plot = _project(tmp_path)
    assert sources.search_roots([str(plot)]) == [str(proj)]


def test_source_saved_relative_and_found_after_a_move(tmp_path):
    proj, _ = _project(tmp_path)
    script = str(proj / "R" / "plots.R")
    asset = {"source": sources.make_source(script)}
    sources.add_relative(asset, str(proj))
    assert asset["source"]["rel"] == os.path.join("R", "plots.R")
    moved = tmp_path / "moved"
    os.rename(proj, moved)
    assert sources.resolve_source(asset, str(moved)) == str(moved / "R" / "plots.R")
    assert sources.resolve_source(asset, None) is None


def test_document_for_save_adds_the_relative_path(tmp_path):
    proj, _ = _project(tmp_path)
    from mosaic.model import new_document
    doc = new_document()
    doc["assets"]["as_1"] = {"name": "fig2b.pdf", "primary": "pdf", "size_pt": [10, 10], "variants": {},
                             "source": {"path": str(proj / "R" / "plots.R"), "by": "you"}}
    out = docfile.prepared(doc, str(proj / "fig.mff"), prune=False)
    assert out["assets"]["as_1"]["source"]["rel"] == os.path.join("R", "plots.R")


def test_split_script_line():
    text, script = claude.split_script("Changed the axis text to 7 pt.\n\nMOSAIC-SCRIPT: `/a/plots.R`\n")
    assert text == "Changed the axis text to 7 pt." and script == "/a/plots.R"
    assert claude.split_script("Couldn't find it.\nMOSAIC-SCRIPT: unknown")[1] is None


def test_prompt_says_what_mosaic_knows():
    ctx = {"name": "fig2b.pdf", "files": ["/p/figures/fig2b.pdf"], "script": None, "guesses": [{"path": "/p/R/plots.R"}],
           "size_mm": [120, 80], "placed_mm": [89, 59.3], "scale_pct": 74.2, "journal": "Nature",
           "check": ["fig2b.pdf: text 4.5 pt, below Nature's 5 pt"]}
    p = claude.build_prompt(ctx, "make the text bigger", "edit")
    for bit in ("/p/figures/fig2b.pdf", "isn't known", "/p/R/plots.R", "74.2%", "Nature", "below Nature's 5 pt",
                "The request: make the text bigger"):
        assert bit in p
    assert "Don't change or run anything" in claude.build_prompt(ctx, "", "find")


def test_allowed_tools():
    assert "Bash" not in " ".join(claude.allowed_tools("find", True))
    assert "Bash(Rscript:*)" in claude.allowed_tools("edit", False)
    assert "Bash" in claude.allowed_tools("edit", True)


FAKE = r'''
import json, os, sys
args = sys.argv[1:]
prompt = args[args.index("-p") + 1]
out = lambda e: print(json.dumps(e), flush=True)
sid = "sess-" + ("2" if "--resume" in args else "1")
out({"type": "system", "subtype": "init", "session_id": sid, "cwd": os.getcwd()})
with open(os.path.join(os.getcwd(), "args.json"), "w") as fh:
    json.dump(args, fh)
script = os.path.join(os.getcwd(), "R", "plots.R")
out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": script}}]}})
with open(script, "a") as fh:
    fh.write("# bigger text\n")
out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "Rscript R/plots.R"}}]}})
with open(os.path.join(os.getcwd(), "figures", "fig2b.pdf"), "ab") as fh:
    fh.write(b"% again\n")
out({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True, "content": "Error in library(x)\nmore"}]}})
reply = "Made the text 7 pt and saved the plot again.\nMOSAIC-SCRIPT: R/plots.R"
out({"type": "assistant", "message": {"content": [{"type": "text", "text": reply}]}})
out({"type": "result", "subtype": "success", "is_error": False, "result": reply, "session_id": sid, "total_cost_usd": 0.0123,
     "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "rm -rf data"}}]})
'''


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    if os.name == "nt":
        prog = tmp_path / "claude.bat"
        script = tmp_path / "fake_claude.py"
        script.write_text(FAKE)
        prog.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        prog = tmp_path / "claude"
        prog.write_text(f"#!{sys.executable}\n" + FAKE)
        prog.chmod(prog.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("MOSAIC_CLAUDE", str(prog))
    return prog


def _wait(run, timeout=20):
    end = time.time() + timeout
    while run.state()["status"] == "running" and time.time() < end:
        time.sleep(0.05)
    return run.state()


def test_a_run_from_start_to_end(tmp_path, fake_claude):
    proj, plot = _project(tmp_path)
    assert claude.find_claude() == str(fake_claude)
    ctx = {"name": "fig2b.pdf", "files": [str(plot)], "script": None}
    run = claude.start(ctx, "make the text 7 pt")
    st = _wait(run)
    assert st["status"] == "done", st
    assert run.cwd == str(proj)   # (the project, found by its .git)
    kinds = [(e["kind"], e["text"]) for e in st["events"]]
    assert ("tool", "Edited plots.R") in kinds and ("tool", "Ran Rscript R/plots.R") in kinds
    assert ("note", "That didn't work: Error in library(x)") in kinds
    assert ("text", "Made the text 7 pt and saved the plot again.") in kinds
    assert any(k == "note" and "Not allowed: Ran rm -rf data" in t for k, t in kinds)
    assert st["script"] == str(proj / "R" / "plots.R")   # (relative to where it ran)
    assert st["session_id"] == "sess-1" and st["cost"] == pytest.approx(0.0123)
    args = json.loads((proj / "args.json").read_text())
    assert "--resume" not in args and "Bash(Rscript:*)" in args and "acceptEdits" in args
    # A follow-up continues the conversation with the request alone
    run2 = claude.start(ctx, "-and the title too", session_id="sess-1")
    assert _wait(run2)["session_id"] == "sess-2"
    args = json.loads((proj / "args.json").read_text())
    assert args[args.index("--resume") + 1] == "sess-1"
    assert args[args.index("-p") + 1] == "The request: -and the title too"


def test_stop(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("(a POSIX stand-in)")
    prog = tmp_path / "claude"
    prog.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    prog.chmod(prog.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("MOSAIC_CLAUDE", str(prog))
    run = claude.start({"files": [], "cwd": str(tmp_path)}, "x")
    run.stop()
    run.proc.wait(timeout=10)
    assert run.state()["status"] == "stopped"


def test_api_context(tmp_path):
    from mosaic.app.api import Api
    from mosaic.model import new_document
    proj, plot = _project(tmp_path)
    doc = new_document()
    doc["assets"]["as_1"] = {"name": "fig2b.pdf", "primary": "pdf", "size_pt": [200, 100],
                             "variants": {"pdf": {"src": str(plot), "kind": "pdf"}}}
    doc["pages"][0]["items"].append({"id": "it_1", "type": "picture", "asset": "as_1", "frame": [0, 0, 100, 50],
                                     "crop": [0, 0, 0, 0]})
    api = Api.__new__(Api)   # (no windows or preferences needed)
    ctx = api._agent_context(doc, 0, "it_1", None)
    assert ctx["files"] == [str(plot)] and ctx["script"] is None
    assert ctx["guesses"][0]["path"] == str(proj / "R" / "plots.R")
    assert ctx["scale_pct"] == pytest.approx(50)
    assert ctx["placed_mm"][0] == pytest.approx(100 * 25.4 / 72)
