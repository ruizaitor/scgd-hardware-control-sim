"""Adapters to plug RemotePlasmaPromptBridge cleanly into GELP-dev-interfaz/main.py.

Preserves the exact signatures of:
- ``confirm_operator_action(owner, message, logger=None, timeout=60.0)``
- ``ScheduleTestingPage._confirm_discharge_before_pump_stop(self)``

When a remote schedule execution scope is active, prompts are bridged exclusively
to the originating remote admin session without ever opening a Tkinter modal on
the Raspberry Pi. When no remote scope is active, local Tkinter behavior is
preserved untouched.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from bridge.plasma_prompt_bridge import RemotePlasmaPromptBridge

DEFAULT_FINISH_DISCHARGE_OFF_MESSAGE = "Put discharge off to finish sequence"


def make_bridged_confirm_operator_action(
    local_confirm_fn: Callable[..., bool],
    prompt_bridge: RemotePlasmaPromptBridge,
) -> Callable[..., bool]:
    """Wrap ``confirm_operator_action(owner, message, logger=None, timeout=60.0)``."""

    @functools.wraps(local_confirm_fn)
    def bridged_confirm_operator_action(
        owner: Any,
        message: str,
        logger: Callable[[str], None] | None = None,
        timeout: float = 60.0,
    ) -> bool:
        remote_result = prompt_bridge.request_confirmation(
            message,
            kind=None,
            timeout=timeout,
            logger=logger,
        )
        if remote_result is not None:
            return bool(remote_result)
        return bool(local_confirm_fn(owner, message, logger=logger, timeout=timeout))

    return bridged_confirm_operator_action


def make_bridged_discharge_off_confirm(
    local_confirm_fn: Callable[[Any], bool],
    prompt_bridge: RemotePlasmaPromptBridge,
    *,
    message: str = DEFAULT_FINISH_DISCHARGE_OFF_MESSAGE,
    timeout: float = 60.0,
) -> Callable[[Any], bool]:
    """Wrap ``ScheduleTestingPage._confirm_discharge_before_pump_stop(self)``."""

    @functools.wraps(local_confirm_fn)
    def bridged_confirm_discharge_before_pump_stop(self: Any) -> bool:
        page_logger = getattr(self, "_log", None)
        remote_result = prompt_bridge.request_confirmation(
            message,
            kind="plasma_off",
            timeout=timeout,
            logger=page_logger if callable(page_logger) else None,
        )
        if remote_result is not None:
            return bool(remote_result)
        return bool(local_confirm_fn(self))

    return bridged_confirm_discharge_before_pump_stop


def install_interfaz_prompt_adapters(
    main_module: Any,
    schedule_page_cls: type,
    prompt_bridge: RemotePlasmaPromptBridge,
) -> None:
    """Install both plasma confirmation wrappers on GELP-dev-interfaz/main.py in-place."""
    if not getattr(main_module.confirm_operator_action, "_gelp_remote_bridged", False):
        wrapped_confirm = make_bridged_confirm_operator_action(
            main_module.confirm_operator_action,
            prompt_bridge,
        )
        wrapped_confirm._gelp_remote_bridged = True  # type: ignore[attr-defined]
        main_module.confirm_operator_action = wrapped_confirm

    if not getattr(
        schedule_page_cls._confirm_discharge_before_pump_stop,
        "_gelp_remote_bridged",
        False,
    ):
        wrapped_discharge = make_bridged_discharge_off_confirm(
            schedule_page_cls._confirm_discharge_before_pump_stop,
            prompt_bridge,
        )
        wrapped_discharge._gelp_remote_bridged = True  # type: ignore[attr-defined]
        schedule_page_cls._confirm_discharge_before_pump_stop = wrapped_discharge
