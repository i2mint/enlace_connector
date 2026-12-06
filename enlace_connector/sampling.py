"""Run a connector tool's LLM on the client's model (MCP sampling), offline otherwise.

An *agentic* connector tool (query reformulation, LLM selection, a synopsis) needs
a ``prompt -> str`` callable. MCP *sampling* lets the server ask the connected
client's model instead of a metered key: FastMCP exposes it as ``ctx.sample``.
This module turns that into the sync callable the tool's seams take, and makes
the tool degrade instead of fail when the client cannot sample.

**Client support (re-checked 2026-12-06, docs only).** Claude's own MCP client (claude.ai,
Desktop, mobile, Cowork, Claude Code) lists sampling among the features it does
*not* yet support (its connector docs: "don't build a feature that depends on them"; how
a request would be approved is not documented; a tool call may take 240 s on claude.ai and
Desktop, ``MCP_TOOL_TIMEOUT`` on Claude Code), so under Claude the tool runs on its fallback: a configured
``prompt -> str`` (a key, or ``coact.resolve_llm()`` on a developer machine), or
no LLM at all (offline). Clients that advertise ``sampling`` get it with no code
change. Re-check when Claude's connector docs change. FastMCP 4's 2026-07-28 protocol era removed server-initiated requests,
so a client that negotiates it cannot sample either (the tool runs on its fallback).

- :func:`client_supports_sampling` — does this request's client advertise it?
- :func:`sampling_llm` — a sync ``prompt -> str`` over ``ctx.sample``, to call
  from a worker thread (the tool's seams are sync, the server loop is not).
- :func:`llm_tool` — wrap a sync ``fn(..., llm=None)`` into an async tool that
  picks the LLM per request (sampling, else *fallback*, else ``None``), runs
  ``fn`` off the event loop, and retries on the fallback if sampling fails
  mid-call. The connector never hard-fails for want of an LLM.

>>> def search(query: str, *, llm=None) -> str:
...     return query.upper() if llm is None else llm(query)
>>> tool = llm_tool(search)
>>> [p for p in tool.__signature__.parameters]
['query', 'ctx']
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import threading
import typing
from typing import Any, Callable, Optional

__all__ = [
    "SamplingUnavailable",
    "client_supports_sampling",
    "sampling_llm",
    "llm_tool",
    "DFLT_MAX_TOKENS",
    "DFLT_SAMPLING_TIMEOUT_S",
]

logger = logging.getLogger(__name__)

LLMCallable = Callable[[str], str]

#: ``max_tokens`` of one sampling request (FastMCP's own default is 512, short
#: for a synopsis).
DFLT_MAX_TOKENS = 1024
#: seconds one sampling request may take before it counts as unavailable;
#: well under the 240 s a Claude client allows a whole tool call.
DFLT_SAMPLING_TIMEOUT_S = 60.0


class SamplingUnavailable(RuntimeError):
    """The client cannot (or did not) answer a sampling request."""


class _SamplingFailed(SamplingUnavailable):
    """Raised by :func:`sampling_llm` only, so that :func:`llm_tool` reruns ``fn``
    for a failed sampling request and not for a ``SamplingUnavailable`` of the
    tool's own."""


_stateless_noted = False


def client_supports_sampling(ctx: Any) -> bool:
    """Whether the client behind *ctx* (a ``fastmcp.Context``) advertises sampling.

    ``False`` when it cannot be told (no session, an older SDK): the safe answer,
    since the tool then runs on its fallback.

    **Sampling needs a stateful session.** A connector served with
    ``stateless_http=True`` (the ``ConnectorSpec`` default) builds a fresh
    session per request that never saw the client's ``initialize``, so this is
    always ``False`` there; set ``stateless_http=False`` on the spec for sampling.
    That case is logged once, at info level, so it is not invisible.
    """
    global _stateless_noted
    try:
        from mcp.types import ClientCapabilities, SamplingCapability

        if getattr(ctx, "_is_modern_protocol", lambda: False)():
            return False  # the 2026-07-28 protocol era has no server->client requests
        session = ctx.session
        if getattr(session, "_client_params", True) is None and not _stateless_noted:
            _stateless_noted = True
            logger.info(
                "MCP session without client parameters (stateless_http=True?): "
                "sampling is unavailable; tools run on their fallback or offline"
            )
        return bool(
            session.check_client_capability(
                ClientCapabilities(sampling=SamplingCapability())
            )
        )
    except (RuntimeError, AttributeError, ImportError):  # no session or API
        logger.debug("cannot tell whether the client samples", exc_info=True)
        return False


