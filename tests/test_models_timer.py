from typing import Any

import pytest
from pydantic import ValidationError

from mqttcommander.models import TasmotaTimerConfig

TIMER: dict[str, Any] = {
    "Enable": 1,
    "Mode": 0,
    "Time": "22:00",
    "Window": 0,
    "Days": "1111111",
    "Repeat": 1,
    "Output": 1,
}


@pytest.mark.parametrize("action", [0, 1, 2, 3])
def test_timer_action_accepts_off_on_toggle_rule(action: int) -> None:
    timer = TasmotaTimerConfig.model_validate({**TIMER, "Action": action})
    assert timer.action == action


@pytest.mark.parametrize("action", [-1, 4, 16])
def test_timer_action_rejects_out_of_range(action: int) -> None:
    with pytest.raises(ValidationError):
        TasmotaTimerConfig.model_validate({**TIMER, "Action": action})


def test_timer_output_still_starts_at_one() -> None:
    with pytest.raises(ValidationError):
        TasmotaTimerConfig.model_validate({**TIMER, "Output": 0, "Action": 0})
