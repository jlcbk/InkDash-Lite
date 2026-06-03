.PHONY: help run ci test

PYTHON ?= python3
HOST ?= 0.0.0.0
PORT ?= 8080

help:
	@echo "InkDash Lite"
	@echo "  make run      启动服务"
	@echo "  make ci       运行本地检查"
	@echo "  make test     运行单元测试"

run:
	$(PYTHON) app.py --host $(HOST) --port $(PORT)

ci:
	$(PYTHON) -m py_compile app.py
	$(PYTHON) -m unittest discover -s tests

test:
	$(PYTHON) -m unittest discover -s tests
