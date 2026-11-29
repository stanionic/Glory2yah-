"""CLI for the UWZ gateway agent.

    python -m gateway_agent enroll   --data-dir DIR --cloud-url URL --token TOKEN
    python -m gateway_agent serve    --data-dir DIR --cloud-url URL --portal-url URL
    python -m gateway_agent run      --data-dir DIR --cloud-url URL [--portal-url URL]
    python -m gateway_agent portal   --data-dir DIR --cloud-url URL [--portal-url URL]
    python -m gateway_agent status   --data-dir DIR --cloud-url URL
    python -m gateway_agent firewall --cloud-url URL --portal-url URL [--out-dir DIR]

``serve`` is the production command: it runs the sync loop, the local captive
portal and local housekeeping (expiry, deauthorization, quota, usage) together.
``run`` only syncs (useful when the portal is supervised separately).
"""
import argparse
import json
import socket
import sys
import threading
import time

from .agent import GatewayAgent
from .client import CloudRejected, UrllibTransport

_SYNC_COMMANDS = ('run', 'serve', 'portal')


def _lan_ip():
    """Best-effort LAN address of this router (never a public address)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('10.255.255.255', 1))
        return s.getsockname()[0]
    except OSError:
        return '127.0.0.1'
    finally:
        s.close()


def _portal_url(a):
    """The LAN URL buyers use to reach this portal, as registered with the cloud."""
    if getattr(a, 'portal_url', None):
        return a.portal_url.rstrip('/')
    host = a.portal_host
    if host in ('0.0.0.0', '::', '', '127.0.0.1', '::1'):
        host = _lan_ip()
    return f'http://{host}:{a.portal_port}'


def build_agent(a):
    """Build the agent for this invocation (kept separate so it is testable)."""
    portal_url = _portal_url(a) if a.command in _SYNC_COMMANDS else getattr(a, 'portal_url', None)
    return GatewayAgent(a.data_dir, a.cloud_url,
                        transport=UrllibTransport(allow_insecure=a.insecure_http),
                        portal_url=portal_url)


def _access(a):
    from .portal.access import NdsctlController, RecordingController
    return NdsctlController() if a.access == 'ndsctl' else RecordingController()


def _usage(a):
    from .portal.access import NdsctlUsage
    return NdsctlUsage() if a.access == 'ndsctl' else None


def _portal_server(a, agent, access):
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
    from .portal.access import ArpMacResolver
    from .portal.app import PortalApp

    class _Threaded(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    class _Quiet(WSGIRequestHandler):
        def log_message(self, *args):        # never log request lines (no codes in logs)
            pass

    return make_server(a.portal_host, a.portal_port,
                       PortalApp(agent.engine, access, ArpMacResolver()),
                       server_class=_Threaded, handler_class=_Quiet)


def _sync_loop(a, agent, access=None, usage=None):
    """One process, one supervisor: sync, then local housekeeping. Never exits on
    a network error; offline is a normal state for a router."""
    delay = 1
    while True:
        res = agent.run_once()
        try:
            agent.maintain(access, usage)
        except Exception as e:               # housekeeping must never stop the sync loop
            agent.store.set('last_error', f'maintain failed: {type(e).__name__}')
        delay = a.interval if res.get('online') else min(delay * 2, 300)
        time.sleep(delay)


def _firewall(a):
    from .portal.firewall import write_bundle
    files = write_bundle(a.out_dir, portal_url=_portal_url(a), cloud_url=a.cloud_url,
                         iface=a.iface, cloud_ip=a.cloud_ip)
    print(json.dumps(files, indent=2))
    print('\nInstall these files on the router, then run:\n'
          f'  python -m gateway_agent serve --data-dir {a.data_dir} '
          f'--cloud-url {a.cloud_url} --portal-url {_portal_url(a)} --access ndsctl',
          file=sys.stderr)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog='gateway_agent')
    p.add_argument('command', choices=['enroll', 'run', 'serve', 'portal', 'status', 'firewall'])
    p.add_argument('--data-dir', default='/opt/uwz')
    p.add_argument('--cloud-url', required=True)
    p.add_argument('--token', help='one-time enrollment token (enroll)')
    p.add_argument('--interval', type=int, default=30)
    p.add_argument('--insecure-http', action='store_true', help='testing only')
    p.add_argument('--portal-host', default='0.0.0.0')
    p.add_argument('--portal-port', type=int, default=8080)
    p.add_argument('--portal-url', help='LAN URL buyers use, e.g. http://192.168.1.1:8080')
    p.add_argument('--access', choices=['none', 'ndsctl'], default='none')
    p.add_argument('--out-dir', default='.', help='where the firewall bundle is written')
    p.add_argument('--iface', default='br-lan', help='LAN bridge (OpenWrt)')
    p.add_argument('--cloud-ip', help='optional fixed IP of the cloud (for the pre-auth allowlist)')
    a = p.parse_args(argv)

    if a.command == 'firewall':
        return _firewall(a)

    agent = build_agent(a)
    if a.command == 'enroll':
        try:
            out = agent.enroll(a.token or '')
        except CloudRejected as e:
            print(f'Enrollment failed: {e}', file=sys.stderr)
            return 1
        print(json.dumps({'gateway_uid': out['gateway_uid'], 'vendor_uid': out['vendor_uid']}))
    elif a.command == 'status':
        print(json.dumps(agent.status(), indent=2))
    elif a.command == 'portal':
        access = _access(a)
        agent.restore_access(access)
        srv = _portal_server(a, agent, access)
        print(f'portal on {a.portal_host}:{a.portal_port} url={agent.portal_url} access={a.access}')
        srv.serve_forever()
    elif a.command == 'serve':
        access = _access(a)
        agent.restore_access(access)
        srv = _portal_server(a, agent, access)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f'portal on {a.portal_host}:{a.portal_port} url={agent.portal_url} access={a.access}')
        try:
            _sync_loop(a, agent, access, _usage(a))
        except KeyboardInterrupt:
            srv.shutdown()
    else:
        _sync_loop(a, agent)
    return 0


if __name__ == '__main__':
    sys.exit(main())
