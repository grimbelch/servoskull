"""One autonomous game owns the eye at a time, across voice and web requests."""

import threading

_lock = threading.Lock()
_agent = None


def current():
    agent = _agent
    return agent if agent and agent.is_running() else None


def start(agent, *args, **kwargs) -> str:
    """Return a spoken reason on failure, or the empty string on success."""
    global _agent
    from core import display

    with _lock:
        if current():
            return "I am already playing a game. Ask me to stop it first."
        problem = agent.start(*args, **kwargs)
        if not problem:
            _agent = agent
            display.game_changed()
        return problem


def stop(agent=None) -> bool:
    from core import display

    with _lock:
        active = current()
        if not active or (agent is not None and agent is not active):
            return False
        active.stop()
        display.game_changed()
        return True
