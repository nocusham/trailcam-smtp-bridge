"""Isolated DNS and HTTPS transport checks for session-approved regional API origins."""
import asyncio
import ipaddress
import socket

import httpx

DNS_TIMEOUT_SECONDS = 5
_SIXTO4_NETWORK = ipaddress.ip_network('2002::/16')


class RegionalTargetError(ValueError):
    def __init__(self):
        super().__init__('Disallowed regional API network destination')


class RegionalResolutionError(OSError):
    def __init__(self, diagnostic_kind='connect_error'):
        self.diagnostic_kind = diagnostic_kind
        super().__init__('Regional API DNS resolution failed')


def _is_public_address(address):
    return (address.is_global and not address.is_private
            and not address.is_loopback and not address.is_link_local
            and not address.is_multicast and not address.is_reserved
            and not address.is_unspecified)


def _embedded_ipv4(address):
    if address.version != 6:
        return ()
    embedded = []
    if address in _SIXTO4_NETWORK:
        embedded.append(ipaddress.IPv4Address(address.packed[2:6]))
    teredo = getattr(address, 'teredo', None)
    if teredo is not None:
        embedded.extend(teredo)
    return tuple(embedded)


def validate_public_addresses(addresses):
    """Require one actual answer family and public normalized/embedded addresses."""
    try:
        candidates = tuple(addresses)
    except TypeError:
        raise RegionalTargetError() from None
    if not candidates:
        raise RegionalTargetError()
    validated = []
    families = set()
    for value in candidates:
        try:
            if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
                address = value
            elif type(value) is str:
                address = ipaddress.ip_address(value)
            else:
                raise ValueError
        except ValueError:
            raise RegionalTargetError() from None
        normalized = getattr(address, 'ipv4_mapped', None) or address
        for candidate in (normalized, *_embedded_ipv4(address)):
            if not _is_public_address(candidate):
                raise RegionalTargetError()
        families.add(address.version)
        validated.append(address)
    if len(families) != 1:
        raise RegionalTargetError()
    return tuple(validated)


def resolve_public_addresses(host, port=443, *, resolver=None):
    """Resolve once and return only a homogeneous set of public numeric addresses."""
    resolve = socket.getaddrinfo if resolver is None else resolver
    try:
        answers = resolve(host, port, 0, socket.SOCK_STREAM)
    except OSError:
        raise RegionalResolutionError() from None
    if not answers:
        raise RegionalTargetError()
    addresses = []
    try:
        for answer in answers:
            if not isinstance(answer, (tuple, list)) or len(answer) != 5:
                raise ValueError
            family, socket_type, _protocol, _canonical, sockaddr = answer
            if (family not in (socket.AF_INET, socket.AF_INET6)
                    or socket_type != socket.SOCK_STREAM
                    or not isinstance(sockaddr, (tuple, list))
                    or len(sockaddr) != (2 if family == socket.AF_INET else 4)
                    or type(sockaddr[0]) is not str
                    or type(sockaddr[1]) is not int
                    or sockaddr[1] != port
                    or not sockaddr[0]
                    or '%' in sockaddr[0]):
                raise ValueError
            address = ipaddress.ip_address(sockaddr[0])
            if ((family == socket.AF_INET and address.version != 4)
                    or (family == socket.AF_INET6 and address.version != 6)):
                raise ValueError
            addresses.append(address)
    except (TypeError, ValueError, IndexError):
        raise RegionalTargetError() from None
    return validate_public_addresses(addresses)


async def resolve_public_addresses_async(host, port=443, *, timeout=DNS_TIMEOUT_SECONDS, resolver=None):
    """Run blocking resolution outside the event loop with a bounded wait."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(resolve_public_addresses, host, port, resolver=resolver),
            timeout=timeout,
        )
    except (RegionalTargetError, RegionalResolutionError):
        raise
    except TimeoutError:
        raise RegionalResolutionError('timeout') from None
    except OSError:
        raise RegionalResolutionError() from None
    except (TypeError, ValueError):
        raise RegionalTargetError() from None


def default_regional_transport_factory():
    return httpx.AsyncHTTPTransport(verify=True, trust_env=False, retries=0)
