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
    assert 'Content-Security-Policy "frame-ancestors \'none\'"' in caddy
    assert 'X-Frame-Options "DENY"' in caddy
    assert 'Permissions-Policy "camera=(), microphone=(), geolocation=()"' in caddy


def test_database_backup_uses_production_env_file():
    backup = (DEPLOY / "backup.sh").read_text()
    assert '--env-file "${COMPOSE_ENV_FILE:-.env}"' in backup
