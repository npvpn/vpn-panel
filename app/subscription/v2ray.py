import base64
import copy
import json
import urllib.parse as urlparse
from random import choice
from urllib.parse import quote
from uuid import UUID

from jinja2.exceptions import TemplateNotFound

from app.models.host_balancing import HostBalancing
from app.subscription.funcs import get_grpc_gun, get_grpc_multi
from app.templates import render_template
from app.utils.helpers import UUIDEncoder
from app.xray.client_configs import select_config
from app.xray.host_balancer import apply_host_balancer, pin_host_routes, proxy_outbound_tag
from app.xray.host_injection import InjectionError, strip_injection_directives, validate_composed_tag_graph
from config import (
    EXTERNAL_CONFIG,
    GRPC_USER_AGENT_TEMPLATE,
    MUX_TEMPLATE,
    USER_AGENT_TEMPLATE,
    V2RAY_SETTINGS_TEMPLATE,
    V2RAY_SUBSCRIPTION_TEMPLATE,
)


class V2rayShareLink(str):
    def __init__(self):
        self.links = []

    def add_link(self, link):
        self.links.append(link)

    def render(self, reverse=False):
        if EXTERNAL_CONFIG:
            self.links.append(EXTERNAL_CONFIG)
        if reverse:
            self.links.reverse()
        return self.links

    def add(self, remark: str, address: str, inbound: dict, settings: dict):
        net = inbound["network"]
        multi_mode = inbound.get("multiMode", False)
        old_path: str = inbound["path"]

        if net in ["grpc", "gun"]:
            if multi_mode:
                path = get_grpc_multi(old_path)
            else:
                path = get_grpc_gun(old_path)
            if old_path.startswith("/"):
                path = quote(path, safe="-_.!~*'()")

        else:
            path = old_path

        if inbound["protocol"] == "vmess":
            link = self.vmess(
                remark=remark,
                address=address,
                port=inbound["port"],
                id=settings["id"],
                net=net,
                tls=inbound["tls"],
                sni=inbound.get("sni", ""),
                fp=inbound.get("fp", ""),
                alpn=inbound.get("alpn", ""),
                pbk=inbound.get("pbk", ""),
                sid=inbound.get("sid", ""),
                spx=inbound.get("spx", ""),
                host=inbound["host"],
                path=path,
                type=inbound["header_type"],
                ais=inbound.get("ais", ""),
                fs=inbound.get("fragment_setting", ""),
                multiMode=multi_mode,
                mode=inbound.get("mode", "auto"),
                heartbeatPeriod=inbound.get("heartbeatPeriod", 0),
                xhttp_extra=inbound.get("xhttp_extra"),
            )

        elif inbound["protocol"] == "vless":
            link = self.vless(
                remark=remark,
                address=address,
                port=inbound["port"],
                id=settings["id"],
                flow=settings.get("flow", ""),
                encryption=inbound.get("encryption", "none"),
                net=net,
                tls=inbound["tls"],
                sni=inbound.get("sni", ""),
                fp=inbound.get("fp", ""),
                alpn=inbound.get("alpn", ""),
                pbk=inbound.get("pbk", ""),
                sid=inbound.get("sid", ""),
                spx=inbound.get("spx", ""),
                host=inbound["host"],
                path=path,
                type=inbound["header_type"],
                ais=inbound.get("ais", ""),
                fs=inbound.get("fragment_setting", ""),
                multiMode=multi_mode,
                mode=inbound.get("mode", "auto"),
                heartbeatPeriod=inbound.get("heartbeatPeriod", 0),
                xhttp_extra=inbound.get("xhttp_extra"),
            )

        elif inbound["protocol"] == "trojan":
            link = self.trojan(
                remark=remark,
                address=address,
                port=inbound["port"],
                password=settings["password"],
                flow=settings.get("flow", ""),
                net=net,
                tls=inbound["tls"],
                sni=inbound.get("sni", ""),
                fp=inbound.get("fp", ""),
                alpn=inbound.get("alpn", ""),
                pbk=inbound.get("pbk", ""),
                sid=inbound.get("sid", ""),
                spx=inbound.get("spx", ""),
                host=inbound["host"],
                path=path,
                type=inbound["header_type"],
                ais=inbound.get("ais", ""),
                fs=inbound.get("fragment_setting", ""),
                multiMode=multi_mode,
                mode=inbound.get("mode", "auto"),
                heartbeatPeriod=inbound.get("heartbeatPeriod", 0),
                xhttp_extra=inbound.get("xhttp_extra"),
            )

        elif inbound["protocol"] == "shadowsocks":
            link = self.shadowsocks(
                remark=remark,
                address=address,
                port=inbound["port"],
                password=settings["password"],
                method=settings["method"],
            )
        else:
            return

        self.add_link(link=link)

    @classmethod
    def vmess(
        cls,
        remark: str,
        address: str,
        port: int,
        id: str | UUID,
        host="",
        net="tcp",
        path="",
        type="",
        tls="none",
        sni="",
        fp="",
        alpn="",
        pbk="",
        sid="",
        spx="",
        ais="",
        fs="",
        multiMode: bool = False,
        mode: str = "auto",
        heartbeatPeriod: int = 0,
        xhttp_extra: dict | None = None,
    ):
        payload = {
            "add": address,
            "aid": "0",
            "host": host,
            "id": str(id),
            "net": net,
            "path": path,
            "port": port,
            "ps": remark,
            "scy": "auto",
            "tls": tls,
            "type": type,
            "v": "2",
        }

        if fs:
            payload["fragment"] = fs

        if tls == "tls":
            payload["sni"] = sni
            payload["fp"] = fp
            if alpn:
                payload["alpn"] = alpn
            if fs:
                payload["fragment"] = fs
            if ais:
                payload["allowInsecure"] = 1

        elif tls == "reality":
            payload["sni"] = sni
            payload["fp"] = fp
            payload["pbk"] = pbk
            payload["sid"] = sid
            if spx:
                payload["spx"] = spx

        if net == "grpc":
            if multiMode:
                payload["mode"] = "multi"
            else:
                payload["mode"] = "gun"

        elif net in ("splithttp", "xhttp"):
            payload["type"] = mode
            if xhttp_extra:
                payload["extra"] = copy.deepcopy(xhttp_extra)

        elif net == "ws":
            if heartbeatPeriod:
                payload["heartbeatPeriod"] = heartbeatPeriod

        return "vmess://" + base64.b64encode(json.dumps(payload, sort_keys=True).encode("utf-8")).decode()

    @classmethod
    def vless(
        cls,
        remark: str,
        address: str,
        port: int,
        id: str | UUID,
        net="ws",
        path="",
        host="",
        type="",
        flow="",
        tls="none",
        sni="",
        fp="",
        alpn="",
        pbk="",
        sid="",
        spx="",
        ais="",
        fs="",
        multiMode: bool = False,
        mode: str = "auto",
        heartbeatPeriod: int = 0,
        xhttp_extra: dict | None = None,
        encryption: str = "none",
    ):

        payload = {"security": tls, "type": net, "headerType": type}
        # NPVPN-2657: VLESS Encryption; при none ссылка прежняя — клиенты и так берут none.
        if encryption and encryption != "none":
            payload["encryption"] = encryption
        if flow and (tls in ("tls", "reality") and net in ("tcp", "raw", "kcp") and type != "http"):
            payload["flow"] = flow

        if net == "grpc":
            payload["serviceName"] = path
            payload["authority"] = host
            if multiMode:
                payload["mode"] = "multi"
            else:
                payload["mode"] = "gun"

        elif net == "quic":
            payload["key"] = path
            payload["quicSecurity"] = host

        elif net in ("splithttp", "xhttp"):
            payload["path"] = path
            payload["host"] = host
            payload["mode"] = mode
            if xhttp_extra:
                payload["extra"] = json.dumps(xhttp_extra, separators=(",", ":"))

        elif net == "kcp":
            payload["seed"] = path
            payload["host"] = host

        elif net == "ws":
            payload["path"] = path
            payload["host"] = host
            if heartbeatPeriod:
                payload["heartbeatPeriod"] = heartbeatPeriod

        else:
            payload["path"] = path
            payload["host"] = host

        if tls == "tls":
            payload["sni"] = sni
            payload["fp"] = fp
            if alpn:
                payload["alpn"] = alpn
            if fs:
                payload["fragment"] = fs
            if ais:
                payload["allowInsecure"] = 1

        elif tls == "reality":
            payload["sni"] = sni
            payload["fp"] = fp
            payload["pbk"] = pbk
            payload["sid"] = sid
            if spx:
                payload["spx"] = spx

        return "vless://" + f"{id}@{address}:{port}?" + urlparse.urlencode(payload) + f"#{(urlparse.quote(remark))}"

    @classmethod
    def trojan(
        cls,
        remark: str,
        address: str,
        port: int,
        password: str,
        net="tcp",
        path="",
        host="",
        type="",
        flow="",
        tls="none",
        sni="",
        fp="",
        alpn="",
        pbk="",
        sid="",
        spx="",
        ais="",
        fs="",
        multiMode: bool = False,
        mode: str = "auto",
        heartbeatPeriod: int = 0,
        xhttp_extra: dict | None = None,
    ):

        payload = {"security": tls, "type": net, "headerType": type}
        if flow and (tls in ("tls", "reality") and net in ("tcp", "raw", "kcp") and type != "http"):
            payload["flow"] = flow

        if net == "grpc":
            payload["serviceName"] = path
            payload["authority"] = host
            if multiMode:
                payload["mode"] = "multi"
            else:
                payload["mode"] = "gun"

        elif net in ("splithttp", "xhttp"):
            payload["path"] = path
            payload["host"] = host
            payload["mode"] = mode
            if xhttp_extra:
                payload["extra"] = json.dumps(xhttp_extra, separators=(",", ":"))

        elif net == "quic":
            payload["key"] = path
            payload["quicSecurity"] = host

        elif net == "kcp":
            payload["seed"] = path
            payload["host"] = host

        elif net == "ws":
            payload["path"] = path
            payload["host"] = host
            if heartbeatPeriod:
                payload["heartbeatPeriod"] = heartbeatPeriod

        else:
            payload["path"] = path
            payload["host"] = host

        if tls == "tls":
            payload["sni"] = sni
            payload["fp"] = fp
            if alpn:
                payload["alpn"] = alpn
            if fs:
                payload["fragment"] = fs
            if ais:
                payload["allowInsecure"] = 1
        elif tls == "reality":
            payload["sni"] = sni
            payload["fp"] = fp
            payload["pbk"] = pbk
            payload["sid"] = sid
            if spx:
                payload["spx"] = spx

        return (
            "trojan://"
            + f"{urlparse.quote(password, safe=':')}@{address}:{port}?"
            + urlparse.urlencode(payload)
            + f"#{urlparse.quote(remark)}"
        )

    @classmethod
    def shadowsocks(cls, remark: str, address: str, port: int, password: str, method: str):
        return (
            "ss://"
            + base64.b64encode(f"{method}:{password}".encode()).decode()
            + f"@{address}:{port}#{urlparse.quote(remark)}"
        )


