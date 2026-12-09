"""Exceptions shared by the runner and the jobs."""


class NeedsApproval(Exception):
    """The job would cost more than the approved budget; nothing was spent."""


class BudgetExceeded(Exception):
    """Actual spend reached the approved budget; the job stopped."""
