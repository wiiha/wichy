"""Process-global registry of in-flight tool calls, with kill support.

The single source of truth for which tool calls are currently executing, so
the user can force-stop a running call without stopping the agent or the
wichy instance itself.

- ``register`` is called by ``BaseTool.validate_and_execute`` before
  ``execute()`` starts; ``finish_call`` removes the entry.
- ``request_kill`` marks the record, then delivers by the best available
  mechanism: a registered ``Popen`` handle gets SIGKILL on the whole process
  group (children included), pure-Python tools get ``ToolKilledError`` raised
  into their thread and re-delivered by a monitor thread for up to ~10s
  (15s for ``task`` entries, where the backstop is last resort).
- The executing thread never kills itself: it observes the mark after
  ``execute()`` returns and swaps the result for the kill string.
- Killing a finished call is a race-tolerant no-op (the API answers 200).

Kill delivery relies on the MARK, not on where the async-raised exception
pops: when calls are nested on one thread (task agents) it may land in an
inner handler, which converts it. The backstop is armed only cross-thread and
only for calls without a process handle.

Registry state is guarded by one lock, held only for dict/list operations,
never during I/O, process kills, or async-raise deliveries.
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional

# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------

#: Cap for the recently-killed history.
KILLED_HISTORY_MAX = 50

#: Cap for the recently-finished (NOT killed) call history, consulted by
#: the kill API so a stale kill request answers 200 ``killed: false``.
FINISHED_HISTORY_MAX = 200

#: Interval between async-raise re-deliveries in the monitor loop.
_ASYNC_RAISE_INTERVAL_S = 0.25

#: How long the monitor loop keeps re-delivering before giving up
#: (the exception then stays armed until the next bytecode boundary).
_ASYNC_RAISE_GRACE_S = 10.0

#: Longer grace for ``task`` tool entries: the cascade kill is tried
#: first, and a raw raise into a task frame may be swallowed by an
#: inner tool's exception handler.
_TASK_ASYNC_RAISE_GRACE_S = 15.0


class ToolKilledError(Exception):
    """Raised into a tool's executing thread when it is force-killed.

    This error is only ever delivered cross-thread via
    ``PyThreadState_SetAsyncExc``. It must never escape
    ``BaseTool.validate_and_execute`` unconverted; the ``was_killed``
    check there swaps it into the kill result string.
    """


# ---------------------------------------------------------------------------
# Kill record
# ---------------------------------------------------------------------------


class KillRecord:
    """One registered in-flight tool call.

    All attributes are written by the executing thread at register time
    (or by the kill machinery under the registry lock); reads are cheap
    and lock-free on purpose -- the agent-side finalize happens on the
    SAME thread that ran ``execute()``.
    """

    def __init__(
        self,
        tool_call_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        agent_id: str,
        thread: Optional[threading.Thread] = None,
        in_task_agent_frame: bool = False,
    ) -> None:
        self.tool_call_id = tool_call_id
        self.tool_name = tool_name
        self.arguments = arguments
        self.agent_id = agent_id
        #: The executing thread object (liveness checks for the kill
        #: backstop; idents get recycled, objects do not). ``None`` for a
        #: pending record created before its worker has started.
        self.thread = thread
        self.thread_ident = (thread.ident or 0) if thread is not None else 0
        #: True inside a task agent frame: arms the longer backstop grace.
        self.in_task_agent_frame = in_task_agent_frame
        #: True only for an approved direct server call. This is deliberately
        #: call-scoped: nested calls, child threads, and workers each get a
        #: fresh record whose default is False.
        self.verification_granted = False
        #: For ``task`` tool calls: the agent_id of the spawned task
        #: agent, attached by the task tool after creating it, so a
        #: kill of this call cascades (request_stop + inner kills).
        self.task_agent_id: Optional[str] = None
        self.start_time = time.time()
        self.finish_time: Optional[float] = None
        #: Set once a kill has been requested. The executing thread
        #: polls this after ``execute()`` returns.
        self.kill_requested = threading.Event()
        self.reason: Optional[str] = None
        #: Subprocess handle for process-group kills (bash tool).
        self._process: Optional[subprocess.Popen[Any]] = None
        #: True once a process-group kill has been attempted.
        self.process_killed = False
        #: Optional outer-run cancellation callback, supplied by the owning
        #: execution coordinator. When set, ``request_kill`` delivers through it
        #: instead of attaching to a process or arming the async monitor.
        #: Signature: ``callback(reason: Optional[str]) -> None``.
        self.outer_run_cancel: Optional[Callable[[Optional[str]], None]] = None

    # -- process plumbing (used by subprocess tools like bash) --------------

    def set_process(self, process: subprocess.Popen[Any]) -> None:
        """Register the Popen handle so kills can target the process group.

        Called by the tool right after spawning the subprocess. If a
        kill was already requested, the process group is killed
        immediately (closing the race between spawn and kill, which
        would otherwise orphan the freshly spawned subprocess).
        """
        with _LOCK:
            self._process = process
            already_requested = self.kill_requested.is_set()
        if already_requested:
            self.kill_process_group()

    def attach_task_agent(self, agent_id: str) -> None:
        """Attach the agent_id of the task agent spawned by this call.

        Called by the task tool right after creating the TaskAgent, so
        a later kill of this ``task`` call can cascade into that agent
        (request_stop + kill of its in-flight calls). If a kill was
        already requested, the cascade fires immediately (closing the
        race between spawn and kill).
        """
        with _LOCK:
            self.task_agent_id = agent_id
            already_requested = self.kill_requested.is_set()
            reason = self.reason
        if already_requested:
            # Late-attach recovery: fire the full cascade, not just the
            # stopper (no inner call exists yet, but the call is idempotent).
            _stop_task_agent(agent_id, reason)
            kill_calls_for_agent(agent_id, reason)

    def kill_process_group(self) -> bool:
        """SIGKILL the whole process group of the stored Popen handle.

        Returns True if a kill was attempted, False if there is no process
        handle or the child was already reaped (its pid may have been
        recycled). ``ProcessLookupError`` is swallowed: the race between
        process death and killpg is normal operation.
        """
        with _LOCK:
            process = self._process
        if process is None or process.returncode is not None:
            # No handle, or the tool already waited/reaped the child:
            # nothing to kill, and a reaped pid must never be killed.
            return False
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            # Already dead / not ours -- nothing more to do.
            pass
        with _LOCK:
            self.process_killed = True
        return True

    # -- introspection ---------------------------------------------------------

    def duration_s(self) -> float:
        """Seconds this call has been running so far."""
        end = self.finish_time if self.finish_time is not None else time.time()
        return end - self.start_time

    def snapshot(self) -> Dict[str, Any]:
        """Return a JSON-safe dict for API listings."""
        return {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "arguments": _safe_args(self.arguments),
            "agent_id": self.agent_id,
            "status": "killed" if self.kill_requested.is_set() else "running",
            "started_at": self.start_time,
            "duration_s": round(self.duration_s(), 2),
        }


# ---------------------------------------------------------------------------
# Registry state
# ---------------------------------------------------------------------------

# Reentrant: the REPL SIGINT handler (main thread) kills in-flight
# calls even if the signal lands while that same thread is inside a
# locked registry op; a plain Lock would self-deadlock there.
_LOCK = threading.RLock()
_REGISTRY: Dict[str, KillRecord] = {}
_KILLED_HISTORY: Deque[Dict[str, Any]] = deque(maxlen=KILLED_HISTORY_MAX)
#: Bounded ring of recently finished (NOT killed) call ids, so a stale
#: kill click answers 200 instead of 404.
_FINISHED_HISTORY: Deque[str] = deque(maxlen=FINISHED_HISTORY_MAX)
#: Ambient agent-id stack for nested registrations on one thread; only the
#: executing thread manipulates it, and push/pop must pair in try/finally.
_AGENT_ID_STACK = threading.local()

#: Current in-flight record for THIS thread's innermost call. Lets a tool's
#: execute() attach metadata (spawned task agent, Popen handle) to its own
#: record without exposing the hidden kwargs to pydantic.
_CURRENT_RECORD = threading.local()


def set_current_record(record: Optional[KillRecord]) -> None:
    """Set the current thread's innermost in-flight call record.

    Called by validate_and_execute around execute(). Only the executing
    thread may call this; the previous value is saved/restored by the
    caller so nesting works (a task call contains inner tool calls).
    """
    _CURRENT_RECORD.record = record


def current_record() -> Optional[KillRecord]:
    """Return the current thread's innermost in-flight record, if any."""
    return getattr(_CURRENT_RECORD, "record", None)


