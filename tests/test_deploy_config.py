"""Deploy files must not fight the app's own migration runner or lose the site."""
from pathlib import Path

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"


def test_prod_postgres_does_not_preapply_migrations():
    # Mounting migrations into docker-entrypoint-initdb.d applies them without recording them in
    # schema_migrations, so the app's runner would apply them again and crash on the first start.
    assert "docker-entrypoint-initdb.d" not in (DEPLOY / "docker-compose.prod.yml").read_text()


def test_caddy_serves_the_site_for_non_api_paths():
    caddy = (DEPLOY / "Caddyfile").read_text()
    assert "file_server" in caddy and "/srv/site" in caddy
    assert "/srv/site" in (DEPLOY / "docker-compose.prod.yml").read_text()


def test_caddy_proxies_ops_metrics_and_model_info_routes():
    caddy = (DEPLOY / "Caddyfile").read_text()
    matcher = next(line for line in caddy.splitlines() if "@app path" in line)
    assert "/metrics" in matcher and "/model-info" in matcher


def test_caddy_sets_browser_security_headers_for_site_and_api():
    caddy = (DEPLOY / "Caddyfile").read_text()
    assert 'Strict-Transport-Security "max-age=31536000"' in caddy
    assert 'X-Content-Type-Options "nosniff"' in caddy
    assert 'Referrer-Policy "no-referrer"' in caddy
    assert "Content-Security-Policy \"default-src 'self'; script-src 'self'" in caddy
    assert "script-src-attr 'none'" in caddy
    assert "style-src-attr 'none'" in caddy
    assert "frame-ancestors 'none'" in caddy
    assert "object-src 'none'" in caddy
    assert "base-uri 'none'" in caddy
    assert "upgrade-insecure-requests" in caddy
    assert 'X-Frame-Options "DENY"' in caddy
    assert 'Permissions-Policy "camera=(), microphone=(), geolocation=()"' in caddy


def test_caddy_disables_replayable_http3_early_data():
    caddy = (DEPLOY / "Caddyfile").read_text()
    assert "0rtt off" in caddy


def test_uvicorn_only_trusts_configured_reverse_proxy_networks():
    argument = "--forwarded-allow-ips=${TRUSTED_PROXY_CIDRS:-172.16.0.0/12}"
    for name in ("docker-compose.prod.yml", "docker-compose.staging.yml"):
        compose = (DEPLOY / name).read_text()
        assert argument in compose
        assert "--forwarded-allow-ips=*" not in compose


def test_docker_default_only_trusts_loopback_proxy_headers():
    dockerfile = (DEPLOY.parent / "Dockerfile").read_text()
    assert "FORWARDED_ALLOW_IPS=127.0.0.1,::1" in dockerfile
    assert '"--forwarded-allow-ips", "*"' not in dockerfile


def test_database_backup_uses_production_env_file():
    backup = (DEPLOY / "backup.sh").read_text()
    assert '--env-file "${COMPOSE_ENV_FILE:-.env}"' in backup
