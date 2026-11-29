"""Convert SWE-smith trajectories (SWE-agent + Claude, MIT) into our harness's tool format.

External data, not competition data: rules 4b do not apply, but nothing here is committed.
`train.jsonl` stays local. Needs `pyarrow`, which is not a project dependency (scratch venv).
Only the resolved rows of the `tool` split are used.

  python -m analysis.smith_dataset OUT_DIR TEMPLATE_JSONL SHARD.parquet [...]
      [--max N] [--per-repo N] [--per-instance N]

TEMPLATE_JSONL is a teacher `train.jsonl` (docs/research/teacher-traces.md): its first record
gives the system prompt, the user-message layout and the tool schemas, so the converted records
look like what the harness sends. Lossy on purpose (docs/research/external-data.md): exit codes,
`write_file` results and edit diffs are rebuilt, not recorded.
"""

from __future__ import annotations

import difflib
import json
import re
import sys
import zlib
from collections import Counter
from pathlib import Path

MAX_CALLS = 20
MAX_CHARS = 30_000  # about 9k tokens: the trainer's cap
MAX_STDOUT = 5_000  # run_command output cap
MAX_VIEW_LINES, MAX_VIEW_CHARS = 150, 10_000  # read_file caps
COMPETITION_REPOS = {"fastapi", "rich", "requests", "httpx"}


def excluded(instance_id: str) -> bool:
    repo = instance_id.split(".")[0].split("__")[-1].lower()
    return repo in COMPETITION_REPOS


def _text(content) -> str:
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content)
    return (content or "").replace("\r\n", "\n")


def _obs(m: dict) -> str:
    t = _text(m.get("content"))
    return t.removeprefix("OBSERVATION:\n").removeprefix("OBSERVATION:")


def _patch_files(patch: str) -> set[str]:
    return set(re.findall(r"^\+\+\+ b/(\S+)", patch, re.M))


def _rel(path: str) -> str:
    return path.removeprefix("/testbed/")


def _user_message(template_user: str, issue: str, repo: str) -> str:
    template_user = re.sub(
        r"(for repository )\S+",
        lambda m: m.group(1) + (repo or "the repository"),
        template_user,
        count=1,
    )
    head, _, rest = template_user.partition("Problem Statement:\n")
    _, _, budget = rest.partition("\n\n## Task Budget")
    budget = budget.split("\n\n## Workspace Layout")[0]
    return f"{head}Problem Statement:\n{issue}\n\n## Task Budget{budget}\n"


def _parse_view(obs: str) -> tuple[list[str], int | None, int | None] | None:
    lines, nums = [], []
    for ln in obs.split("\n")[1:]:
        m = re.match(r"\s*(\d+)(?:\t(.*))?$", ln)  # a last blank line loses its tab
        if not m:
            return None
        nums.append(int(m.group(1)))
        lines.append(m.group(2) or "")
    return (lines, nums[0], nums[-1]) if nums else None


