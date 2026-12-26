"""Async answer generation: grounded calls, tool loop, streaming, and usage metrics.

simple_rag.answer is the synchronous version used by the CLI. The API needs
async, so these functions take an anthropic.AsyncAnthropic client.
"""

import json
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from typing import Any

from anthropic import AsyncAnthropic
from anthropic.types import ContentBlock, MessageParam, ToolResultBlockParam

from app.rag.hybrid import Chunk
from app.rag.simple_rag import CITATION, MODEL, SYSTEM, build_context
from app.schemas import Citation, CitationSpan
from app.tools import TOOLS, run_tool

MAX_TOKENS = 2000
# Cap on request/tool rounds, so a model that keeps calling tools cannot spin.
MAX_STEPS = 4
SNIPPET_CHARS = 300

# Estimated USD per 1M tokens (input, output) by model family prefix.
MODEL_PRICING_PER_MILLION: tuple[tuple[str, tuple[float, float]], ...] = (
    ("claude-opus", (15.0, 75.0)),
    ("claude-sonnet", (3.0, 15.0)),
    ("claude-haiku", (1.0, 5.0)),
)
DEFAULT_PRICING_PER_MILLION: tuple[float, float] = (3.0, 15.0)

TOOL_NOTE = """
You also have tools. A fact a tool returns counts as context: you may use it
and cite it as (source: tool name).
"""
SYSTEM_WITH_TOOLS = SYSTEM + TOOL_NOTE


@dataclass
class GenerationResult:
    """Generated text plus token usage reported by the model."""

    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = MODEL


@dataclass
class StreamUsage:
    """Mutable token usage container populated once a streaming call finishes."""

    input_tokens: int = 0
    output_tokens: int = 0
    model: str = MODEL


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """Estimate request cost in USD from model name and token counts."""
    lower = model.lower()
    in_rate, out_rate = DEFAULT_PRICING_PER_MILLION
    for prefix, rates in MODEL_PRICING_PER_MILLION:
        if lower.startswith(prefix):
            in_rate, out_rate = rates
            break
    cost = (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000
    return round(cost, 6)


def _question_message(question: str, chunks: list[tuple[str, str]]) -> MessageParam:
    """Build the user turn: the retrieved chunks as data, then the question."""
    context = build_context(chunks)
    return {"role": "user", "content": f"Context:\n\n{context}\n\nQuestion: {question}"}


def _text_of(blocks: Iterable[ContentBlock]) -> str:
    """Join the text blocks of a response, ignoring thinking and tool blocks."""
    return "\n".join(block.text for block in blocks if block.type == "text")


def _tool_results(blocks: Iterable[ContentBlock]) -> list[ToolResultBlockParam]:
    """Run every tool Claude asked for and return one result block per call.

    All results go back in a single user message. A failing tool returns an
    error result rather than being dropped: an unanswered tool_use block makes
    the next request invalid.
    """
    results: list[ToolResultBlockParam] = []
    for block in blocks:
        if block.type != "tool_use":
            continue
        params: dict[str, Any] = block.input if isinstance(block.input, dict) else {}
        try:
            content, is_error = run_tool(block.name, params), False
        except Exception as exc:  # a broken tool must still produce a result
            content, is_error = f"tool failed: {exc}", True
        results.append(
            {
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": content,
                "is_error": is_error,
            }
        )
    return results


async def answer_with_usage(
    client: AsyncAnthropic,
    question: str,
    chunks: list[tuple[str, str]],
    *,
    model: str = MODEL,
) -> GenerationResult:
    """Answer the question from the chunks, letting Claude call tools first.

    Returns the final text along with cumulative token usage across tool rounds.
    """
    if client is None:
        raise RuntimeError("Anthropic client is not configured (missing ANTHROPIC_API_KEY)")
    messages: list[MessageParam] = [_question_message(question, chunks)]
    total_input = 0
    total_output = 0

    for _ in range(MAX_STEPS):
        response = await client.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            system=SYSTEM_WITH_TOOLS,
            tools=TOOLS,
            messages=messages,
        )
        usage = getattr(response, "usage", None)
        if usage is not None:
            total_input += int(getattr(usage, "input_tokens", 0) or 0)
            total_output += int(getattr(usage, "output_tokens", 0) or 0)

        if response.stop_reason != "tool_use":
            return GenerationResult(
                text=_text_of(response.content),
                input_tokens=total_input,
                output_tokens=total_output,
                model=model,
            )
        messages.append({"role": "assistant", "content": response.content})
        messages.append({"role": "user", "content": _tool_results(response.content)})
    raise RuntimeError(f"tool loop did not finish within {MAX_STEPS} steps")


async def answer(
    client: AsyncAnthropic,
    question: str,
    chunks: list[tuple[str, str]],
    *,
    model: str = MODEL,
) -> str:
    """Answer the question from the chunks and return only the answer text."""
    result = await answer_with_usage(client, question, chunks, model=model)
    return result.text


async def stream_answer(
    client: AsyncAnthropic,
    question: str,
    chunks: list[tuple[str, str]],
    *,
    model: str = MODEL,
    usage: StreamUsage | None = None,
) -> AsyncIterator[str]:
    """Yield the answer text as it is generated. No tools on this path."""
    if client is None:
        raise RuntimeError("Anthropic client is not configured (missing ANTHROPIC_API_KEY)")
    async with client.messages.stream(
        model=model,
        max_tokens=MAX_TOKENS,
        system=SYSTEM,
        messages=[_question_message(question, chunks)],
    ) as stream:
        async for text in stream.text_stream:
            yield text
        if usage is not None:
            usage.model = model
            final_message = await stream.get_final_message()
            msg_usage = getattr(final_message, "usage", None)
            if msg_usage is not None:
                usage.input_tokens = int(getattr(msg_usage, "input_tokens", 0) or 0)
                usage.output_tokens = int(getattr(msg_usage, "output_tokens", 0) or 0)


def build_citations(answer_text: str, chunks: list[Chunk]) -> list[Citation]:
    """Map inline `(source: ...)` citations in the answer to retrieved chunks.

    Preserves citation order and records character spans where each source was
    cited. Returns an empty list on explicit refusals (`I don't know`), or falls
    back to all retrieved chunks when an answer omits inline citations.
    """
    best: dict[str, Chunk] = {}
    for item in chunks:  # keeps retrieval order, best chunk per source
        best.setdefault(item.source, item)

    spans_by_source: dict[str, list[CitationSpan]] = {}
    ordered_sources: list[str] = []
    for match in CITATION.finditer(answer_text):
        span = CitationSpan(start=match.start(), end=match.end(), text=match.group(0))
        for raw_name in match.group(1).split(","):
            name = raw_name.strip()
            if name in best:
                if name not in spans_by_source:
                    ordered_sources.append(name)
                    spans_by_source[name] = []
                spans_by_source[name].append(span)

    if ordered_sources:
        return [
            Citation(
                source=name,
                source_id=best[name].id,
                snippet=best[name].text[:SNIPPET_CHARS],
                spans=spans_by_source[name],
            )
            for name in ordered_sources
        ]

    if answer_text.strip().lower().startswith("i don't know"):
        return []

    return [
        Citation(
            source=name,
            source_id=chunk.id,
            snippet=chunk.text[:SNIPPET_CHARS],
            spans=[],
        )
        for name, chunk in best.items()
    ]


def sse(event: str, data: dict[str, Any]) -> str:
    """Format one server-sent event: a named event and a JSON data line."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"
