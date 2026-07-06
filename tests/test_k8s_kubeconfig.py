"""Тесты узкого kubeconfig-ридера (app/k8s/kubeconfig.py).

Проверяет разбор реального формата (bearer-token + CA), отказ на client-cert
авторизации и отказ на неподдерживаемых конструкциях YAML (anchors/alias).
"""

import base64

import pytest

from app.k8s.kubeconfig import KubeconfigError, parse_kubeconfig

_FAKE_PEM = b"-----BEGIN CERTIFICATE-----\nZmFrZS1jZXJ0LWRhdGE=\n-----END CERTIFICATE-----\n"
_CA_B64 = base64.b64encode(_FAKE_PEM).decode()


def _sample(extra_user_field: str = "token: sometoken12345") -> str:
    return f"""apiVersion: v1
kind: Config
preferences: {{}}

clusters:
- cluster:
    certificate-authority-data: {_CA_B64}
    server: https://192.168.1.100:6443
  name: my-cluster

users:
- name: my-user
  user:
    {extra_user_field}

contexts:
- context:
    cluster: my-cluster
    namespace: my-namespace
    user: my-user
  name: my-context

current-context: my-context
"""


def test_parses_real_shape():
    ctx = parse_kubeconfig(_sample())
    assert ctx.server == "https://192.168.1.100:6443"
    assert ctx.token == "sometoken12345"
    assert ctx.namespace == "my-namespace"
    assert ctx.context_name == "my-context"
    assert ctx.ca_pem == _FAKE_PEM


def test_rejects_client_cert_auth():
    with pytest.raises(KubeconfigError):
        parse_kubeconfig(_sample("client-certificate-data: c29tZWNlcnQ="))


def test_rejects_missing_token():
    text = _sample().replace("    token: sometoken12345\n", "")
    with pytest.raises(KubeconfigError):
        parse_kubeconfig(text)


def test_rejects_yaml_anchors():
    text = _sample().replace("kind: Config", "kind: &anchor Config")
    with pytest.raises(KubeconfigError):
        parse_kubeconfig(text)


def test_rejects_missing_ca():
    text = _sample().replace(f"    certificate-authority-data: {_CA_B64}\n", "")
    with pytest.raises(KubeconfigError):
        parse_kubeconfig(text)


def test_rejects_unknown_current_context():
    text = _sample().replace("current-context: my-context", "current-context: nope")
    with pytest.raises(KubeconfigError):
        parse_kubeconfig(text)
