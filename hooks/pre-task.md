# Pre-task

Require a ready schema-valid task contract and non-overlapping leases. Enforce context,
changed-file, retry, and concurrency budgets before dispatch.

For tasks authorized to write code, apply `base/agents/code-commenting-agent.md` from
the workflow root as part of the same implementation pass. If the installed base pack
predates that agent, follow the same default: explain non-obvious intent, contracts, and
edge cases in the changed code, and check the comments in the existing diff review.
