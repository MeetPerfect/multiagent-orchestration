# Estuary 本地校验入口：make check 一条命令跑完 lint + 单测 + 回归回放（与 CI 同口径）。
PY ?= python3
RUFF ?= ruff
POC := poc

.PHONY: install test lint replay check

# 装成可编辑包并带上 dev 依赖（含锁版 ruff）
install:
	$(PY) -m pip install -e "./$(POC)[dev]"

# 全量单测（零第三方依赖）
test:
	cd $(POC) && PYTHONPATH=src $(PY) -m unittest discover -s tests

# ruff 版本与 CI 一致（0.17.8，poc/pyproject.toml 的 dev 依赖与 required-version）
lint:
	cd $(POC) && $(RUFF) check .

# 回归回放：有回退退出码 1
replay:
	cd $(POC) && PYTHONPATH=src $(PY) -m orchestra.replay

check: lint test replay