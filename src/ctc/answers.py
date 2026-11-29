"""Questions and answers (task 07): the ❓ message, parsing the owner's reply, and the prompts that
carry the answers back to Claude. Pure functions; the store keeps the state.

Question number 0 stands for one free-form answer to everything (`all: …`).
"""

from __future__ import annotations

import json
import re

from ctc.db import Job
from ctc.notifier import review_lines

ALL = 0
_NUMBERED = re.compile(r"(\d{1,2})[ \t]*[.):](?:[ \t]+|$)(.*)")  # the space keeps "3.11" a word
_EVERYTHING = re.compile(r"all[ \t]*:\s*", re.I)


def questions_of(job: Job) -> list[str]:
    """The full questions of the job's last REVIEW result."""
    try:
        questions = json.loads(job.result_json or "{}").get("questions")
    except (ValueError, AttributeError):
        return []
    return [str(q) for q in questions] if isinstance(questions, list) else []


def question_message(job: Job) -> str:
    """The ❓ message rebuilt from the database (`questions`, and a re-send after a restart)."""
    return "\n".join(review_lines(job.project, job.task, job.summary or "", questions_of(job)))


def unanswered(total: int, answers: dict[int, str]) -> list[int]:
    if ALL in answers:
        return []
    return [n for n in range(1, total + 1) if n not in answers]


def parse_answers(body: str, total: int, pending: dict[int, str]) -> dict[int, str] | str:
    """The owner's text → {question number: answer}, or an error text (then nothing is stored)."""
    text = body.strip()
    if not text:
        return "That answer is empty."
    if match := _EVERYTHING.match(text):
        rest = text[match.end() :].strip()
        return {ALL: rest} if rest else "That answer is empty."

    lines = text.splitlines()
    first = _NUMBERED.fullmatch(lines[0].strip())
    if total <= 1:  # the whole text is the answer; only drop a lone "1." in front
        others = any(_NUMBERED.fullmatch(line) for line in lines[1:])
        if first and first.group(1) == "1" and not others:
            rest = "\n".join([first.group(2), *lines[1:]]).strip()
            return {1: rest} if rest else "That answer is empty."
        return {1: text}

    if first is None:
        missing = unanswered(total, pending)
        if len(missing) == 1:
            return {missing[0]: text}
        return (
            f"There are {total} questions. Number your answers (1. … 2. …),"
            " or start with all: to answer everything at once."
        )

    found: dict[int, list[str]] = {}
    number = 0
    for index, line in enumerate(lines):
        match = first if index == 0 else _NUMBERED.fullmatch(line.rstrip())
        if match is None:
            found[number].append(line)
            continue
        number = int(match.group(1))
        if not 1 <= number <= total:
            return f"There is no question {number} (1-{total}). Nothing was saved."
        if number in found:
            return f"Question {number} is answered twice. Nothing was saved."
        found[number] = [match.group(2)]
    parsed = {n: "\n".join(parts).strip() for n, parts in found.items()}
    empty = [n for n, answer in parsed.items() if not answer]
    if empty:
        return f"The answer to question {empty[0]} is empty. Nothing was saved."
    return parsed


def _indented(text: str) -> str:
    return text.replace("\n", "\n     ")


def answers_block(job: Job, answers: dict[int, str]) -> str:
    questions = questions_of(job)
    lines = ["Owner's answers:"]
    for number, question in enumerate(questions, 1):
        lines.append(f"{number}. {question}")
        if number in answers:
            lines.append(f"   → {_indented(answers[number])}")
        elif ALL not in answers:
            lines.append("   → (not answered: make a reasonable choice and record it)")
    if ALL in answers:
        lines.append(f"Answer to all of them:\n   → {_indented(answers[ALL])}")
    lines.append(
        "Continue the task per CLAUDE.md. First check git status, recent commits and the tracker"
        " task, so you don't redo or duplicate finished steps."
    )
    return "\n".join(lines)


def resume_prompt(job: Job, answers: dict[int, str]) -> str:
    """Sent with `--resume`."""
    head = f"CTC: the owner answered your questions for task {job.task_no}."
    return f"{head}\n{answers_block(job, answers)}"


def fresh_prompt(job: Job, answers: dict[int, str]) -> str:
    """For a new session, when the one that asked can't be resumed."""
    head = (
        f"{job.prompt}\n\nCTC: an earlier run of this task stopped to ask the owner the questions"
        " below. Its session is gone, so this is a fresh start."
    )
    return f"{head}\n{answers_block(job, answers)}"
