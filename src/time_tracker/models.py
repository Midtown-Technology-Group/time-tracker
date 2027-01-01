"""Data models for time tracking."""
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Optional
from pydantic import BaseModel, Field, model_serializer


def _elapsed(start: datetime, end: datetime) -> timedelta:
    # Measure aware intervals across DST in UTC. Historical naive timestamps
    # retain their original wall-clock basis.
    if start.utcoffset() is not None and end.utcoffset() is not None:
        start = start.astimezone(timezone.utc)
        end = end.astimezone(timezone.utc)
    return end - start


class EntryStatus(str, Enum):
    """Status of a time entry."""
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"


class TimeEntry(BaseModel):
    """A single time tracking entry."""
    id: str = Field(default_factory=lambda: datetime.now().isoformat())
    task: str  # Task description or linked task ID
    category: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    start_time: datetime
    end_time: Optional[datetime] = None
    paused_duration: int = 0  # whole seconds deducted from elapsed time
    paused_microseconds: int = 0  # carry fractions while the timer is active
    paused_at: Optional[datetime] = None
    status: EntryStatus = EntryStatus.RUNNING
    notes: Optional[str] = None
    hourly_rate: Optional[float] = None  # For billable time
    billable: bool = False

    @model_serializer(mode="wrap")
    def serialize_entry(self, handler):
        """Keep the original JSON shape for entries without new pause data."""
        data = handler(self)
        if self.paused_at is None:
            data.pop("paused_at", None)
        if not self.paused_microseconds:
            data.pop("paused_microseconds", None)
        return data

    @property
    def _paused_time(self) -> timedelta:
        return timedelta(seconds=self.paused_duration, microseconds=self.paused_microseconds)

    def finish_pause(self, now: datetime) -> None:
        """Account for the open break once, on either resume or stop."""
        if self.paused_at is None:
            # Older paused timers saved whole seconds worked and no boundary.
            paused = _elapsed(self.start_time, now) - self._paused_time
            if paused < timedelta():
                raise RuntimeError("Cannot reconcile prior work with the saved timer start")
        else:
            paused = self._paused_time + _elapsed(self.paused_at, now)
        self.paused_duration = paused // timedelta(seconds=1)
        self.paused_microseconds = paused.microseconds
        self.paused_at = None

    def complete(self, now: datetime) -> None:
        """Freeze worked seconds in the original completed-entry format."""
        if self.status == EntryStatus.PAUSED:
            self.finish_pause(now)
        self.end_time = now
        self.status = EntryStatus.COMPLETED
        if self.paused_microseconds:
            # Older readers deduct only whole seconds. Round work once, then
            # save the deduction that gives those readers the same duration.
            elapsed_seconds = int(_elapsed(self.start_time, now).total_seconds())
            self.paused_duration = elapsed_seconds - self.duration_seconds
            self.paused_microseconds = 0
    
    @property
    def duration_seconds(self) -> int:
        """Calculate total duration in seconds."""
        if self.status == EntryStatus.PAUSED and self.paused_at is None:
            return self.paused_duration  # legacy paused timer, see finish_pause
        end = self.end_time or self.paused_at or datetime.now(self.start_time.tzinfo)
        worked = _elapsed(self.start_time, end) - self._paused_time
        return int(worked.total_seconds())
    
    @property
    def duration_formatted(self) -> str:
        """Format duration as HH:MM:SS."""
        seconds = self.duration_seconds
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    
    @property
    def value(self) -> Optional[float]:
        """Calculate monetary value if hourly rate set."""
        if self.hourly_rate:
            return (self.duration_seconds / 3600) * self.hourly_rate
        return None


class Category(BaseModel):
    """A time tracking category."""
    name: str
    color: str = "blue"
    hourly_rate: Optional[float] = None
    billable_by_default: bool = False


class DailySummary(BaseModel):
    """Summary of time tracked for a day."""
    date: str  # YYYY-MM-DD
    total_seconds: int
    billable_seconds: int
    by_category: dict[str, int]  # category -> seconds
    by_task: dict[str, int]  # task -> seconds
    entries: list[TimeEntry]
    
    @property
    def total_formatted(self) -> str:
        """Format total time."""
        hours = self.total_seconds // 3600
        minutes = (self.total_seconds % 3600) // 60
        return f"{hours}h {minutes}m"
    
    @property
    def billable_formatted(self) -> str:
        """Format billable time."""
        hours = self.billable_seconds // 3600
        minutes = (self.billable_seconds % 3600) // 60
        return f"{hours}h {minutes}m"
