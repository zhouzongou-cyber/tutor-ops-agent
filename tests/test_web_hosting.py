"""验证 Phase 2 现代化五视图 Web 前端由 FastAPI 单命令完整托管且所有静态模块可正常加载"""
from pathlib import Path
from fastapi.testclient import TestClient

from app.main import app


def test_fastapi_hosts_v2_five_view_web_workbench():
    client = TestClient(app)

    root_resp = client.get("/")
    assert root_resp.status_code == 200
    html = root_resp.text
    for view_key in ("dashboard", "assistant", "schedule", "resources", "finance", "knowledge", "observability"):
        assert f'data-view="{view_key}"' in html
    assert 'id="role-btn-admin"' in html
    assert 'id="role-btn-teacher"' in html
    assert 'id="login-overlay"' in html
    assert 'id="copilot-drawer"' in html

    static_assets = [
        "/static/css/styles.css",
        "/static/js/app.js",
        "/static/js/api.js",
        "/static/js/copilot.js",
        "/static/js/utils.js",
        "/static/js/views/dashboard.js",
        "/static/js/views/assistant.js",
        "/static/js/views/schedule.js",
        "/static/js/views/resources.js",
        "/static/js/views/finance.js",
        "/static/js/views/knowledge.js",
        "/static/js/views/observability.js",
    ]
    for asset in static_assets:
        res = client.get(asset)
        assert res.status_code == 200, f"静态资源加载失败: {asset}"
        assert len(res.text) > 100

    # 确认旧版单页 Streamlit 已废弃移除
    repo_root = Path(__file__).resolve().parent.parent
    assert not (repo_root / "ui" / "streamlit_app.py").exists()
