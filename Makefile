# 自动优先用 .venv 里的解释器（本机默认 python 是 3.10，不满足 >=3.11）
ifeq ($(OS),Windows_NT)
VENV_PY := .venv/Scripts/python.exe
else
VENV_PY := .venv/bin/python
endif

PYTHON ?= $(if $(wildcard $(VENV_PY)),$(VENV_PY),python)

.PHONY: install test lint check

install:
	$(PYTHON) -m pip install -e ".[dev]"

test:
	$(PYTHON) -m pytest

lint:
	$(PYTHON) -m ruff check .

check: lint test