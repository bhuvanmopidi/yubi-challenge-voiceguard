# One-command entry points. `make run` builds the image and runs the pipeline end to end.
IMAGE ?= voiceguard
OUT   ?= $(CURDIR)/out

.PHONY: run run-live build test-docker local test lint fmt schema lock train train-docker llm-record clean

run: build                      ## build image + run the end-to-end demo offline (outputs in ./out)
	mkdir -p $(OUT)
	docker run --rm -v "$(OUT):/app/out" $(IMAGE)

run-live: build                 ## same, with the LIVE LLM tier (needs ANTHROPIC_API_KEY in .env)
	mkdir -p $(OUT)
	docker run --rm --env-file .env -e VOICEGUARD_TIER2=live -v "$(OUT):/app/out" $(IMAGE)

build:
	docker build -t $(IMAGE) .

test-docker: build              ## run the full test suite inside the container
	docker run --rm $(IMAGE) pytest

local:                          ## run without Docker (requires uv)
	uv run voiceguard demo

test:
	uv run pytest

lint:
	uv run ruff check src tests scripts
	uv run ruff format --check src tests scripts

fmt:
	uv run ruff format src tests scripts
	uv run ruff check --fix src tests scripts

lock:                           ## after a dependency change: re-lock and re-export the image's requirements
	uv lock
	uv export --frozen --group dev --no-emit-project --no-emit-package ruff --no-emit-package hf-xet -o requirements.lock

schema:                         ## regenerate docs/schema/call.schema.json from the pydantic models
	uv run voiceguard schema > docs/schema/call.schema.json

train:                          ## reproduce the committed Tier 1 model (models/tier1, seed 42)
	uv run voiceguard train --out models/tier1 --seed 42 --vocab-from models/tier1

train-docker: build             ## same, inside the Linux container (canonical build environment)
	docker run --rm -v "$(CURDIR)/models:/app/models" $(IMAGE) voiceguard train --out /app/models/tier1 --seed 42 --vocab-from /app/models/tier1

llm-record:                     ## record real Tier 2 judgements into the committed cache (needs .env)
	uv run voiceguard llm-record

clean:
	rm -rf out .pytest_cache .ruff_cache

select-model:                   ## 5-seed stability study; ship the median-calibration-AP seed
	uv run voiceguard train-seeds --work out/seeds --ship

bench:                          ## benchmark harness -> docs/benchmark_report.html (~35 s)
	uv run voiceguard bench --out out/bench --publish docs/benchmark_report.html

replay:                         ## live replay demo page -> docs/replay.html
	uv run voiceguard replay --out docs/replay.html
