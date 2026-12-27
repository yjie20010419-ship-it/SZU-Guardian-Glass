from __future__ import annotations

import ctypes
import ipaddress
import secrets
import socket
import struct
import sys
import time
from threading import BoundedSemaphore
from dataclasses import dataclass, field
from contextvars import ContextVar
from concurrent.futures import ThreadPoolExecutor
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3 import HTTPConnectionPool, HTTPSConnectionPool, PoolManager
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.exceptions import NameResolutionError


FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
PREFERRED_CAMPUS_NETWORK = ipaddress.ip_network("172.30.0.0/16")
CACHE_SECONDS = 600.0
# Only web probes use these slots. Portal operations stay on the owner thread.
# Five direct checks (three HTTP and two HTTPS), with two IPv4 attempts
# each. Give each a place even when every connection is waiting on headers.
# Each group joins all workers. Further answers share each name's two slots.
_WEB_SLOTS = BoundedSemaphore(10)
DIRECT_DNS_SERVERS = (
    "192.168.247.6",
    "223.5.5.5",
    "119.29.29.29",
    "114.114.114.114",
)

_WINDOWS_NO_ERROR = 0
_WINDOWS_ERROR_BUFFER_OVERFLOW = 111
_WINDOWS_IF_OPER_STATUS_UP = 1
_WINDOWS_GAA_FLAGS = 0x0002 | 0x0004 | 0x0080  # Skip any/multicast, include gateways.
_IP_UNICAST_IF = 31  # Windows ws2ipdef.h, not exposed in Python 3.14.
_LAN = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


class DirectNetworkError(ConnectionError):
    pass


@dataclass(frozen=True, slots=True)
class AdapterDnsConfig:
    source_ip: str
    dns_servers: tuple[str, ...]
    if_index: int = 0
    gateway: str = ""
    hardware: bool = False
    identity: bytes = field(default=b"", repr=False)
    mac: bytes = field(default=b"", repr=False)

    @property
    def usable(self) -> bool:
        return (
            self.hardware and self.if_index > 0
            and _valid_source_ipv4(self.source_ip)
            and _valid_source_ipv4(self.gateway)
            and self.source_ip != self.gateway
            and bool(self.dns_servers)
            and all(_valid_dns_ipv4(ip) for ip in self.dns_servers)
        )


