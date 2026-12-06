from types import SimpleNamespace

import pytest

from atg.agent import READ_ONLY_TOOLS, AgentSettings
from atg.anthropic_provider import AnthropicError, AnthropicProvider, price
from atg.loop import CUT_OFF, LoopAgent, LoopDiagnoser, LoopPlanner, ToolCall, Turn
from atg.tools import ToolBox, ToolSpec


# --- tools ---------------------------------------------------------------------------

@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    (root / "src" / "api").mkdir(parents=True)
    (root / "src" / "api" / "PetTest.java").write_text("class PetTest {\n  int a = 1;\n  int b = 1;\n}\n",
                                                        encoding="utf-8")
    (root / "target").mkdir()
    (root / "target" / "Junk.java").write_text("class Junk {}", encoding="utf-8")
    return root


def call(box, name, **tool_input):
    return box.run("c1", name, tool_input)


def test_read_numbers_lines_and_pages_long_files(project):
    box = ToolBox(project, READ_ONLY_TOOLS)

    assert call(box, "Read", file_path="src/api/PetTest.java").text.splitlines()[1] == "2\t  int a = 1;"
    paged = call(box, "Read", file_path="src/api/PetTest.java", offset=2, limit=1).text
    assert paged.startswith("2\t  int a = 1;") and "read on with offset 3" in paged


def test_write_creates_folders_and_edit_needs_a_unique_match(project):
    box = ToolBox(project, ("Read", "Write", "Edit"))

    assert call(box, "Write", file_path="src/api/new/A.java", content="class A {}\n").text.startswith("Created")
    ambiguous = call(box, "Edit", file_path="src/api/PetTest.java", old_string="= 1", new_string="= 2")
    assert ambiguous.is_error and "occurs 2 times" in ambiguous.text
    assert not call(box, "Edit", file_path="src/api/PetTest.java", old_string="= 1", new_string="= 2",
                    replace_all=True).is_error
    assert "a = 2" in (project / "src/api/PetTest.java").read_text(encoding="utf-8")
    assert call(box, "Edit", file_path="src/api/PetTest.java", old_string="nope", new_string="x").is_error


def test_glob_and_grep_search_the_project_but_not_build_output(project):
    box = ToolBox(project, READ_ONLY_TOOLS)

    assert call(box, "Glob", pattern="**/*.java").text == "src/api/PetTest.java"
    assert call(box, "Grep", pattern="int b", output_mode="content").text == "src/api/PetTest.java:3:  int b = 1;"
    assert call(box, "Grep", pattern="class", glob="*.java").text == "src/api/PetTest.java"


@pytest.mark.parametrize("name, tool_input, message", [
    ("Write", {"file_path": "../outside.txt", "content": "x"}, "Only files inside"),
    ("Glob", {"pattern": "../**/*"}, "stay inside the project"),
    ("Bash", {"command": "mvn test && del /q *"}, "only single `mvn ...` commands"),
    ("Bash", {"command": "rm -rf src"}, "only single `mvn ...` commands"),
    ("Write", {"file_path": "A.java"}, "needs content"),
    ("Read", {"file_path": "A.java", "offset": "3"}, "offset must be of type integer"),
    ("Delete", {"file_path": "A.java"}, "not available"),
])
def test_calls_outside_the_rules_are_refused_and_not_run(project, name, tool_input, message):
    box = ToolBox(project, ("Read", "Write", "Edit", "Glob", "Grep", "Bash"))

    result = box.run("c1", name, tool_input)

    assert result.is_error and message in result.text
    assert not (project.parent / "outside.txt").exists() and (project / "src").exists()


def test_read_only_sessions_cannot_write(project):
    result = call(ToolBox(project, READ_ONLY_TOOLS), "Write", file_path="A.java", content="x")

    assert result.is_error and not (project / "A.java").exists()


