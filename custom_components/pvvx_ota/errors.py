"""Translated exceptions: every user-facing error is a translation key under ``exceptions`` in strings.json."""

from __future__ import annotations

from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError

from .const import DOMAIN
from .ota import (
    FirmwareFetchError,
    NotPvvxError,
    OtaLinkLost,
    OtaSlowLink,
    OtaTimeout,
    OtaUnverified,
    ProbeLinkError,
)


def _placeholders(values: dict[str, object]) -> dict[str, str]:
    return {key: str(value) for key, value in values.items()}


def ha_error(key: str, **placeholders: object) -> HomeAssistantError:
    """A failure of the operation (the sensor, the link, a proxy)."""
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=_placeholders(placeholders)
    )


def validation_error(key: str, **placeholders: object) -> ServiceValidationError:
    """Input the caller can fix (a bad value, a path that is not allowed, a missing confirmation)."""
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=_placeholders(placeholders)
    )


def not_ready(key: str, **placeholders: object) -> ConfigEntryNotReady:
    """The entry cannot be set up yet; Home Assistant retries."""
    return ConfigEntryNotReady(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=_placeholders(placeholders)
    )


def ota_error(name: str, err: Exception) -> HomeAssistantError:
    """A failed Bluetooth operation. The common classes get a text of their own (so the whole message is translated);
    anything else keeps the sensor's own wording after a translated prefix."""
    if isinstance(err, OtaTimeout):
        return ha_error("sensor_timeout", name=name)
    if isinstance(err, OtaLinkLost):
        return ha_error("link_lost", name=name)
    if isinstance(err, OtaSlowLink):
        return ha_error("slow_link", name=name)
    if isinstance(err, ProbeLinkError):  # before NotPvvxError (its parent)
        return ha_error("sensor_no_reply", name=name)
    if isinstance(err, NotPvvxError):
        return ha_error("not_pvvx", name=name)
    return ha_error("sensor_error", name=name, error=err)


def flash_reason(err: Exception) -> str | None:
    """The translated class of a flash failure (a suffix of the ``flash_failed_*`` keys), None for anything else."""
    if isinstance(err, OtaUnverified):
        return "unverified"
    if isinstance(err, OtaTimeout):
        return "timeout"
    if isinstance(err, OtaLinkLost):
        return "link_lost"
    if isinstance(err, OtaSlowLink):
        return "slow_link"
    if isinstance(err, FirmwareFetchError):
        return "download"
    return None


def flash_error(name: str, reason: str | None, text: str) -> HomeAssistantError:
    """The error of a failed flash: the common classes (``reason``, see flash_reason) have a complete translated text;
    anything else keeps the English ``text`` after a translated prefix. The technical detail is in the log either way."""
    if reason is None:
        return ha_error("flash_failed", name=name, error=text)
    return ha_error(f"flash_failed_{reason}", name=name)
