LOAD_DIR := source_directory()
LOAD_UPSTREAM := env_var_or_default("OSDC_UPSTREAM", LOAD_DIR / "../../../../ci-infra/osdc")

_kind-load action scenario="normal":
    @OSDC_UPSTREAM="{{LOAD_UPSTREAM}}" uv run --frozen --project "{{LOAD_UPSTREAM}}" python -u "{{LOAD_DIR}}/scripts/python/kind_load.py" "{{action}}" {{quote(scenario)}}

kind-load-create: (_kind-load "create")

kind-load-install-arc: (_kind-load "install-arc")

kind-load-guard: (_kind-load "guard")

kind-load-test scenario="normal": (_kind-load "test" scenario)

kind-load-cleanup-github: (_kind-load "cleanup-github")

kind-load-delete: (_kind-load "delete")

kind-load-unit:
    @OSDC_UPSTREAM="{{LOAD_UPSTREAM}}" uv run --frozen --project "{{LOAD_UPSTREAM}}" python -m pytest -q "{{LOAD_DIR}}/scripts/python"