def push_agent_id(agent_id: str) -> None:
    """Push the ambient agent_id used as fallback for nested calls."""
    stack = getattr(_AGENT_ID_STACK, "stack", None)
    if stack is None:
        stack = []
        _AGENT_ID_STACK.stack = stack
    stack.append(agent_id)


def pop_agent_id() -> None:
    """Pop the ambient agent_id stack (paired with push_agent_id)."""
    stack = getattr(_AGENT_ID_STACK, "stack", None)
    if stack:
        stack.pop()


def current_agent_id() -> Optional[str]:
    """Return the current ambient agent_id, if any."""
    stack: Optional[List[str]] = getattr(_AGENT_ID_STACK, "stack", None)
    if stack:
        return str(stack[-1])
    return None


def generate_tool_call_id() -> str:
    """Generate a synthetic id for calls that have no LLM-assigned id."""
    return f"call_{uuid.uuid4().hex[:24]}"


# ---------------------------------------------------------------------------
# Register / unregister (executing thread only)
# ---------------------------------------------------------------------------


def register(
    tool_call_id: str,
    tool_name: str,
    arguments: Dict[str, Any],
    agent_id: str = "root",
    in_task_agent_frame: bool = False,
) -> KillRecord:
    """Register a call as in-flight (last-wins on tool_call_id).

    Called by ``validate_and_execute`` at the top, on the thread that
    will run ``execute()``. A second register with the same id replaces
    the live record (orphaning the old one's kill mark); ids are
    LLM-assigned or uuid-synthetic, so collisions only occur in tests.
    """
    record = KillRecord(
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        arguments=arguments,
        agent_id=agent_id,
        thread=threading.current_thread(),
        in_task_agent_frame=in_task_agent_frame,
    )
    with _LOCK:
        _REGISTRY[record.tool_call_id] = record
    return record


