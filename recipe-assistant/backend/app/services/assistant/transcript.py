"""The protocol of a conversation: what was sent to Claude and what came back.

It is only ever added to. A thinking block is good only for the conversation it was
written in, word for word, so nothing that was sent is changed later. The one message
that may grow is a last one of the user: no answer has followed it yet.

After each function the protocol can be sent once `close_open_tool_uses` has run: user
and assistant take turns, and each `tool_use` is answered in the next message.
Nothing here commits.
"""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.assistant import AssistantMessage, AssistantProposal, AssistantTurn
from app.services.assistant.proposals import answer_of, card
from app.services.assistant.tools import as_result, label_of

CUT_OFF = "Abgebrochen."
#: What the API writes in the place of a progress note that was cut off.
_INTERRUPTED = "This part of the response was interrupted before it finished."


async def load_transcript(db: AsyncSession, thread_id: int) -> list[dict]:
    """The `messages` of the next request."""
    return [{"role": m.role, "content": m.content} for m in await _messages(db, thread_id)]


async def _messages(db: AsyncSession, thread_id: int) -> list[AssistantMessage]:
    return list(await db.scalars(
        select(AssistantMessage).where(AssistantMessage.thread_id == thread_id)
        .order_by(AssistantMessage.seq)
    ))


async def append_message(
    db: AsyncSession, *, thread_id: int, turn_id: int, role: str, content: list[dict],
    synthetic: bool = False,
) -> AssistantMessage:
    last = await db.scalar(
        select(func.max(AssistantMessage.seq)).where(AssistantMessage.thread_id == thread_id)
    )
    message = AssistantMessage(
        thread_id=thread_id, turn_id=turn_id, seq=(last or 0) + 1, role=role, content=content,
        synthetic=synthetic,
    )
    db.add(message)
    await db.flush()
    return message


async def add_user_blocks(
    db: AsyncSession, *, thread_id: int, turn_id: int, blocks: list[dict]
) -> AssistantMessage:
    """What the user says next: added to the last message if that is the user's too (the
    answer to it was refused, or cut off before anything came), else a new one."""
    last = await db.scalar(
        select(AssistantMessage).where(AssistantMessage.thread_id == thread_id)
        .order_by(AssistantMessage.seq.desc()).limit(1)
    )
    if last is None or last.role != "user":
        return await append_message(db, thread_id=thread_id, turn_id=turn_id, role="user",
                                    content=blocks)
    last.content = [*last.content, *blocks]  # a new list: changes inside the old one are not saved
    await db.flush()
    return last


def apply_fallback_rules(content: list[dict]) -> list[dict]:
    """What goes back to Claude of an answer that changed models in between.

    Where a model declined, a `fallback` block stands, and another one goes on. Of
    what comes before the last of them only the text and the `fallback` blocks may
    be sent back; the calls made there are not carried out either.
    """
    last = max((i for i, block in enumerate(content) if block["type"] == "fallback"), default=0)
    return [block for block in content[:last] if block["type"] in ("text", "fallback")] + content[last:]


def without_blank_text(content: list[dict]) -> list[dict]:
    """The answer without text blocks that say nothing. Claude writes some, but the API
    refuses them in a request; its check of the thinking blocks does not count them."""
    return [block for block in content if block["type"] != "text" or block["text"].strip()]


def tool_result(tool_use_id: str, content: str, is_error: bool) -> dict:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": content,
            "is_error": is_error}


async def open_tool_uses(db: AsyncSession, thread_id: int) -> list[str]:
    """The calls nobody has answered. Only the last answer can have some."""
    messages = await _messages(db, thread_id)
    answered = {block["tool_use_id"] for m in messages for block in m.content
                if block["type"] == "tool_result"}
    return [block["id"] for m in messages if m.role == "assistant" for block in m.content
            if block["type"] == "tool_use" and block["id"] not in answered]


async def close_open_tool_uses(db: AsyncSession, thread_id: int, turn_id: int) -> int:
    """Answer them: without a result the API takes nothing more in this thread. It is an error,
    except for a call that had put its card on the table: that card is there to be tapped."""
    left = await open_tool_uses(db, thread_id)
    if left:
        made = {p.tool_use_id: answer_of(p) for p in await db.scalars(
            select(AssistantProposal).where(AssistantProposal.thread_id == thread_id,
                                            AssistantProposal.tool_use_id.in_(left))
        )}
        await add_user_blocks(db, thread_id=thread_id, turn_id=turn_id, blocks=[
            tool_result(each, as_result(made[each]), False) if each in made
            else tool_result(each, CUT_OFF, True) for each in left
        ])
    return len(left)


# --- For the page ---


async def display_items(db: AsyncSession, thread_id: int) -> list[dict]:
    """The conversation as the page shows it, turn by turn. Each item has `type`, and
    `turn_id`, `status` and `cost_usd_micros` of its turn:

    - question: text, author
    - tools: labels, each once
    - notes: notes, what Claude said between two looks
    - answer: text (Markdown)
    - proposal: card
    - partial: text, of an answer that was cut off
    - error: text
    """
    turns = await db.scalars(
        select(AssistantTurn).where(AssistantTurn.thread_id == thread_id).order_by(AssistantTurn.id)
    )
    answers: dict[int, list[list[dict]]] = defaultdict(list)
    for message in await _messages(db, thread_id):
        if message.role == "assistant" and not message.synthetic:
            answers[message.turn_id].append(message.content)
    cards: dict[int, list[dict]] = defaultdict(list)
    for proposal in await db.scalars(
        select(AssistantProposal).where(AssistantProposal.thread_id == thread_id)
        .order_by(AssistantProposal.id)
    ):
        cards[proposal.turn_id].append(card(proposal))

    items = []
    for turn in turns:
        said = answers[turn.id]
        blocks = [block for content in said for block in content]
        labels = dict.fromkeys(label_of(b["name"]) for b in blocks if b["type"] == "tool_use")
        notes = [b["thinking"] for b in blocks if b["type"] == "thinking" and is_note(b["thinking"])]
        of_turn = [{"type": "question", "text": turn.question, "author": turn.author}]
        if labels:
            of_turn.append({"type": "tools", "labels": list(labels)})
        if notes:
            of_turn.append({"type": "notes", "notes": notes})
        if text := "\n\n".join(filter(None, map(text_of, said))):
            of_turn.append({"type": "answer", "text": text})
        of_turn += [{"type": "proposal", "card": each} for each in cards[turn.id]]
        if turn.partial_text:
            of_turn.append({"type": "partial", "text": turn.partial_text})
        if turn.error:
            of_turn.append({"type": "error", "text": turn.error})
        about = {"turn_id": turn.id, "status": turn.status, "cost_usd_micros": turn.cost_usd_micros}
        items += [{**about, **item} for item in of_turn]
    return items


def text_of(content: list[dict]) -> str:
    """The text of one answer, with a blank line between two blocks. A model that takes over
    (`fallback`) goes on where the text of the other one broke off, so nothing is put there."""
    text, between = "", ""
    for block in content:
        if block["type"] == "fallback":
            between = ""
        elif block["type"] == "text":
            text += between + block["text"]
            between = "\n\n"
    return text


def is_note(thinking: str) -> bool:
    """Whether the text of a thinking block is for the page, also while it still grows."""
    return not _INTERRUPTED.startswith(thinking.strip())