def test_maven_runs_in_the_project_root(project, monkeypatch):
    seen = {}

    def fake_run(command, **kwargs):
        seen.update(command=command, cwd=kwargs["cwd"])
        return SimpleNamespace(returncode=1, stdout="[ERROR] x\n", stderr="")
    monkeypatch.setattr("atg.tools.subprocess.run", fake_run)

    result = call(ToolBox(project, ("Bash",)), "Bash", command=f'cd "{project.resolve()}" && mvn -q test-compile')

    assert seen == {"command": "mvn -q test-compile", "cwd": project.resolve()}
    assert result.text == "Exit code 1\n[ERROR] x"


# --- the loop ---------------------------------------------------------------------------

class ScriptedProvider:
    """Answers each `send` with the next scripted turn and records what it was sent."""

    def __init__(self, *turns):
        self.turns, self.sent, self.started = list(turns), [], []

    def conversation(self, system, tools, settings):
        self.started.append((system, [t.name for t in tools], settings))
        return self

    def send(self, text, results):
        self.sent.append((text, [(r.call_id, r.text, r.is_error) for r in results]))
        return self.turns.pop(0)


def test_session_runs_tool_calls_until_the_model_ends(project):
    provider = ScriptedProvider(
        Turn("I'll write it.", [ToolCall("t1", "Write", {"file_path": "A.java", "content": "class A {}"})],
             "tool_use", 0.10),
        Turn("SCENARIOS\nSCN-1 -> A#a", [], "end", 0.05))
    session = LoopAgent(provider).start("system", project)

    result = session.run("write tests")

    assert (project / "A.java").read_text(encoding="utf-8") == "class A {}"
    assert result.text == "SCENARIOS\nSCN-1 -> A#a" and result.cost_usd == pytest.approx(0.15)
    assert provider.sent[1][1] == [("t1", "Created A.java (1 lines)", False)]
    assert provider.started[0][1] == ["Read", "Glob", "Grep", "Write", "Edit", "Bash"]


def test_cut_off_calls_are_not_run_and_the_model_is_told(project):
    provider = ScriptedProvider(
        Turn("", [ToolCall("t1", "Write", {"file_path": "A.java", "content": "class A {"})], "max_tokens", 0.3),
        Turn("done", [], "end", 0.01))

    LoopAgent(provider).start("system", project).run("go")

    assert not (project / "A.java").exists()
    assert provider.sent[1][1] == [("t1", CUT_OFF, True)]


def test_session_stops_at_its_budget_and_a_follow_up_answers_the_open_calls(project):
    read = ToolCall("t1", "Read", {"file_path": "src/api/PetTest.java"})
    provider = ScriptedProvider(Turn("reading", [read], "tool_use", 0.6),
                                Turn("fixed", [], "end", 0.1))
    session = LoopAgent(provider, AgentSettings(max_budget_usd=0.5)).start("system", project)

    first = session.run("go")
    second = session.follow_up("The project does not compile.")

    assert (first.text, first.cost_usd) == ("reading", 0.6)
    assert provider.sent[1][0] == "The project does not compile."
    assert provider.sent[1][1][0][0] == "t1" and provider.sent[1][1][0][2] is True
    assert (second.text, second.cost_usd) == ("fixed", 0.1)


def test_session_stops_at_its_turn_limit(project):
    read = ToolCall("t1", "Read", {"file_path": "src/api/PetTest.java"})
    provider = ScriptedProvider(*[Turn("", [read], "tool_use", 0.01) for _ in range(5)])

    LoopAgent(provider, AgentSettings(max_turns=3)).start("system", project).run("go")

    assert len(provider.sent) == 3


def test_diagnoser_is_read_only_and_planner_has_no_tools(project):
    provider = ScriptedProvider(Turn("SCN-1: api-bug - x", [], "end", 0.02), Turn("{}", [], "end", 0.01))

    assert LoopDiagnoser(provider, "diagnose").diagnose(project, "pet", "input") == ("SCN-1: api-bug - x", 0.02)
    assert LoopPlanner(provider, "plan").propose("input") == ("{}", 0.01)
    assert [tools for _, tools, _ in provider.started] == [list(READ_ONLY_TOOLS), []]


# --- the Anthropic adapter ------------------------------------------------------------------

