"""Kill switch. SPEC §8: one action; it cancels pending model calls without waiting for
them and forbids any further write. Works mid-run.

The switch is a file next to the run database (state/KILL), so any process can press it
(the CLI, the run screen) and every process sees it at once. It stays on until turned
off: a pressed switch must never be released by the program itself.

  uv run letmiga kill          press
  uv run letmiga kill --off    release
"""

from pathlib import Path


class Killed(Exception):
    """Raised wherever the switch is seen. Not an LLMError: no agent may swallow it."""


class KillSwitch:
    def __init__(self, folder: Path):
        self.path = Path(folder) / "KILL"

    def on(self, reason: str = "pressed") -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(reason + "\n", encoding="utf-8")

    def off(self) -> None:
        self.path.unlink(missing_ok=True)

    def is_on(self) -> bool:
        return self.path.exists()

    def __call__(self) -> bool:
        return self.is_on()