def _valid_source_ipv4(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(parsed in block for block in _LAN)


def _valid_dns_ipv4(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return (
        parsed.version == 4
        and not parsed.is_unspecified
        and not parsed.is_loopback
        and not parsed.is_link_local
        and not parsed.is_multicast
        and parsed not in FAKE_IP_NETWORK
    )


def _merge_dns_servers(*groups: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(server for group in groups for server in group))


def _hardware_interface(index: int) -> bool:
    """Windows MIB_IF_ROW2.HardwareInterface distinguishes TAP from Ethernet."""
    from ctypes import wintypes as w

    class Row(ctypes.Structure):
        # MIB_IF_ROW2 through InterfaceAndOperStatusFlags, plus room for
        # the trailing status fields and counters written by GetIfEntry2.
        _fields_ = [
            ("Luid", ctypes.c_ulonglong), ("Index", w.ULONG),
            ("Guid", w.BYTE * 16), ("Alias", w.WCHAR * 257),
            ("Description", w.WCHAR * 257), ("AddressLength", w.ULONG),
            ("PhysicalAddress", w.BYTE * 32), ("PermanentAddress", w.BYTE * 32),
            ("Mtu", w.ULONG), ("Type", w.ULONG), ("Tunnel", w.ULONG),
            ("Media", w.ULONG), ("PhysicalMedium", w.ULONG),
            ("Access", w.ULONG), ("Direction", w.ULONG), ("Flags", w.BYTE),
            ("Rest", w.BYTE * 512),
        ]

    get = ctypes.WinDLL("iphlpapi").GetIfEntry2
    get.argtypes = [ctypes.POINTER(Row)]
    get.restype = w.ULONG
    row = Row(Index=index)
    return (
        get(ctypes.byref(row)) == 0 and row.Type in (6, 71)
        and bool(row.Flags & 1) and not row.Flags & 0xFA
    )


def gateway_reachable(adapter: AdapterDnsConfig) -> bool:
    """Resolve only this adapter's configured next hop. No ICMP dependency."""
    if sys.platform != "win32" or not adapter.usable:
        return False
    from ctypes import wintypes as w

    arp = ctypes.WinDLL("iphlpapi").SendARP
    arp.argtypes = [w.ULONG, w.ULONG, ctypes.c_void_p, ctypes.POINTER(w.ULONG)]
    arp.restype = w.ULONG
    hardware = (w.ULONG * 2)()
    size = w.ULONG(ctypes.sizeof(hardware))
    target, source = (
        int.from_bytes(socket.inet_aton(ip), "little")
        for ip in (adapter.gateway, adapter.source_ip)
    )
    return (
        arp(target, source, hardware, ctypes.byref(size)) == 0
        and size.value >= 6 and any(hardware)
    )


def windows_adapter_dns_configs() -> list[AdapterDnsConfig]:
    """Read active IPv4 addresses and their DNS servers via GetAdaptersAddresses."""
    if sys.platform != "win32":
        return []

    from ctypes import wintypes

    class SocketAddress(ctypes.Structure):
        _fields_ = [
            ("lpSockaddr", ctypes.c_void_p),
            ("iSockaddrLength", ctypes.c_int),
        ]

    class AdapterUnicastAddress(ctypes.Structure):
        pass

    class AdapterDnsServerAddress(ctypes.Structure):
        pass

    AdapterUnicastAddress._fields_ = [
        ("Alignment", ctypes.c_ulonglong),
        ("Next", ctypes.POINTER(AdapterUnicastAddress)),
        ("Address", SocketAddress),
    ]
    AdapterDnsServerAddress._fields_ = [
        ("Alignment", ctypes.c_ulonglong),
        ("Next", ctypes.POINTER(AdapterDnsServerAddress)),
        ("Address", SocketAddress),
    ]

    class AdapterAddresses(ctypes.Structure):
        pass

    AdapterAddresses._fields_ = [
        ("Length", wintypes.ULONG),
        ("IfIndex", wintypes.DWORD),
        ("Next", ctypes.POINTER(AdapterAddresses)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(AdapterUnicastAddress)),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.POINTER(AdapterDnsServerAddress)),
        ("DnsSuffix", wintypes.LPWSTR),
        ("Description", wintypes.LPWSTR),
        ("FriendlyName", wintypes.LPWSTR),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", wintypes.DWORD),
        ("Flags", wintypes.DWORD),
        ("Mtu", wintypes.DWORD),
        ("IfType", wintypes.DWORD),
        ("OperStatus", ctypes.c_int),
        ("Ipv6IfIndex", wintypes.DWORD),
        ("ZoneIndices", wintypes.DWORD * 16),
        ("FirstPrefix", ctypes.c_void_p),
        ("TransmitLinkSpeed", ctypes.c_ulonglong),
        ("ReceiveLinkSpeed", ctypes.c_ulonglong),
        ("FirstWinsServerAddress", ctypes.c_void_p),
        # IP_ADAPTER_GATEWAY_ADDRESS_LH has the same address-list prefix.
        ("FirstGatewayAddress", ctypes.POINTER(AdapterDnsServerAddress)),
    ]

    def ipv4_from_socket_address(value: SocketAddress) -> str | None:
        if not value.lpSockaddr or value.iSockaddrLength < 8:
            return None
        raw = ctypes.string_at(value.lpSockaddr, value.iSockaddrLength)
        family = struct.unpack_from("H", raw)[0]
        if family != socket.AF_INET:
            return None
        return socket.inet_ntoa(raw[4:8])

    # This function defines its ctypes structures locally. A cached
    # windll function would share mutable argtypes across concurrent web
    # probes and occasionally reject a different thread's pointer type.
    get_adapters_addresses = ctypes.WinDLL("iphlpapi", use_last_error=True).GetAdaptersAddresses
    get_adapters_addresses.argtypes = [
        wintypes.ULONG,
        wintypes.ULONG,
        ctypes.c_void_p,
        ctypes.POINTER(AdapterAddresses),
        ctypes.POINTER(wintypes.ULONG),
    ]
    get_adapters_addresses.restype = wintypes.ULONG

    size = wintypes.ULONG(15_000)
    while True:
        buffer = ctypes.create_string_buffer(size.value)
        addresses = ctypes.cast(buffer, ctypes.POINTER(AdapterAddresses))
        result = get_adapters_addresses(
            socket.AF_INET,
            _WINDOWS_GAA_FLAGS,
            None,
            addresses,
            ctypes.byref(size),
        )
        if result == _WINDOWS_ERROR_BUFFER_OVERFLOW:
            continue
        if result != _WINDOWS_NO_ERROR:
            raise OSError(result, "GetAdaptersAddresses failed")
        break

    configs: list[AdapterDnsConfig] = []
    adapter = addresses
    while adapter:
        current = adapter.contents
        if (current.OperStatus == _WINDOWS_IF_OPER_STATUS_UP
                and current.IfType in (6, 71)
                and current.Length >= ctypes.sizeof(AdapterAddresses)
                and _hardware_interface(current.IfIndex)):
            gateway = ""
            gateway_node = current.FirstGatewayAddress
            while gateway_node:
                address = ipv4_from_socket_address(gateway_node.contents.Address)
                if address and _valid_source_ipv4(address):
                    gateway = address
                    break
                gateway_node = gateway_node.contents.Next
            dns_servers: list[str] = []
            dns_address = current.FirstDnsServerAddress
            while dns_address:
                address = ipv4_from_socket_address(dns_address.contents.Address)
                if address and _valid_dns_ipv4(address):
                    dns_servers.append(address)
                dns_address = dns_address.contents.Next

            unicast_address = current.FirstUnicastAddress
            while unicast_address:
                address = ipv4_from_socket_address(unicast_address.contents.Address)
                if address and _valid_source_ipv4(address):
                    configs.append(
                        AdapterDnsConfig(
                            source_ip=address,
                            dns_servers=tuple(dict.fromkeys(dns_servers)),
                            if_index=current.IfIndex,
                            gateway=gateway,
                            hardware=True, identity=current.AdapterName or b"",
                            mac=bytes(current.PhysicalAddress[:current.PhysicalAddressLength]),
                        )
                    )
                unicast_address = unicast_address.contents.Next
        adapter = current.Next

    configs.sort(
        key=lambda config: (
            ipaddress.ip_address(config.source_ip) not in PREFERRED_CAMPUS_NETWORK,
            not bool(config.dns_servers),
        )
    )
    return [config for config in configs if config.usable]


def _skip_dns_name(packet: bytes, offset: int) -> int:
    while offset < len(packet):
        length = packet[offset]
        if length & 0xC0 == 0xC0:
            return offset + 2
        if length == 0:
            return offset + 1
        offset += length + 1
    raise DirectNetworkError("直连 DNS 返回了无效数据")


def query_a_record(
    hostname: str,
    dns_server: str,
    source_ip: str,
    timeout: float = 2.0,
    *,
    if_index: int = 0,
) -> list[str]:
    transaction_id = secrets.randbits(16)
    labels = hostname.rstrip(".").split(".")
    question_name = b"".join(
        bytes((len(label.encode("idna")),)) + label.encode("idna")
        for label in labels
    ) + b"\x00"
    packet = (
        struct.pack("!HHHHHH", transaction_id, 0x0100, 1, 0, 0, 0)
        + question_name
        + struct.pack("!HH", 1, 1)
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(timeout)
        if if_index:
            sock.setsockopt(socket.IPPROTO_IP, _IP_UNICAST_IF, struct.pack("!I", if_index))
        sock.bind((source_ip, 0))
        sock.connect((dns_server, 53))
        sock.send(packet)
        response = sock.recv(4096)
    finally:
        sock.close()

    if len(response) < 12:
        raise DirectNetworkError("直连 DNS 响应过短")
    response_id, flags, question_count, answer_count, _, _ = (
        struct.unpack("!HHHHHH", response[:12])
    )
    if (response_id != transaction_id or flags & 0xFA0F != 0x8000
            or question_count != 1 or response[12:len(packet)].lower() != packet[12:].lower()):
        raise DirectNetworkError("直连 DNS 查询失败")

    offset = len(packet)

    addresses: list[str] = []
    for _ in range(answer_count):  # Never use unrelated NS/glue addresses.
        offset = _skip_dns_name(response, offset)
        if offset + 10 > len(response):
            break
        record_type, record_class, _ttl, length = struct.unpack(
            "!HHIH", response[offset : offset + 10]
        )
        offset += 10
        value = response[offset : offset + length]
        offset += length
        if record_type == 1 and record_class == 1 and length == len(value) == 4:
            address = socket.inet_ntoa(value)
            if not _valid_dns_ipv4(address):
                raise DirectNetworkError("直连 DNS 返回虚拟或无效地址")
            addresses.append(address)
    return list(dict.fromkeys(addresses))


def local_ipv4_candidates() -> list[str]:
    try:
        adapter_addresses = [
            config.source_ip for config in windows_adapter_dns_configs()
        ]
    except OSError:
        adapter_addresses = []
    if adapter_addresses:
        return list(dict.fromkeys(adapter_addresses))

    try:
        addresses = socket.gethostbyname_ex(socket.gethostname())[2]
    except socket.gaierror as exc:
        raise DirectNetworkError("无法读取本机网卡地址") from exc

    valid: list[str] = []
    for address in addresses:
        if _valid_source_ipv4(address):
            valid.append(address)
    valid.sort(
        key=lambda value: ipaddress.ip_address(value) not in PREFERRED_CAMPUS_NETWORK
    )
    return valid


@dataclass
class WireGate:
    source: str
    peer: str
    check_now: Callable[[], None]
    used: bool = False
    dormitory: bool = False

    def check(self, host, sock, data):
        expected_host = "172.30.255.42" if self.dormitory else "net.szu.edu.cn"
        expected_port = 801 if self.dormitory else 443
        prefix = b"GET /eportal/portal/login/?" if self.dormitory else b"GET /cgi-bin/srun_portal?"
        if (self.used or host != expected_host or not isinstance(data, bytes)
                or not data.startswith(prefix)
                or sock.getsockname()[0] != self.source or sock.getpeername()[:2] != (self.peer, expected_port)):
            raise DirectNetworkError("认证连接身份或发送次数异常")
        self.used = True
        # The last read-only check uses a separate verified portal socket.
        # Its GET must not be mistaken for a replay of this guarded write.
        token = _pending_write.set(None)
        try:
            self.check_now()
        finally:
            _pending_write.reset(token)


_pending_write: ContextVar[WireGate | None] = ContextVar("campus_write", default=None)


def guarded_get(session, base, path, params, expected_ip, before_write):
    """Require a verified, explicitly bound session. Never retry this GET."""
    if (base != "https://net.szu.edu.cn" or path != "/cgi-bin/srun_portal"
            or session.verify is not True or session.trust_env or session.proxies
            or session.auth or params.get("ip") != expected_ip or not expected_ip
            or params.get("action") not in ("login", "logout") or _pending_write.get()):
        raise DirectNetworkError("重登请求身份不完整")
    adapter = session.get_adapter(base)
    if (not isinstance(adapter, SourceAddressAdapter) or not adapter.if_index
            or adapter.source_ip != expected_ip or not adapter.resolver
            or adapter.max_retries.total != 0):
        raise DirectNetworkError("认证连接未绑定物理网卡")
    peer = adapter.resolver("net.szu.edu.cn")
    if not _valid_source_ipv4(peer):
        raise DirectNetworkError("认证服务地址不在校内")
    gate = WireGate(expected_ip, peer, before_write)
    token = _pending_write.set(gate)
    try:
        result = session.get(base + path, params=params, headers={
            "Connection": "close", "Cache-Control": "no-store",
        }, allow_redirects=False, timeout=(3, 6))
        if not gate.used:
            raise DirectNetworkError("未确认直连发送条件")
        return result
    finally:
        _pending_write.reset(token)


def eportal_get(session, url, params, source, before_write):
    """Keep the original HTTP endpoint, charge it at the actual send boundary."""
    if (url != "http://172.30.255.42:801/eportal/portal/login/" or _pending_write.get()
            or not source or session.trust_env or session.proxies or session.auth):
        raise DirectNetworkError("宿舍区认证条件变化")
    adapter = session.get_adapter(url)
    if (not isinstance(adapter, SourceAddressAdapter) or not adapter.if_index
            or adapter.source_ip != source or not adapter.resolver or adapter.max_retries.total != 0):
        raise DirectNetworkError("宿舍区认证连接未绑定物理网卡")
    gate = WireGate(source, "172.30.255.42", before_write, dormitory=True)
    token = _pending_write.set(gate)
    try:
        result = session.get(url, params=params, timeout=(4, 10), allow_redirects=False,
                             headers={"Connection": "close", "Cache-Control": "no-store"})
        if not gate.used:
            raise DirectNetworkError("未确认宿舍区登录提交条件")
        return result
    finally:
        _pending_write.reset(token)


Resolver = Callable[[str], str | tuple[str, ...]]


def _resolving_connection(base: type, resolver: Resolver) -> type:
    """A connection class that looks names up through ``resolver``.

    Only the TCP connect uses the resolved IP.  The Host header, the TLS SNI
    and the certificate check all keep the real hostname, so HTTPS stays
    fully verified even though DNS goes through the campus adapter.
    """

    class ResolvingConnection(base):  # type: ignore[misc, valid-type]
        def send(self, data):
            # Requests may spend seconds opening a TLS connection. Check
            # again after the handshake, before writing the one GET.
            gate = _pending_write.get()
            if gate:
                if self.sock is None:
                    self.connect()
                gate.check(self.host, self.sock, data)
            return super().send(data)

        def _new_conn(self):  # noqa: ANN202 - mirrors urllib3
            hostname = self._dns_host
            try:
                ipaddress.ip_address(hostname.strip("[]"))
                return super()._new_conn()
            except ValueError:
                pass
            try:
                address = resolver(hostname.rstrip("."))
            except (OSError, DirectNetworkError) as exc:
                raise NameResolutionError(
                    hostname, self, socket.gaierror(str(exc))
                ) from exc
            # The application path can supply the full, unbound system
            # answer in resolver order. Preserve TCP fallback, but do not
            # perform a second hostname lookup with unverified addresses.
            from urllib3.exceptions import ConnectTimeoutError
            choices = address if isinstance(address, tuple) else (address,)
            if not choices:
                raise NameResolutionError(hostname, self, socket.gaierror("empty address set"))
            try:
                for index, choice in enumerate(choices):
                    self._dns_host = choice
                    try:
                        return super()._new_conn()
                    except ConnectTimeoutError:  # includes NewConnectionError
                        if index + 1 == len(choices):
                            raise
            finally:
                self._dns_host = hostname

    return ResolvingConnection


class SourceAddressAdapter(HTTPAdapter):
    """Bind every connection to the campus adapter's address and, when a
    resolver is given, resolve names with the campus DNS servers."""

    def __init__(self, source_ip: str, resolver: Resolver | None = None, *args, if_index: int = 0, **kwargs):
        self.source_ip = source_ip
        self.resolver = resolver
        self.if_index = if_index
        super().__init__(*args, **kwargs)

    def init_poolmanager(
        self,
        connections: int,
        maxsize: int,
        block: bool = False,
        **pool_kwargs,
    ) -> None:
        pool_kwargs["source_address"] = (self.source_ip, 0)
        if self.if_index:
            pool_kwargs["socket_options"] = [
                *HTTPConnection.default_socket_options,
                (socket.IPPROTO_IP, _IP_UNICAST_IF, struct.pack("!I", self.if_index)),
            ]
        self.poolmanager = PoolManager(
            num_pools=connections,
            maxsize=maxsize,
            block=block,
            **pool_kwargs,
        )
        if self.resolver is not None:
            http_pool = type(
                "ResolvingHTTPPool",
                (HTTPConnectionPool,),
                {"ConnectionCls": _resolving_connection(HTTPConnection, self.resolver)},
            )
            https_pool = type(
                "ResolvingHTTPSPool",
                (HTTPSConnectionPool,),
                {"ConnectionCls": _resolving_connection(HTTPSConnection, self.resolver)},
            )
            self.poolmanager.pool_classes_by_scheme = {"http": http_pool, "https": https_pool}


def create_bound_session(
    source_ip: str, resolver: Resolver | None = None, *, if_index: int = 0
) -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    session.mount("http://", SourceAddressAdapter(source_ip, resolver, if_index=if_index))
    session.mount("https://", SourceAddressAdapter(source_ip, resolver, if_index=if_index))
    return session


@dataclass(slots=True)
class DirectRoute:
    source_ip: str
    dns_servers: tuple[str, ...] = DIRECT_DNS_SERVERS
    adapter: AdapterDnsConfig | None = None
    _cache: dict[str, list[str]] = field(default_factory=dict)
    # When each cached name was resolved; entries expire after CACHE_SECONDS
    # so a changed server address is picked up without waiting for a failure.
    _cached_at: dict[str, float] = field(default_factory=dict)

    @classmethod
    def discover(cls) -> "DirectRoute":
        try:
            adapter_configs = windows_adapter_dns_configs()
        except OSError:
            adapter_configs = []

        routes = [
            cls(config.source_ip, config.dns_servers, config)
            for config in adapter_configs if config.usable
        ]

        if not routes:
            raise DirectNetworkError(
                "未找到校园网物理网卡；请确认已连接校园有线网络或 SZU_WLAN"
            )

        fallback = None
        for route in routes:
            try:
                addresses = route.resolve("net.szu.edu.cn")
                if _valid_source_ipv4(addresses[0]):
                    return route
                fallback = fallback or route  # probes only, never campus recovery
            except DirectNetworkError:
                continue
        if fallback is not None:
            return fallback
        raise DirectNetworkError(
            "无法通过物理网卡进行直连 DNS 查询；请检查校园网连接"
        )

    def resolve(self, hostname: str, *, fresh: bool = False) -> list[str]:
        cached = self._cache.get(hostname)
        if cached is not None and not fresh:
            # Entries seeded without a timestamp are treated as fresh.
            cached_at = self._cached_at.setdefault(hostname, time.monotonic())
            if time.monotonic() - cached_at < CACHE_SECONDS:
                return cached
        errors: list[str] = []
        for server in self.dns_servers:
            try:
                options = {"if_index": self.adapter.if_index} if self.adapter else {}
                addresses = query_a_record(hostname, server, self.source_ip, **options)
                if addresses:
                    if hostname != "net.szu.edu.cn" and not all(
                        ipaddress.ip_address(ip).is_global and _valid_dns_ipv4(ip)
                        for ip in addresses
                    ):
                        raise DirectNetworkError("外网检测域名未解析为公网地址")
                    self._cache[hostname] = addresses
                    self._cached_at[hostname] = time.monotonic()
                    return addresses
            except (OSError, DirectNetworkError) as exc:
                errors.append(type(exc).__name__)
        if cached is not None and not fresh:
            # Keep using the old address if a refresh fails; the probes will
            # report a real outage on their own.
            self._cached_at[hostname] = time.monotonic()
            return cached
        detail = "/".join(errors) or "无 A 记录"
        raise DirectNetworkError(f"无法直连解析 {hostname}（{detail}）")

    def validate_campus(self, probe_hosts: tuple[str, ...] = ()) -> None:
        """Require current hardware, a local gateway and fresh, adapter-only DNS.

        Private addressing is only corroboration. The caller must also verify
        SRun via TLS and, for an active session, the device and account.
        """
        if not self.current():
            raise DirectNetworkError("物理网卡、地址或网关已变化")
        if not gateway_reachable(self.adapter):
            raise DirectNetworkError("物理网卡默认网关不可达")
        portal = "net.szu.edu.cn"
        previous = self.resolve(portal)[0]
        fresh_addresses = self.resolve(portal, fresh=True)
        if previous not in fresh_addresses or not all(map(_valid_source_ipv4, fresh_addresses)):
            raise DirectNetworkError("校园认证域名解析不在校内或已变化")
        destinations = set()
        for name in probe_hosts:
            addresses = self.resolve(name, fresh=True)
            if any(not ipaddress.ip_address(ip).is_global or not _valid_dns_ipv4(ip)
                   for ip in addresses):
                raise DirectNetworkError("检测域名解析为虚拟或内网地址")
            if destinations.intersection(addresses):
                raise DirectNetworkError("多个检测域名解析至相同地址，可能受到代理干扰")
            destinations.update(addresses)

    def current(self) -> bool:
        return bool(
            self.adapter and self.adapter.usable and self.adapter.source_ip == self.source_ip
            and self.dns_servers == self.adapter.dns_servers
            and self.adapter in windows_adapter_dns_configs()
        )

    def fresh_answers(self, names) -> bool:
        now = time.monotonic()
        return all(host in self._cache and 0 <= now - self._cached_at.get(host, -CACHE_SECONDS)
                   <= CACHE_SECONDS - 30 for host in names)

    def public_answers(self, host: str) -> tuple[str, ...]:
        """Validate *every* A answer. Never truncate a set to prove an outage."""
        from .windows_state import best_route
        addresses = tuple(dict.fromkeys(self.resolve(host)))
        if not self.adapter or not 1 <= len(addresses) <= 8:
            raise DirectNetworkError("直连地址数量无法在时限内全面核实")
        for address in addresses:
            if (not _valid_dns_ipv4(address) or not ipaddress.ip_address(address).is_global
                    or best_route(address, self.source_ip, self.adapter.if_index)
                        != (self.adapter.if_index, self.adapter.gateway)):
                raise DirectNetworkError("检测地址或物理出口无法核对")
        return addresses

    def each_public(self, host: str, visit):
        """One fresh, source-bound GET per valid public A, retaining hostname/SNI."""
        start = time.monotonic()
        addresses = self.public_answers(host)

        def one(address):
            def pinned(query):
                if query.casefold() != host.casefold():
                    raise DirectNetworkError("探测主机发生变化")
                return address

            left = 10 - (time.monotonic() - start)
            if not 0 < left <= 10 or not _WEB_SLOTS.acquire(timeout=left):
                raise DirectNetworkError("备选地址未能及时核实")
            try:
                if time.monotonic() - start >= 10:
                    raise DirectNetworkError("本组探测已过期")
                with create_bound_session(self.source_ip, pinned, if_index=self.adapter.if_index) as session:
                    return visit(session)
            finally:
                _WEB_SLOTS.release()

        if len(addresses) == 1:
            replies = [one(addresses[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(2, len(addresses)), thread_name_prefix="guardian-ip") as pool:
                replies = list(pool.map(one, addresses))
        if (not 0 <= time.monotonic() - start <= 10 or not self.current()
                or addresses != self.public_answers(host)):
            raise DirectNetworkError("探测超时或备选地址与路由已变化")
        return replies

    def session(self) -> requests.Session:
        """Session bound to the campus adapter that resolves names with the
        campus DNS; URLs keep their real hostnames, so TLS is verified."""
        return create_bound_session(
            self.source_ip, lambda host: self.resolve(host)[0],
            if_index=self.adapter.if_index if self.adapter else 0,
        )

    def rewrite_url(self, url: str) -> tuple[str, str]:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        if not hostname:
            raise DirectNetworkError(f"无效的检测地址：{url}")
        try:
            ipaddress.ip_address(hostname)
            return url, hostname
        except ValueError:
            pass

        address = self.resolve(hostname)[0]
        port = f":{parsed.port}" if parsed.port else ""
        rewritten = urlunsplit(
            (parsed.scheme, f"{address}{port}", parsed.path, parsed.query, parsed.fragment)
        )
        return rewritten, hostname
