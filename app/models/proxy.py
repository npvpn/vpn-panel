import json
import re
from enum import Enum
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.host_balancing import HostBalancing
from app.models.host_injection import HostInjection
from app.utils.system import random_password
from xray_api.types.account import (
    ShadowsocksAccount,
    ShadowsocksMethods,
    TrojanAccount,
    VLESSAccount,
    VMessAccount,
    XTLSFlows,
)

FRAGMENT_PATTERN = re.compile(r"^((\d{1,4}-\d{1,4})|(\d{1,4})),((\d{1,3}-\d{1,3})|(\d{1,3})),(tlshello|\d|\d\-\d)$")

NOISE_PATTERN = re.compile(
    r"^(rand:(\d{1,4}-\d{1,4}|\d{1,4})|str:.+|hex:.+|base64:.+)(,(\d{1,4}-\d{1,4}|\d{1,4}))?(&(rand:(\d{1,4}-\d{1,4}|\d{1,4})|str:.+|hex:.+|base64:.+)(,(\d{1,4}-\d{1,4}|\d{1,4}))?)*$"
)

_FINALMASK_ROOT_KEYS = frozenset({"tcp", "udp", "quicParams"})
_FINALMASK_MAX_BYTES = 16384


def _validate_finalmask_layer(layer: object, label: str) -> None:
    if not isinstance(layer, list) or not layer:
        raise ValueError(f"finalmask.{label} must be a non-empty array")
    for item in layer:
        if not isinstance(item, dict) or set(item) - {"type", "settings"}:
            raise ValueError(f"finalmask.{label} items must be objects with type and settings")
        mask_type = item.get("type")
        settings = item.get("settings")
        if not isinstance(mask_type, str) or not mask_type.strip():
            raise ValueError(f"finalmask.{label} type must be a non-empty string")
        if not isinstance(settings, dict):
            raise ValueError(f"finalmask.{label} settings must be an object")
        if mask_type != "fragment":
            continue
        if "interval" in settings:
            raise ValueError("finalmask fragment uses delay or delays, not interval")
        if "packets" not in settings:
            raise ValueError("finalmask fragment requires packets")
        if "length" not in settings and "lengths" not in settings:
            raise ValueError("finalmask fragment requires length or lengths")
        if "delay" not in settings and "delays" not in settings:
            raise ValueError("finalmask fragment requires delay or delays")
        for name in ("length", "delay"):
            if name not in settings:
                continue
            value = settings[name]
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError(f"finalmask fragment {name} must be an integer or a string")


class ProxyTypes(str, Enum):
    # proxy_type = protocol

    VMess = "vmess"
    VLESS = "vless"
    Trojan = "trojan"
    Shadowsocks = "shadowsocks"

    @property
    def account_model(self):
        if self == self.VMess:
            return VMessAccount
        if self == self.VLESS:
            return VLESSAccount
        if self == self.Trojan:
            return TrojanAccount
        if self == self.Shadowsocks:
            return ShadowsocksAccount

    @property
    def settings_model(self):
        if self == self.VMess:
            return VMessSettings
        if self == self.VLESS:
            return VLESSSettings
        if self == self.Trojan:
            return TrojanSettings
        if self == self.Shadowsocks:
            return ShadowsocksSettings


class ProxySettings(BaseModel, use_enum_values=True):
    @classmethod
    def from_dict(cls, proxy_type: ProxyTypes, _dict: dict):
        return ProxyTypes(proxy_type).settings_model.model_validate(_dict)

    def dict(self, *, no_obj=False, **kwargs):
        if no_obj:
            return json.loads(self.json())
        return super().dict(**kwargs)


class VMessSettings(ProxySettings):
    id: UUID = Field(default_factory=uuid4)

    def revoke(self):
        self.id = uuid4()


class VLESSSettings(ProxySettings):
    id: UUID = Field(default_factory=uuid4)
    flow: XTLSFlows = XTLSFlows.NONE

    def revoke(self):
        self.id = uuid4()


class TrojanSettings(ProxySettings):
    password: str = Field(default_factory=random_password)
    flow: XTLSFlows = XTLSFlows.NONE

    def revoke(self):
        self.password = random_password()


class ShadowsocksSettings(ProxySettings):
    password: str = Field(default_factory=random_password)
    method: ShadowsocksMethods = ShadowsocksMethods.CHACHA20_POLY1305

    def revoke(self):
        self.password = random_password()


class ProxyHostSecurity(str, Enum):
    inbound_default = "inbound_default"
    none = "none"
    tls = "tls"


ProxyHostALPN = Enum(
    "ProxyHostALPN",
    {
        "none": "",
        "h3": "h3",
        "h2": "h2",
        "http/1.1": "http/1.1",
        "h3,h2,http/1.1": "h3,h2,http/1.1",
        "h3,h2": "h3,h2",
        "h2,http/1.1": "h2,http/1.1",
    },
)


ProxyHostFingerprint = Enum(
    "ProxyHostFingerprint",
    {
        "none": "",
        "chrome": "chrome",
        "firefox": "firefox",
        "safari": "safari",
        "ios": "ios",
        "android": "android",
        "edge": "edge",
        "360": "360",
        "qq": "qq",
        "random": "random",
        "randomized": "randomized",
    },
)


class FormatVariables(dict):
    def __missing__(self, key):
        return key.join("{}")


class ManagedHostOption(BaseModel):
    id: int
    entry_node_id: int
    entry_node_name: str
    entry_inbound_tag: str
    mode: Literal["haproxy", "xray"]
    public_address: str
    public_port: int
    exit_node_id: int
    exit_node_name: str
    exit_inbound_tag: str
    profile_inbound_tag: str


