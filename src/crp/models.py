"""Domain models (design doc §4). Pydantic for validation at service edges;
structured-output schema for subagents derives from Finding."""
from datetime import datetime
from pydantic import BaseModel, Field


class MRSubmission(BaseModel):
    """Direct-API / webhook-normalized MR registration."""
    mr_id: str
    repo_id: str
    mr_url: str
    author: str
    commit_hash: str
    create_time: datetime | None = None


class Finding(BaseModel):
    """What a subagent must emit (structured output), one per issue."""
    category: str
    severity: str = Field(pattern="^(critical|major|minor)$")
    description: str = Field(max_length=700)  # ~100 words
    suggested_fix: str | None = None
    file_path: str
    line_start: int
    line_end: int
    diff_side: str = Field(default="RIGHT", pattern="^(LEFT|RIGHT)$")
    issue_class: str                          # stable label for fingerprinting
    snippet: str                              # flagged code, for fingerprint
    confidence: float = Field(ge=0, le=1, default=0.8)


class ReviewResult(BaseModel):
    source_agent: str
    findings: list[Finding]
    completed: bool                           # False => coverage gap (§5)
    tokens_in: int = 0
    tokens_out: int = 0
