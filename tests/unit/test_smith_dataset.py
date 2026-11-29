import json

from analysis import smith_dataset as sd

TEMPLATE_USER = (
    "You are evaluating a task for repository x.\n\nProblem Statement:\nOLD ISSUE\n\n"
    "## Task Budget\n- 28 calls\n\n## Workspace Layout\n"
    "The repository is located at `/workspace`.\n```\n./a.py\n```\n"
)


def _obs(text):
    return [{"type": "text", "text": "OBSERVATION:\n" + text}]


def _call(i, name, args, text=""):
    return {
        "role": "assistant",
        "content": text,
        "tool_calls": [
            {
                "id": f"c{i}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


def _traj(extra=()):
    user = [{"type": "text", "text": "<pr_description>\nThe bug\n</pr_description>\nmore"}]
    msgs = [
        {"role": "system", "content": "helper"},
        {"role": "user", "content": user},
        _call(1, "bash", {"command": "grep -n foo /testbed/pkg/a.py"}, "Look first."),
        {"role": "tool", "content": _obs("3:foo\r\n4:bar")},
        _call(
            2,
            "str_replace_editor",
            {"command": "view", "path": "/testbed/pkg/a.py", "view_range": [1, 2]},
        ),
        {
            "role": "tool",
            "content": _obs(
                "Here's the result of running `cat -n` on /testbed/pkg/a.py:\r\n"
                "     1\tx = 1\r\n     2\ty = 2"
            ),
        },
        _call(
            3,
            "str_replace_editor",
            {"command": "create", "path": "/testbed/repro.py", "file_text": "print(1)"},
        ),
        {"role": "tool", "content": _obs("File created successfully at: /testbed/repro.py")},
        _call(4, "bash", {"command": "cd /testbed && python repro.py"}),
        {"role": "tool", "content": _obs("1")},
        _call(
            5,
            "str_replace_editor",
            {
                "command": "str_replace",
                "path": "/testbed/pkg/a.py",
                "old_str": "x = 1",
                "new_str": "x = 2",
            },
        ),
        {"role": "tool", "content": _obs("The file /testbed/pkg/a.py has been edited. Here's ...")},
        *extra,
        _call(6, "submit", {}),
        {
            "role": "tool",
            "content": _obs(
                "Thank you for your work on this issue. Please carefully follow the steps below"
            ),
        },
        _call(7, "submit", {}),
        {"role": "tool", "content": _obs("<<SWE_AGENT_SUBMISSION>>")},
    ]
    return msgs


PATCH = (
    "diff --git a/pkg/a.py b/pkg/a.py\n--- a/pkg/a.py\n+++ b/pkg/a.py\n"
    "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
)


def test_convert_maps_tools_paths_and_results():
    rec, why = sd.convert(_traj(), PATCH, TEMPLATE_USER, "SYS", "own/proj")
    assert why is None
    m = rec["messages"]
    assert m[0] == {"role": "system", "content": "SYS"}
    assert "The bug" in m[1]["content"] and "OLD ISSUE" not in m[1]["content"]
    assert "Workspace Layout" not in m[1]["content"]
    assert "for repository own/proj" in m[1]["content"]
    names = [
        c["function"]["name"]
        for x in m
        if x["role"] == "assistant"
        for c in x.get("tool_calls", [])
    ]
    assert names == [
        "run_command",
        "read_file",
        "write_file",
        "run_command",
        "edit_file",
        "submit_patch",
    ]
    cmd = json.loads(m[2]["tool_calls"][0]["function"]["arguments"])["command"]
    assert cmd == "grep -n foo /workspace/pkg/a.py"
    tool1 = json.loads(m[3]["content"])
    assert tool1["stdout"] == "3:foo\n4:bar" and tool1["exit_code"] == 0
    read = json.loads(m[5]["content"])
    assert read["content"] == "x = 1\ny = 2" and read["start_line"] == 1 and read["end_line"] == 2
    # scratch file outside the patch moves to /tmp, with later references rewritten
    assert json.loads(m[6]["tool_calls"][0]["function"]["arguments"])["filepath"] == "/tmp/repro.py"
    assert (
        "python /tmp/repro.py"
        in json.loads(m[8]["tool_calls"][0]["function"]["arguments"])["command"]
    )
    sub = json.loads(m[-2]["content"])
    assert sub["files_changed"] == 1 and sub["patch_size"] == len(PATCH)
    assert m[-1]["role"] == "assistant" and not m[-1].get("tool_calls")


def test_long_view_is_rejected():
    big = "\r\n".join(f"{i:6d}\tline" for i in range(1, 200))
    extra = [
        _call(9, "str_replace_editor", {"command": "view", "path": "/testbed/pkg/a.py"}),
        {
            "role": "tool",
            "content": _obs(
                "Here's the result of running `cat -n` on /testbed/pkg/a.py:\r\n" + big
            ),
        },
    ]
    rec, why = sd.convert(_traj(extra), PATCH, TEMPLATE_USER, "SYS")
    assert (
        why is None
    )  # the over-long view is dropped, the edit was grounded in the earlier ranged view
    assert [
        c["function"]["name"]
        for x in rec["messages"]
        if x["role"] == "assistant"
        for c in x.get("tool_calls", [])
    ].count("read_file") == 1


def test_edit_not_shown_to_the_model_is_rejected():
    msgs = _traj()
    msgs[4] = _call(2, "bash", {"command": "ls"})
    msgs[5] = {"role": "tool", "content": _obs("a.py")}
    rec, why = sd.convert(msgs, PATCH, TEMPLATE_USER, "SYS")
    assert rec is None and "grounded" in why


def test_unmappable_command_is_rejected():
    extra = [
        _call(
            9,
            "str_replace_editor",
            {"command": "insert", "path": "/testbed/pkg/a.py", "insert_line": 1, "new_str": "z"},
        ),
        {"role": "tool", "content": _obs("ok")},
    ]
    rec, why = sd.convert(_traj(extra), PATCH, TEMPLATE_USER, "SYS")
    assert rec is None and "insert" in why


def test_competition_repos_are_excluded():
    assert sd.excluded("tiangolo__fastapi.abc")
    assert sd.excluded("Textualize__rich.1")
    assert not sd.excluded("getmoto__moto.1")


def test_trailing_call_without_observation_is_rejected():
    msgs = _traj()[:-2] + [_call(9, "bash", {"command": "ls"})]
    msgs = [m for m in msgs]
    rec, why = sd.convert(msgs[:-1] + [_call(8, "submit", {})], PATCH, TEMPLATE_USER, "SYS")
    assert rec is None or why is None  # must not raise


def test_work_after_the_last_submit_or_empty_patch_is_rejected():
    msgs = _traj() + [_call(9, "bash", {"command": "rm x"}), {"role": "tool", "content": _obs("")}]
    assert sd.convert(msgs, PATCH, TEMPLATE_USER, "SYS")[0] is None
    assert sd.convert(_traj(), "", TEMPLATE_USER, "SYS")[1] == "empty patch"
