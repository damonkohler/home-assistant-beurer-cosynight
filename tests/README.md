# Beurer CosyNight Test Suite

## Setup

```bash
cd /home/claude/haos-config/repos/home-assistant-beurer-cosynight
python -m venv venv
venv/bin/pip install -r requirements-dev.txt
```

## Running Tests

```bash
# All tests
PYTHONPATH=. ./venv/bin/python -m pytest tests/ -v

# Single file
PYTHONPATH=. ./venv/bin/python -m pytest tests/test_number.py -v

# Single test
PYTHONPATH=. ./venv/bin/python -m pytest tests/test_number.py::TestTimerNumber::test_default_value -v

# With coverage
PYTHONPATH=. ./venv/bin/python -m pytest tests/ --cov=custom_components/beurer_cosynight --cov-report=term-missing -v

# Stop on first failure
PYTHONPATH=. ./venv/bin/python -m pytest tests/ -x -v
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
| `test_select.py` | `select.py` | `BodyZone`/`FeetZone` entities: option reading, quickstart dispatch, lock serialization, TOCTOU race prevention |
| `test_sensor.py` | `sensor.py` | `DeviceTimerSensor` entity: native_value from coordinator, device class, platform setup |

## Conventions

- **Async tests**: All async tests use `pytest-asyncio` with `asyncio_mode = "auto"` (no explicit `@pytest.mark.asyncio` needed).
- **Mocking style**: `from unittest.mock import AsyncMock, MagicMock, patch` (direct imports).
- **Fixtures**: Shared fixtures live in `conftest.py`. Per-file fixtures are defined at the top of each test file.
- **Test doubles**: `FakeHttpClient` (protocol boundary stub) for the HTTP layer. Mock coordinators with real `asyncio.Lock` for concurrency tests.
- **Assertions**: Tests assert on behavioral outcomes (return values, side effects, state changes), not internal wiring.