def register_pending(
    tool_call_id: str,
    tool_name: str,
    arguments: Dict[str, Any],
    agent_id: str = "root",
    in_task_agent_frame: bool = False,
) -> KillRecord:
    """Register a pending call that has no executing thread yet.

    Used by callers that start a gated worker afterwards: the record
    exists so a kill can be requested before the worker starts, but no
    thread/ident is attached until ``attach_thread`` runs. Unlike
    ``register``, this never replaces an existing live record: if the id
    is already in-flight, the existing record is returned unchanged.
    """
    with _LOCK:
        existing = _REGISTRY.get(tool_call_id)
        if existing is not None:
            return existing
        record = KillRecord(
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            arguments=arguments,
            agent_id=agent_id,
            thread=None,
            in_task_agent_frame=in_task_agent_frame,
        )
        _REGISTRY[record.tool_call_id] = record
        return record


def attach_thread(record: KillRecord, thread: threading.Thread) -> bool:
    """Attach the actual worker thread to a pending record under the lock.

    Returns True if the record is still the registry's live record and no
    kill has been requested; False if it was killed (the mark/reason are
    preserved) or is no longer live. The caller must check the return
    value before running the tool body: a False means the body must not
    execute. No async monitor is started here.
    """
    with _LOCK:
        live = _REGISTRY.get(record.tool_call_id)
        if live is not record:
            return False
        record.thread = thread
        record.thread_ident = thread.ident or 0
        return not record.kill_requested.is_set()


def attach_outer_cancel(
    record: KillRecord, callback: Callable[[Optional[str]], None]
) -> None:
    """Attach an outer-run cancellation callback to ``record`` by identity.

    If a kill was already requested, the callback is invoked immediately
    with the preserved reason, outside the registry lock, so a late attach
    still delivers the cancellation.
    """
    with _LOCK:
        live = _REGISTRY.get(record.tool_call_id)
        if live is not record:
            return
        record.outer_run_cancel = callback
        already = record.kill_requested.is_set()
        reason = record.reason
    if already:
        try:
            callback(reason)
        except BaseException:
            pass