async def _sample(ctx: Any, prompt: str, **kwargs: Any) -> Any:
    """Ask the client's model one question: ``ctx.sample`` where FastMCP has it (3.x),
    else the MCP session's ``create_message`` (FastMCP 4.x dropped ``Context.sample``).

    Returns something with ``.text`` (3.x) or a ``CreateMessageResult`` (4.x), which
    :func:`sampling_llm` reads the text from either way.
    """
    if hasattr(ctx, "sample"):
        return await ctx.sample(prompt, **kwargs)
    from mcp.types import SamplingMessage, TextContent

    result = await ctx.session.create_message(
        [SamplingMessage(role="user", content=TextContent(type="text", text=prompt))],
        **kwargs,
    )
    content = result.content
    if isinstance(content, list):  # a with-tools result may carry several blocks
        content = next((c for c in content if getattr(c, "type", "") == "text"), None)
    return getattr(content, "text", None)


def sampling_llm(
    ctx: Any,
    *,
    loop: Optional[asyncio.AbstractEventLoop] = None,
    system_prompt: Optional[str] = None,
    max_tokens: int = DFLT_MAX_TOKENS,
    temperature: Optional[float] = None,
    timeout: float = DFLT_SAMPLING_TIMEOUT_S,
    cancelled: Optional[threading.Event] = None,
) -> LLMCallable:
    """A sync ``prompt -> str`` that asks the client's model through ``ctx.sample``.

    Create it inside the async tool (so *loop* defaults to the running one) and
    call it from a worker thread, as :func:`llm_tool` does: it schedules the
    request on *loop* and waits for the answer. Calling it on the loop's own
    thread would deadlock, so that raises ``RuntimeError``. Any failure of the
    request (the client does not sample, it refused, it timed out) raises
    :class:`SamplingUnavailable`. Once *cancelled* (an event the caller sets when
    the request is abandoned) is set, every call raises at once, so a worker
    thread left behind by a cancelled request stops at its next LLM call.
    """
    loop = loop or asyncio.get_running_loop()

    def llm(prompt: str) -> str:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if cancelled is not None and cancelled.is_set():
            raise _SamplingFailed("the request was cancelled")
        if running is loop:
            raise RuntimeError(
                "sampling_llm was called on the event loop's thread; call it from "
                "a worker thread (asyncio.to_thread), as llm_tool does"
            )
        coro = _sample(
            ctx,
            prompt,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            result = future.result(timeout)
        except Exception as exc:
            future.cancel()
            raise _SamplingFailed(f"sampling failed: {exc}") from exc
        text = getattr(result, "text", result)
        if not isinstance(text, str):
            raise _SamplingFailed(f"sampling returned no text ({type(text).__name__})")
        return text

    return llm


def _resolve_fallback(fallback: Any) -> Optional[LLMCallable]:
    """A ``prompt -> str``, a ``"module:attr"`` ref to one, or ``None`` (offline)."""
    if fallback is None or callable(fallback):
        return fallback
    if isinstance(fallback, str):
        from py2mcp.util import import_object

        obj = import_object(fallback)
        if not callable(obj):
            raise TypeError(f"fallback {fallback!r} is not callable")
        return obj
    raise TypeError(f"fallback must be a callable, a 'module:attr' ref or None, not {fallback!r}")


def llm_tool(
    fn: Optional[Callable] = None,
    *,
    llm_param: str = "llm",
    fallback: Any = None,
    use_sampling: bool = True,
    **sampling_kwargs: Any,
):
    """Wrap a sync ``fn(..., llm=None)`` into an async MCP tool that brings its LLM.

    Per request, the LLM is: a :func:`sampling_llm` when *use_sampling* and the
    client advertises sampling; else *fallback* (a ``prompt -> str``, or a
    ``"module:attr"`` ref to one, resolved once, at wrap time); else ``None``,
    which ``fn`` must treat as "run offline". If a sampling request fails while
    ``fn`` runs, ``fn`` runs again with the fallback (or offline): the tool
    answers either way. ``fn`` runs in a worker thread, so a slow search does not
    block the server.

    The rerun starts ``fn`` from the beginning, so ``fn`` must be safe to run
    twice up to its first LLM call (a search is; a tool that writes before
    asking the LLM is not). Only a failed sampling request triggers it, not a
    :class:`SamplingUnavailable` that ``fn`` raises itself. A cancelled request
    cannot stop the worker thread, but its next LLM call raises at once.

    The tool's signature is ``fn``'s minus *llm_param*, plus ``ctx`` (which
    FastMCP injects and hides from the client); name and docstring are ``fn``'s.
    ``sampling_kwargs`` go to :func:`sampling_llm` (``system_prompt``,
    ``max_tokens``, ``temperature``, ``timeout``). Usable bare or with arguments:
    ``@llm_tool`` or ``@llm_tool(fallback="mypkg.llm:chat")``.
    """
    if fn is None:
        return functools.partial(
            llm_tool,
            llm_param=llm_param,
            fallback=fallback,
            use_sampling=use_sampling,
            **sampling_kwargs,
        )
    if inspect.iscoroutinefunction(fn):
        raise TypeError(f"llm_tool wraps a sync function; {fn.__name__} is async")
    sig = inspect.signature(fn)
    if llm_param not in sig.parameters:
        raise TypeError(f"{fn.__name__} takes no {llm_param!r} parameter to inject")
    if sig.parameters[llm_param].kind is inspect.Parameter.POSITIONAL_ONLY:
        raise TypeError(f"{fn.__name__}'s {llm_param!r} is positional-only; it is passed by name")
    if "ctx" in sig.parameters:
        raise TypeError(f"{fn.__name__} already has a 'ctx' parameter")
    fallback_llm = _resolve_fallback(fallback)

    from fastmcp import Context

    async def tool(*args, ctx: Context, **kwargs):
        def run(llm):
            return fn(*args, **{**kwargs, llm_param: llm})

        if use_sampling and client_supports_sampling(ctx):
            cancelled = threading.Event()
            llm = sampling_llm(ctx, cancelled=cancelled, **sampling_kwargs)
            try:
                return await asyncio.to_thread(run, llm)
            except asyncio.CancelledError:
                cancelled.set()  # the thread runs on; its next llm() call stops it
                raise
            except _SamplingFailed as exc:
                logger.warning(
                    "%s: %s; running on the %s", fn.__name__, exc,
                    "fallback LLM" if fallback_llm else "offline path",
                )
        return await asyncio.to_thread(run, fallback_llm)

    try:  # resolved here: string annotations would not resolve in this module
        hints = typing.get_type_hints(fn, include_extras=True)
    except Exception:
        hints = dict(getattr(fn, "__annotations__", {}))
    hints.pop(llm_param, None)
    params = [
        p.replace(annotation=hints.get(name, p.annotation))
        for name, p in sig.parameters.items()
        if name != llm_param
    ]
    ctx_param = inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context)
    var_kw = [p for p in params if p.kind is inspect.Parameter.VAR_KEYWORD]
    params = [p for p in params if p.kind is not inspect.Parameter.VAR_KEYWORD]
    tool.__signature__ = sig.replace(
        parameters=[*params, ctx_param, *var_kw],
        return_annotation=hints.get("return", sig.return_annotation),
    )
    tool.__annotations__ = {**hints, "ctx": Context}
    tool.__name__ = fn.__name__
    tool.__qualname__ = getattr(fn, "__qualname__", fn.__name__)
    tool.__doc__ = fn.__doc__
    tool.__module__ = fn.__module__
    tool.__wrapped_llm_fn__ = fn
    return tool
