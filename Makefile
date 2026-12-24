# The handful of things you actually type. Everything here is a shortcut for a
# command in the README, not a new way of doing anything.

.PHONY: help run service restart stop doctor monitor export sessions usage runs-advice init wire unwire verify test lint fmt check

help:  ## Show this help
	@grep -hE '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

run:  ## Start the control plane
	uv run halyard

# `s` is the subcommand: install, uninstall, or status (the default).
#
#     make service s=install
service:  ## Manage the launchd service, macOS  [s=install|restart|stop|status|uninstall]
	uv run halyard service $(s)

# The two typed daily, so they get names of their own. `restart` is also how you
# update: the agent pulls and syncs on its own way up.
restart:  ## Restart the service — this is also how you deploy a merge
	uv run halyard service restart

stop:  ## Stop the service, keeping it installed (for working on Halyard itself)
	uv run halyard service stop

doctor:  ## Check the configuration and say what is wrong with it
	@uv run halyard doctor

monitor:  ## Watch what Halyard is running, as it runs; Ctrl-C leaves and stops nothing
	@uv run halyard monitor

export:  ## Everything Halyard keeps — config, database, logs — in one dated zip under export/
	@uv run halyard export

sessions:  ## List the session names this machine can see
	@uv run halyard sessions

# `d` is how many days back to look, a week unless given.
#
#     make usage        the last seven days
#     make usage d=1    the last one
usage:  ## What the turns Halyard started itself used, by model and purpose  [d=<days>]
	@uv run halyard usage $(d)

#     make runs-advice p=alpha-engine            a model proposes, you add what you agree with
#     make runs-advice p=alpha-engine e=1        only the evidence, and no model
runs-advice:  ## What project p could trust to run without a card  [p=<project> d=<days> e=1]
	@uv run halyard upkeep runs-advice $(p) $(if $(d),--days $(d)) $(if $(e),--evidence)

init:  ## Build halyard.yaml, wire a project, and check it
	uv run halyard init

# `p` names a project from halyard.yaml, or a directory. With neither, the
# configuration decides — which is the point, and why this does not fall back
# to the working directory: that is almost always the Halyard checkout, and
# gating it means the control plane's own commands go through the hook it is
# serving.
#
#     make wire            every project in halyard.yaml
#     make wire p=alpha    one of them
wire:  ## Put the gate on a project  [p=<project|dir>]
	uv run halyard wire $(p)

unwire:  ## Take the gate off again  [p=<project|dir>]
	uv run halyard unwire $(p)

# Costs real turns on a real model: it drives each runtime into the gate and
# reads what happened. Kept out of `check` for that reason.
verify:  ## Prove the gate stops things, by running into it  [r=<runtime>]
	uv run halyard verify $(r)

test:  ## Run the test suite
	uv run pytest -q

lint:  ## Lint and check formatting
	uv run ruff check .
	uv run ruff format --check .

fmt:  ## Format
	uv run ruff format .

check: lint test  ## What CI runs
