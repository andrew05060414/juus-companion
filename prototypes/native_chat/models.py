"""Environment-configured model profiles for local one-on-one chat."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from prototypes.shared.model_gateway import ModelGateway, OpenAICompatibleGateway


@dataclass(frozen=True, slots=True)
class ModelProfile:
    id: str
    label: str
    model_name: str
    base_url: str | None
    api_key_env: str

    @property
    def configured(self) -> bool:
        return bool(self.base_url)


_NO_KEY_ENV = "JUUS_NATIVE_CHAT_NO_API_KEY"
_PLACEHOLDER_MARKERS = ("example.invalid", "replace-with", "placeholder", "changeme")


def _usable_env(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        return ""
    lowered = value.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return ""
    return value


def _paired_shared_gateway(env: Mapping[str, str]) -> tuple[str, str]:
    juus_base_url = _usable_env(env, "JUUS_MODEL_BASE_URL")
    if juus_base_url:
        key_env = "JUUS_MODEL_API_KEY" if _usable_env(env, "JUUS_MODEL_API_KEY") else _NO_KEY_ENV
        return juus_base_url, key_env

    ninerouter_base_url = _usable_env(env, "NINEROUTER_URL")
    if ninerouter_base_url:
        key_env = "NINEROUTER_KEY" if _usable_env(env, "NINEROUTER_KEY") else _NO_KEY_ENV
        return ninerouter_base_url, key_env

    return "", _NO_KEY_ENV


def load_model_profiles(environ: Mapping[str, str] | None = None) -> tuple[ModelProfile, ...]:
    """Load two logical comparison lanes without hardcoding endpoints or secrets."""

    env = os.environ if environ is None else environ
    shared_base_url, shared_key_env = _paired_shared_gateway(env)

    def profile(prefix: str, profile_id: str, label: str, default_model: str) -> ModelProfile:
        lane_base_url = _usable_env(env, f"JUUS_{prefix}_BASE_URL")
        lane_key = f"JUUS_{prefix}_API_KEY" if _usable_env(env, f"JUUS_{prefix}_API_KEY") else ""
        if lane_base_url:
            base_url = lane_base_url
            api_key_env = lane_key or _NO_KEY_ENV
        else:
            base_url = shared_base_url
            api_key_env = shared_key_env
        return ModelProfile(
            id=profile_id,
            label=label,
            model_name=env.get(f"JUUS_{prefix}_MODEL", default_model).strip() or default_model,
            base_url=base_url or None,
            api_key_env=api_key_env,
        )

    return (
        profile("GEMINI", "gemini-carbon", "Gemini 4 Carbon", "gemini-4-carbon"),
        profile(
            "SONNET",
            "sonnet",
            "Sonnet",
            env.get("NINEROUTER_SONNET_MODEL", "sonnet").strip() or "sonnet",
        ),
    )


class GatewayRouter:
    def __init__(
        self, gateways: Mapping[str, ModelGateway], profiles: Sequence[ModelProfile]
    ) -> None:
        self._gateways = dict(gateways)
        self.profiles = tuple(profiles)

    def complete(
        self, model_id: str, *, messages: Sequence[Mapping[str, str]], metadata: Mapping[str, str]
    ) -> str:
        try:
            gateway = self._gateways[model_id]
        except KeyError as exc:
            raise RuntimeError(f"unknown model profile: {model_id}") from exc
        return gateway.complete(messages=messages, metadata=metadata)

    @classmethod
    def from_profiles(
        cls,
        profiles: Sequence[ModelProfile],
        *,
        timeout_seconds: float = 45.0,
        reject_cut_off: bool = False,
    ) -> GatewayRouter:
        gateways: dict[str, ModelGateway] = {}
        for profile in profiles:
            if profile.base_url:
                gateways[profile.id] = OpenAICompatibleGateway(
                    profile.base_url,
                    model=profile.model_name,
                    api_key_env=profile.api_key_env,
                    timeout_seconds=timeout_seconds,
                    reject_cut_off=reject_cut_off,
                )
        return cls(gateways, profiles)

    def gateway_map(self) -> dict[str, ModelGateway]:
        return dict(self._gateways)

    def unconfigured_labels(self) -> list[str]:
        return [profile.label for profile in self.profiles if not profile.configured]
