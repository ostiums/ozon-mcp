# Exact cart quantities

A caller can lose the reply while the session worker finishes a write.
Repeating a request for one unit must leave one unit. An additive fake
reproduced the second and third units with the existing async tool.

## Approaches

A delta sent to the add endpoint assumes stable server semantics and
cannot safely handle decreases. Removing and re-adding a line risks losing
its selection. Use the cart's single-line commands instead. The cause of
the upstream additive behavior is unknown.

## Decisions

Keep the gate and the entire operation on the existing session worker.
Retain the matching line's controls across pagination without exposing them
in tool results. Require a declared count matching distinct valid lines.
Every present `cartSplit` must decode to an object with a `cartItems` list.
Absence means zero only on a complete read. Skip an exact match.
Only add a missing SKU. Validate the cart command, target and quantity
limits before changing a line. Zero uses its delete control, even on a line
with no quantity picker. Never issue selection commands.

Read back after a write, even if its response was lost. Report the observed
quantity or absence, or state that the outcome is unknown. A timeout can
precede a late commit. Coordinate clients sharing a local profile and mark
an add pending before dispatch so a replacement worker cannot add again
while the outcome is unresolved. A complete read that finds the line
clears the marker. If the line is absent, clear it only when the add
returned HTTP 4xx other than 408 and a complete read confirmed absence.
Even HTTP 200 can precede a late add. While the marker remains and the SKU
is absent, refuse retries including zero. If the add never takes effect,
the marker can remain indefinitely.

This does not coordinate manual edits or independent browser profiles.
For `v2/addToCart` only, both transports use the actual HTTP status even if
the response body supplies a conflicting `_httpStatus`. Keep the public
schema, dependencies and other mutations unchanged.
Use synthetic pages and local tests only.
