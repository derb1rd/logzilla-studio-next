"""Тесты хранилища kubeconfig'ов и снэпшотов (app/k8s/store.py, snapshot_store.py).

Использует LOGZILLA3000_DATA_DIR, чтобы не трогать реальную data/ проекта.
"""

import base64
import importlib

import pytest

_FAKE_PEM = b"-----BEGIN CERTIFICATE-----\nZmFrZS1jZXJ0LWRhdGE=\n-----END CERTIFICATE-----\n"
_CA_B64 = base64.b64encode(_FAKE_PEM).decode()

_SAMPLE_KC = f"""apiVersion: v1
kind: Config
clusters:
- cluster:
    certificate-authority-data: {_CA_B64}
    server: https://10.0.0.5:6443
  name: c1
users:
- name: u1
  user:
    token: abc123
contexts:
- context:
    cluster: c1
    namespace: checkout
    user: u1
  name: ctx1
current-context: ctx1
"""


@pytest.fixture
def k8s_modules(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGZILLA3000_DATA_DIR", str(tmp_path))
    from app.k8s import snapshot_store, store
    importlib.reload(store)
    importlib.reload(snapshot_store)
    return store, snapshot_store


def test_save_list_delete_stand(k8s_modules):
    store, _ = k8s_modules
    info = store.save_stand(_SAMPLE_KC, "stage-3")
    assert info.slug == "stage-3"
    assert info.default_namespace == "checkout"
    assert info.context_name == "ctx1"

    stands = store.list_stands()
    assert [s.slug for s in stands] == ["stage-3"]

    ctx = store.load_context("stage-3")
    assert ctx.server == "https://10.0.0.5:6443"

    store.touch_last_used("stage-3")
    assert store.get_stand("stage-3").last_used_at is not None

    assert store.delete_stand("stage-3") is True
    assert store.list_stands() == []
    assert store.delete_stand("stage-3") is False


def test_slug_collision_gets_suffix(k8s_modules):
    store, _ = k8s_modules
    store.save_stand(_SAMPLE_KC, "dup")
    info2 = store.save_stand(_SAMPLE_KC, "dup")
    assert info2.slug == "dup-2"


def test_list_stands_empty_when_dir_missing(k8s_modules):
    store, _ = k8s_modules
    assert store.list_stands() == []


def test_path_traversal_slugs_rejected(k8s_modules, tmp_path):
    """Slug из URL/тела не должен вырываться за data/kubeconfigs/ (path traversal).

    Сохраняем «жертву» рядом с data/ и убеждаемся, что traversal-slug не читает
    и не удаляет её — get_stand/load_context/delete_stand обязаны отказать.
    """
    store, _ = k8s_modules
    victim = tmp_path / "victim.yaml"
    victim.write_text("SECRET", encoding="utf-8")

    for bad in ["..\\..\\victim", "../../victim", "a/b", "a.b", "%2e%2e", "UPPER"]:
        assert store.get_stand(bad) is None
        assert store.delete_stand(bad) is False
        with pytest.raises(store.KubeconfigError):
            store.load_context(bad)

    assert victim.exists(), "traversal-slug не должен был затронуть внешний файл"


def test_snapshot_traversal_ids_rejected(k8s_modules, tmp_path):
    _, snapshot_store = k8s_modules
    victim_dir = tmp_path / "victimdir"
    victim_dir.mkdir()
    (victim_dir / "keep.txt").write_text("KEEP", encoding="utf-8")

    for bad in ["..\\..\\victimdir", "../../victimdir", "s-../x", "s-/etc", "plainname"]:
        assert snapshot_store.load_snapshot_result(bad) is None
        assert snapshot_store.delete_snapshot(bad) is False

    assert (victim_dir / "keep.txt").exists()


def test_snapshot_roundtrip_and_rotation(k8s_modules):
    _, snapshot_store = k8s_modules
    result_dict = {"records": [{"a": 1}, {"a": 2}], "status": "ok"}

    metas = []
    for i in range(snapshot_store.MAX_SNAPSHOTS_PER_STAND + 3):
        meta = snapshot_store.save_snapshot(
            slug="stage-3", namespace="checkout", pods=["api"], since_seconds=300,
            label=f"run {i}", result_dict=result_dict, errors=0, warnings=0,
        )
        metas.append(meta)

    remaining = snapshot_store.list_snapshots(slug="stage-3")
    assert len(remaining) == snapshot_store.MAX_SNAPSHOTS_PER_STAND

    loaded = snapshot_store.load_snapshot_result(metas[-1].snapshot_id)
    assert loaded == result_dict

    # Самые старые (первые 3) должны были быть вытеснены ротацией.
    remaining_ids = {m.snapshot_id for m in remaining}
    assert metas[0].snapshot_id not in remaining_ids
    assert metas[-1].snapshot_id in remaining_ids

    assert snapshot_store.delete_snapshot(metas[-1].snapshot_id) is True
    assert snapshot_store.delete_snapshot("s-doesnotexist") is False


def test_delete_snapshots_for_slug(k8s_modules):
    _, snapshot_store = k8s_modules
    rd = {"records": [], "status": "ok"}
    for i in range(3):
        snapshot_store.save_snapshot(slug="alpha", namespace="n", pods=["p"], since_seconds=300,
                                     label=str(i), result_dict=rd, errors=0, warnings=0)
    snapshot_store.save_snapshot(slug="beta", namespace="n", pods=["p"], since_seconds=300,
                                 label="keep", result_dict=rd, errors=0, warnings=0)

    removed = snapshot_store.delete_snapshots_for_slug("alpha")
    assert removed == 3
    assert snapshot_store.list_snapshots(slug="alpha") == []
    # снэпшоты другого стенда не затронуты
    assert len(snapshot_store.list_snapshots(slug="beta")) == 1
    # повторный вызов — идемпотентен
    assert snapshot_store.delete_snapshots_for_slug("alpha") == 0