class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.message


class FakeClient:
    def __init__(self, *messages):
        self.messages, self.requests = list(messages), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **request):
        self.requests.append({**request, "messages": [dict(m) for m in request["messages"]]})
        return FakeStream(self.messages.pop(0))


def message(*content, stop="end_turn", model="claude-sonnet-5-5", **usage):
    counts = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
              "cache_read_input_tokens": 0, **usage}
    return SimpleNamespace(content=list(content), stop_reason=stop, model=model, usage=SimpleNamespace(**counts))


def block(type_, **fields):
    return SimpleNamespace(type=type_, **fields)


def test_anthropic_conversation_sends_tools_caching_effort_and_returns_results_first():
    client = FakeClient(
        message(block("thinking", thinking=""), block("text", text="reading"),
                block("tool_use", id="tu1", name="Read", input={"file_path": "A.java"}),
                stop="tool_use", input_tokens=1000, output_tokens=200, cache_creation_input_tokens=4000),
        message(block("text", text="done"), cache_read_input_tokens=5000, output_tokens=100))
    tools = [ToolSpec("Read", "read", {"type": "object", "properties": {}, "required": []})]
    conversation = AnthropicProvider(client).conversation("system", tools, AgentSettings(effort="medium"))

    first = conversation.send("go", [])
    from atg.tools import ToolResult
    second = conversation.send(None, [ToolResult("tu1", "1\tclass A", False)])

    request = client.requests[0]
    assert (request["model"], request["system"], request["output_config"]) == (
        "claude-sonnet-5-5", "system", {"effort": "medium"})
    assert request["cache_control"] == {"type": "ephemeral"} and request["thinking"] == {"type": "adaptive"}
    assert request["tools"][0]["name"] == "Read" and request["tools"][0]["eager_input_streaming"] is True
    assert (first.text, first.stop, first.calls) == ("reading", "tool_use",
                                                     [ToolCall("tu1", "Read", {"file_path": "A.java"})])
    assert first.cost_usd == pytest.approx((1000 * 2 + 4000 * 2 * 1.25 + 200 * 10) / 1e6)
    replay = client.requests[1]["messages"]
    assert [m["role"] for m in replay] == ["user", "assistant", "user"]
    assert replay[1]["content"][0].type == "thinking"  # thinking blocks go back unchanged
    assert replay[2]["content"] == [{"type": "tool_result", "tool_use_id": "tu1", "content": "1\tclass A",
                                     "is_error": False}]
    assert (second.text, second.stop) == ("done", "end")
    assert second.cost_usd == pytest.approx((5000 * 0.10 + 100 * 10) / 1e6)


def test_a_planning_conversation_sends_no_tools_and_unknown_models_are_refused():
    client = FakeClient(message(block("text", text="{}")))

    AnthropicProvider(client).conversation("plan", [], AgentSettings()).send("input", [])

    assert "tools" not in client.requests[0]
    with pytest.raises(AnthropicError, match="no price known"):
        AnthropicProvider(client).conversation("x", [], AgentSettings(model="claude-unknown"))
    assert price("claude-haiku-5-5", SimpleNamespace(input_tokens=1_000_000, output_tokens=0)) == pytest.approx(0.10)


def test_a_cancel_stops_the_session_after_the_running_tools_without_another_model_call(tmp_path):
    from atg.progress import Cancelled, Progress

    progress = Progress()
    (tmp_path / "a.txt").write_text("hi", encoding="utf-8")
    provider = ScriptedProvider(Turn("", [ToolCall("1", "Read", {"file_path": "a.txt"})], "tool_use", 0.1),
                                Turn("never sent", [], "end", 0.1))

    session = LoopAgent(provider, AgentSettings(), progress).start("system", tmp_path)
    original = session.tools.run

    def run_then_cancel(*args):
        result = original(*args)
        progress.cancel()
        return result

    session.tools.run = run_then_cancel
    with pytest.raises(Cancelled):
        session.run("go")

    assert len(provider.sent) == 1 and len(provider.turns) == 1
