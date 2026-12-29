# Exact cart quantity implementation plan

**Goal** Make retries safe when the caller loses a cart write reply.

**Architecture** Use the existing paginated reader, single session worker and
cart page command transport. Protect uncertain first adds across workers.

**Tech stack** Python 3.13, pytest, Ruff and ty.

**Spec** [Exact cart quantities](../specs/2026-12-29-cart-quantity-design.md)

## Global Constraints

Keep permissions, dependencies and tool schemas unchanged. Use only synthetic
data and offline tests. Do not change checkout, orders or other account tools.

## Review Focus

Check SKU aliases, missing counts, extra command targets, interrupted writes
and a retry before an earlier add becomes visible.

### Task 1: Choose and verify a single cart mutation

- [ ] In tests/services, reproduce the duplicate with an additive session and a cancelled async waiter. Assert one add across retries. Exercise actual writes under both allowed gates.
- [ ] In parsing/cart.py and services/cart.py, retain line controls and require a complete paginated cart. Test later pages, malformed targets and missing controls.
- [ ] Keep set_cart_quantity(sku, quantity) and WriteResult. Choose no-op, first add, changeItemQuantity or deleteItems. Verify limits, untouched ticks and other lines, readback after errors, mismatch and unknown outcomes.
- [ ] Run the cart tests and check the failing reproduction now passes.

### Task 2: Guard first adds across worker lifetimes

- [ ] Reproduce a timeout before the add appears and a competing client observing absence. Assert at most one additive request.
- [ ] Coordinate by local profile in the private runtime directory. Record an unresolved add before dispatch. Refuse a second add until reconciled, including after worker replacement.
- [ ] Test recovery on observed presence and isolation by SKU and profile. Run cart tests.

### Task 3: Describe and verify the contract

- [ ] Update tools/cart.py, both READMEs and CHANGELOG.md with no-op, readback, failure and retry semantics.
- [ ] Compare the MCP input and output schemas. Run Ruff format and lint, ty and the full offline pytest suite.
