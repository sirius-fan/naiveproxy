#!/usr/bin/env python3
"""Loopback interop test. Supply --naive and --caddy built with the UDP plugin."""

import argparse
import contextlib
import ipaddress
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import tempfile
import time


HOST = '127.0.0.1'


@contextlib.contextmanager
def service(command, port, directory, env, host=HOST):
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(command, cwd=directory, env=env,
                                stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 10
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    with socket.create_connection((host, port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                raise RuntimeError(f'{command[0]} did not start')
            yield
        except BaseException:
            log.seek(0)
            print(log.read().decode(errors='replace'))
            raise
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def free_port():
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def read_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise EOFError('SOCKS connection closed during handshake')
        data.extend(chunk)
    return bytes(data)


def associate(control, source_port=0, authenticate=False):
    method = 2 if authenticate else 0
    control.sendall(bytes((5, 1, method)))
    assert read_exact(control, 2) == bytes((5, method))
    if authenticate:
        control.sendall(b'\x01\x04user\x04pass')
        assert read_exact(control, 2) == b'\x01\x00'
    control.sendall(b'\x05\x03\x00\x01' + bytes(4) + source_port.to_bytes(2, 'big'))
    version, status, reserved, addr_type = read_exact(control, 4)
    assert (version, reserved) == (5, 0) and addr_type in (1, 4)
    address = str(ipaddress.ip_address(read_exact(control, 4 if addr_type == 1 else 16)))
    return status, (address, int.from_bytes(read_exact(control, 2), 'big'))


def udp_socket(stack, address=HOST, port=0):
    family = socket.AF_INET6 if ':' in address else socket.AF_INET
    sock = stack.enter_context(socket.socket(family, socket.SOCK_DGRAM))
    sock.bind((address, port))
    sock.settimeout(5)
    return sock


def packet(address, port, payload):
    try:
        ip = ipaddress.ip_address(address)
        address_bytes = (b'\x01' if ip.version == 4 else b'\x04') + ip.packed
    except ValueError:
        name = address.encode('ascii')
        address_bytes = bytes((3, len(name))) + name
    return bytes(3) + address_bytes + port.to_bytes(2, 'big') + payload


def round_trip(origin_sockets, client, relay, target, payload):
    port = origin_sockets[0].getsockname()[1]
    client.sendto(packet(target, port, payload), relay)
    ready, _, _ = select.select(origin_sockets, [], [], 5)
    assert ready, f'no UDP datagram at {target}:{port}'
    origin = ready[0]
    data, peer = origin.recvfrom(65535)
    assert data == payload
    origin.sendto(data, peer)
    reply, sender = client.recvfrom(65535)
    assert sender[:2] == relay
    assert reply == packet(origin.getsockname()[0], port, payload)


def tcp_round_trip(socks_port, listener):
    with socket.create_connection((HOST, socks_port), timeout=5) as control:
        control.sendall(b'\x05\x01\x00')
        assert read_exact(control, 2) == b'\x05\x00'
        port = listener.getsockname()[1].to_bytes(2, 'big')
        control.sendall(b'\x05\x01\x00\x01' + socket.inet_aton(HOST) + port)
        assert read_exact(control, 10)[:2] == b'\x05\x00'
        control.sendall(b'tcp')
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(5)
            assert read_exact(conn, 3) == b'tcp'
            conn.sendall(b'ack')
            assert read_exact(control, 3) == b'ack'


def exercise(socks_port, origins, blocked, tcp_origin):
    with (socket.create_connection((HOST, socks_port), timeout=5) as control,
          contextlib.ExitStack() as stack):
        client = udp_socket(stack)
        outsider = udp_socket(stack)
        status, relay = associate(control)
        assert status == 0 and relay[0] == HOST and relay[1] > 0
        port = origins[0].getsockname()[1]
        # A malformed first datagram must not claim the association.
        outsider.sendto(b'\0', relay)
        round_trip(origins, client, relay, HOST, b'first')
        tcp_round_trip(socks_port, tcp_origin)
        outsider.sendto(packet(HOST, port, b'wrong sender'), relay)
        client.sendto(b'\0\0\x01' + packet(HOST, port, b'fragment')[3:], relay)
        client.sendto(packet(HOST, blocked.getsockname()[1], b'blocked port'), relay)
        round_trip(origins, client, relay, 'localhost', b'')
        if len(origins) == 2:
            round_trip(origins, client, relay, '::1', b'IPv6')
        round_trip(origins, client, relay, HOST, bytes(range(256)) * 234)
        # Cross the padding boundary and exercise adjacent frames in one stream read.
        burst = [bytes([i]) * (i + 1) for i in range(16)]
        for data in burst:
            client.sendto(packet(HOST, port, data), relay)
        at_origin = [origins[0].recvfrom(65535) for _ in burst]
        assert sorted(data for data, _ in at_origin) == burst
        for data, peer in reversed(at_origin):
            origins[0].sendto(data, peer)
        echoed = sorted(client.recvfrom(65535)[0] for _ in burst)
        assert echoed == [packet(HOST, port, data) for data in burst]
        assert not select.select([blocked, outsider], [], [], 0.2)[0]

        with socket.create_connection((HOST, socks_port), timeout=5) as second:
            status, another = associate(second, outsider.getsockname()[1])
            assert status == 0 and another != relay
            client.sendto(packet(HOST, port, b'wrong fixed port'), another)
            round_trip(origins, outsider, another, HOST, b'second association')
        control.close()
        # Wait for the TCP FIN to be processed before testing the old relay.
        time.sleep(0.2)
        client.sendto(packet(HOST, port, b'after close'), relay)
        assert not select.select(origins, [], [], 0.3)[0]


def test(args, directory):
    cert, key = directory / 'tls.crt', directory / 'tls.key'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt',
                    'ec_paramgen_curve:prime256v1', '-nodes', '-days', '1',
                    '-subj', '/CN=localhost', '-addext',
                    'subjectAltName=DNS:localhost,IP:127.0.0.1',
                    '-keyout', key, '-out', cert], check=True, capture_output=True)
    env = dict(os.environ, SSL_CERT_FILE=str(cert), XDG_DATA_HOME=str(directory),
               XDG_CONFIG_HOME=str(directory))
    with contextlib.ExitStack() as stack:
        tcp_origin = stack.enter_context(socket.socket())
        tcp_origin.bind((HOST, 0))
        tcp_origin.listen()
        tcp_origin.settimeout(5)
        target_port = tcp_origin.getsockname()[1]
        origins = [udp_socket(stack, port=target_port)]
        if socket.has_ipv6:
            try:
                origins.append(udp_socket(stack, '::1', target_port))
            except OSError:
                pass
        blocked = udp_socket(stack)
        server = free_port()
        config = directory / 'Caddyfile'
        config.write_text(f'''{{
    admin off
    auto_https disable_redirects
    order forward_proxy before respond
}}
:{server} {{
    bind 127.0.0.1
    tls "{cert}" "{key}"
    log {{
        output file "{directory}/access.json"
        format json
    }}
    forward_proxy {{
        basic_auth test password
        probe_resistance
        ports {target_port}
        acl {{
            allow 127.0.0.1/32 ::1/128
            deny all
        }}
    }}
    respond 404
}}
''')
        stack.enter_context(service([args.caddy, 'run', '--config', config],
                                    server, directory, env))
        for scheme, http_version in [('https', 'HTTP/2.0'), ('quic', 'HTTP/3.0')]:
            socks = free_port()
            command = [args.naive, f'--listen=socks://{HOST}:{socks}', '--log',
                       f'--proxy={scheme}://test:password@{HOST}:{server}']
            with service(command, socks, directory, env):
                exercise(socks, origins, blocked, tcp_origin)
            logs = [json.loads(line) for line in (directory / 'access.json').read_text().splitlines()]
            connections = {}
            for row in logs:
                req = row['request']
                if req['proto'] == http_version and req['method'] == 'CONNECT' and row['status'] == 200:
                    connections.setdefault(req['host'], set()).add(req['remote_port'])
            assert connections['naive-udp.invalid:443'] & connections[f'{HOST}:{target_port}']
            print(f'PASS SOCKS5 UDP and TCP share one {http_version} connection to Caddy')

        if len(origins) == 2:
            socks = free_port()
            command = [args.naive, f'--listen=socks://user:pass@[::1]:{socks}', '--log',
                       f'--proxy=https://test:password@{HOST}:{server}']
            with (service(command, socks, directory, env, host='::1'),
                  socket.create_connection(('::1', socks), timeout=5) as control):
                status, relay = associate(control, authenticate=True)
                assert status == 0 and relay[0] == '::1'
                round_trip(origins, udp_socket(stack, '::1'), relay, HOST, b'auth')
            print('PASS authenticated SOCKS5 IPv6 listener')

        for upstream in [None, f'http://{HOST}:{server}', f'socks://{HOST}:{server}']:
            socks = free_port()
            command = [args.naive, f'--listen=socks://{HOST}:{socks}', '--log']
            if upstream:
                command.append(f'--proxy={upstream}')
            with (service(command, socks, directory, env),
                  socket.create_connection((HOST, socks), timeout=5) as control):
                assert associate(control)[0] == 7
        print('PASS direct, HTTP and SOCKS upstreams reject UDP ASSOCIATE')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('naive', 'caddy'):
        parser.add_argument(f'--{name}', type=lambda p: Path(p).resolve(), required=True)
    with tempfile.TemporaryDirectory() as directory:
        test(parser.parse_args(), Path(directory))
