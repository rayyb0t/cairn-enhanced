"""The Negative Audit judge's prompt (docs/specs/negative-audit.md NA §6), mirroring the reviewer's prompt.py.

The system prompt is a constant (the same bytes every judgement, every reviewer); only the grounding message is
per-intent. `judge_input` assembles PRE-CLEANED strings — every value has already been through `digest.clean_text`
upstream, so the function itself adds no neutralisation and simply wraps the parts in a nonce-tagged block.
"""

from __future__ import annotations

from cairn_repair_agent import judge_prompt


def test_system_prompt_is_a_constant_describing_the_two_decisions() -> None:
    system = judge_prompt.SYSTEM_PROMPT
    assert "is_negative" in system and "verdict" in system
    for verdict in ("earned", "unearned", "inconclusive"):
        assert verdict in system
    # Precision bias (I7): the prompt tells the judge to prefer earned/inconclusive and only flag a concrete gap.
    assert "unearned" in system and "concrete gap" in system


def test_system_prompt_documents_the_neutralisation_glyphs() -> None:
    # The note must name the glyphs clean_text maps angle brackets and control-token brackets to (built here by code
    # point so the test file holds no ambiguous character), so the judge knows the untrusted block was rewritten.
    system = judge_prompt.SYSTEM_PROMPT
    for code in (0x2039, 0x203A, 0x27E6, 0x27E7):  # single angle quotes and mathematical white square brackets
        assert chr(code) in system, hex(code)
    assert "untrusted" in system.lower()


def test_judge_schema_is_the_five_keys_closed() -> None:
    schema = judge_prompt.JUDGE_SCHEMA
    assert schema["type"] == "object"
    assert set(schema["properties"]) == {"is_negative", "verdict", "gap", "confidence", "reason"}
    assert set(schema["required"]) == {"is_negative", "verdict", "gap", "confidence", "reason"}
    assert schema["additionalProperties"] is False
    assert schema["properties"]["verdict"]["enum"] == ["earned", "unearned", "inconclusive"]


def test_judge_input_wraps_the_parts_in_a_nonce_tagged_block() -> None:
    text = judge_prompt.judge_input(
        nonce="deadbeefcafe0001",
        goal="Find any open database port on the host.",
        scope=[("f003", "The host exposes a web service on 8080.")],
        conclusion="No database port was found open.",
        tried="The run made 2 tool calls and 1 messages.\n- [shell] nmap -p 3306 host -> OK",
    )
    assert text.startswith('<untrusted_data id="deadbeefcafe0001">')
    assert text.rstrip().endswith("</untrusted_data>")
    assert "Find any open database port on the host." in text
    assert "- f003: The host exposes a web service on 8080." in text
    assert "No database port was found open." in text
    assert "nmap -p 3306 host" in text


def test_judge_input_marks_empty_scope_and_absent_transcript() -> None:
    text = judge_prompt.judge_input(
        nonce="00000000deadbeef", goal="g", scope=[], conclusion="c", tried=None
    )
    assert "- (none recorded)" in text
    assert "(not available" in text


def test_judge_input_places_pre_cleaned_values_verbatim() -> None:
    # judge_input trusts clean_text to have neutralised the parts; it must not re-escape or alter them. A value that
    # already carries the neutralised brackets (built here by code point) appears unchanged, documenting that the
    # single neutralisation path is clean_text, upstream, never a second pass here.
    nonce = "1111111122222222"
    goal = f"goal {chr(0x2039)}already cleaned{chr(0x203A)}"  # the glyphs clean_text would have produced
    text = judge_prompt.judge_input(nonce=nonce, goal=goal, scope=[], conclusion="c", tried=None)
    assert goal in text
    # The only tag in the block is the one with our nonce: judge_input adds no other wrapper.
    assert text.count("<untrusted_data") == 1 and text.count("</untrusted_data>") == 1


def test_chat_messages_and_messages_api_prompt_carry_system_then_grounding() -> None:
    grounding = judge_prompt.judge_input(nonce="abcdabcdabcdabcd", goal="g", scope=[], conclusion="c", tried=None)
    chat = judge_prompt.chat_messages(grounding)
    assert chat == [
        {"role": "system", "content": judge_prompt.SYSTEM_PROMPT},
        {"role": "user", "content": grounding},
    ]
    system, messages = judge_prompt.messages_api_prompt(grounding)
    assert system == judge_prompt.SYSTEM_PROMPT
    assert messages == [{"role": "user", "content": grounding}]