def convert(msgs: list[dict], patch: str, template_user: str, system: str, repo: str = ""):
    """Return (record, None) or (None, reason)."""
    um = re.search(r"<pr_description>\n(.*?)\n</pr_description>", _text(msgs[1]["content"]), re.S)
    if not um:
        return None, "no pr_description"
    turns = [  # the final submit has no observation in some runs
        (m, msgs[i + 1] if i + 1 < len(msgs) else {"content": ""})
        for i, m in enumerate(msgs)
        if m["role"] == "assistant" and m.get("tool_calls")
    ]
    if any(len(a["tool_calls"]) != 1 for a, _ in turns):
        return None, "parallel calls"
    parsed = [
        (
            a,
            json.loads(a["tool_calls"][0]["function"]["arguments"]),
            a["tool_calls"][0]["function"]["name"],
            o,
        )
        for a, o in turns
    ]
    in_patch = _patch_files(patch)
    tmp = {  # scratch files the fix does not keep move to /tmp, out of the patch
        _rel(a["path"]): "/tmp/" + Path(a["path"]).name
        for _, a, n, _ in parsed
        if n == "str_replace_editor"
        and a.get("command") == "create"
        and _rel(a["path"]) not in in_patch
    }

    def fix(s: str, cmd: bool = False) -> str:
        for rel, new in tmp.items():
            s = s.replace("/testbed/" + rel, new)
            if cmd:
                s = re.sub(r"(?<![\w/.\-])" + re.escape(rel) + r"(?![\w.\-])", new, s)
        return s.replace("/testbed", "/workspace")

    def path(p: str) -> str:
        p = fix(p)
        return p.removeprefix("/workspace/")

    out: list[dict] = [
        {"role": "system", "content": system},
        {"role": "user", "content": _user_message(template_user, um.group(1), repo)},
    ]
    last_submit = len(parsed) - 1
    if not parsed or parsed[-1][2] != "submit":
        return None, "no submit"
    if not in_patch:
        return None, "empty patch"
    k = 0
    seen = ""  # everything the model has been shown or wrote so far
    for i, (_a, args, name, o) in enumerate(parsed):
        obs = fix(_obs(o))
        if name == "submit":
            if i != last_submit:
                continue
            call, res = (
                "submit_patch",
                {"status": "ok", "patch_size": len(patch), "files_changed": len(in_patch)},
            )
            call_args: dict = {}
        elif name == "bash":
            cmd = fix(args["command"], cmd=True)
            call, call_args = "run_command", {"command": cmd}
            if "Traceback (most recent call last)" in obs:
                res = {"status": "ok", "stdout": "", "stderr": obs[-MAX_STDOUT:], "exit_code": 1}
            else:
                res = {"status": "ok", "stdout": obs[:MAX_STDOUT], "stderr": "", "exit_code": 0}
        elif name == "str_replace_editor":
            c = args.get("command")
            p = path(args["path"])
            if c == "view":
                if obs.startswith("Here's the files and directories"):
                    call = "run_command"
                    call_args = {
                        "command": f"find {fix(args['path'])} -maxdepth 2 -not -path '*/.*'"
                    }
                    res = {
                        "status": "ok",
                        "stdout": "\n".join(obs.split("\n")[1:])[:MAX_STDOUT],
                        "stderr": "",
                        "exit_code": 0,
                    }
                else:
                    v = _parse_view(obs)
                    if (
                        v is None
                    ):  # abbreviated or invalid view: drop the pair, the edit check below
                        continue  # still requires every edit to be grounded in what the model saw
                    lines, s, e = v
                    body = "\n".join(lines)
                    if len(lines) > MAX_VIEW_LINES or len(body) > MAX_VIEW_CHARS:
                        continue
                    call = "read_file"
                    call_args = {"filepath": p, "start_line": s, "end_line": e}
                    res = {
                        "status": "ok",
                        "filepath": p,
                        "content": body,
                        "start_line": s,
                        "end_line": e,
                        "is_truncated": False,
                    }
            elif c == "str_replace":
                if "No replacement was performed" in obs or "did not appear" in obs:
                    continue  # a refused edit: drop the pair
                old, new = fix(args["old_str"]), fix(args.get("new_str") or "")
                call = "edit_file"
                call_args = {"filepath": p, "old_string": old, "new_string": new}
                diff = "".join(
                    difflib.unified_diff(
                        old.splitlines(True), new.splitlines(True), f"a/{p}", f"b/{p}"
                    )
                )
                res = {
                    "status": "ok",
                    "filepath": p,
                    "occurrences": 1,
                    "strategy": "exact",
                    "diff": diff,
                    "is_truncated": False,
                }
            elif c == "create":
                content = fix(args["file_text"])
                call = "write_file"
                call_args = {
                    "filepath": p if not path(args["path"]).startswith("/") else path(args["path"]),
                    "content": content,
                }
                res = {
                    "status": "ok",
                    "filepath": call_args["filepath"],
                    "bytes": len(content.encode()),
                }
            else:
                return None, f"editor command {c}"
        else:
            return None, f"tool {name}"
        if call == "edit_file" and call_args["filepath"].startswith("/tmp/") is False:
            if call_args["old_string"] not in seen:
                return None, "edit not grounded in what was shown"
        seen += "\n".join(str(v) for v in res.values())
        seen += "\n" + call_args.get("content", "") + "\n" + call_args.get("new_string", "")
        turn: dict = {  # no narration: the chat template drops text that sits beside a tool call
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"call_{k}",
                    "type": "function",
                    "function": {"name": call, "arguments": json.dumps(call_args)},
                }
            ],
        }
        out += [turn, {"role": "tool", "tool_call_id": f"call_{k}", "content": json.dumps(res)}]
        k += 1
    out.append({"role": "assistant", "content": "Done."})
    names = [t["tool_calls"][0]["function"] for t in out if t.get("tool_calls")]
    if len(names) > MAX_CALLS:
        return None, "over the call limit"
    if not any(n["name"] == "edit_file" for n in names):
        return None, "no edit_file"
    run = 1
    for x, y in zip(names, names[1:], strict=False):
        run = run + 1 if x == y else 1
        if run >= 3:
            return None, "repeated call loop"
    if sum(len(str(m.get("content"))) + len(str(m.get("tool_calls"))) for m in out) > MAX_CHARS:
        return None, "too long"
    return {"messages": out, "meta": {"calls": len(names)}}, None


