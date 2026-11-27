"""
Hard time limits for AI calls.

Why (7 Oct 2026): a run sat for 25+ minutes on one recording. The Gemini
request never returned, and the HTTP timeout alone did not stop it. Now every
audio analysis runs with a wall-clock deadline. When the deadline passes, the
call is given up, the run moves on to the next recording, and the skipped one
is tried again on the next run (nothing is marked as analysed).
"""

import threading

# One recording normally takes 20-90 seconds. Anything past this is stuck.
AUDIO_CALL_DEADLINE_SECONDS = 240
# HTTP-level timeout for each request (milliseconds), a bit under the deadline.
AUDIO_HTTP_TIMEOUT_MS = 200_000
TEXT_HTTP_TIMEOUT_MS = 120_000


def audio_thinking_config(types):
    """Cap on the model's hidden 'thinking' for audio analysis (project_config.AUDIO_THINKING_BUDGET).

    Thinking tokens are billed like output tokens, and by default Gemini 2.5 Flash decides
    for itself how many to use. Summarising one call into fixed fields does not need
    thousands of them. None keeps the model's own choice."""
    try:
        import project_config
        budget = getattr(project_config, "AUDIO_THINKING_BUDGET", None)
    except Exception:
        budget = None
    return None if budget is None else types.ThinkingConfig(thinking_budget=int(budget))


class AICallTimeout(RuntimeError):
    pass


def call_with_deadline(fn, seconds=AUDIO_CALL_DEADLINE_SECONDS):
    """Run fn() and return its result, or raise AICallTimeout after `seconds`.

    The stuck request keeps running in a background (daemon) thread, so it
    never blocks the rest of the run or stops the program from exiting."""
    box = {}

    def runner():
        try:
            box["value"] = fn()
        except BaseException as e:  # passed back to the caller below
            box["error"] = e

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise AICallTimeout(f"AI call took longer than {seconds} seconds; skipped for now")
    if "error" in box:
        raise box["error"]
    return box.get("value")