def detach_outer_cancel(
    record: KillRecord, callback: Callable[[Optional[str]], None]
) -> None:
    """Detach the outer-run callback by identity (stale detach is a no-op).

    Only clears the callback if it is still the exact object supplied, so
    a stale ``finally`` from an earlier run cannot remove a newer one.
    """
    with _LOCK:
        if record.outer_run_cancel is callback:
            record.outer_run_cancel = None


def unregister(tool_call_id: str) -> None:
    """Remove a finished call from the registry (idempotent)."""
    with _LOCK:
        _REGISTRY.pop(tool_call_id, None)


def get_record(tool_call_id: str) -> Optional[KillRecord]:
    """Return the live record for a call id, or None if finished."""
    with _LOCK:
        return _REGISTRY.get(tool_call_id)


# ---------------------------------------------------------------------------
# Cascade hook (task agents)
# ---------------------------------------------------------------------------

#: Optional callback invoked by request_kill when the killed record is a
#: ``task`` tool call, installed by the task module to avoid an import cycle.
_TASK_AGENT_STOPPER_LOCK = threading.RLock()
_task_agent_stopper: Optional[Any] = None


def set_task_agent_stopper(callback: Optional[Any]) -> None:
    """Install (or clear) the cascade-stop callback for task agents.

    The callback receives the agent_id of the task agent whose enclosing
    ``task`` tool call is being killed. It must stop the agent
    (request_stop + killed fast-exit flag) without raising; exceptions
    are swallowed by the caller because a kill must never fail the
    request path.
    """
    global _task_agent_stopper
    with _TASK_AGENT_STOPPER_LOCK:
        _task_agent_stopper = callback


def _stop_task_agent(agent_id: str, reason: Optional[str]) -> None:
    """Invoke the installed task-agent stopper, swallowing all errors.

    BaseException, not just Exception: request_kill promises to NEVER
    raise, and it runs on threads where a KeyboardInterrupt (REPL
    Ctrl+C path) or SystemExit must not abort the kill delivery.
    """
    with _TASK_AGENT_STOPPER_LOCK:
        callback = _task_agent_stopper
    if callback is None:
        return
    try:
        callback(agent_id, reason)
    except BaseException:
        # The kill mark is already set; a failing cascade callback must
        # never fail the request_kill path.
        pass


# ---------------------------------------------------------------------------
# Kill request (cross-thread)
# ---------------------------------------------------------------------------


def request_kill(tool_call_id: str, reason: Optional[str] = None) -> bool:
    """Request a force-kill of a tool call. Best-effort, non-blocking.

    Returns True if the call was in-flight and got marked (kill armed),
    False if the id was unknown. NEVER raises.

    Delivery is idempotent: a repeat request on an already-marked call only
    updates the reason. A first request marks the record (so the executing
    thread's kill check wins even if every delivery mechanism fails), then
    kills the process group if a Popen handle exists, otherwise arms the
    async-raise monitor for pure-Python calls on another thread.
    """
    with _LOCK:
        record = _REGISTRY.get(tool_call_id)
        if record is None:
            return False
        already_marked = record.kill_requested.is_set()
        record.kill_requested.set()
        if reason is not None and record.reason is None:
            record.reason = reason
        has_process = record._process is not None
        in_task_frame = record.in_task_agent_frame
        task_agent_id = record.task_agent_id
        outer_callback = record.outer_run_cancel
        has_thread = record.thread is not None and bool(record.thread_ident)
        self_kill = record.thread_ident == threading.current_thread().ident
    # Outside the lock: side effects. Repeat requests do nothing here.
    if already_marked:
        return True
    # Cascade first, before arming the async-raise backstop: the thread
    # unwinds through the inner handlers, and the backstop is last resort.
    if task_agent_id is not None:
        _stop_task_agent(task_agent_id, reason)
        kill_calls_for_agent(task_agent_id, reason)
    if outer_callback is not None:
        # Outer records own delivery: the coordinator stores the reason
        # and writes to its self-pipe. Never arm the async monitor here.
        try:
            outer_callback(reason)
        except BaseException:
            pass
    elif has_process:
        record.kill_process_group()
    elif has_thread and not self_kill:
        _start_async_raise_monitor(
            record,
            _TASK_ASYNC_RAISE_GRACE_S if in_task_frame else _ASYNC_RAISE_GRACE_S,
        )
    return True