class V2rayJsonConfig(str):
    _choose = staticmethod(choice)

    def __new__(cls, configs=None, default_id=None):
        # str subclass: __new__ must absorb the kwargs, or str.__new__ would reject them with TypeError
        return super().__new__(cls)

    def __init__(self, configs=None, default_id=None):
        self.config = []
        # {id документа: распарсенный полный конфиг}; пустые тела сюда не попадают.
        self.configs = configs or {}
        # Вторая ступень фолбэка: документ `default` для хостов БЕЗ собственной
        # привязки (host.client_config_id = NULL).
        self.default_id = default_id
        self._file_template_cache = None
        self.mux_template = render_template(MUX_TEMPLATE)
        user_agent_data = json.loads(render_template(USER_AGENT_TEMPLATE))

        if "list" in user_agent_data and isinstance(user_agent_data["list"], list):
            self.user_agent_list = user_agent_data["list"]
        else:
            self.user_agent_list = []

        grpc_user_agent_data = json.loads(render_template(GRPC_USER_AGENT_TEMPLATE))

        if "list" in grpc_user_agent_data and isinstance(grpc_user_agent_data["list"], list):
            self.grpc_user_agent_data = grpc_user_agent_data["list"]
        else:
            self.grpc_user_agent_data = []

        try:
            self.settings = json.loads(render_template(V2RAY_SETTINGS_TEMPLATE))
        except TemplateNotFound:
            self.settings = {}

        del user_agent_data, grpc_user_agent_data

    def _file_template(self) -> dict:
        """Файловый шаблон — последний рубеж, читается ЛЕНИВО.

        В штатной панели документы заполнены, и рендер jinja на горячем /sub/
        не нужен вовсе. Ленивость заодно сохраняет работоспособность песочницы
        tests/test_v2ray_extra.py, где app.templates.render_template заглушён None.
        """
        if self._file_template_cache is None:
            self._file_template_cache = json.loads(render_template(V2RAY_SUBSCRIPTION_TEMPLATE))
        return self._file_template_cache

    def base_template(self, client_config_id=None):
        base = select_config(self.configs, self.default_id, client_config_id)
        return base if base is not None else self._file_template()

    def _assemble_config(self, remarks, outbounds, client_config_id=None):
        base = self.base_template(client_config_id)
        # deepcopy обязателен: select_config отдаёт ОБЩИЙ объект из карты, а дальше
        # он мутируется — без копии второй сервер унёс бы outbounds первого.
        json_template = strip_injection_directives(base)
        json_template["remarks"] = remarks
        # .get: конфиг без ключа outbounds — валидный JSON-объект, рендер на нём падать не должен.
        json_template["outbounds"] = outbounds + json_template.get("outbounds", [])
        return json_template

    def add_config(self, remarks, outbounds, client_config_id=None):
        self.config.append(self._assemble_config(remarks, outbounds, client_config_id))

    def build_endpoint_outbounds(self, endpoint, tag: str, *, helper_tag: str):
        inbound = endpoint.inbound
        dialer = self.make_dialer_outbound(self._fragment_for_dialer(inbound), inbound.get("noise_setting"))
        if dialer:
            dialer["tag"] = helper_tag
        outbound = self._build_proxy_outbound(
            tag, endpoint.address, inbound, endpoint.settings, helper_tag if dialer else ""
        )
        return [outbound, dialer] if dialer else [outbound]

    @staticmethod
    def _composed_balancing(config, balancing):
        if balancing is not None or not (config.get("routing") or {}).get("balancers"):
            return balancing or HostBalancing(strategy="leastPing").model_dump(mode="json")
        return None

    def add_probe_endpoint(self, remark, tag, endpoint, client_config_id, participants, balancing, *, composed=False):
        try:
            config = self._assemble_config(remark, [], client_config_id)
            template_outbounds = config["outbounds"]
            tags = [outbound["tag"] for outbound in template_outbounds if outbound.get("tag")]
            if not isinstance(config.get("inbounds", []), list) or not isinstance(config.get("routing", {}), dict):
                raise InjectionError("invalid_probe_template")
            for inbound in config.get("inbounds", []):
                if inbound.get("protocol") in {"socks", "http"}:
                    listen = inbound.get("listen")
                    if listen in (None, "", "0.0.0.0"):
                        inbound["listen"] = "127.0.0.1"
                    elif listen == "::":
                        inbound["listen"] = "::1"
        except (AttributeError, KeyError, TypeError) as exc:
            raise InjectionError("invalid_probe_template") from exc
        template_tags = set(tags)
        if len(tags) != len(template_tags) or participants & template_tags:
            raise InjectionError("outbound_tag_collision")

        reserved_tags = participants | template_tags
        helper_tag = "dialer"
        while helper_tag in reserved_tags:
            helper_tag = f"_{helper_tag}"
        # Keep optional transport fields stable across successive probe subscriptions.
        builder = copy.copy(self)
        builder._choose = min
        outbounds = builder.build_endpoint_outbounds(endpoint, tag, helper_tag=helper_tag)
        config["outbounds"] = outbounds + template_outbounds
        # Mobile VPN clients need a local listener to pass application traffic to Xray.
        if not config.get("inbounds"):
            config["inbounds"] = [
                {
                    "tag": "socks",
                    "port": 10808,
                    "listen": "127.0.0.1",
                    "protocol": "socks",
                    "settings": {"udp": True, "auth": "noauth", "userLevel": 8},
                    "sniffing": {"enabled": True, "routeOnly": False, "destOverride": ["http", "tls", "quic"]},
                },
                {
                    "tag": "http",
                    "port": 10809,
                    "listen": "127.0.0.1",
                    "protocol": "http",
                    "settings": {"userLevel": 8, "allowTransparent": False},
                    "sniffing": {"enabled": True, "routeOnly": False, "destOverride": ["http", "tls", "quic"]},
                },
            ]
        try:
            if composed:
                balancing = self._composed_balancing(config, balancing)
            if balancing is not None:
                config = apply_host_balancer(config, balancing, participants=sorted(participants))
            pin_host_routes(config, participants, tag, template_outbounds)
            validate_composed_tag_graph(config)
        except (AttributeError, KeyError, TypeError) as exc:
            raise InjectionError("invalid_probe_template") from exc
        self.config.append(config)
        return config

    def add_composed(self, remark, endpoints, client_config_id=None, balancing=None):
        outbounds = []
        blocked = {tag for tag, endpoint in endpoints if endpoint.denied}
        participants = [tag for tag, _ in endpoints if tag not in blocked]
        for index, (tag, endpoint) in enumerate(endpoints):
            if tag in blocked:
                continue
            outbounds.extend(self.build_endpoint_outbounds(endpoint, tag, helper_tag=f"__npvpn_dialer_{index}"))
        config = self._assemble_config(remark, outbounds, client_config_id)
        # A manual template still owns routing if its last balancer is removed below.
        balancing = self._composed_balancing(config, balancing)
        tags = [outbound["tag"] for outbound in config["outbounds"] if outbound.get("tag")]
        if blocked:
            # Do not let a prefix selector include the placeholder.
            routing = config.get("routing") or {}
            prefixes = set(participants)
            for balancer in routing.get("balancers", []):
                prefixes.update(balancer.get("selector", []))
            deny = "__npvpn_torrent_denied"
            reserved = set(tags) | blocked
            # A suffix alone cannot escape a prefix selector.
            if deny in reserved or deny.startswith(tuple(prefixes)):
                initials = {tag[0] for tag in reserved | prefixes if tag}
                for code in range(ord("a"), 0xD800):
                    if chr(code) not in initials:
                        deny = chr(code) + deny
                        break
                else:
                    raise InjectionError("outbound_prefix_collision")
            for outbound in config["outbounds"]:
                proxy = outbound.get("proxySettings") or {}
                if proxy.get("tag") in blocked:
                    proxy["tag"] = deny
                sockopt = (outbound.get("streamSettings") or {}).get("sockopt") or {}
                if sockopt.get("dialerProxy") in blocked:
                    sockopt["dialerProxy"] = deny
            denied_balancers = set()
            remaining_balancers = []
            if balancing is None:
                for balancer in routing.get("balancers", []):
                    selectors = tuple(balancer.get("selector", []))
                    if any(tag.startswith(selectors) for tag in blocked) and not any(
                        tag.startswith(selectors) for tag in tags
                    ):
                        denied_balancers.add(balancer["tag"])
                        continue
                    if balancer.get("fallbackTag") in blocked:
                        balancer["fallbackTag"] = deny
                    remaining_balancers.append(balancer)
                if denied_balancers:
                    routing["balancers"] = remaining_balancers
            for rule in routing.get("rules", []):
                if rule.get("balancerTag") in denied_balancers:
                    rule.pop("balancerTag")
                    rule["outboundTag"] = deny
                elif rule.get("outboundTag") in blocked:
                    rule["outboundTag"] = deny
            config["outbounds"].append({"tag": deny, "protocol": "blackhole"})
            tags.append(deny)
        if len(tags) != len(set(tags)):
            raise InjectionError("outbound_tag_collision")
        if balancing is not None:
            others = set(tags) - set(participants)
            if any(other.startswith(tag) for tag in participants for other in others):
                raise InjectionError("outbound_prefix_collision")
            config = apply_host_balancer(config, balancing, participants=participants)
        validate_composed_tag_graph(config)
        self.config.append(config)

    def add_blocked(self, remark, stub):
        # Dedicated placeholder cannot inherit injection/routing or expose real endpoints.
        self.config.append({"remarks": remark, "outbounds": [{"tag": "proxy", "protocol": "blackhole"}]})

    def add_balanced(
        self,
        remark: str,
        addresses: list,
        inbound: dict,
        settings: dict,
        client_config_id: int | None = None,
        balancing: dict | None = None,
    ):
        """Multi-address хост → один конфиг с N proxy-outbound + xray-балансировщик."""
        dialer = self.make_dialer_outbound(self._fragment_for_dialer(inbound), inbound["noise_setting"])
        dialer_proxy = dialer["tag"] if dialer else ""
        outbounds = [
            self._build_proxy_outbound(proxy_outbound_tag(i), address, inbound, settings, dialer_proxy)
            for i, address in enumerate(addresses)
        ]
        if dialer:
            outbounds.append(dialer)
        config = self._assemble_config(remark, outbounds, client_config_id)
        self.config.append(apply_host_balancer(config, balancing))

    def render(self, reverse=False):
        if reverse:
            self.config.reverse()
        return json.dumps(self.config, indent=4, cls=UUIDEncoder)

    @staticmethod
    def tls_config(sni=None, fp=None, alpn=None, ais: bool = False) -> dict:

        tlsSettings = {}
        if sni is not None:
            tlsSettings["serverName"] = sni

        tlsSettings["allowInsecure"] = ais if ais else False

        if fp:
            tlsSettings["fingerprint"] = fp
        if alpn:
            tlsSettings["alpn"] = [alpn] if not isinstance(alpn, list) else alpn

        tlsSettings["show"] = False

        return tlsSettings

    @staticmethod
    def reality_config(sni=None, fp=None, pbk=None, sid=None, spx=None) -> dict:

        realitySettings = {}
        if sni is not None:
            realitySettings["serverName"] = sni
        if fp:
            realitySettings["fingerprint"] = fp

        realitySettings["show"] = False

        if pbk:
            realitySettings["publicKey"] = pbk
        if sid:
            realitySettings["shortId"] = sid
        if spx:
            realitySettings["spiderX"] = spx

        return realitySettings

    def ws_config(
        self, path: str = "", host: str = "", random_user_agent: bool = False, heartbeatPeriod: int = 0
    ) -> dict:
        wsSettings = copy.deepcopy(self.settings.get("wsSettings", {}))

        if "headers" not in wsSettings:
            wsSettings["headers"] = {}
        if path:
            wsSettings["path"] = path
        if host:
            wsSettings["host"] = host
        if random_user_agent:
            wsSettings["headers"]["User-Agent"] = self._choose(self.user_agent_list)
        if heartbeatPeriod:
            wsSettings["heartbeatPeriod"] = heartbeatPeriod

        return wsSettings

    def httpupgrade_config(self, path: str = "", host: str = "", random_user_agent: bool = False) -> dict:
        httpupgradeSettings = copy.deepcopy(self.settings.get("httpupgradeSettings", {}))

        if "headers" not in httpupgradeSettings:
            httpupgradeSettings["headers"] = {}
        if path:
            httpupgradeSettings["path"] = path
        if host:
            httpupgradeSettings["host"] = host
        if random_user_agent:
            httpupgradeSettings["headers"]["User-Agent"] = self._choose(self.user_agent_list)

        return httpupgradeSettings

    def splithttp_config(
        self,
        path: str = "",
        host: str = "",
        random_user_agent: bool = False,
        mode: str = "auto",
        xhttp_extra: dict | None = None,
    ) -> dict:
        config = copy.deepcopy(self.settings.get("splithttpSettings", {}))

        config["mode"] = mode
        if path:
            config["path"] = path
        if host:
            config["host"] = host
        if random_user_agent:
            config["headers"]["User-Agent"] = self._choose(self.user_agent_list)

        # extra хоста/инбаунда заменяет extra шаблона целиком; своих значений
        # панель не добавляет — незаданное клиент берёт из дефолтов ядра.
        if xhttp_extra:
            config["extra"] = copy.deepcopy(xhttp_extra)

        return config

    def grpc_config(
        self, path: str = "", host: str = "", multiMode: bool = False, random_user_agent: bool = False
    ) -> dict:
        config = copy.deepcopy(
            self.settings.get(
                "grpcSettings",
                {
                    "idle_timeout": 60,
                    "health_check_timeout": 20,
                    "permit_without_stream": False,
                    "initial_windows_size": 35538,
                },
            )
        )

        config["multiMode"] = multiMode

        if path:
            config["serviceName"] = path
        if host:
            config["authority"] = host

        if random_user_agent:
            config["user_agent"] = self._choose(self.grpc_user_agent_data)

        return config

    def tcp_config(self, headers="none", path: str = "", host: str = "", random_user_agent: bool = False) -> dict:
        if headers == "http":
            config = copy.deepcopy(
                self.settings.get(
                    "tcphttpSettings",
                    {
                        "header": {
                            "request": {
                                "headers": {
                                    "Accept-Encoding": ["gzip", "deflate"],
                                    "Connection": ["keep-alive"],
                                    "Pragma": "no-cache",
                                },
                                "method": "GET",
                                "version": "1.1",
                            }
                        }
                    },
                )
            )
        else:
            config = copy.deepcopy(
                self.settings.get("tcpSettings", self.settings.get("rawSettings", {"header": {"type": "none"}}))
            )
        if "header" not in config:
            config["header"] = {}

        if headers:
            config["header"]["type"] = headers

        if any((path, host, random_user_agent)):
            if "request" not in config["header"]:
                config["header"]["request"] = {}

        if any((random_user_agent, host)):
            if "headers" not in config["header"]["request"]:
                config["header"]["request"]["headers"] = {}

        if path:
            config["header"]["request"]["path"] = [path]

        if host:
            config["header"]["request"]["headers"]["Host"] = [host]

        if random_user_agent:
            config["header"]["request"]["headers"]["User-Agent"] = [self._choose(self.user_agent_list)]

        return config

    def http_config(self, net="http", path: str = "", host: str = "", random_user_agent: bool = False) -> dict:
        if net == "h2":
            config = copy.deepcopy(self.settings.get("h2Settings", {"header": {}}))
        elif net == "h3":
            config = copy.deepcopy(self.settings.get("h3Settings", {"header": {}}))
        else:
            config = self.settings.get("httpSettings", {"header": {}})
        if "header" not in config:
            config["header"] = {}

        config["path"] = path
        if host:
            config["host"] = [host]
        else:
            config["host"] = []
        if random_user_agent:
            config["headers"]["User-Agent"] = [self._choose(self.user_agent_list)]

        return config

    def quic_config(self, path=None, host=None, header=None) -> dict:
        quicSettings = copy.deepcopy(
            self.settings.get("quicSettings", {"security": "none", "header": {"type": "none"}, "key": ""})
        )
        if "header" not in quicSettings:
            quicSettings["header"] = {"type": "none"}

        if path:
            quicSettings["key"] = path
        if host:
            quicSettings["security"] = host
        if header:
            quicSettings["header"]["type"] = header

        return quicSettings

    def kcp_config(self, seed=None, host=None, header=None) -> dict:
        kcpSettings = copy.deepcopy(
            self.settings.get(
                "kcpSettings",
                {
                    "header": {"type": "none"},
                    "mtu": 1350,
                    "tti": 50,
                    "uplinkCapacity": 12,
                    "downlinkCapacity": 100,
                    "congestion": False,
                    "readBufferSize": 2,
                    "writeBufferSize": 2,
                },
            )
        )
        if "header" not in kcpSettings:
            kcpSettings["header"] = {"type": "none"}

        if seed:
            kcpSettings["seed"] = seed
        if header:
            kcpSettings["header"]["type"] = header
        if host:
            kcpSettings["header"]["domain"] = host

        return kcpSettings

    @staticmethod
    def stream_setting_config(
        network=None, security=None, network_setting=None, tls_settings=None, sockopt=None
    ) -> dict:

        streamSettings = {"network": network}

        if security and security != "none":
            streamSettings["security"] = security
            streamSettings[f"{security}Settings"] = tls_settings

        if network and network_setting:
            streamSettings[f"{network}Settings"] = network_setting

        if sockopt:
            streamSettings["sockopt"] = sockopt

        return streamSettings

    @staticmethod
    def vmess_config(address=None, port=None, id=None) -> dict:
        return {
            "vnext": [
                {
                    "address": address,
                    "port": port,
                    "users": [
                        {"id": id, "alterId": 0, "email": "https://gozargah.github.io/marzban/", "security": "auto"}
                    ],
                }
            ]
        }

    @staticmethod
    def vless_config(address=None, port=None, id=None, flow="", *, network: str = "", encryption: str = "none") -> dict:
        user = {
            "id": id,
            "security": "auto",
            "encryption": encryption or "none",  # NPVPN-2657: ключ VLESS Encryption из инбаунда
            "email": "https://gozargah.github.io/marzban/",
            "alterId": 0,
        }
        # INCY expects an omitted flow instead of null in XHTTP profiles.
        if flow is not None or network not in ("xhttp", "splithttp"):
            user["flow"] = flow
        return {
            "vnext": [
                {
                    "address": address,
                    "port": port,
                    "users": [user],
                }
            ]
        }

    @staticmethod
    def trojan_config(address=None, port=None, password=None) -> dict:
        return {
            "servers": [
                {
                    "address": address,
                    "port": port,
                    "password": password,
                    "email": "https://gozargah.github.io/marzban/",
                }
            ]
        }

    @staticmethod
    def shadowsocks_config(address=None, port=None, password=None, method=None) -> dict:
        return {
            "servers": [
                {
                    "address": address,
                    "port": port,
                    "password": password,
                    "email": "https://gozargah.github.io/marzban/",
                    "method": method,
                    "uot": False,
                }
            ]
        }

    @staticmethod
    def _fragment_for_dialer(inbound: dict) -> str:
        if inbound.get("finalmask"):
            return ""
        return inbound.get("fragment_setting") or ""

    @staticmethod
    def make_fragment(fragment: str) -> dict:
        length, interval, packets = fragment.split(",")
        return {"packets": packets, "length": length, "interval": interval}

    @staticmethod
    def make_noises(noises: str) -> list:
        sn = noises.split("&")
        noises_settings = []
        for n in sn:
            try:
                tp, delay = n.split(",")
                _type, packet = tp.split(":")
                noises_settings.append({"type": _type, "packet": packet, "delay": delay})
            except ValueError:
                pass

        return noises_settings

    @staticmethod
    def make_dialer_outbound(fragment: str = "", noises: str = "") -> dict | None:
        dialer_settings = {}
        if fragment:
            dialer_settings["fragment"] = V2rayJsonConfig.make_fragment(fragment)
        if noises:
            dialer_settings["noises"] = V2rayJsonConfig.make_noises(noises)

        if dialer_settings:
            return {"tag": "dialer", "protocol": "freedom", "settings": dialer_settings}

        return None

    def make_stream_setting(
        self,
        net="",
        path="",
        host="",
        tls="",
        sni="",
        fp="",
        alpn="",
        pbk="",
        sid="",
        spx="",
        headers="",
        ais="",
        dialer_proxy="",
        multiMode: bool = False,
        random_user_agent: bool = False,
        mode: str = "auto",
        heartbeatPeriod: int = 0,
        xhttp_extra: dict | None = None,
    ) -> dict:

        if net == "ws":
            network_setting = self.ws_config(
                path=path, host=host, random_user_agent=random_user_agent, heartbeatPeriod=heartbeatPeriod
            )
        elif net == "grpc":
            network_setting = self.grpc_config(
                path=path, host=host, multiMode=multiMode, random_user_agent=random_user_agent
            )
        elif net in ("h3", "h2", "http"):
            network_setting = self.http_config(net=net, path=path, host=host, random_user_agent=random_user_agent)
        elif net == "kcp":
            network_setting = self.kcp_config(seed=path, host=host, header=headers)
        elif net in ("tcp", "raw") and tls != "reality":
            network_setting = self.tcp_config(
                headers=headers, path=path, host=host, random_user_agent=random_user_agent
            )
        elif net == "quic":
            network_setting = self.quic_config(path=path, host=host, header=headers)
        elif net == "httpupgrade":
            network_setting = self.httpupgrade_config(path=path, host=host, random_user_agent=random_user_agent)
        elif net in ("splithttp", "xhttp"):
            network_setting = self.splithttp_config(
                path=path,
                host=host,
                random_user_agent=random_user_agent,
                mode=mode,
                xhttp_extra=xhttp_extra,
            )
        else:
            network_setting = {}

        if tls == "tls":
            tls_settings = self.tls_config(sni=sni, fp=fp, alpn=alpn, ais=ais)
        elif tls == "reality":
            tls_settings = self.reality_config(sni=sni, fp=fp, pbk=pbk, sid=sid, spx=spx)
        else:
            tls_settings = None

        if dialer_proxy:
            sockopt = {"dialerProxy": dialer_proxy}
        else:
            sockopt = None

        return self.stream_setting_config(
            network=net, security=tls, network_setting=network_setting, tls_settings=tls_settings, sockopt=sockopt
        )

    def _build_proxy_outbound(self, tag, address, inbound, settings, dialer_proxy=""):
        net = inbound["network"]
        protocol = inbound["protocol"]
        port = inbound["port"]
        if isinstance(port, str):
            ports = port.split(",")
            port = int(self._choose(ports))

        tls = inbound["tls"]
        headers = inbound["header_type"]
        path = inbound["path"]
        multi_mode = inbound.get("multiMode", False)

        if net in ["grpc", "gun"]:
            if multi_mode:
                path = get_grpc_multi(path)
            else:
                path = get_grpc_gun(path)

        outbound = {"tag": tag, "protocol": protocol}

        if protocol == "vmess":
            outbound["settings"] = self.vmess_config(address=address, port=port, id=settings["id"])
        elif protocol == "vless":
            if net in ("tcp", "raw", "kcp") and headers != "http" and tls in ("tls", "reality"):
                flow = settings.get("flow", "")
            else:
                flow = None
            outbound["settings"] = self.vless_config(
                address=address,
                port=port,
                id=settings["id"],
                flow=flow,
                network=net,
                encryption=inbound.get("encryption", "none"),
            )
        elif protocol == "trojan":
            outbound["settings"] = self.trojan_config(address=address, port=port, password=settings["password"])
        elif protocol == "shadowsocks":
            outbound["settings"] = self.shadowsocks_config(
                address=address, port=port, password=settings["password"], method=settings["method"]
            )

        alpn = inbound.get("alpn", None)
        outbound["streamSettings"] = self.make_stream_setting(
            net=net,
            tls=tls,
            sni=inbound["sni"],
            host=inbound["host"],
            path=path,
            alpn=alpn.rsplit(sep=",") if alpn else None,
            fp=inbound.get("fp", ""),
            pbk=inbound.get("pbk", ""),
            sid=inbound.get("sid", ""),
            spx=inbound.get("spx", ""),
            headers=headers,
            ais=inbound.get("ais", ""),
            dialer_proxy=dialer_proxy,
            multiMode=multi_mode,
            random_user_agent=inbound.get("random_user_agent", False),
            mode=inbound.get("mode", "auto"),
            heartbeatPeriod=inbound.get("heartbeatPeriod", 0),
            xhttp_extra=inbound.get("xhttp_extra"),
        )
        if inbound.get("finalmask"):
            outbound["streamSettings"]["finalmask"] = copy.deepcopy(inbound["finalmask"])

        if inbound.get("mux_enable", False):
            mux_config = json.loads(self.mux_template)["v2ray"]
            mux_config["enabled"] = True
            outbound["mux"] = mux_config

        return outbound

    def add(self, remark: str, address: str, inbound: dict, settings: dict, client_config_id: int | None = None):
        dialer = self.make_dialer_outbound(self._fragment_for_dialer(inbound), inbound["noise_setting"])
        dialer_proxy = dialer["tag"] if dialer else ""
        outbound = self._build_proxy_outbound("proxy", address, inbound, settings, dialer_proxy)
        outbounds = [outbound]
        if dialer:
            outbounds.append(dialer)
        self.add_config(remarks=remark, outbounds=outbounds, client_config_id=client_config_id)