class ProxyHost(BaseModel):
    managed_route_id: int | None = Field(default=None, gt=0)
    # NPVPN-2044: id нужен для upsert в update_hosts. None на запись = новый хост.
    # Класс один на чтение и запись (crud.py: ProxyHost as ProxyHostModify), поэтому
    # id заодно появляется в ответе GET — фронт обязан вернуть его назад, иначе хост
    # будет пересоздан и потеряет пины с отметкой аренды.
    id: int | None = None
    remark: str
    address: str = ""
    is_placeholder: bool = False
    port: int | None = Field(None, nullable=True)
    sni: str | None = Field(None, nullable=True)
    host: str | None = Field(None, nullable=True)
    path: str | None = Field(None, nullable=True)
    security: ProxyHostSecurity = ProxyHostSecurity.inbound_default
    alpn: ProxyHostALPN = ProxyHostALPN.none
    fingerprint: ProxyHostFingerprint = ProxyHostFingerprint.none
    bot_usernames: list[str] = Field(default_factory=list)
    # NPVPN-2044: боты, которым этот хост отмечен арендованным. Подмножество
    # bot_usernames — аренда без доступа бессмысленна (проверяется в update_hosts).
    rented_bot_usernames: list[str] = Field(default_factory=list)
    node_ids: list[int] = Field(default_factory=list)
    # Профиль клиентского routing (NPVPN-2024). None — фолбэк на профиль `default`.
    client_config_id: int | None = None
    # Read-only template metadata for form validation; never persisted from requests.
    template_injection: HostInjection | None = None
    host_injection: HostInjection | None = None
    group_tag: str = Field(default="", max_length=128)
    is_hidden: bool = False
    balancing: HostBalancing | None = None
    balancer_nodes_source: Literal["host", "selected"] = "host"
    balancer_node_ids: list[Annotated[int, Field(strict=True, gt=0)]] = Field(default_factory=list)
    allowinsecure: bool | None = None
    is_disabled: bool | None = None
    mux_enable: bool | None = None
    fragment_setting: str | None = Field(None, nullable=True)
    noise_setting: str | None = Field(None, nullable=True)
    random_user_agent: bool | None = None
    use_sni_as_host: bool | None = None
    xhttp_extra: dict | None = None
    finalmask: dict | None = None
    # NPVPN-2072: сужение адресов настраивается на хосте. size=None/0 — отдавать все
    # адреса; rotation_days=None — дефолт _DEFAULT_ROTATION_DAYS при чтении настроек.
    address_subset_enabled: bool = False
    address_subset_size: int | None = None
    address_rotation_days: int | None = None
    order: int | None = None  # None on write = append to the end
    model_config = ConfigDict(from_attributes=True)

    @field_validator("remark", mode="after")
    def validate_remark(cls, v):
        try:
            v.format_map(FormatVariables())
        except ValueError as exc:
            raise ValueError("Invalid formatting variables")

        return v

    @field_validator("address", mode="after")
    def validate_address(cls, v):
        try:
            v.format_map(FormatVariables())
        except ValueError as exc:
            raise ValueError("Invalid formatting variables")

        return v

    @field_validator("fragment_setting", check_fields=False)
    @classmethod
    def validate_fragment(cls, v):
        if v and not FRAGMENT_PATTERN.match(v):
            raise ValueError("Fragment setting must be like this: length,interval,packet (10-100,100-200,tlshello).")
        return v

    @field_validator("noise_setting", check_fields=False)
    @classmethod
    def validate_noise(cls, v):
        if v:
            if not NOISE_PATTERN.match(v):
                raise ValueError("Noise setting must be like this: packet,delay (rand:10-20,100-200).")
            if len(v) > 2000:
                raise ValueError("Noise can't be longer that 2000 character")
        return v

    @field_validator("xhttp_extra", check_fields=False)
    @classmethod
    def validate_xhttp_extra(cls, v):
        if v is not None and not isinstance(v, dict):
            raise ValueError("xhttp_extra must be a JSON object")
        return v

    @model_validator(mode="after")
    def validate_regular_address(self):
        if not self.is_placeholder and "address" not in self.model_fields_set:
            raise ValueError("address is required for a regular host")
        return self

    @model_validator(mode="after")
    def validate_finalmask(self):
        mask = self.finalmask
        if mask is None:
            return self
        if not isinstance(mask, dict) or not mask:
            raise ValueError("finalmask must be a non-empty JSON object")
        if set(mask) - _FINALMASK_ROOT_KEYS:
            raise ValueError("finalmask allows only tcp, udp and quicParams")
        encoded = json.dumps(mask, separators=(",", ":"), ensure_ascii=False).encode()
        if len(encoded) > _FINALMASK_MAX_BYTES:
            raise ValueError("finalmask JSON must be at most 16384 bytes")
        if "tcp" in mask:
            _validate_finalmask_layer(mask["tcp"], "tcp")
        if "udp" in mask:
            _validate_finalmask_layer(mask["udp"], "udp")
        quic = mask.get("quicParams")
        if quic is not None and not isinstance(quic, dict):
            raise ValueError("finalmask.quicParams must be an object")
        if (self.fragment_setting or "").strip():
            raise ValueError("fragment_setting and finalmask cannot both be set")
        return self


class ProxyInbound(BaseModel):
    tag: str
    protocol: ProxyTypes
    network: str
    tls: str
    port: int | str