def kill_all_in_flight(reason: Optional[str] = None) -> List[Dict[str, Any]]:
    """Kill every in-flight call (REPL Ctrl+C path). Returns summaries."""
    with _LOCK:
        ids = list(_REGISTRY.keys())
    killed: List[Dict[str, Any]] = []
    for call_id in ids:
        if request_kill(call_id, reason):
            with _LOCK:
                record = _REGISTRY.get(call_id)
                if record is not None:
                    killed.append(
                        {
                            "tool_call_id": call_id,
                            "tool_name": record.tool_name,
                        }
                    )
    return killed


def kill_calls_for_agent(agent_id: str, reason: Optional[str] = None) -> List[str]:
    """Kill every in-flight call registered under agent_id (cascade).

    Used by the cascade kill of a ``task`` tool call: all inner calls
    under that task agent get killed with the same reason. Returns the
    killed ids.
    """
    with _LOCK:
        ids = [
            record.tool_call_id
            for record in _REGISTRY.values()
            if record.agent_id == agent_id
        ]
    for call_id in ids:
        request_kill(call_id, reason)
    return ids


# ---------------------------------------------------------------------------
# Kill confirmation (executing thread)
# ---------------------------------------------------------------------------


def was_killed(tool_call_id: str) -> bool:
    """True if a kill was requested for this call id.

    ID-BASED query: consults the live record first, then the killed history
    once the record is popped. Used after a call is gone (race-tolerant API
    responses, tests). It must NOT decide a call's RESULT string or kill
    event: ids are LLM-assigned and can recur, so the history fallback cannot
    decide a NEW call's result. Those decisions read the record OBJECT instead
    (see ``record_is_killed``).
    """
    with _LOCK:
        record = _REGISTRY.get(tool_call_id)
        if record is not None:
            return record.kill_requested.is_set()
        for entry in _KILLED_HISTORY:
            if entry["tool_call_id"] == tool_call_id:
                return True
    return False


def killed_reason(tool_call_id: str) -> Optional[str]:
    """Return the user-given kill reason for a call id, if any."""
    with _LOCK:
        record = _REGISTRY.get(tool_call_id)
        if record is not None:
            return record.reason
        for entry in _KILLED_HISTORY:
            if entry["tool_call_id"] == tool_call_id:
                return entry.get("reason")
    return None


def record_is_killed(record: Optional[KillRecord]) -> bool:
    """Identity-based kill check for a record captured at register time.

    Answers ONLY for the exact record object: it never sees a previous
    call that shared the id, and never flips a fresh successful call
    into a kill because a provider re-emitted a killed tool_call_id.
    This is the API for deciding a call's RESULT string.
    """
    return record is not None and record.kill_requested.is_set()


def record_kill_reason(record: Optional[KillRecord]) -> Optional[str]:
    """User-given kill reason from a record captured at register time."""
    return record.reason if record is not None else None


# Finalize handoff: finish_call pops the record before AgentCore._tool_call
# inspects the outcome, so an id-based lookup there could consult the killed
# history instead. The outcome is recorded on the executing thread instead.
_LAST_FINALIZE = threading.local()


def mark_last_call_killed(killed: bool, reason: Optional[str] = None) -> None:
    """Record (executing thread) whether the just-finished call was killed."""
    _LAST_FINALIZE.last = (bool(killed), reason)


def last_call_was_killed() -> bool:
    """True if the calling thread's most recent call was kill-marked."""
    last = getattr(_LAST_FINALIZE, "last", None)
    return bool(last and last[0])


def last_call_kill_reason() -> Optional[str]:
    """Reason recorded by the calling thread's most recent call, if killed."""
    last = getattr(_LAST_FINALIZE, "last", None)
    return last[1] if last else None


# ---------------------------------------------------------------------------
# Unregister-with-history (called by validate_and_execute finally)
# ---------------------------------------------------------------------------


