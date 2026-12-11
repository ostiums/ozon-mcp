# Live product delivery implementation plan

Follow the [design](../specs/2026-12-11-live-delivery-design.md). The public tool schemas and single-navigation behavior are compatibility constraints. Tests use synthetic routed pages and the worktree environment.

## Task 1. Read the displayed destination

- Reproduce the captionless courier field in an HTML fixture with a fictional address. Include the observed product layout, purchase button and recommendation distractions so task 2 can reuse it.
- In the fixed snapshot and parser, accept the courier span owned by the destination widget and its content block. Preserve pickup, visibility, ambiguity and private-header exclusions. Reject blocks with unrelated captions and avoid treating instructions to select an address as a destination.
- Test both product tools and the actual browser snapshot. Run relevant tests, Ruff and ty. Commit only the changes for this task.

## Task 2. Wait for the main purchase subline

- Reuse the courier fixture to exercise a main button initially showing only its purchase label and a later delivery subline. Exercise both purchase labels, a recommendation which already has a date, an already populated page and a subline that never appears.
- Extend the owned-page reader only for eligible product detail pages with a pending main purchase subline. Use an optional nine-second maximum shortened by the existing read deadline. Preserve snapshot time, the existing short settle, document identity and error handling. Products that already declare delivery should have no additional wait. Search and review reads retain their current timing.
- Test delayed and missing sublines through the production read path, including a tight deadline. Verify the resulting fields through the product tools. Run the targeted tests, Ruff and ty. Commit only the changes for this task.

## Publication

Review each task and the complete diff, simplify, run CI locally, then push, open the PR, watch CI and squash merge.
