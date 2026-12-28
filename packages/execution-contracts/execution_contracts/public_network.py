"""Resolve public destinations once; consumers connect only to returned IPs."""
import ipaddress
import socket


def public_addresses(host, port, *, resolver=socket.getaddrinfo):
    if not host or len(host)>253 or any(c in host for c in ('%','\\','/','@')):
        raise ValueError('Invalid broker hostname.')
    values=resolver(host,port,type=socket.SOCK_STREAM)
    if not values or len(values)>32:raise ValueError('Broker DNS result is empty or excessive.')
    result=[]
    for family,kind,protocol,_,address in values:
        ip=ipaddress.ip_address(address[0])
        translated=isinstance(ip,ipaddress.IPv6Address) and (ip in ipaddress.IPv6Network('64:ff9b::/96') or ip in ipaddress.IPv6Network('64:ff9b:1::/48'))
        if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified or translated or getattr(ip,'ipv4_mapped',None) or getattr(ip,'sixtofour',None) or getattr(ip,'teredo',None):
            raise ValueError('Broker DNS includes a non-public address.')
        result.append((family,kind,protocol,address))
    return result


def connect_public(host,port,*,timeout=5,resolver=socket.getaddrinfo):
    addresses=public_addresses(host,port,resolver=resolver)
    addresses.sort(key=lambda entry:entry[0]!=socket.AF_INET)
    failure=None
    for family,kind,protocol,address in addresses[:4]:
        connection=socket.socket(family,kind,protocol);connection.settimeout(timeout)
        try:
            connection.connect(address)
            return connection
        except OSError as exc:
            failure=exc;connection.close()
    raise OSError('Approved public addresses could not be reached.') from failure
