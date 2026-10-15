PYTHON ?= python3
NODE ?= .tools/node/node-v24.21.0-linux-x64/bin/node
WEB_EXT ?= node_modules/web-ext/bin/web-ext
VENV_PYTHON ?= .venv/bin/python

.PHONY: test test-js extension-lint extension-build extension-sign-unlisted browser-test python-wheel check

test:
	PYTHONPATH=src $(PYTHON) -m unittest discover --start-directory tests --top-level-directory . -v

test-js:
	$(NODE) --test tests-js/*.test.js

extension-lint:
	$(NODE) $(WEB_EXT) lint --source-dir extension

extension-build:
	$(NODE) $(WEB_EXT) build --source-dir extension --artifacts-dir .artifacts/web-ext --overwrite-dest

extension-sign-unlisted:
	@test -n "$$WEB_EXT_API_KEY" || (echo "WEB_EXT_API_KEY is required; refusing to sign" >&2; exit 1)
	@test -n "$$WEB_EXT_API_SECRET" || (echo "WEB_EXT_API_SECRET is required; refusing to sign" >&2; exit 1)
	$(NODE) $(WEB_EXT) sign --source-dir extension --artifacts-dir .artifacts/web-ext --channel=unlisted --api-key "$$WEB_EXT_API_KEY" --api-secret "$$WEB_EXT_API_SECRET"

browser-test: extension-build
	SE_CACHE_PATH="$(CURDIR)/.tools/selenium-cache" PYTHONPATH=src $(VENV_PYTHON) -m unittest tests.test_extension_browser -v

python-wheel:
	$(PYTHON) -m pip wheel --no-deps --wheel-dir .artifacts/python-dist .

check: test test-js extension-lint extension-build
