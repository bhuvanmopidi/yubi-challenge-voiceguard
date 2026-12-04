# One-command entry points. `make run` builds the image and runs the pipeline end to end.
IMAGE ?= voiceguard
OUT   ?= $(CURDIR)/out

.PHONY: run build test-docker local test lint fmt schema clean

run: build                      ## build image + run pipeline on sample data (outputs in ./out)
	mkdir -p $(OUT)
	docker run --rm -v "$(OUT):/app/out" $(IMAGE)

build:
	docker build -t $(IMAGE) .

test-docker: build              ## run the full test suite inside the container
	docker run --rm $(IMAGE) pytest

local:                          ## run without Docker (requires uv)
	uv run voiceguard run --input data/samples/calls.jsonl --out out

test:
	uv run pytest

lint:
	uv run ruff check src tests
	uv run ruff format --check src tests

fmt:
	uv run ruff format src tests
	uv run ruff check --fix src tests

schema:                         ## regenerate docs/schema/call.schema.json from the pydantic models
	uv run voiceguard schema > docs/schema/call.schema.json

clean:
	rm -rf out .pytest_cache .ruff_cache
