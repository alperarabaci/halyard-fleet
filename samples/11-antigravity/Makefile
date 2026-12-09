# The tests, as the driver runs them. Halyard's own `test-fast` — `/command`,
# and the `developed` and `close` transitions — runs the same tests without make,
# so that its last line is theirs.
.PHONY: test-fast
test-fast:
	python3 -m unittest -q
