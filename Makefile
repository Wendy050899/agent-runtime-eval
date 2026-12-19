# agent-runtime-eval - cross-platform GNU make entry points.
# Recipe lines are tab-indented and delegate to Python (scripts/tasks.py, scripts/env_setup.py,
# scripts/clean.py, run_all.py), so no POSIX utilities (rm/cp/cat/python3) are required.
# Windows 11: GNU Make 4.4.1 (E:\MSYS2\ucrt64\bin) works from cmd.exe, PowerShell or MSYS2.
# Override the base interpreter with: make PYTHON=py lint
PYTHON ?= python

.PHONY: install lint format typecheck test coverage demo eval eval-bad eval-regression eval-extended eval-openai run-all api docker-build docker-up docker-down clean

install:
	$(PYTHON) scripts/env_setup.py

lint:
	$(PYTHON) scripts/tasks.py lint

format:
	$(PYTHON) scripts/tasks.py format

typecheck:
	$(PYTHON) scripts/tasks.py typecheck

test:
	$(PYTHON) scripts/tasks.py test

coverage:
	$(PYTHON) scripts/tasks.py coverage

demo:
	$(PYTHON) scripts/tasks.py demo

# Full EvalOps gate on the baseline dataset (expected: PASS, exit 0).
eval:
	$(PYTHON) scripts/tasks.py eval

# Fault-injection proof: bad policy must trip the gate (expected: exit 1, gate FAILED).
eval-bad:
	$(PYTHON) scripts/tasks.py eval-bad

eval-regression:
	$(PYTHON) scripts/tasks.py eval-regression

eval-extended:
	$(PYTHON) scripts/tasks.py eval-extended

eval-openai:
	$(PYTHON) scripts/tasks.py eval-openai

# Make-free pipeline: create .venv -> install -> lint -> typecheck -> test -> demo -> eval gates.
run-all:
	$(PYTHON) run_all.py

api:
	$(PYTHON) scripts/tasks.py api

docker-build:
	docker compose build

docker-up:
	docker compose up -d

docker-down:
	docker compose down

clean:
	$(PYTHON) scripts/clean.py
