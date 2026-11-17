"""Infrastructure contracts without Docker, credentials or private fixtures."""
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_compose_is_isolated_and_has_all_workers():
    path = ROOT / "compose.yaml"
    if not path.exists():
        pytest.skip("Compose control file intentionally excluded from runtime image")
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    services = config["services"]
    assert config["networks"]["isolated"]["internal"] is True
    # Só o gateway publica portas, e só 80/443 (HTTPS pelo Caddy).
    assert [p.rsplit(":", 1)[-1] for p in services["gateway"]["ports"]] == ["80", "443", "443/udp"]
    assert [name for name, s in services.items() if "ports" in s] == ["gateway"]
    assert services["db"]["volumes"] == ["postgres:/var/lib/postgresql"]
    assert "${PRM_DB_PASSWORD:?" in services["db"]["environment"]["POSTGRES_PASSWORD"]
    with_store_credentials = set()
    for name in ("api", "worker-registration", "worker-removal", "worker-datasheets", "worker-alerts"):
        service = services[name]
        env = service["environment"]
        assert "env_file" not in service
        assert env["PRM_DATABASE_URL"].endswith("@db:5432/prm_docker") and "${PRM_DB_PASSWORD:?" in env["PRM_DATABASE_URL"]
        assert env["PRM_PUBLISH_ENABLED"] == "${PRM_PUBLISH_ENABLED:-false}"
        assert env["PRM_REMOVAL_PRODUCTION_ALLOWED"] == "${PRM_REMOVAL_PRODUCTION_ALLOWED:-false}"
        assert env["PRM_SESSION_COOKIE_SECURE"] == "true" and env["PRM_ENVIRONMENT"] == "production"
        assert service["cap_drop"] == ["ALL"] and "no-new-privileges:true" in service["security_opt"]
        assert service["mem_limit"] and service["pids_limit"]
        assert all(not v.startswith((".", "/", "C:")) for v in service["volumes"])
        if "CHOICE_WC_SECRET" in env:
            with_store_credentials.add(name)
    assert with_store_credentials == {"api", "worker-registration", "worker-removal"}
    assert services["api"]["environment"]["FORWARDED_ALLOW_IPS"] == "${PRM_GATEWAY_IP:-172.16.250.10}"
    radar = services["worker-radar"]
    assert radar["read_only"] is True and radar["networks"] == ["isolated", "radar-egress"]
    assert radar["environment"]["PRM_DATABASE_URL"].startswith("postgresql+psycopg://prm_radar:")
    assert not any(k.startswith(("CHOICE_", "SAG_", "PORTWELL_")) for k in radar["environment"])


def test_migration_refuses_production():
    result = subprocess.run([sys.executable, str(ROOT / "docker/migrate.py")],
        env={**os.environ, "PRM_DATABASE_URL": "postgresql://localhost/prm_mvp"},
        capture_output=True, text=True)
    assert result.returncode != 0
    assert "prm_docker" in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock is enforced by Linux container")
def test_worker_refuses_production_and_duplicate_queue(tmp_path):
    import fcntl
    script = ROOT / "docker/worker.py"
    env = {**os.environ, "PRM_DOCKER_WORKERS_ENABLED": "true",
           "PRM_DATABASE_URL": "postgresql://localhost/prm_mvp"}
    result = subprocess.run([sys.executable, str(script), "registration"], env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "Windows preservado" in result.stderr
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/store_registration_worker.py").write_text("raise AssertionError('must not start')")
    directory = tmp_path / "data/store_publish"
    directory.mkdir(parents=True)
    env["PRM_DATABASE_URL"] = "postgresql://db/prm_docker"
    with (directory / ".registration.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run([sys.executable, str(script), "registration"], cwd=tmp_path,
                                env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "Já existe worker" in result.stderr