def finish_call(
    tool_call_id: str, expected_record: Optional[KillRecord] = None
) -> None:
    """Unregister a call; if it was killed, append to bounded history.

    MUST be called from the executing thread in a finally block, so a
    record never leaks past its call. Keep the surrounding finally
    block tiny: an async-raise straggler landing inside it would
    escape both validate_and_execute's except handlers.

    When ``expected_record`` is supplied, the pop is identity-checked: if
    the registry holds a different object under this id (a stale finish
    for a re-registered id), nothing is popped.
    """
    with _LOCK:
        if (
            expected_record is not None
            and _REGISTRY.get(tool_call_id) is not expected_record
        ):
            return
        record = _REGISTRY.pop(tool_call_id, None)
        if record is not None:
            record.finish_time = time.time()
            if record.kill_requested.is_set():
                _KILLED_HISTORY.append(
                    {
                        "tool_call_id": record.tool_call_id,
                        "tool_name": record.tool_name,
                        "killed_at": record.finish_time,
                        "reason": record.reason,
                    }
                )
            else:
                # Finished normally: remember the id (bounded) so a
                # kill request arriving after completion answers a
                # race-tolerant 200 instead of 404.
                _FINISHED_HISTORY.append(record.tool_call_id)


# ---------------------------------------------------------------------------
# Listing / introspection (API layer)
# ---------------------------------------------------------------------------


def list_in_flight() -> List[Dict[str, Any]]:
    """Snapshot of all in-flight calls (registry-backed API listing).

    Argument stringification happens OUTSIDE the registry lock: a
    misbehaving __str__ must never stall kill requests.
    """
    with _LOCK:
        records = list(_REGISTRY.values())
    return [record.snapshot() for record in records]


def list_killed_ids() -> List[str]:
    """The last (up to 50) killed call ids, oldest first."""
    with _LOCK:
        return [entry["tool_call_id"] for entry in _KILLED_HISTORY]


def call_exists(tool_call_id: str) -> bool:
    """True if the id is in-flight, killed (history), or recently
    finished normally (bounded ring).

    Used by the API to distinguish "unknown id" (404) from
    "already finished" (200, killed: false).
    """
    with _LOCK:
        if tool_call_id in _REGISTRY:
            return True
        for entry in _KILLED_HISTORY:
            if entry["tool_call_id"] == tool_call_id:
                return True
        return tool_call_id in _FINISHED_HISTORY


def is_in_flight(tool_call_id: str) -> bool:
    """True if the id is currently in-flight."""
    with _LOCK:
        return tool_call_id in _REGISTRY


# ---------------------------------------------------------------------------
# Async thread interruption (the backstop for pure-Python tools)
# ---------------------------------------------------------------------------


def _async_raise(thread_ident: int, exc: type[BaseException]) -> bool:
    """Raise ``exc`` inside the thread identified by ``thread_ident``.

    Uses ``PyThreadState_SetAsyncExc``: the exception is delivered at the next
    bytecode boundary of the target thread. Returns True if the call succeeded.

    This is the nuclear option. The exception may land anywhere in the target
    thread's frames -- including an inner tool call's exception handler
    (nested task agents share one thread). Kill correctness therefore relies
    on the kill mark and the kill swap in validate_and_execute, not on where
    the exception pops.

    Never call with the CURRENT thread's ident: a self-interrupt would pop
    inside the caller's own frame instead of inside execute().
    """
    if not thread_ident:
        return False
    if thread_ident == threading.get_ident():
        return False
    try:
        result = ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(thread_ident), ctypes.py_object(exc)
        )
        return bool(result == 1)
    except (SystemError, RuntimeError, TypeError, ValueError):
        # Thread may have exited between our check and the call.
        return False


