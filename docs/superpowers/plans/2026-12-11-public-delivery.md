# Public delivery implementation plan

**Goal** — Return the storefront's delivery dates while Vladimir compares gifts. See the [design](../specs/2026-12-11-public-delivery-design.md).

## Global constraints

Read only public pages. Keep tool names and existing results compatible. Preserve explicit wording and return null for absent or ambiguous information. Use only sanitized DOM excerpts in tests/fixtures. Each public product tool gets one product navigation.

## 1. Search grid

- [ ] Reduce the saved grid markup to a realistic fixture. Test relative and calendar dates, a missing badge and ambiguous declarations at the search service boundary.
- [ ] Extend the tile parser, PublicProduct and public tile projection. Verify SKU scoping and duplicate declarations. Run targeted tests and review the diff.

## 2. Product delivery

- [ ] Identify the visible product declarations using the saved widget inventory and a read-only product observation as needed. Record the observed structures and capture behavior.
- [ ] Exercise the fixed page reader and shared extraction with product_details and delivery_estimate. Include missing, conflicting, location and SKU cases. Retain the delivery estimate model and add nullable product card fields.
- [ ] Update tool documentation and changelog. Run targeted tests and review the diff.

## 3. Verify and publish

- [ ] Obtain whole-branch code review, apply findings, then simplify the changed code. Run Ruff format and lint, ty and the full pytest suite.
- [ ] Push the topic branch, open a PR, watch CI, fix failures and squash merge after checks pass. Record the merge SHA and installation instructions.
