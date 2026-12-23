FULLTAG=registry.example.com/ai-inbox:latest
DOCKERFILE=Dockerfile
all: build

build:
	docker build -t $(FULLTAG) -f $(DOCKERFILE) --build-arg BUILD_COMMIT=$(shell git rev-parse HEAD) .

rebuild:
	docker build --no-cache -t $(FULLTAG) -f $(DOCKERFILE) --build-arg BUILD_COMMIT=$(shell git rev-parse HEAD) .

push: build
	docker push $(FULLTAG)

test:
	python -m pytest -q
