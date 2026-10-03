from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse
import json
import sqlite3

import pytest

from sovoice.access_control import AccessStore, LOCAL_USER_ID
from test_access_control_api import local_headers, proxy_headers, request_json
from test_web_api import make_base_dir, running_server


def test_invitation_one_use_expiry_and_issuer_revocation(tmp_path):
    store = AccessStore(tmp_path / 'access.sqlite3')
    invitation = store.create_device_invitation('我的 iPhone', LOCAL_USER_ID)
    token = invitation['invitation']
    assert token.encode() not in (tmp_path / 'access.sqlite3').read_bytes()
    def redeem(_):
        try: return store.redeem_device_invitation(token)
        except ValueError: return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(redeem, range(2)))
    assert sum(result is not None for result in results) == 1
    identity, credential = next(result for result in results if result)
    assert identity['role'] == 'client' and 'admin' not in identity['scopes']
    assert store.authenticate_credential(credential)['identity_id'] == identity['identity_id']
    assert store.rename_device(identity['identity_id'], '我的手机')['name'] == '我的手机'
    expiring = store.create_device_invitation('Expired', LOCAL_USER_ID)
    with sqlite3.connect(store.database_path) as connection:
        connection.execute("UPDATE device_invitations SET expires_at='2000-01-01'")
    with pytest.raises(ValueError): store.redeem_device_invitation(expiring['invitation'])
    issuer, _ = store.create_identity('Administrator', 'user')
    revoked = store.create_device_invitation('Revoked invitation', issuer['identity_id'])
    store.revoke_identity(issuer['identity_id'])
    with pytest.raises(ValueError): store.redeem_device_invitation(revoked['invitation'])


def test_pairing_api_https_admin_scope_and_independent_devices(tmp_path):
    with running_server(make_base_dir(tmp_path), tmp_path / 'workspace') as (host, port):
        def call(method, path, body=None, headers=None):
            return request_json(host, port, method, path, body, headers=headers)
        _, admin, _ = call('POST', '/api/identities', {'name': 'Admin', 'role': 'user'}, local_headers(host, port))
        admin_headers = proxy_headers(token=admin['credential'])
        status, _, _ = call('POST', '/api/device-invitations', {'name': 'Phone'}, proxy_headers())
        assert status == 401
        status, _, _ = call('POST', '/api/device-invitations', {'name': 'Phone'}, local_headers(host, port))
        assert status == 403
        foreign = dict(admin_headers, Origin='https://untrusted.example')
        assert call('POST', '/api/device-invitations', {'name': 'Phone'}, foreign)[0] == 403
        assert call('POST', '/api/device-invitations', {'name': 'Phone', 'role': 'user'}, admin_headers)[0] == 400
        devices = []
        for name in ['Phone', 'Tablet']:
            status, invitation, headers = call('POST', '/api/device-invitations', {'name': name}, admin_headers)
            assert status == 201 and headers['cache-control'] == 'no-store'
            assert '<svg' in invitation['qr_svg'] and 'sovoice_client_' not in json.dumps(invitation)
            token = urlparse(invitation['link']).fragment
            assert call('POST', '/client/v1/pair', {'invitation': token}, local_headers(host, port))[0] == 403
            status, paired, headers = call('POST', '/client/v1/pair', {'invitation': token}, proxy_headers())
            assert status == 201 and headers['cache-control'] == 'no-store'
            assert paired['identity']['role'] == 'client'
            assert call('POST', '/client/v1/pair', {'invitation': token}, proxy_headers())[0] == 410
            devices.append(paired)
        phone_headers = proxy_headers(token=devices[0]['credential'])
        assert call('POST', '/api/device-invitations', {'name': 'Elevated'}, phone_headers)[0] == 403
        path = '/api/identities/' + devices[0]['identity']['identity_id']
        assert call('POST', path + '/rename', {'name': 'My Phone'}, admin_headers)[1]['identity']['name'] == 'My Phone'
        assert call('DELETE', path, headers=admin_headers)[0] == 200
        assert call('GET', '/client/v1/me', headers=phone_headers)[0] == 401
        assert call('GET', '/client/v1/me', headers=proxy_headers(token=devices[1]['credential']))[0] == 200


def test_browser_invitation_with_configured_external_proxy_port(tmp_path):
    from sovoice.config import load_config
    from sovoice.web import _merge_settings_into_raw
    base = make_base_dir(tmp_path)
    origin = 'https://sovoice.home.arpa:8443'
    config = base / 'config.toml'
    config.write_text('[gateway]\npublic_origin = "' + origin + '"\n')
    cfg = load_config(base)
    for reset in (False, True):
        assert _merge_settings_into_raw({'gateway': {'public_origin': origin}}, {}, current_cfg=cfg, reset=reset)['gateway']['public_origin'] == origin
    with running_server(base, tmp_path / 'workspace') as (host, port):
        def call(path, body, headers):
            return request_json(host, port, 'POST', path, body, headers=headers)
        _, admin, _ = call('/api/identities', {'name': 'Admin', 'role': 'user'}, local_headers(host, port))
        _, _, session = call('/api/auth/session', {}, proxy_headers(token=admin['credential']))
        headers = proxy_headers(cookie=session['set-cookie'].split(';', 1)[0])
        headers['Origin'] = origin  # NPM sends Host without :8443; use cookie auth like a browser.
        status, invitation, _ = call('/api/device-invitations', {'name': 'Phone'}, headers)
        assert status == 201 and urlparse(invitation['link']).query.endswith('%3A8443')
        for wrong in ('https://sovoice.home.arpa:9443', 'https://foreign.example:8443', origin + '/path'):
            assert call('/api/device-invitations', {'name': 'Rejected'}, dict(headers, Origin=wrong))[0] == 403
        assert call('/api/device-invitations', {'name': 'Rejected'}, dict(headers, Host='foreign.example'))[0] == 403
        assert call('/api/device-invitations', {'name': 'Rejected'}, dict(headers, **{'X-Forwarded-Proto': 'http'}))[0] in (403, 426)
        config.write_text('[gateway]\npublic_origin = "' + origin + '"\ntrusted_proxies = []\n')
        assert call('/api/device-invitations', {'name': 'Rejected'}, headers)[0] in (403, 426)
        config.write_text('[gateway]\n')
        assert call('/api/device-invitations', {'name': 'Rejected'}, headers)[0] == 403
