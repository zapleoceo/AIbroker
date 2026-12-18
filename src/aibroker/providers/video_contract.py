"""Provider-neutral asynchronous video result, separate from chat usage metadata."""
from dataclasses import dataclass


@dataclass(frozen=True)
class VideoResult:
    id: str
    status: str
    url: str | None = None
    # Vivix A1 reports the rendered length; it is the billed quantity of the price table.
    duration_ms: int | None = None

    @property
    def terminal(self) -> bool:
        return self.status in {"succeeded", "failed", "timeout"}
