"""Original-file limits used by upload routes and archive readers."""

SUBMISSION_SOURCE_MAX_BYTES = 20 * 1024**2
SUBMISSION_ROSTER_MAX_BYTES = 5 * 1024**2
DEMO_MEMBER_MAX_BYTES = 5 * 1024**2


def demo_submission(owner_id: str) -> bool:
    return owner_id.startswith(("demo_", "frontier_demo_"))
