# Beurer CosyNight Test Suite

## Setup

With [uv](https://docs.astral.sh/uv/), from the repository's root:

```bash
uv venv
uv pip install -r requirements-dev.txt
```

`.python-version` names the Python version and `requirements-dev.txt` pins every package, so the tests, ruff and mypy run on the same versions here and on GitHub. The pins are for Linux.

## Running Tests

```bash
# All tests
uv run --no-project pytest tests

# Single file
uv run --no-project pytest tests/test_number.py -v

# Single test
uv run --no-project pytest tests/test_number.py::TestTimerNumber::test_default_value -v

# With coverage
uv run --no-project pytest tests --cov=custom_components/beurer_cosynight --cov-report=term-missing

# Stop on first failure
uv run --no-project pytest tests -x
```

## Lint and Types

```bash
uv run --no-project ruff check .
uv run --no-project ruff format --check .
uv run --no-project mypy custom_components tests
```

## Test Structure

| File | Module Under Test | Description |
|---|---|---|
| `conftest.py` | -- | Shared fixtures: `mock_hass`, `mock_hub_async`, `FakeHttpClient`, `make_cloud`, mock constants |
| `fake_beurer_cloud.py` | -- | `FakeBeurerCloud`: Beurer's SSO token endpoint and CosyNight v2 device API behind a real `aiohttp.ClientSession` |
| `ha_rig.py` | -- | Real test Home Assistant instances on a `FakeBeurerCloud`; restarts reuse the config directory |
| `test_api_client.py` | `beurer_cosynight.py` | Dataclass fields (`Device`, `Status`, `Quickstart`) |
| `test_api_client_async.py` | `beurer_cosynight.py` | Async API client over `FakeHttpClient`: grants, login rejection, stored login state, refresh, device access, get_status, list_devices, quickstart, error hierarchy |
| `test_api_client_cloud.py` | `beurer_cosynight.py` | API client against `FakeBeurerCloud`: SSO grants, token shapes, 80% refresh, rotation, shared grants, v2 device calls |
| `test_button.py` | `button.py` | `StopButton` entity: press sends quickstart with zeros, error handling, entity metadata |
| `test_config_flow.py` | `config_flow.py` | Config flow forms, reauth and the stored login state, translations, flow metadata |
| `test_config_flow_cloud.py` | `config_flow.py` | One form error per failure class, resubmission, empty device list, account mismatch |
| `test_coordinator.py` | `coordinator.py` | Coordinator: update interval, data fetching, error mapping, quickstart lock |
| `test_http_client.py` | `conftest.py`, `beurer_cosynight.py` | `FakeHttpClient` test double; `AiohttpClient` error mapping |
| `test_init.py` | `__init__.py` | Integration setup/unload, quickstart service handler, schema validation, platform list |
| `test_init_cloud.py` | `__init__.py`, `coordinator.py` | Setup, polling, re-auth and restarts in a real test HA on `FakeBeurerCloud` |
| `test_number.py` | `number.py` | `TimerNumber` entity: range/step/mode/unit, timespan conversion, state restoration, platform setup |
| `test_repository_contract.py` | -- | What HACS and hassfest read: owner, issue page, version, minimum Home Assistant version |
| `test_select.py` | `select.py` | `BodyZone`/`FeetZone` entities: option reading, quickstart dispatch, lock serialization, TOCTOU race prevention |
| `test_sensor.py` | `sensor.py` | `DeviceTimerSensor` entity: native_value from coordinator, device class, platform setup |

## Conventions

- **Async tests**: All async tests use `pytest-asyncio` with `asyncio_mode = "auto"` (no explicit `@pytest.mark.asyncio` needed).
- **Mocking style**: `from unittest.mock import AsyncMock, MagicMock, patch` (direct imports).
- **Fixtures**: Shared fixtures live in `conftest.py`. Per-file fixtures are defined at the top of each test file.
- **Test doubles**: `FakeHttpClient` (protocol boundary stub) for the HTTP layer. Mock coordinators with real `asyncio.Lock` for concurrency tests.
- **Assertions**: Tests assert on behavioral outcomes (return values, side effects, state changes), not internal wiring.