def build(shards, template: dict, max_n: int, per_repo: int, per_instance: int = 1):
    import pyarrow.parquet as pq

    sysmsg, usermsg = template["messages"][0]["content"], template["messages"][1]["content"]
    kept, stats, seen, repos = [], Counter(), Counter(), Counter()
    for sh in shards:
        for batch in pq.ParquetFile(sh).iter_batches(batch_size=100):
            for r in batch.to_pylist():
                stats["rows"] += 1
                iid = r["instance_id"]
                if not r["resolved"]:
                    continue
                stats["resolved"] += 1
                if excluded(iid):
                    stats["dropped: competition repo"] += 1
                    continue
                repo = iid.split(".")[0]
                if seen[iid] >= per_instance or repos[repo] >= per_repo:
                    stats["dropped: duplicate or repo cap"] += 1
                    continue
                try:
                    rec, why = convert(
                        json.loads(r["messages"]),
                        r["patch"],
                        usermsg,
                        sysmsg,
                        iid.split(".")[0].replace("__", "/"),
                    )
                except (KeyError, TypeError, ValueError):
                    rec, why = None, "malformed call arguments"
                if rec is None:
                    stats[f"dropped: {why}"] += 1
                    continue
                seen[iid] += 1
                repos[repo] += 1
                rec.update(id=iid, tools=template["tools"])
                rec["meta"].update(
                    repo=repo,
                    split="val" if zlib.crc32(repo.encode()) % 10 == 0 else "train",
                    source="smith",
                )  # whole repos held out
                kept.append(rec)
                if len(kept) >= max_n:
                    stats["kept"] = len(kept)
                    return kept, dict(stats), repos
    stats["kept"] = len(kept)
    return kept, dict(stats), repos


def main(argv: list[str]) -> int:
    opts = {"--max": 1000, "--per-repo": 40, "--per-instance": 1}
    for flag in opts:
        if flag in argv:
            i = argv.index(flag)
            opts[flag] = int(argv[i + 1])
            argv = argv[:i] + argv[i + 2 :]
    out = Path(argv[1])
    out.mkdir(parents=True, exist_ok=True)
    template = json.loads(Path(argv[2]).open().readline())
    kept, stats, repos = build(
        argv[3:], template, opts["--max"], opts["--per-repo"], opts["--per-instance"]
    )
    with (out / "train.jsonl").open("w") as fh:
        for r in kept:
            fh.write(json.dumps(r) + "\n")
    stats["repos"] = len(repos)
    (out / "stats.json").write_text(json.dumps(stats, indent=1))
    print(json.dumps(stats, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