def _start_async_raise_monitor(record: KillRecord, grace_s: float) -> None:
    """Spawn the monitor daemon that re-delivers async-raise until the call
    finishes or the grace period expires.

    The first delivery is delayed by one interval, so the request_kill caller
    (which may share the thread with the record) is out of its frame before
    the exception lands.

    The monitor is bound to the record OBJECT, not the call id: ids get
    re-used, and a stale monitor must never fire into a fresh record's thread.
    Thread liveness is checked per delivery, since idents are recycled.
    """

    def _monitor() -> None:
        deadline = time.monotonic() + grace_s
        time.sleep(_ASYNC_RAISE_INTERVAL_S)
        while time.monotonic() < deadline:
            with _LOCK:
                live = _REGISTRY.get(record.tool_call_id)
                if live is not record:
                    # Call finished (or id re-registered): done.
                    return
            if record.thread is None or not record.thread.is_alive():
                return
            if record.thread_ident == threading.get_ident():
                # Executing thread requested its own kill: it observes
                # the kill_requested mark itself; never raise into it.
                return
            if not _async_raise(record.thread_ident, ToolKilledError):
                return
            time.sleep(_ASYNC_RAISE_INTERVAL_S)

    try:
        thread = threading.Thread(
            target=_monitor, name=f"kill-monitor-{record.tool_call_id}", daemon=True
        )
        thread.start()
    except RuntimeError:
        # Thread exhaustion: correctness does not depend on delivery
        # (the kill mark is already set); never raise out of here.
        pass


# ---------------------------------------------------------------------------
# REPL interrupt guard (Ctrl+C while the agent processes input)
# ---------------------------------------------------------------------------


def repl_interrupt_guard(
    on_kill: Optional[Any] = None,
) -> Any:
    """Context manager: SIGINT while tools run kills them instead of
    interrupting the whole turn.

    Installed around ``root_agent.process()`` in the REPL. The handler kills
    every in-flight tool call and swallows the signal (the killed calls return
    kill strings and the agent continues); if none are in flight it re-raises
    KeyboardInterrupt, preserving the pre-existing REPL behavior. Never raises.

    The previous handler is always restored on exit (other libraries install
    SIGINT handlers too, and the guard must not leak). Signal handlers can
    only be installed from the main thread; off the main thread this degrades
    to a no-op that still runs the body.

    Only works where the terminal emits SIGINT at all; in raw-mode IDE debug
    terminals (``stty -isig``) Ctrl+C is a stdin byte, and the UI Kill buttons
    are the only fallback.
    """

    import contextlib
    import signal

    @contextlib.contextmanager
    def _guard():
        try:
            previous = signal.getsignal(signal.SIGINT)
        except ValueError:
            # Not on the main thread: nothing to install.
            yield
            return

        def _handle_sigint(signum, frame):  # noqa: ANN001
            try:
                killed = kill_all_in_flight(reason="REPL interrupt")
            except BaseException:
                killed = []
            if killed:
                if on_kill is not None:
                    try:
                        on_kill(killed)
                    except BaseException:
                        pass
                # Swallow: the agent keeps running with kill results.
                return
            # No tools running: old behavior -- interrupt the turn.
            raise KeyboardInterrupt

        try:
            signal.signal(signal.SIGINT, _handle_sigint)
        except ValueError:
            # Race: left the main thread between getsignal and signal().
            yield
            return
        try:
            yield
        finally:
            try:
                signal.signal(signal.SIGINT, previous)
            except ValueError:
                pass

    return _guard()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _safe_args(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Shallow copy of args safe for JSON serialization + size caps."""
    safe: Dict[str, Any] = {}
    for key, value in arguments.items():
        # Internal kwargs (leading underscore) are plumbing, not args.
        if str(key).startswith("_"):
            continue
        try:
            text = str(value)
        except Exception:
            text = "<unrepresentable>"
        safe[str(key)] = text[:200]
    return safe


# ---------------------------------------------------------------------------
# Test support
# ---------------------------------------------------------------------------


def _reset_for_tests() -> None:
    """Clear all registry state. Test-only.

    Also clears the ambient agent-id stack and current-record slot of
    the CALLING thread (thread-locals of other threads cannot be
    reached from here; tests must not leak pushes on foreign threads).
    The installed task-agent stopper is intentionally left in place:
    it is module behavior, not per-test state.
    """
    with _LOCK:
        _REGISTRY.clear()
        _KILLED_HISTORY.clear()
        _FINISHED_HISTORY.clear()
    if getattr(_AGENT_ID_STACK, "stack", None):
        _AGENT_ID_STACK.stack = []
    if getattr(_CURRENT_RECORD, "record", None) is not None:
        _CURRENT_RECORD.record = None
