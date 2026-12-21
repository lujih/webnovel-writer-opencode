"""
Webnovel Dashboard - FastAPI 主应用

接口分两类，安全边界不同：

* **只读（绝大多数）**：GET 端点，查询 state.json / index.db / 合同树 / runtime
  产物，不做任何写入。文件读取一律经 path_guard.safe_resolve 校验，且只放行
  正文/大纲/设定集 三个目录。
* **写（少数，需显式放行）**：文风约束编辑（master-setting / anti-patterns /
  prompts）、单文件保存（/api/files/write）、运维操作（/api/actions/*）与
  批量写删（/api/batch/*）。写路径受三层保护：
    1. Host 守卫——拒绝非本机 Host，堵 DNS rebinding 的读取面；
    2. CSRF 守卫——带 Origin 的写请求必须来自允许源，且允许源**跟随实际端口**
       （create_app(port=...)），否则 --port 换端口后面板会静默变只读；
    3. path_guard——文件写只允许落在三个内容目录内，SSOT 与 .story-system
       一律不可写。
"""

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .path_guard import safe_resolve
from .watcher import FileWatcher

# ---------------------------------------------------------------------------
# 全局状态
# ---------------------------------------------------------------------------
_project_root: Path | None = None
_watcher = FileWatcher()

# 允许访问本面板的源。写操作（CSRF 守卫）与 CORS 共用同一份，
# 避免两处名单漂移后凭空放行或误伤。
#
# ⚠️ 端口不能写死：`server.py` 暴露了 `--port`，而它的端口占用提示还主动建议
# 用户「使用其他端口: --port 8766」。若名单只有 8765，用户照做之后面板会变成
# **只读**——所有 PUT/POST/DELETE 都被自己的 CSRF 守卫拒掉，界面上表现为
# 「改了没反应」。因此真实监听端口由 create_app(port=...) 追加进来，
# 这份常量只作为「未指定端口时」的默认值（保持既有测试与调用方行为不变）。
_DEFAULT_PORT = 8765
_VITE_DEV_PORT = 5173

# IP 字面量判定：Host 守卫与 Origin 守卫共用，定义在两者之前。
#
# 每段限制 0-255。早先用 `\d{1,3}` 匹配每段，于是 `999.999.999.999` 也会被
# 当成 IP 字面量放行——Origin 守卫会把这种畸形值当作"本机 IP"接受。真实
# 浏览器不会产生这种值，但守卫不该建立在"攻击者守规矩"之上。
_IPV4_OCTET = r"(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IPV4_RE = re.compile(rf"^{_IPV4_OCTET}(?:\.{_IPV4_OCTET}){{3}}$")
_LOOPBACK_V6 = frozenset({"::1", "0:0:0:0:0:0:0:1"})

_LOCAL_ORIGINS = frozenset({
    f"http://127.0.0.1:{_DEFAULT_PORT}", f"http://localhost:{_DEFAULT_PORT}",
    f"http://127.0.0.1:{_VITE_DEV_PORT}", f"http://localhost:{_VITE_DEV_PORT}",
})


def _build_local_origins(
    port: int | None,
    host: str | None = None,
) -> tuple[frozenset[str], bool]:
    """算出允许源名单，并返回是否放行「任意 IP 字面量」。

    返回二元组 `(origins, allow_any_ip)`：

    * 传 `port=None` → 默认名单（8765 + Vite 5173），`allow_any_ip=False`。
      供测试与嵌入式调用沿用旧行为。
    * 传了 `port` → 把 127.0.0.1/localhost + 该端口并入。
    * `host` 是**具体**地址（127.0.0.1 / localhost / 某个局域网 IP）→
      只精确加入该地址，`allow_any_ip=False`。别人用另一个 IP 访问仍被拒。
    * `host` 是**通配**地址（0.0.0.0 / :: / 空）→ 无法预先枚举本机网卡，
      于是放行「任意 IP 字面量 + 本次端口」，`allow_any_ip=True`。

    为什么通配场景放行任意 IP 不扩大攻击面：DNS rebinding 的攻击前提是
    **域名**——攻击者把自己的 evil.com 解析到 127.0.0.1，浏览器随后带着
    `Host: evil.com` / `Origin: http://evil.com` 发请求。IP 字面量在浏览器
    里不可能由攻击者指定（它来自地址栏，用户看到的就是 IP）。因此域名仍
    必须精确匹配，IP 可以放宽。

    ⚠️ `host` 必须一起传，否则会重演「面板读得到、写全废」：
    `--host 0.0.0.0` 后从 `192.168.x.x:8766` 访问时，Host 守卫放行 IP
    字面量（读正常），但 Origin 主机名不在名单里 → 所有写操作 403。
    """
    if port is None or not isinstance(port, int) or not (0 < port < 65536):
        return _LOCAL_ORIGINS, False

    origins = _LOCAL_ORIGINS | {
        f"http://127.0.0.1:{port}", f"http://localhost:{port}",
    }

    host = (host or "").strip().lower()
    if is_wildcard_host(host):
        # 通配绑定：本机任意网卡都可访问，交给 allow_any_ip 判断
        return origins, True
    if host in ("127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"):
        return origins, False

    # 具体地址（如 192.168.1.5）：精确加入，不放宽
    origins = origins | {f"http://{host}:{port}", f"https://{host}:{port}"}
    return origins, False


def is_wildcard_host(host: str | None) -> bool:
    """监听地址是否为“所有网卡”的通配形式。"""
    return (host or "").strip().lower() in ("0.0.0.0", "::", "[::]", "")


def _origin_allowed(
    origin: str | None,
    local_origins: frozenset[str],
    allow_any_ip: bool = False,
) -> bool:
    """判断 Origin 是否放行。无 Origin（curl/脚本）放行——见 _csrf_guard 注释。

    精确匹配优先。`allow_any_ip=True`（服务以 0.0.0.0 监听）时，额外放行
    「任意 IP 字面量 + 已知端口」；**域名永远要求精确匹配**。
    """
    if not origin:
        return True
    if origin in local_origins:
        return True
    if not allow_any_ip:
        return False

    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False

    hostname = parsed.hostname or ""
    is_ip_literal = bool(_IPV4_RE.match(hostname)) or hostname in _LOOPBACK_V6
    if not is_ip_literal:
        return False

    allowed_ports = {
        int(u.rsplit(":", 1)[-1]) for u in local_origins if u.rsplit(":", 1)[-1].isdigit()
    }
    return parsed.port is not None and parsed.port in allowed_ports

# Host 头白名单里除了固定名字，还允许任何 IP 字面量（见 _host_is_local）。
# 原因：`--host 0.0.0.0` 时用户会用 192.168.x.x 访问，把 IP 写死会误伤；
# 而 DNS rebinding 的攻击面恰恰要求 Host 是**域名**（攻击者让自己的域名解析到
# 127.0.0.1），IP 字面量在浏览器里不可能由攻击者指定，因此放行 IP 不削弱防护。
_ALLOWED_HOSTNAMES = frozenset({"localhost"})

# 反向代理 / 自定义域名的逃生口，逗号分隔。
_ALLOW_HOSTS_ENV = "WEBNOVEL_DASHBOARD_ALLOW_HOSTS"

def _host_is_local(host_header: str) -> bool:
    """判断 Host 头是否指向本机。

    DNS rebinding 的攻击链是：受害者浏览器访问 evil.com → 攻击者把该域名
    解析到 127.0.0.1 → 浏览器带着 `Host: evil.com` 请求本面板。此时 Origin
    也是 evil.com，会被 _csrf_guard 挡掉**写**操作；但 GET 没有任何守卫，
    整本小说（state.json / index.db / 正文）会被静默读走。所以必须校验 Host。

    允许：localhost、任何 IPv4 字面量、回环 IPv6、以及
    WEBNOVEL_DASHBOARD_ALLOW_HOSTS 里显式列出的名字。

    刻意**不**放行 Starlette TestClient 默认的 `testserver`：给安全控制留一个
    "只是测试用"的例外，迟早会有人拿它当挡箭牌放宽。测试侧改用回环 base_url
    （见 tests/test_dashboard_host_guard.py），生产名单里不留后门。
    """
    host = (host_header or "").strip().lower()
    if not host:
        return False
    if host.startswith("["):
        end = host.find("]")
        hostname = host[1:end] if end > 0 else host
        if hostname in _LOOPBACK_V6:
            return True
        if not end > 0:
            return False
        rest = host[end + 1:]
        if rest and not rest.startswith(":"):
            return False
    else:
        hostname = host.rsplit(":", 1)[0] if host.count(":") == 1 else host

    if hostname in _ALLOWED_HOSTNAMES:
        return True
    if _IPV4_RE.match(hostname):
        return True
    extra = os.environ.get(_ALLOW_HOSTS_ENV, "")
    return any(hostname == e.strip().lower() for e in extra.split(",") if e.strip())

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
STATIC_DIR = Path(__file__).parent / "frontend" / "dist"

_ACTION_RATE_LIMIT: dict[str, float] = {}  # action → last invoke timestamp


def _get_project_root() -> Path:
    if _project_root is None:
        raise HTTPException(status_code=500, detail="项目根目录未配置")
    return _project_root


def _webnovel_dir() -> Path:
    return _get_project_root() / ".webnovel"


def _story_system_dir() -> Path:
    return _get_project_root() / ".story-system"


def _build_story_runtime_health_report(project_root: Path) -> dict:
    from data_modules.story_runtime_health import build_story_runtime_health

    return build_story_runtime_health(project_root)


def _ensure_scripts_dir_on_path() -> None:
    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    scripts_entry = str(scripts_dir)
    if scripts_entry not in sys.path:
        sys.path.append(scripts_entry)


def _load_state_payload(*, required: bool = False) -> dict:
    state_path = _webnovel_dir() / "state.json"
    if not state_path.is_file():
        if required:
            raise HTTPException(404, "state.json 不存在")
        return {}

    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail=f"state.json 读取失败: {exc}") from exc

    return payload if isinstance(payload, dict) else {}


def _parse_json_value(raw: object, default):
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _resolve_volume_for_chapter(state: dict, chapter: int) -> int | None:
    progress = state.get("progress") if isinstance(state, dict) else {}
    if not isinstance(progress, dict):
        return None
    volumes_planned = progress.get("volumes_planned")
    if not isinstance(volumes_planned, list):
        return None

    best: tuple[int, int] | None = None
    for item in volumes_planned:
        if not isinstance(item, dict):
            continue
        volume = item.get("volume")
        if not isinstance(volume, int) or volume <= 0:
            continue
        chapter_range = str(item.get("chapters_range") or "").strip()
        if "-" not in chapter_range:
            continue
        left, _, right = chapter_range.partition("-")
        try:
            start = int(left.strip())
            end = int(right.strip())
        except ValueError:
            continue
        if start <= 0 or end <= 0 or start > end:
            continue
        if start <= chapter <= end:
            candidate = (start, volume)
            if best is None or candidate[0] > best[0] or (
                candidate[0] == best[0] and candidate[1] < best[1]
            ):
                best = candidate
    return best[1] if best else None


def _build_ced_summary(ced_trends: dict, skipped: int) -> dict:
    """汇总三个 CED 口径，供界面显示趋势方向。

    返回 `{<口径>: {avg, latest, trend}}`：
      - avg    该口径平均值（无可算章节时为 None）
      - latest 最新一章的值
      - trend  与平均值的相对变化："up" / "down" / "flat" / None
                （错误密度**下降**是改善，故 trend 方向按"变好/变差"给）

    `skipped` 是被排除的章数（解析失败或算不出），原样透出——
    让界面能提示"有 N 章未计入"，而不是让读者以为曲线覆盖了全部章节。
    """
    summary: dict = {}
    # 显式遍历三个口径，而非 iteritems(ced_trends)：空 trends 时后者
    # 一个 key 都产不出，响应就缺 ced_raw 等字段，前端只能判两处形状。
    for key in ("ced_raw", "ced_weighted", "ced_blocking"):
        points = (ced_trends or {}).get(key) or []
        values = [p["ced"] for p in points if p.get("ced") is not None]
        if not values:
            summary[key] = {"avg": None, "latest": None, "trend": None}
            continue

        avg = round(sum(values) / len(values), 4)
        latest = round(values[0], 4)        # 按章倒序插入，首条即最新
        delta = latest - avg
        if abs(delta) < 1e-9:
            trend = "flat"
        elif delta < 0:
            trend = "down"       # 错误密度下降 = 改善
        else:
            trend = "up"

        summary[key] = {"avg": avg, "latest": latest, "trend": trend}

    counted = [len((ced_trends or {}).get(k) or [])
               for k in ("ced_raw", "ced_weighted", "ced_blocking")]
    summary["chapters_counted"] = (sum(counted) // len(counted)) if counted else 0
    summary["chapters_skipped"] = skipped
    return summary


def _build_strand_map(state: dict) -> dict[int, str]:
    tracker = state.get("strand_tracker") if isinstance(state, dict) else {}
    history = tracker.get("history") if isinstance(tracker, dict) else []
    if not isinstance(history, list):
        return {}

    strand_map: dict[int, str] = {}
    for index, entry in enumerate(history, start=1):
        if not isinstance(entry, dict):
            continue
        chapter_value = entry.get("chapter", index)
        try:
            chapter = int(chapter_value)
        except (TypeError, ValueError):
            chapter = index
        strand = str(entry.get("strand") or entry.get("dominant") or "").strip().lower()
        if chapter > 0 and strand and chapter not in strand_map:
            strand_map[chapter] = strand
    return strand_map


def _extract_story_chapter(path: Path) -> int:
    stem = path.stem
    if "_" not in stem:
        return 0
    _, _, tail = stem.partition("_")
    try:
        return int(tail.split(".")[0])
    except ValueError:
        return 0


def _inspect_vector_db(project_root: Path) -> dict:
    from data_modules.config import DataModulesConfig

    cfg = DataModulesConfig.from_project_root(project_root)
    vector_db = cfg.vector_db
    exists = vector_db.is_file()
    size_bytes = vector_db.stat().st_size if exists else 0
    record_count = 0
    error = ""

    if exists and size_bytes > 0:
        try:
            with sqlite3.connect(str(vector_db)) as conn:
                cursor = conn.cursor()
                table_exists = cursor.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vectors'"
                ).fetchone()
                if table_exists:
                    row = cursor.execute("SELECT COUNT(*) FROM vectors").fetchone()
                    record_count = int(row[0] or 0) if row else 0
        except sqlite3.Error as exc:
            error = str(exc)

    return {
        "path": str(vector_db),
        "exists": exists,
        "size_bytes": size_bytes,
        "record_count": record_count,
        "error": error,
    }


def _build_env_status(project_root: Path) -> dict:
    from data_modules.config import DataModulesConfig

    cfg = DataModulesConfig.from_project_root(project_root)
    vector_info = _inspect_vector_db(project_root)

    embed_ready = bool(str(cfg.embed_api_key or "").strip())
    rerank_ready = bool(str(cfg.rerank_api_key or "").strip())
    vector_ready = bool(vector_info["exists"] and vector_info["size_bytes"] > 0)

    if vector_ready and embed_ready and rerank_ready:
        rag_mode = "full"
    elif vector_ready and embed_ready:
        rag_mode = "embed_only"
    else:
        rag_mode = "bm25_only"

    return {
        "embed": {
            "base_url": cfg.embed_base_url,
            "model": cfg.embed_model,
            "api_key_present": embed_ready,
        },
        "rerank": {
            "base_url": cfg.rerank_base_url,
            "model": cfg.rerank_model,
            "api_key_present": rerank_ready,
        },
        "vector_db": vector_info,
        "rag_mode": rag_mode,
    }


# ---------------------------------------------------------------------------
# 应用工厂
# ---------------------------------------------------------------------------

def create_app(
    project_root: str | Path | None = None,
    *,
    port: int | None = None,
    host: str | None = None,
) -> FastAPI:
    """构建 FastAPI 应用。

    `port` / `host` 用于把实际监听地址并入 CSRF/CORS 的允许源。两者不传时
    沿用 8765 + Vite 5173 的默认名单，既有调用方与测试零改动。

    为什么两个都要传：`server.py` 同时暴露 `--port` 与 `--host`，任一维度
    漏传都会让面板**读得到、写全废**——
      * 漏 `port`：换端口后 Origin 端口对不上 → 403；
      * 漏 `host`：`--host 0.0.0.0` 后从局域网 IP 访问，Origin 主机名对不上
        （而 Host 守卫恰恰放行 IP 字面量）→ 403。
    两者都是静默故障：GET 一切正常，只有编辑动作失效。
    """
    global _project_root

    if project_root:
        if _project_root is not None:
            import warnings
            warnings.warn(f"Dashboard project_root 被覆盖: {_project_root} → {project_root}", stacklevel=2)
        _project_root = Path(project_root).resolve()

    local_origins, allow_any_ip = _build_local_origins(port, host)

    _ensure_scripts_dir_on_path()

    @asynccontextmanager
    async def _lifespan(_: FastAPI):
        if _project_root is None:
            yield
            return

        webnovel = _webnovel_dir()
        story_system = _story_system_dir()

        # 确保关键目录存在
        runtime_dir = webnovel / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)

        if webnovel.is_dir() or story_system.is_dir():
            _watcher.start(
                watch_webnovel_dir=webnovel if webnovel.is_dir() else None,
                watch_story_system_dir=story_system if story_system.is_dir() else None,
                loop=asyncio.get_running_loop(),
            )

        async def _polling_loop():
            """Periodically push workflow and debt status to SSE clients."""
            while True:
                try:
                    await asyncio.sleep(30)
                    if not _watcher._subscribers:
                        continue
                    try:
                        from data_modules.workflow_checkpoint import all_chapters_progress
                        wf = all_chapters_progress(_get_project_root())
                        _watcher.publish(json.dumps({"type": "workflow-status", "data": wf, "ts": time.time()}))
                    except Exception:
                        pass
                except asyncio.CancelledError:
                    break

        poll_task = asyncio.create_task(_polling_loop())
        try:
            yield
        finally:
            poll_task.cancel()
            try:
                await poll_task
            except asyncio.CancelledError:
                pass
            _watcher.stop()

    app = FastAPI(title="Webnovel Dashboard", version="0.1.0", lifespan=_lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(local_origins),
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _host_guard(request, call_next):
        """校验 Host 头，挡住 DNS rebinding 的**读取**路径。

        _csrf_guard 只保护写方法，而 GET 能读走整本书：rebinding 页面里
        `fetch('http://evil.com:8765/api/project/info')` 解析到 127.0.0.1、
        浏览器认为同源（Host 与 Origin 都是 evil.com），响应可读。
        只放行本机 Host，攻击者的域名一律 400。
        """
        if not _host_is_local(request.headers.get("host", "")):
            return JSONResponse(
                {"detail": f"拒绝非本机 Host: {request.headers.get('host', '')}"},
                status_code=400,
            )
        return await call_next(request)

    @app.middleware("http")
    async def _csrf_guard(request, call_next):
        """写操作校验 Origin —— CORS 管不到 CSRF。

        CORS 只约束**读取**响应：跨站的 <form> POST、以及 content-type 为
        text/plain 的简单 fetch 不触发预检，服务端会照常执行副作用，只是把
        响应挡在浏览器外。任何网页都能因此对 127.0.0.1:8765 发起
        /api/actions/ssot-rebuild（重写 state.json）或
        /api/actions/batch（批量写章节）。

        浏览器对跨站写请求必定携带 Origin，因此「带了 Origin 就必须在自己的
        源里」即可挡住浏览器发起的 CSRF。缺少 Origin（curl / 脚本）时放行：
        能发起本地请求的进程本就有完整文件系统权限，此处防的不是它。
        """
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            if not _origin_allowed(origin, local_origins, allow_any_ip):
                return JSONResponse(
                    {"detail": f"拒绝跨站写请求: {origin}"}, status_code=403
                )
        return await call_next(request)

    # ===========================================================
    # API：项目元信息
    # ===========================================================

    @app.get("/api/project/info")
    def project_info():
        """返回 state.json 完整内容（只读）。"""
        return _load_state_payload(required=True)

    @app.get("/api/story-runtime/health")
    def story_runtime_health():
        return _build_story_runtime_health_report(_get_project_root())

    # ===========================================================
    # API：实体数据库（index.db 只读查询）
    # ===========================================================

    def _get_db() -> sqlite3.Connection:
        db_path = _webnovel_dir() / "index.db"
        if not db_path.is_file():
            raise HTTPException(404, "index.db 不存在")
        conn = sqlite3.connect(str(db_path), timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.row_factory = sqlite3.Row
        return conn

    def _fetchall_safe(conn: sqlite3.Connection, query: str, params: tuple = ()) -> list[dict]:
        """执行只读查询；若目标表不存在（旧库），返回空列表。"""
        try:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower() or "no such column" in str(exc).lower():
                return []
            raise HTTPException(status_code=500, detail=f"数据库查询失败: {exc}") from exc

    @app.get("/api/entities")
    def list_entities(
        entity_type: Optional[str] = Query(None, alias="type"),
        include_archived: bool = False,
    ):
        """列出所有实体（可按类型过滤）。"""
        with closing(_get_db()) as conn:
            q = "SELECT * FROM entities"
            params: list = []
            clauses: list[str] = []
            if entity_type:
                clauses.append("type = ?")
                params.append(entity_type)
            if not include_archived:
                clauses.append("is_archived = 0")
            if clauses:
                q += " WHERE " + " AND ".join(clauses)
            q += " ORDER BY last_appearance DESC"
            return _fetchall_safe(conn, q, tuple(params))

    @app.get("/api/entities/{entity_id}")
    def get_entity(entity_id: str):
        with closing(_get_db()) as conn:
            rows = _fetchall_safe(conn, "SELECT * FROM entities WHERE id = ?", (entity_id,))
            if not rows:
                raise HTTPException(404, "实体不存在")
            return rows[0]

    @app.get("/api/entities/{entity_id}/timeline")
    def entity_timeline(entity_id: str):
        """返回实体的完整状态变化时间线。"""
        with closing(_get_db()) as conn:
            changes = _fetchall_safe(conn,
                "SELECT * FROM state_changes WHERE entity_id = ? ORDER BY chapter ASC",
                (entity_id,))

            # 使用 SQLite json_each 在 SQL 层过滤
            appearances = _fetchall_safe(conn,
                """SELECT DISTINCT s.chapter, s.scene_index, s.location, s.summary
                   FROM scenes s, json_each(s.characters) je
                   WHERE je.value = ?
                   ORDER BY s.chapter ASC""",
                (entity_id,))

        return {"changes": changes, "appearances": appearances}

    @app.get("/api/consistency/anomalies")
    def consistency_anomalies(chapter: Optional[int] = None):
        """检测实体状态异常跳变。"""
        with closing(_get_db()) as conn:
            if chapter is not None:
                rows = _fetchall_safe(conn,
                    "SELECT * FROM state_changes WHERE chapter <= ? ORDER BY chapter ASC, id ASC",
                    (chapter,))
            else:
                rows = _fetchall_safe(conn,
                    "SELECT * FROM state_changes ORDER BY chapter ASC, id ASC", ())

        anomalies = []
        entity_states = {}  # entity_id → {field: last_value}

        for row in rows:
            eid = row.get("entity_id")
            field = row.get("field")
            old_val = row.get("old_value")
            new_val = row.get("new_value")
            row_chapter = row.get("chapter")

            if eid not in entity_states:
                entity_states[eid] = {}
            prev = entity_states[eid].get(field)

            # 检测异常：值未实际改变
            if prev is not None and new_val == prev:
                anomalies.append({
                    "type": "no_change",
                    "entity_id": eid,
                    "field": field,
                    "chapter": row_chapter,
                    "detail": f"{field} 从 {old_val} 变为 {new_val}，但值未实际改变",
                })
            # 检测异常：值回退到之前的状态
            elif prev is not None and old_val is not None and new_val == old_val and new_val != prev:
                anomalies.append({
                    "type": "value_reverted",
                    "entity_id": eid,
                    "field": field,
                    "chapter": row_chapter,
                    "detail": f"{field} 回退到 {new_val}（之前是 {prev}）",
                })

            entity_states[eid][field] = new_val

        return {"anomalies": anomalies, "total": len(anomalies)}

    @app.get("/api/relationships")
    def list_relationships(entity: Optional[str] = None, limit: int = 200):
        with closing(_get_db()) as conn:
            if entity:
                return _fetchall_safe(conn,
                    "SELECT * FROM relationships WHERE from_entity = ? OR to_entity = ? ORDER BY chapter DESC LIMIT ?",
                    (entity, entity, limit))
            return _fetchall_safe(conn,
                "SELECT * FROM relationships ORDER BY chapter DESC LIMIT ?", (limit,))

    @app.get("/api/relationship-events")
    def list_relationship_events(
        entity: Optional[str] = None,
        from_chapter: Optional[int] = None,
        to_chapter: Optional[int] = None,
        limit: int = 200,
    ):
        with closing(_get_db()) as conn:
            q = "SELECT * FROM relationship_events"
            params: list = []
            clauses: list[str] = []
            if entity:
                clauses.append("(from_entity = ? OR to_entity = ?)")
                params.extend([entity, entity])
            if from_chapter is not None:
                clauses.append("chapter >= ?")
                params.append(from_chapter)
            if to_chapter is not None:
                clauses.append("chapter <= ?")
                params.append(to_chapter)
            if clauses:
                q += " WHERE " + " AND ".join(clauses)
            q += " ORDER BY chapter DESC, id DESC LIMIT ?"
            params.append(limit)
            return _fetchall_safe(conn, q, tuple(params))

    @app.get("/api/chapters")
    def list_chapters():
        with closing(_get_db()) as conn:
            rows = _fetchall_safe(conn, "SELECT * FROM chapters ORDER BY chapter ASC")
            return [{**r, "characters": _parse_json_value(r.get("characters"), [])} for r in rows]

    @app.get("/api/scenes")
    def list_scenes(chapter: Optional[int] = None, limit: int = 500):
        with closing(_get_db()) as conn:
            if chapter is not None:
                return _fetchall_safe(conn,
                    "SELECT * FROM scenes WHERE chapter = ? ORDER BY scene_index ASC", (chapter,))
            return _fetchall_safe(conn,
                "SELECT * FROM scenes ORDER BY chapter ASC, scene_index ASC LIMIT ?", (limit,))

    @app.get("/api/reading-power")
    def list_reading_power(limit: int = 50):
        with closing(_get_db()) as conn:
            return _fetchall_safe(conn,
                "SELECT * FROM chapter_reading_power ORDER BY chapter DESC LIMIT ?", (limit,))

    @app.get("/api/forecast/summary")
    def forecast_summary(limit: int = Query(10, ge=1, le=50)):
        """叙事预报：最近 forecast 列表 + 本卷覆盖率。

        forecast 是纯增量可跳过的功能——目录不存在时返回空结构，不 404。
        """
        from data_modules.narrative_forecast import list_forecasts, forecast_coverage

        root = _get_project_root()
        rows = list_forecasts(root, limit=limit)

        # 本卷覆盖率：从 state.json 取当前章与卷章节范围
        state_file = _webnovel_dir() / "state.json"
        coverage = {"total_chapters": 0, "with_forecast": 0,
                    "with_selection": 0, "coverage": 0.0}
        if state_file.is_file():
            try:
                import json as _json
                state = _json.loads(state_file.read_text(encoding="utf-8"))
                current = int(state.get("progress", {}).get("current_chapter") or 0)
                vol = state.get("volume_progress", {})
                vol_chapters = vol.get("chapter_range") or []
                if isinstance(vol_chapters, (list, tuple)) and len(vol_chapters) >= 2:
                    start_ch, end_ch = int(vol_chapters[0]), int(vol_chapters[1])
                    chapter_list = list(range(start_ch, end_ch + 1))
                    coverage = forecast_coverage(root, chapter_list)
                elif current > 0:
                    # 无卷信息时按最近 10 章统计
                    lo = max(1, current - 9)
                    coverage = forecast_coverage(root, list(range(lo, current + 1)))
            except (ValueError, KeyError, TypeError, OSError):
                pass

        return {"forecasts": rows, "coverage": coverage}

    @app.get("/api/review/flags")
    def review_flags(limit: int = Query(10, ge=1, le=50)):
        """最近 N 章 commit 的 review_flags（门禁分层后的语义观察标记）。

        纯读：扫描 commit JSON 的 `review_flags` 字段，聚合每章的
        待仲裁/已仲裁 flag 数与 severity 分布。无新表、无迁移——
        flags 是 commit 的衍生数据，随 commit JSON 走。
        """
        from data_modules.story_contracts import StoryContractPaths

        root = _get_project_root()
        paths = StoryContractPaths.from_project_root(root)
        commits_dir = paths.commits_dir
        if not commits_dir.is_dir():
            return {"chapters": [], "total_pending": 0}

        import json as _json
        import re as _re
        rows = []
        for d in sorted(commits_dir.glob("chapter_*.commit.json"),
                       key=lambda p: int(_re.search(r"chapter_(\d+)", p.name).group(1)),
                       reverse=True)[:limit]:
            m = _re.search(r"chapter_(\d+)", d.name)
            chapter = int(m.group(1)) if m else 0
            try:
                payload = _json.loads(d.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            flags = payload.get("review_flags") or []
            pending = [f for f in flags if isinstance(f, dict) and f.get("triage") is None]
            triaged = [f for f in flags if isinstance(f, dict) and f.get("triage") is not None]
            sev_dist: Dict[str, int] = {}
            for f in pending:
                sev = str(f.get("severity") or "unknown")
                sev_dist[sev] = sev_dist.get(sev, 0) + 1
            rows.append({
                "chapter": chapter,
                "status": (payload.get("meta") or {}).get("status"),
                "total_flags": len(flags),
                "pending": len(pending),
                "triaged": len(triaged),
                "pending_severity": sev_dist,
                "flags": [
                    {"index": i, "severity": f.get("severity"),
                     "category": f.get("category"),
                     "description": f.get("description"),
                     "triage": f.get("triage")}
                    for i, f in enumerate(flags) if isinstance(f, dict)
                ],
            })
        total_pending = sum(r["pending"] for r in rows)
        return {"chapters": rows, "total_pending": total_pending}

    @app.put("/api/review/flags/triage")
    def review_flags_triage(payload: dict):
        """仲裁一条 flag：confirm / dismiss（写回 commit JSON 的 triage 字段）。

        与 CLI `flag-triage` 等价——dashboard 是给人工裁决用的 Web 入口。
        不改 commit status（门禁分层的底线：语义问题不拒章，仲裁只留痕）。
        """
        from data_modules.story_contracts import StoryContractPaths

        chapter = payload.get("chapter")
        index = payload.get("index")
        action = payload.get("action")
        if not isinstance(chapter, int) or not isinstance(index, int) or action not in ("confirm", "dismiss"):
            return JSONResponse({"ok": False, "error": "需 chapter(int)/index(int)/action(confirm|dismiss)"},
                                status_code=400)
        decision = "confirmed" if action == "confirm" else "dismissed"
        root = _get_project_root()
        paths = StoryContractPaths.from_project_root(root)
        commit_file = paths.commit_json(chapter)
        if not commit_file.is_file():
            return JSONResponse({"ok": False, "error": f"第 {chapter} 章 commit 不存在"},
                                status_code=404)
        import json as _json
        try:
            commit_payload = _json.loads(commit_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return JSONResponse({"ok": False, "error": f"commit 解析失败：{exc}"},
                                status_code=400)
        flags = commit_payload.get("review_flags") or []
        if not isinstance(flags, list) or index < 0 or index >= len(flags):
            return JSONResponse({"ok": False, "error": f"index {index} 越界（共 {len(flags)} 条）"},
                                status_code=400)
        flag = flags[index]
        if not isinstance(flag, dict):
            return JSONResponse({"ok": False, "error": "flag 条目形状异常"}, status_code=400)
        previous = flag.get("triage")
        flag["triage"] = decision
        commit_payload["review_flags"] = flags
        # 原子写（复用本 dashboard 内的 _atomic_write_json，与其它 PUT 端点一致）
        try:
            _atomic_write_json(commit_file, commit_payload)
        except OSError as exc:
            return JSONResponse({"ok": False, "error": f"写回失败：{exc}"}, status_code=500)
        return {"ok": True, "chapter": chapter, "index": index,
                "triage": decision, "previous_triage": previous}

    @app.get("/api/effectiveness/stats")
    def effectiveness_stats():
        """新功能的效果指标：审查标记误判率 + 叙事预报 vs CED。

        纯读（commit JSON / review_metrics / forecasts 目录），不写任何东西。
        """
        from data_modules.effectiveness_stats import (
            flag_triage_stats,
            forecast_effectiveness,
        )

        root = _get_project_root()
        return {
            "flag_triage": flag_triage_stats(root),
            "forecast_effectiveness": forecast_effectiveness(root),
        }

    @app.get("/api/review-metrics")
    def list_review_metrics(limit: int = 20):
        with closing(_get_db()) as conn:
            rows = _fetchall_safe(conn,
                "SELECT * FROM review_metrics ORDER BY end_chapter DESC LIMIT ?", (limit,))
            return [{**r,
                "dimension_scores": _parse_json_value(r.get("dimension_scores"), {}),
                "severity_counts": _parse_json_value(r.get("severity_counts"), {}),
                "critical_issues": _parse_json_value(r.get("critical_issues"), [])}
                for r in rows]

    @app.get("/api/review/analytics")
    def review_analytics(limit: int = Query(50, ge=1, le=200)):
        """返回审查结果的深度分析。"""
        with closing(_get_db()) as conn:
            rows = _fetchall_safe(conn,
                "SELECT * FROM review_metrics ORDER BY end_chapter DESC LIMIT ?", (limit,))

        if not rows:
            # 空库也要返回与有数据时一致的键集合——否则前端得判两处形状，
            # 而 CED 区块的 builder 已能处理全空 trends。
            return {
                "items": [],
                "summary": {},
                "ced_trends": {"ced_raw": [], "ced_weighted": [], "ced_blocking": []},
                "ced_summary": _build_ced_summary({}, 0),
                # 空库也要给这个键：前端 builder 靠 Object.entries 取数，
                # undefined 与 {} 对它等价，但「键缺失」会让契约测试无从断言。
                "error_category_totals": {},
            }

        dimension_trends = {}
        severity_totals = {}
        all_critical_issues = []
        # 5 大类一致性错误的累计计数。与 CED 无关：分类计数来自 issues，
        # 不依赖字数分母，所以不受下面 CED 的跳过逻辑影响。
        error_category_totals = {}
        # CED（一致性错误密度）趋势。三个口径各一条曲线。
        # 仅纳入 review_parseable=1 且分子/分母齐备的章节——见下。
        ced_trends = {"ced_raw": [], "ced_weighted": [], "ced_blocking": []}
        ced_chapters_skipped = 0

        for row in rows:
            chapter = row.get("end_chapter", 0)
            scores = _parse_json_value(row.get("dimension_scores"), {})
            for dim, score in scores.items():
                if dim not in dimension_trends:
                    dimension_trends[dim] = []
                dimension_trends[dim].append({"chapter": chapter, "score": score})

            sev = _parse_json_value(row.get("severity_counts"), {})
            for s, count in sev.items():
                severity_totals[s] = severity_totals.get(s, 0) + count

            issues = _parse_json_value(row.get("critical_issues"), [])
            all_critical_issues.extend(issues)

            # 分类计数与 CED 分开累计：即使该章 CED 算不出（分母为 0），
            # "错了哪一类"仍然是可信信息。
            category_counts = _parse_json_value(row.get("error_category_counts"), {})
            for category, count in (category_counts or {}).items():
                try:
                    error_category_totals[str(category)] = (
                        error_category_totals.get(str(category), 0) + int(count)
                    )
                except (TypeError, ValueError):
                    continue

            # CED 收集。跳过两类章：
            #   1) review_parseable=0 —— 审查输出不可解析，
            #      那一章没有可信的 issue 数据，画上去就是虚假尖峰
            #   2) CED 为 NULL —— 分母为 0（章节文件缺失/空文件），算不出来。
            #      NULL 与 0 是两件事：后者意味着"真的没发现问题"。
            if not row.get("review_parseable"):
                ced_chapters_skipped += 1
                continue
            for key in ced_trends:
                value = row.get(key)
                if value is None:
                    ced_chapters_skipped += 1
                    break
                ced_trends[key].append({"chapter": chapter, "ced": value})

        dimension_averages = {}
        for dim, points in dimension_trends.items():
            valid_scores = [p["score"] for p in points if p["score"] is not None]
            dimension_averages[dim] = sum(valid_scores) / len(valid_scores) if valid_scores else 0

        weakest = sorted(dimension_averages.items(), key=lambda x: x[1])[:3]

        return {
            "dimension_trends": dimension_trends,
            "dimension_averages": dimension_averages,
            "weakest_dimensions": [{"dimension": d, "avg_score": s} for d, s in weakest],
            "severity_totals": severity_totals,
            "critical_issues": all_critical_issues[:20],
            "total_reviews": len(rows),
            "ced_trends": ced_trends,
            "ced_summary": _build_ced_summary(ced_trends, ced_chapters_skipped),
            # 5 大类一致性错误分布。总量会被"轻微文风问题多"稀释，
            # 大类分布才能指出流程该往哪修（世界规则类高 → 补合同；
            # 时间线类高 → 补时间线提取）。外部依据：ConStory-Bench。
            "error_category_totals": dict(sorted(error_category_totals.items())),
        }

    @app.get("/api/changes/list")
    def changes_list(chapter: int = Query(..., ge=1)):
        """某一章的全部状态变更（含风险等级与 lock 比对）。

        与 `/api/changes/audit` 的分工：audit 回溯最近 N 章、只留关键项；
        list 看单章的完整清单——「这章到底改了什么」要的是全量，不是摘要。
        """
        from data_modules.canon_locks import load_locks
        from data_modules.state_change_log import annotate_changes, collect_changes, load_commit

        root = Path(_project_root)
        payload = load_commit(root, chapter)
        if payload is None:
            raise HTTPException(404, f"第 {chapter} 章没有 commit 记录（未提交？）")
        locks = []
        try:
            locks = load_locks(root)
        except Exception as exc:
            print(f"[dashboard] canon_locks unreadable: {exc}", file=sys.stderr)
        rows = annotate_changes(collect_changes(payload), locks)
        return {"chapter": chapter, "changes": rows, "count": len(rows)}

    @app.get("/api/changes/diff")
    def changes_diff(
        from_chapter: int = Query(..., ge=1, alias="from"),
        to_chapter: int = Query(..., ge=1, alias="to"),
    ):
        """两章之间的状态差异（changed / added / removed）。

        `removed` 尤其有用：某字段在前一章存在、后一章消失，通常意味着投影漏了
        一条而不是作者真的删了它——这类"静默丢失"在纯表格视图里看不出来。
        """
        from data_modules.state_change_log import collect_changes, diff_changes, load_commit

        root = Path(_project_root)
        missing = [ch for ch in (from_chapter, to_chapter) if load_commit(root, ch) is None]
        if missing:
            raise HTTPException(404, f"第 {missing[0]} 章没有 commit 记录（未提交？）")
        diff = diff_changes(
            collect_changes(load_commit(root, from_chapter)),
            collect_changes(load_commit(root, to_chapter)),
        )
        return {
            "from": from_chapter,
            "to": to_chapter,
            **diff,
            "counts": {key: len(value) for key, value in diff.items()},
        }

    @app.get("/api/changes/audit")
    def changes_audit(limit: int = Query(20, ge=1, le=200)):
        """最近 N 章里需要人看一眼的状态变更：高危字段 + 违背 canon lock。

        与 `/api/review/analytics` 的分工：那边看「审查说了什么」，这边看
        「提交到底改了什么」。审查会漏报，提交记录不会——同一份数据下，
        后者能抓到审查没提但确实发生了的境界跳变。
        """
        from data_modules.canon_locks import load_locks
        from data_modules.state_change_log import audit_changes

        root = Path(_project_root)
        locks = []
        try:
            locks = load_locks(root)
        except Exception as exc:  # 锁文件损坏不该让整页 500
            print(f"[dashboard] canon_locks unreadable: {exc}", file=sys.stderr)
        try:
            findings = audit_changes(root, limit=limit, locks=locks)
        except Exception as exc:
            print(f"[dashboard] changes audit failed: {exc}", file=sys.stderr)
            findings = []
        return {
            "findings": findings,
            "count": len(findings),
            "locks_loaded": len(locks),
        }

    @app.get("/api/stats/chapter-trend")
    def chapter_trend(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
        state = _load_state_payload()
        strand_map = _build_strand_map(state)

        with closing(_get_db()) as conn:
            total_rows = _fetchall_safe(conn, "SELECT COUNT(*) AS count FROM chapters")
            latest_rows = _fetchall_safe(conn, "SELECT MAX(chapter) AS chapter FROM chapters")
            rows = _fetchall_safe(
                conn,
                """
                WITH selected_chapters AS (
                    SELECT chapter, title, location, word_count, characters, summary
                    FROM chapters
                    ORDER BY chapter DESC
                    LIMIT ? OFFSET ?
                )
                SELECT
                    c.chapter,
                    c.title,
                    c.location,
                    c.word_count,
                    c.characters,
                    c.summary,
                    rp.hook_type,
                    rp.hook_strength,
                    rp.is_transition,
                    rp.override_count,
                    rp.debt_balance,
                    rm.overall_score AS review_score,
                    rm.severity_counts
                FROM selected_chapters c
                LEFT JOIN chapter_reading_power rp ON rp.chapter = c.chapter
                LEFT JOIN review_metrics rm ON rm.end_chapter = c.chapter
                ORDER BY c.chapter ASC
                """,
                (limit, offset),
            )

        hook_strength_value = {"weak": 1, "medium": 3, "strong": 5}
        items = []
        for row in rows:
            chapter = int(row.get("chapter") or 0)
            hook_strength = str(row.get("hook_strength") or "").strip().lower()
            items.append(
                {
                    "chapter": chapter,
                    "title": row.get("title") or "",
                    "location": row.get("location") or "",
                    "word_count": int(row.get("word_count") or 0),
                    "characters": _parse_json_value(row.get("characters"), []),
                    "summary": row.get("summary") or "",
                    "review_score": row.get("review_score"),
                    "review_severity_counts": _parse_json_value(row.get("severity_counts"), {}),
                    "hook_type": row.get("hook_type") or "",
                    "hook_strength": hook_strength,
                    "hook_strength_value": hook_strength_value.get(hook_strength, 0),
                    "is_transition": bool(row.get("is_transition")),
                    "override_count": int(row.get("override_count") or 0),
                    "debt_balance": float(row.get("debt_balance") or 0.0),
                    "strand": strand_map.get(chapter, ""),
                    "volume": _resolve_volume_for_chapter(state, chapter),
                }
            )

        return {
            "items": items,
            "total": int(total_rows[0]["count"] or 0) if total_rows else 0,
            "latest_chapter": int(latest_rows[0]["chapter"] or 0) if latest_rows else 0,
            "limit": limit,
            "offset": offset,
        }

    @app.get("/api/commits")
    def list_commits(limit: int = Query(20, ge=1, le=200)):
        commits_dir = _story_system_dir() / "commits"
        if not commits_dir.is_dir():
            return {"items": [], "total": 0, "limit": limit}

        items = []
        for path in commits_dir.glob("chapter_*.commit.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue

            meta = payload.get("meta") if isinstance(payload, dict) else {}
            provenance = payload.get("provenance") if isinstance(payload, dict) else {}
            chapter = int((meta or {}).get("chapter") or _extract_story_chapter(path))
            items.append(
                {
                    "chapter": chapter,
                    "status": str((meta or {}).get("status") or "missing"),
                    "projection_status": payload.get("projection_status") or {},
                    "write_fact_role": str((provenance or {}).get("write_fact_role") or ""),
                    "contract_refs": payload.get("contract_refs") or {},
                    "path": path.name,
                    "updated_at": datetime.fromtimestamp(
                        path.stat().st_mtime, tz=timezone.utc
                    ).isoformat(),
                }
            )

        items.sort(key=lambda item: item["chapter"], reverse=True)
        return {"items": items[:limit], "total": len(items), "limit": limit}

    @app.get("/api/contracts/summary")
    def contracts_summary():
        from data_modules.story_contracts import StoryContractPaths, read_json_if_exists

        project_root = _get_project_root()
        state = _load_state_payload()
        runtime = _build_story_runtime_health_report(project_root)
        chapter = int(runtime.get("chapter") or ((state.get("progress") or {}).get("current_chapter") or 0))
        current_volume = _resolve_volume_for_chapter(state, chapter) or int(
            ((state.get("progress") or {}).get("current_volume") or 1)
        )

        paths = StoryContractPaths.from_project_root(project_root)
        master_payload = read_json_if_exists(paths.master_json) or {}

        return {
            "chapter": chapter,
            "current_volume": current_volume,
            "master": {
                "exists": bool(master_payload),
                "primary_genre": str(((master_payload.get("route") or {}).get("primary_genre") or "")),
                "core_tone": str(
                    ((master_payload.get("master_constraints") or {}).get("core_tone") or "")
                ),
            },
            "counts": {
                "volumes": len(list(paths.volumes_dir.glob("volume_*.json"))) if paths.volumes_dir.is_dir() else 0,
                "chapters": len(list(paths.chapters_dir.glob("chapter_*.json"))) if paths.chapters_dir.is_dir() else 0,
                "reviews": len(list(paths.reviews_dir.glob("chapter_*.review.json"))) if paths.reviews_dir.is_dir() else 0,
                "commits": len(list(paths.commits_dir.glob("chapter_*.commit.json"))) if paths.commits_dir.is_dir() else 0,
            },
            "current_contracts": {
                "volume": paths.volume_json(current_volume).is_file(),
                "chapter": paths.chapter_json(chapter).is_file() if chapter > 0 else False,
                "review": paths.review_json(chapter).is_file() if chapter > 0 else False,
                "commit": paths.commit_json(chapter).is_file() if chapter > 0 else False,
            },
        }

    @app.get("/api/env-status")
    def env_status():
        return _build_env_status(_get_project_root())

    @app.get("/api/env-status/probe")
    def env_status_probe():
        status = _build_env_status(_get_project_root())
        runtime = _build_story_runtime_health_report(_get_project_root())
        vector_db = status["vector_db"]
        checks = [
            {
                "name": "embed_api_key",
                "ok": bool(status["embed"]["api_key_present"]),
                "detail": "已配置" if status["embed"]["api_key_present"] else "未配置",
            },
            {
                "name": "rerank_api_key",
                "ok": bool(status["rerank"]["api_key_present"]),
                "detail": "已配置" if status["rerank"]["api_key_present"] else "未配置",
            },
            {
                "name": "vector_db",
                "ok": bool(vector_db["exists"] and not vector_db["error"]),
                "detail": vector_db["error"]
                or f"{vector_db['record_count']} records · {vector_db['size_bytes']} bytes",
            },
            {
                "name": "story_runtime",
                "ok": bool(runtime.get("mainline_ready")),
                "detail": (
                    f"chapter={runtime.get('chapter')} "
                    f"status={runtime.get('latest_commit_status')} "
                    f"fallback={','.join(runtime.get('fallback_sources') or []) or 'none'}"
                ),
            },
        ]
        return {
            "ok": all(bool(item["ok"]) for item in checks),
            "rag_mode": status["rag_mode"],
            "checks": checks,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    @app.get("/api/state-changes")
    def list_state_changes(entity: Optional[str] = None, limit: int = 100):
        with closing(_get_db()) as conn:
            if entity:
                return _fetchall_safe(conn,
                    "SELECT * FROM state_changes WHERE entity_id = ? ORDER BY chapter DESC LIMIT ?",
                    (entity, limit))
            return _fetchall_safe(conn,
                "SELECT * FROM state_changes ORDER BY chapter DESC LIMIT ?", (limit,))

    @app.get("/api/aliases")
    def list_aliases(entity: Optional[str] = None):
        with closing(_get_db()) as conn:
            if entity:
                return _fetchall_safe(conn,
                    "SELECT * FROM aliases WHERE entity_id = ?", (entity,))
            return _fetchall_safe(conn, "SELECT * FROM aliases")

    # ===========================================================
    # API：扩展表（v5.3+ / v5.4+）
    # ===========================================================

    @app.get("/api/overrides")
    def list_overrides(status: Optional[str] = None, limit: int = 100):
        with closing(_get_db()) as conn:
            if status:
                return _fetchall_safe(
                    conn,
                    "SELECT * FROM override_contracts WHERE status = ? ORDER BY chapter DESC LIMIT ?",
                    (status, limit),
                )
            return _fetchall_safe(
                conn,
                "SELECT * FROM override_contracts ORDER BY chapter DESC LIMIT ?",
                (limit,),
            )

    def _to_int(value) -> int:
        """把可能为 None / 字符串 / 浮点的 DB 值安全转成 int。

        定义必须在使用它的端点之前：这些端点是**闭包**，虽然 Python 在调用时
        才解析名字，能容忍后置定义，但后置会让"这个函数哪来的"变成每次读代码
        都要往回翻的问题。
        """
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    @app.get("/api/debts")
    def list_debts(status: Optional[str] = None, limit: int = 100):
        with closing(_get_db()) as conn:
            if status:
                return _fetchall_safe(
                    conn,
                    "SELECT * FROM chase_debt WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                    (status, limit),
                )
            return _fetchall_safe(
                conn,
                "SELECT * FROM chase_debt ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            )

    @app.get("/api/debts/summary")
    def debts_summary(limit: int = Query(50, ge=1, le=500)):
        """追读债总览：统计 + 明细，供 /debts 页面一次拿全。

        追读债子系统（`chase_debt` / `debt_events` / 章节复利计息）在此前
        完全没有 UI 入口——表建了、事件写了、`chapter-commit` 也接了，
        但作者在面板上看不到任何一笔债。本端点补齐这块。

        `overdue` 由**当前章**推算而非读 status 字段：`status` 依赖
        `accrue_interest` 被调用过，若作者很久没跑章节提交，库里的
        status 会停留在 'active' 而实际早已过期。两者都返回，让前端可以
        在「库里的状态」与「真实到期情况」不一致时给出提示。
        """
        state = _load_state_payload()
        current_chapter = int((state.get("progress") or {}).get("current_chapter") or 0)

        with closing(_get_db()) as conn:
            # ⚠️ 统计与明细必须分开查。
            # 早先版本对同一批行既算 totals 又 LIMIT，于是 totals 只覆盖前 N 条：
            # 传入 limit=10 时「总余额」会从 60 变成 10，作者看到的是**随分页
            # 参数变化的总额**。统计走聚合 SQL（全表），明细才 LIMIT。
            all_rows = _fetchall_safe(
                conn,
                """
                SELECT id, debt_type, original_amount, current_amount, interest_rate,
                       source_chapter, due_chapter, status
                FROM chase_debt
                """,
            )
            rows = _fetchall_safe(
                conn,
                """
                SELECT id, debt_type, original_amount, current_amount, interest_rate,
                       source_chapter, due_chapter, status, created_at, updated_at
                FROM chase_debt
                ORDER BY
                    CASE status WHEN 'overdue' THEN 0 WHEN 'active' THEN 1 ELSE 2 END,
                    due_chapter ASC,
                    id DESC
                LIMIT ?
                """,
                (limit,),
            )

        def _is_overdue_row(status: str, due: int) -> bool:
            # 真实到期判定：当前章已越过 due_chapter 且债仍未结。
            # 不用库里的 status —— 它只在 accrue_interest 被调用时才推进。
            return status in ("active", "overdue") and due > 0 and current_chapter > due

        # ---- 统计：覆盖**全表**，不受 limit 影响 ----
        by_type: dict[str, dict] = {}
        by_status: dict[str, int] = {}
        total_balance = 0.0
        overdue_count = 0
        for row in all_rows:
            status = str(row.get("status") or "active")
            due = _to_int(row.get("due_chapter"))
            balance = float(row.get("current_amount") or 0.0)

            if _is_overdue_row(status, due):
                overdue_count += 1
            by_status[status] = by_status.get(status, 0) + 1

            dtype = str(row.get("debt_type") or "unknown")
            bucket = by_type.setdefault(dtype, {"count": 0, "total": 0.0})
            bucket["count"] += 1
            bucket["total"] = round(bucket["total"] + balance, 4)

            if status in ("active", "overdue"):
                total_balance += balance

        # ---- 明细：受 limit 限制 ----
        items = []
        for row in rows:
            status = str(row.get("status") or "active")
            due = _to_int(row.get("due_chapter"))
            balance = float(row.get("current_amount") or 0.0)
            original = float(row.get("original_amount") or 0.0)
            is_overdue = _is_overdue_row(status, due)
            dtype = str(row.get("debt_type") or "unknown")

            items.append({
                "id": row.get("id"),
                "debt_type": dtype,
                "original_amount": round(original, 4),
                "current_amount": round(balance, 4),
                # 复利累积倍数：让作者一眼看出"这笔债滚了多少"
                "growth": round(balance / original, 3) if original > 0 else None,
                "interest_rate": float(row.get("interest_rate") or 0.0),
                "source_chapter": _to_int(row.get("source_chapter")),
                "due_chapter": due,
                "chapters_left": (due - current_chapter) if due > 0 else None,
                "status": status,
                "is_overdue": is_overdue,
                "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at"),
            })

        return {
            "items": items,
            "current_chapter": current_chapter,
            "totals": {
                # 全表口径，与 limit 无关；items 只有当前页
                "count": len(all_rows),
                "balance": round(total_balance, 4),
                "overdue": overdue_count,
            },
            # 让调用方知道"明细被截断了吗"
            "truncated": len(all_rows) > len(items),
            "by_status": by_status,
            "by_type": by_type,
            "limit": limit,
        }

    @app.get("/api/debts/{debt_id}")
    def debt_detail(debt_id: int):
        """单笔债务 + 其事件时间线（建债/计息/偿还的全部记录）。"""
        with closing(_get_db()) as conn:
            rows = _fetchall_safe(
                conn, "SELECT * FROM chase_debt WHERE id = ?", (debt_id,)
            )
            if not rows:
                raise HTTPException(404, f"债务不存在: {debt_id}")
            debt = rows[0]
            events = _fetchall_safe(
                conn,
                "SELECT * FROM debt_events WHERE debt_id = ? ORDER BY chapter ASC, id ASC",
                (debt_id,),
            )

        state = _load_state_payload()
        current_chapter = int((state.get("progress") or {}).get("current_chapter") or 0)
        due = _to_int(debt.get("due_chapter"))

        return {
            "debt": debt,
            "events": events,
            "current_chapter": current_chapter,
            "chapters_left": (due - current_chapter) if due > 0 else None,
            "is_overdue": due > 0 and current_chapter > due,
        }


    @app.get("/api/debt-events")
    def list_debt_events(debt_id: Optional[int] = None, limit: int = 200):
        with closing(_get_db()) as conn:
            if debt_id is not None:
                return _fetchall_safe(
                    conn,
                    "SELECT * FROM debt_events WHERE debt_id = ? ORDER BY chapter DESC, id DESC LIMIT ?",
                    (debt_id, limit),
                )
            return _fetchall_safe(
                conn,
                "SELECT * FROM debt_events ORDER BY chapter DESC, id DESC LIMIT ?",
                (limit,),
            )

    @app.get("/api/foreshadowing/reminders")
    def foreshadowing_reminders(threshold: int = Query(5, ge=1, le=20)):
        """返回活跃伏笔提醒（从 state.json plot_threads.foreshadowing 读取）。

        优先显示即将到期的（有 target_chapter/due_chapter 且在当前章节 + threshold 范围内），
        其次显示未回收但无目标章的活跃伏笔。
        """
        state = _load_state_payload()
        current_chapter = int((state.get("progress") or {}).get("current_chapter") or 0)
        items = (state.get("plot_threads") or {}).get("foreshadowing") or []
        if not isinstance(items, list):
            items = []
        due_soon = []
        active_no_deadline = []
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "").strip()
            if status in ("已回收", "已完成", "已解决", "resolved", "done", "closed"):
                continue
            content = str(item.get("content") or item.get("description") or "未命名伏笔")
            due = _to_int(item.get("due_chapter") or item.get("target_chapter") or 0)
            planted = _to_int(item.get("planted_chapter") or item.get("source_chapter") or 0)
            entry = {
                "id": f"fs-{i}",
                "content": content,
                "target_chapter": due if due > 0 else None,
                "planted_chapter": planted,
                "status": status or "active",
                "tier": str(item.get("tier") or ""),
            }
            if due > 0 and current_chapter <= due <= current_chapter + threshold:
                due_soon.append(entry)
            elif due <= 0:
                active_no_deadline.append(entry)
        # 即将到期的排前面，无目标章的排后面
        due_soon.sort(key=lambda r: r["target_chapter"] or 9999)
        active_no_deadline.sort(key=lambda r: r.get("planted_chapter", 0))
        reminders = due_soon + active_no_deadline
        return {"reminders": reminders, "current_chapter": current_chapter, "total": len(items)}


    @app.get("/api/invalid-facts")
    def list_invalid_facts(status: Optional[str] = None, limit: int = 100):
        with closing(_get_db()) as conn:
            if status:
                return _fetchall_safe(
                    conn,
                    "SELECT * FROM invalid_facts WHERE status = ? ORDER BY marked_at DESC LIMIT ?",
                    (status, limit),
                )
            return _fetchall_safe(
                conn,
                "SELECT * FROM invalid_facts ORDER BY marked_at DESC LIMIT ?",
                (limit,),
            )

    @app.get("/api/rag-queries")
    def list_rag_queries(query_type: Optional[str] = None, limit: int = 100):
        with closing(_get_db()) as conn:
            if query_type:
                return _fetchall_safe(
                    conn,
                    "SELECT * FROM rag_query_log WHERE query_type = ? ORDER BY created_at DESC LIMIT ?",
                    (query_type, limit),
                )
            return _fetchall_safe(
                conn,
                "SELECT * FROM rag_query_log ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )

    @app.get("/api/tool-stats")
    def list_tool_stats(tool_name: Optional[str] = None, limit: int = 200):
        with closing(_get_db()) as conn:
            if tool_name:
                return _fetchall_safe(
                    conn,
                    "SELECT * FROM tool_call_stats WHERE tool_name = ? ORDER BY created_at DESC LIMIT ?",
                    (tool_name, limit),
                )
            return _fetchall_safe(
                conn,
                "SELECT * FROM tool_call_stats ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )

    @app.get("/api/checklist-scores")
    def list_checklist_scores(limit: int = 100):
        with closing(_get_db()) as conn:
            return _fetchall_safe(
                conn,
                "SELECT * FROM writing_checklist_scores ORDER BY chapter DESC LIMIT ?",
                (limit,),
            )

    @app.get("/api/diagnostics/summary")
    def diagnostics_summary(limit: int = Query(50, ge=1, le=500)):
        """运维诊断总览：RAG 查询质量 + 工具调用健康度。

        数据来源是 `rag_query_log` 与 `tool_call_stats` 两张表——它们**一直在
        被写入**（`rag_adapter` 每次检索、`context_manager.build` 每次组装都会
        落一行），但面板此前没有任何入口，作者看不到"RAG 到底检索得准不准"、
        "上下文组装失败了几次"。

        这些端点早先只是原始日志转储（`/api/rag-queries`、`/api/tool-stats`），
        直接渲染成表格信息密度太低。这里做聚合：计数、均值、失败率、最慢查询。
        """
        with closing(_get_db()) as conn:
            rag_rows = _fetchall_safe(
                conn,
                """
                SELECT id, query, query_type, results_count, latency_ms, chapter, created_at
                FROM rag_query_log
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            )
            rag_totals = _fetchall_safe(
                conn,
                """
                SELECT COUNT(*) AS total,
                       AVG(latency_ms) AS avg_latency,
                       SUM(CASE WHEN results_count = 0 THEN 1 ELSE 0 END) AS empty_hits
                FROM rag_query_log
                """,
            )
            tool_rows = _fetchall_safe(
                conn,
                """
                SELECT id, tool_name, success, retry_count, error_code, error_message,
                       chapter, created_at
                FROM tool_call_stats
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            )
            tool_totals = _fetchall_safe(
                conn,
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) AS failures
                FROM tool_call_stats
                """,
            )

        def _num(value, default=0.0):
            try:
                return float(value)
            except (TypeError, ValueError):
                return default

        rag_total = int(_num(rag_totals[0].get("total")) if rag_totals else 0)
        tool_total = int(_num(tool_totals[0].get("total")) if tool_totals else 0)
        tool_failures = int(_num(tool_totals[0].get("failures")) if tool_totals else 0)

        # 按 query_type 分桶（rag_query_log 的分类维度）
        by_query_type: dict[str, int] = {}
        # 按工具名分桶，并单独统计失败次数
        by_tool: dict[str, dict] = {}
        latencies = []
        empty_hits = 0

        for row in rag_rows:
            qtype = str(row.get("query_type") or "unknown")
            by_query_type[qtype] = by_query_type.get(qtype, 0) + 1
            latency = _num(row.get("latency_ms"))
            if latency > 0:
                latencies.append(latency)
            if int(_num(row.get("results_count"))) == 0:
                empty_hits += 1

        for row in tool_rows:
            name = str(row.get("tool_name") or "unknown")
            bucket = by_tool.setdefault(name, {"count": 0, "failures": 0})
            bucket["count"] += 1
            if not row.get("success"):
                bucket["failures"] += 1

        latencies.sort()

        def _percentile(values, ratio):
            if not values:
                return None
            index = (len(values) - 1) * ratio
            lower, upper = int(index), min(int(index) + 1, len(values) - 1)
            return round(values[lower] + (values[upper] - values[lower]) * (index - lower), 1)

        slowest = sorted(
            (
                {
                    "query": str(row.get("query") or "")[:120],
                    "query_type": str(row.get("query_type") or ""),
                    "latency_ms": _num(row.get("latency_ms")),
                    "results_count": int(_num(row.get("results_count"))),
                    "chapter": _to_int(row.get("chapter")),
                }
                for row in rag_rows
            ),
            key=lambda item: item["latency_ms"],
            reverse=True,
        )[:5]

        return {
            "rag": {
                "total": rag_total,
                "avg_latency_ms": round(_num(rag_totals[0].get("avg_latency")) if rag_totals else 0, 1),
                "p50_latency_ms": _percentile(latencies, 0.5),
                "p95_latency_ms": _percentile(latencies, 0.95),
                # 窗口内的空命中数（全表口径见 empty_hits_total）
                "empty_hits_in_window": empty_hits,
                "empty_hits_total": int(_num(rag_totals[0].get("empty_hits")) if rag_totals else 0),
                "by_query_type": by_query_type,
                "slowest": slowest,
            },
            "tools": {
                "total": tool_total,
                "failures": tool_failures,
                "failure_rate": round(tool_failures / tool_total, 4) if tool_total else 0.0,
                "by_tool": by_tool,
                "recent_failures": [
                    {
                        "tool_name": str(row.get("tool_name") or ""),
                        "error_code": str(row.get("error_code") or ""),
                        "error_message": str(row.get("error_message") or "")[:200],
                        "chapter": _to_int(row.get("chapter")),
                        "created_at": row.get("created_at"),
                    }
                    for row in tool_rows
                    if not row.get("success")
                ][:10],
            },
            "limit": limit,
        }

    @app.get("/api/story-events")
    def list_story_events(chapter: Optional[int] = None, limit: int = 200):
        with closing(_get_db()) as conn:
            if chapter is not None:
                rows = _fetchall_safe(
                    conn,
                    """
                    SELECT event_id, chapter, event_type, subject, payload_json, created_at
                    FROM story_events
                    WHERE chapter = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (chapter, limit),
                )
            else:
                rows = _fetchall_safe(
                    conn,
                    """
                    SELECT event_id, chapter, event_type, subject, payload_json, created_at
                    FROM story_events
                    ORDER BY chapter DESC, id DESC
                    LIMIT ?
                    """,
                    (limit,),
                )

        normalized = []
        for row in rows:
            payload = {}
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except json.JSONDecodeError:
                payload = {}
            normalized.append({**row, "payload": payload})
        return normalized

    @app.get("/api/story-events/health")
    def story_event_health():
        with closing(_get_db()) as conn:
            event_rows = _fetchall_safe(conn, "SELECT COUNT(*) AS count FROM story_events")
            proposal_rows = _fetchall_safe(
                conn,
                """
                SELECT COUNT(*) AS count
                FROM override_contracts
                WHERE record_type = 'amend_proposal' AND status = 'pending'
                """,
            )

        events_dir = _story_system_dir() / "events"
        file_count = len(list(events_dir.glob("chapter_*.events.json"))) if events_dir.is_dir() else 0
        return {
            "story_events": event_rows[0]["count"] if event_rows else 0,
            "pending_amend_proposals": proposal_rows[0]["count"] if proposal_rows else 0,
            "event_files": file_count,
        }

    # ===========================================================
    # API：文档浏览（正文/大纲/设定集 —— 只读）
    # ===========================================================

    @app.get("/api/files/tree")
    def file_tree():
        """列出 正文/、大纲/、设定集/ 三个目录的树结构。"""
        root = _get_project_root()
        result = {}
        for folder_name in ("正文", "大纲", "设定集"):
            folder = root / folder_name
            if not folder.is_dir():
                result[folder_name] = []
                continue
            result[folder_name] = _walk_tree(folder, root)
        return result

    @app.get("/api/files/read")
    def file_read(path: str):
        """只读读取一个文件内容（限 正文/大纲/设定集 目录）。"""
        root = _get_project_root()
        resolved = safe_resolve(root, path)

        # 二次限制：只允许三大目录
        allowed_parents = [root / n for n in ("正文", "大纲", "设定集")]
        if not any(_is_child(resolved, p) for p in allowed_parents):
            raise HTTPException(403, "仅允许读取 正文/大纲/设定集 目录下的文件")

        if not resolved.is_file():
            raise HTTPException(404, "文件不存在")

        # 文本文件直接读；其他情况返回占位信息
        try:
            content = resolved.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            content = "[二进制文件，无法预览]"

        return {"path": path, "content": content}

    @app.put("/api/files/write")
    def file_write(request: dict):
        """写入文件内容（限 正文/大纲/设定集 目录）。"""
        path = request.get("path")
        content = request.get("content")
        if not path or content is None:
            raise HTTPException(400, "path 和 content 不能为空")

        root = _get_project_root()
        resolved = safe_resolve(root, path)

        # 二次限制：只允许三大目录
        allowed_parents = [root / n for n in ("正文", "大纲", "设定集")]
        if not any(_is_child(resolved, p) for p in allowed_parents):
            raise HTTPException(403, "仅允许写入 正文/大纲/设定集 目录下的文件")

        if not resolved.is_file():
            raise HTTPException(404, "文件不存在")

        # 备份原文件
        backup_ok = True
        try:
            backup = resolved.with_suffix(resolved.suffix + ".bak")
            backup.write_text(resolved.read_text(encoding="utf-8"), encoding="utf-8")
        except Exception:
            # 备份失败不阻断写入，但必须让调用方看见：没有 .bak 就没有回滚点。
            backup_ok = False

        # 写入新内容（原子写：tmp → os.replace，崩溃中写不会留下半截文件）
        tmp = resolved.with_suffix(resolved.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(resolved)

        # 触发 SSE 通知
        try:
            _watcher.publish(json.dumps({
                "type": "file-saved", "path": path, "ts": time.time(),
            }))
        except Exception:
            pass

        payload = {"ok": True, "path": path, "size": len(content), "backup": backup_ok}
        if not backup_ok:
            payload["warning"] = "原文件备份失败，本次写入无法回滚"
        return payload

    # ===========================================================
    # SSE：实时变更推送
    # ===========================================================

    @app.get("/api/events")
    async def sse():
        """Server-Sent Events 端点，推送 .webnovel/.story-system 的文件变更。"""
        q = _watcher.subscribe()

        async def _gen():
            try:
                while True:
                    msg = await q.get()
                    yield f"data: {msg}\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                _watcher.unsubscribe(q)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    # ===========================================================
    # API：写作进度与监控
    # ===========================================================

    @app.get("/api/workflow/status")
    def workflow_status():
        from data_modules.workflow_checkpoint import all_chapters_progress

        return all_chapters_progress(_get_project_root())

    @app.get("/api/context/budget/{chapter}")
    def context_budget(chapter: int):
        trace_file = _webnovel_dir() / "runtime" / f"chapter-{chapter:03d}.trace.json"
        if not trace_file.is_file():
            raise HTTPException(404, "trace 文件不存在")
        return json.loads(trace_file.read_text(encoding="utf-8"))

    # 关键 section 列表（被排除时应告警，可通过 dashboard_config.json 覆盖）
    _DEFAULT_CRITICAL_SECTIONS = {"core", "scene", "story_contract", "user_prompts"}

    def _get_critical_sections() -> set:
        """每次调用重新读取配置，支持运行时修改。"""
        config_path = _get_project_root() / ".webnovel" / "dashboard_config.json"
        if config_path.is_file():
            try:
                cfg = json.loads(config_path.read_text(encoding="utf-8"))
                if isinstance(cfg.get("critical_sections"), list):
                    return set(cfg["critical_sections"])
            except (OSError, json.JSONDecodeError):
                pass
        return _DEFAULT_CRITICAL_SECTIONS

    @app.get("/api/context/health/{chapter}")
    def context_health(chapter: int):
        """返回指定章的上下文健康度报告。"""
        runtime_dir = _webnovel_dir() / "runtime"
        trace_file = runtime_dir / f"chapter-{chapter:03d}.trace.json"
        context_file = runtime_dir / f"chapter-{chapter:03d}.context.json"

        if not trace_file.is_file():
            raise HTTPException(404, "trace 文件不存在")

        trace = json.loads(trace_file.read_text(encoding="utf-8"))
        sections = trace.get("sections", {})
        included = sections.get("included", [])
        excluded = sections.get("excluded", [])

        # 从 context.json 估算 token 数（粗略：len/2，中文偏低约 30%）
        total_tokens = 0
        section_tokens = {}
        memory_stats = {}
        if context_file.is_file():
            try:
                ctx = json.loads(context_file.read_text(encoding="utf-8"))
                # meta 里带分层记忆的结构化统计（见 context_manager._build_pack）：
                # 三层各注入几条、过滤掉多少、冲突几处——判断记忆预算配比的唯一依据。
                memory_stats = dict((ctx.get("meta") or {}).get("memory_stats") or {})
                for name, content in ctx.items():
                    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                    tokens = len(text) // 2
                    section_tokens[name] = tokens
                    total_tokens += tokens
            except (OSError, json.JSONDecodeError):
                pass

        critical_excluded = [s for s in excluded if s in _get_critical_sections()]
        health_score = 100 - len(critical_excluded) * 20

        return {
            "chapter": chapter,
            "stage": trace.get("stage", "unknown"),
            "template": trace.get("template", "default"),
            "included": included,
            "excluded": excluded,
            "critical_excluded": critical_excluded,
            "section_tokens": section_tokens,
            "total_tokens": total_tokens,
            "health_score": max(0, health_score),
            "weights_used": trace.get("weights_used", {}),
            "ranker_enabled": trace.get("ranker", {}).get("enabled", False),
            "memory_stats": memory_stats,
        }

    @app.get("/api/context/history")
    def context_history(limit: int = Query(20, ge=1, le=100)):
        """返回最近 N 章的上下文健康度趋势。"""
        runtime_dir = _webnovel_dir() / "runtime"
        if not runtime_dir.is_dir():
            return {"items": []}

        items = []
        for trace_file in sorted(runtime_dir.glob("chapter-*.trace.json"), reverse=True)[:limit]:
            try:
                trace = json.loads(trace_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            sections = trace.get("sections", {})
            excluded = sections.get("excluded", [])
            critical_excluded = [s for s in excluded if s in _get_critical_sections()]
            items.append({
                "chapter": trace.get("chapter", 0),
                "stage": trace.get("stage", "unknown"),
                "template": trace.get("template", "default"),
                "included_count": len(sections.get("included", [])),
                "excluded_count": len(excluded),
                "critical_excluded_count": len(critical_excluded),
            })
        return {"items": list(reversed(items))}

    # ===========================================================
    # API：质量预警
    # ===========================================================

    def _get_recent_review_scores(project_root: Path, n: int = 5) -> list[dict]:
        db_path = project_root / ".webnovel" / "index.db"
        if not db_path.is_file():
            return []
        try:
            with closing(sqlite3.connect(str(db_path), timeout=5)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT end_chapter, overall_score FROM review_metrics ORDER BY end_chapter DESC LIMIT ?",
                    (n,),
                ).fetchall()
                return [{"chapter": r["end_chapter"], "score": r["overall_score"]} for r in rows]
        except sqlite3.Error:
            return []

    def _is_declining(scores: list[dict], threshold: int = 3) -> bool:
        if len(scores) < threshold:
            return False
        recent = scores[:threshold]
        return all(
            recent[i]["score"] is not None and recent[i + 1]["score"] is not None
            and (recent[i]["score"] or 0) < (recent[i + 1]["score"] or 0)
            for i in range(len(recent) - 1)
        )

    def _get_overdue_debts(project_root: Path, current_chapter: int) -> list[dict]:
        db_path = project_root / ".webnovel" / "index.db"
        if not db_path.is_file():
            return []
        try:
            with closing(sqlite3.connect(str(db_path), timeout=5)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """SELECT cd.id, cd.debt_type, cd.due_chapter, cd.source_chapter, de.note
                       FROM chase_debt cd
                       LEFT JOIN debt_events de ON de.debt_id = cd.id AND de.event_type = 'created'
                       WHERE cd.status IN ('active', 'overdue') AND cd.due_chapter < ?""",
                    (current_chapter,),
                ).fetchall()
                return [dict(r) for r in rows]
        except sqlite3.Error:
            return []

    def _get_long_absent_characters(project_root: Path, current_chapter: int, threshold: int = 20) -> list[dict]:
        db_path = project_root / ".webnovel" / "index.db"
        if not db_path.is_file():
            return []
        try:
            with closing(sqlite3.connect(str(db_path), timeout=5)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT id, canonical_name, last_appearance FROM entities WHERE is_archived = 0 AND (? - last_appearance) > ?",
                    (current_chapter, threshold),
                ).fetchall()
                return [{"id": r["id"], "name": r["canonical_name"],
                         "absent_chapters": current_chapter - int(r["last_appearance"] or 0)} for r in rows]
        except sqlite3.Error:
            return []

    @app.get("/api/alerts")
    def get_alerts():
        state = _load_state_payload()
        progress = state.get("progress") if isinstance(state, dict) else {}
        current_chapter = int(progress.get("current_chapter") or 0)
        project_root = _get_project_root()
        alerts = []

        # Score decline
        recent = _get_recent_review_scores(project_root, 5)
        if _is_declining(recent, threshold=3):
            alerts.append({"type": "score_decline", "severity": "warning",
                           "detail": f"连续{len(recent)}章审查分下降", "chapters": recent})

        # Overdue debts
        overdue = _get_overdue_debts(project_root, current_chapter)
        for d in overdue:
            detail = d.get("note") or d.get("debt_type", "")
            alerts.append({"type": "debt_overdue", "severity": "critical",
                           "detail": detail, "due_chapter": d.get("due_chapter", 0)})

        # Long-absent characters
        absent = _get_long_absent_characters(project_root, current_chapter)
        for c in absent:
            alerts.append({"type": "character_absent", "severity": "info",
                           "detail": f"{c['name']} 已 {c['absent_chapters']} 章未出场"})

        # Strand monotony
        strand_map = _build_strand_map(state)
        recent_chapters = sorted(strand_map.keys(), reverse=True)[:5]
        if len(recent_chapters) >= 5:
            recent_strands = [strand_map.get(ch, "") for ch in recent_chapters]
            if len(set(recent_strands)) == 1 and recent_strands[0]:
                alerts.append({"type": "strand_monotony", "severity": "info",
                               "detail": f"连续 5 章同一主线: {recent_strands[0]}"})

        # Sort by severity
        sev_order = {"critical": 0, "warning": 1, "info": 2}
        alerts.sort(key=lambda a: sev_order.get(a.get("severity", "info"), 2))

        return {"alerts": alerts, "updated_at": datetime.now(timezone.utc).isoformat()}

    # ===========================================================
    # API：文风约束编辑（读写）
    # ===========================================================

    def _master_setting_path() -> Path:
        return _get_project_root() / ".story-system" / "MASTER_SETTING.json"

    def _anti_patterns_path() -> Path:
        return _get_project_root() / ".story-system" / "anti_patterns.json"

    def _atomic_write_json(path: Path, data: Any, *, use_lock: bool = True) -> None:
        """原子写入 JSON 文件（带备份）。

        `use_lock=False` 是给「调用方已持有同一把 .lock」的场景用的逃生口：
        `security_utils.atomic_write_json()` 内部会自己 acquire
        `<file>.lock`，而 filelock **不可重入**——外层若已经持锁
        （`_locked_anti_patterns()`），内层再 acquire 会一直等到超时，
        抛 AtomicWriteError 后被 FastAPI 吞成 500。保持默认 True，
        未加外层锁的调用方行为不变。
        """
        try:
            from security_utils import atomic_write_json as _aw
        except ImportError:
            from scripts.security_utils import atomic_write_json as _aw
        _aw(path, data, backup=True, use_lock=use_lock)

    def _locked_anti_patterns():
        """返回 anti_patterns.json 的文件锁上下文管理器。"""
        import filelock
        lock_path = _anti_patterns_path().with_suffix(".json.lock")
        return filelock.FileLock(str(lock_path), timeout=5)

    @app.get("/api/style/master-setting")
    def get_master_setting():
        """读取 MASTER_SETTING.json。"""
        path = _master_setting_path()
        if not path.is_file():
            raise HTTPException(404, "MASTER_SETTING.json 不存在")
        return json.loads(path.read_text(encoding="utf-8"))

    @app.put("/api/style/master-setting")
    def update_master_setting(request: dict):
        """更新 master_constraints 字段。locked 字段不允许修改。"""
        path = _master_setting_path()
        if not path.is_file():
            raise HTTPException(404, "MASTER_SETTING.json 不存在")

        current = json.loads(path.read_text(encoding="utf-8"))
        constraints = request.get("master_constraints")
        if not isinstance(constraints, dict):
            raise HTTPException(400, "缺少 master_constraints 字段")

        # 检查 locked 字段
        locked = (current.get("override_policy") or {}).get("locked") or []
        for key in constraints:
            if f"master_constraints.{key}" in locked:
                raise HTTPException(403, f"字段 {key} 已锁定，不允许修改")

        current.setdefault("master_constraints", {}).update(constraints)
        _atomic_write_json(path, current)

        # 触发 SSE 通知
        try:
            _watcher.publish(json.dumps({
                "type": "style-updated", "layer": "master-setting", "ts": time.time(),
            }))
        except Exception:
            pass

        return {"ok": True, "master_constraints": current["master_constraints"]}

    @app.get("/api/style/anti-patterns")
    def get_anti_patterns():
        """读取 anti_patterns.json。"""
        path = _anti_patterns_path()
        if not path.is_file():
            return {"patterns": []}
        data = json.loads(path.read_text(encoding="utf-8"))
        return {"patterns": data if isinstance(data, list) else []}

    @app.post("/api/style/anti-patterns")
    def add_anti_pattern(request: dict):
        """追加新反模式（带文件锁防并发）。"""
        text = (request.get("text") or "").strip()
        if not text:
            raise HTTPException(400, "text 不能为空")

        path = _anti_patterns_path()
        with _locked_anti_patterns():
            existing = []
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                existing = data if isinstance(data, list) else []

            # 去重
            seen = {str(item.get("text", "")).strip() for item in existing if isinstance(item, dict)}
            if text in seen:
                raise HTTPException(409, "该反模式已存在")

            entry = {
                "text": text,
                "source_table": "dashboard_manual",
                "source_id": f"manual_{int(time.time())}",
                "added_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            existing.append(entry)
            # 外层已持 _locked_anti_patterns() 的锁，内层不能再 acquire
            _atomic_write_json(path, existing, use_lock=False)

        try:
            _watcher.publish(json.dumps({
                "type": "style-updated", "layer": "anti-patterns", "ts": time.time(),
            }))
        except Exception:
            pass

        return {"ok": True, "entry": entry, "total": len(existing)}

    @app.delete("/api/style/anti-patterns")
    def delete_anti_pattern(text: str = Query(..., min_length=1)):
        """按文本内容删除反模式（带文件锁防并发）。"""
        text = text.strip()
        if not text:
            raise HTTPException(400, "text 不能为空")

        path = _anti_patterns_path()
        if not path.is_file():
            raise HTTPException(404, "anti_patterns.json 不存在")

        with _locked_anti_patterns():
            data = json.loads(path.read_text(encoding="utf-8"))
            existing = data if isinstance(data, list) else []
            new_list = [item for item in existing
                        if not (isinstance(item, dict) and str(item.get("text", "")).strip() == text)]
            if len(new_list) == len(existing):
                raise HTTPException(404, f"未找到反模式: {text}")
            # 外层已持 _locked_anti_patterns() 的锁，内层不能再 acquire
            _atomic_write_json(path, new_list, use_lock=False)

        try:
            _watcher.publish(json.dumps({
                "type": "style-updated", "layer": "anti-patterns", "ts": time.time(),
            }))
        except Exception:
            pass

        return {"ok": True, "removed_text": text, "total": len(new_list)}

    # ===========================================================
    # API：文风约束只读数据
    # ===========================================================

    @app.get("/api/style/techniques")
    def get_techniques():
        """读取写作技法 CSV。"""
        # 从 dashboard 模块位置推导仓库根目录（.opencode/dashboard/app.py → .opencode/）
        opencode_dir = Path(__file__).resolve().parent.parent
        csv_path = opencode_dir / "references" / "csv" / "写作技法.csv"
        if not csv_path.is_file():
            for candidate in [
                _get_project_root() / ".opencode" / "references" / "csv" / "写作技法.csv",
                Path.cwd() / ".opencode" / "references" / "csv" / "写作技法.csv",
            ]:
                if candidate.is_file():
                    csv_path = candidate
                    break
        if not csv_path.is_file():
            return {"techniques": [], "error": f"CSV 文件不存在: {csv_path.name}"}

        import csv as csv_mod
        techniques = []
        try:
            with open(csv_path, "r", encoding="utf-8-sig") as f:
                reader = csv_mod.DictReader(f)
                for row in reader:
                    techniques.append({
                        "id": row.get("编号", ""),
                        "category": row.get("分类", ""),
                        "name": row.get("技法名称", ""),
                        "summary": row.get("核心摘要", ""),
                        "instruction": row.get("大模型指令", ""),
                        "keywords": row.get("关键词", ""),
                        "pitfalls": row.get("毒点", ""),
                        "positive_example": row.get("正例", ""),
                        "negative_example": row.get("反例", ""),
                        "applicable_genre": row.get("适用题材", ""),
                        "scene": row.get("适用场景", ""),
                    })
        except Exception as e:
            return {"techniques": [], "error": f"CSV 读取失败: {e}"}
        return {"techniques": techniques}

    @app.get("/api/style/chapters")
    def list_chapter_contracts():
        """列出所有章级合同摘要。"""
        chapters_dir = _get_project_root() / ".story-system" / "chapters"
        if not chapters_dir.is_dir():
            return {"chapters": []}

        result = []
        for f in sorted(chapters_dir.glob("chapter_*.json"), key=lambda p: int(re.search(r"(\d+)", p.name).group(1)) if re.search(r"(\d+)", p.name) else 0):
            m = re.search(r"chapter_(\d+)\.json$", f.name)
            if not m:
                continue
            ch_num = int(m.group(1))
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                directive = data.get("chapter_directive") or {}
                result.append({
                    "chapter": ch_num,
                    "goal": str(directive.get("goal", ""))[:100],
                    "time_anchor": directive.get("time_anchor", ""),
                    "strand": directive.get("strand", ""),
                    "hook_type": directive.get("hook_type", ""),
                    "hook_strength": directive.get("hook_strength", ""),
                })
            except Exception:
                result.append({"chapter": ch_num, "goal": "(读取失败)", "time_anchor": "", "strand": "", "hook_type": "", "hook_strength": ""})
        return {"chapters": result}

    @app.get("/api/style/chapters/{chapter}")
    def get_chapter_contract(chapter: int):
        """读取单章合同详情。"""
        chapters_dir = _get_project_root() / ".story-system" / "chapters"
        if not chapters_dir.is_dir():
            raise HTTPException(404, "章级合同目录不存在")

        # 尝试多种格式
        for pattern in [f"chapter_{chapter:03d}.json", f"chapter_{chapter:04d}.json", f"chapter_{chapter}.json"]:
            path = chapters_dir / pattern
            if path.is_file():
                return json.loads(path.read_text(encoding="utf-8"))

        raise HTTPException(404, f"第 {chapter} 章合同不存在")

    @app.get("/api/style/prompts")
    def get_prompts():
        """读取设定集/prompts/ 下的所有 .md 文件。"""
        prompts_dir = _get_project_root() / "设定集" / "prompts"
        if not prompts_dir.is_dir():
            return {"prompts": []}
        result = []
        for f in sorted(prompts_dir.glob("*.md")):
            try:
                content = f.read_text(encoding="utf-8").strip()
                result.append({"name": f.stem, "filename": f.name, "content": content})
            except Exception:
                result.append({"name": f.stem, "filename": f.name, "content": "", "error": "读取失败"})
        return {"prompts": result}

    @app.post("/api/style/prompts")
    def create_prompt(request: dict):
        """创建新的提示词文件。"""
        name = (request.get("name") or "").strip()
        content = (request.get("content") or "").strip()
        if not name:
            raise HTTPException(400, "name 不能为空")
        if not content:
            raise HTTPException(400, "content 不能为空")
        # 文件名安全检查：先 strip 再检查路径穿越
        safe_name = name.strip()
        if not safe_name:
            raise HTTPException(400, "文件名不能为空")
        if "/" in safe_name or "\\" in safe_name or safe_name == "..":
            raise HTTPException(400, "文件名包含非法字符")
        if re.search(r'[:*?"<>|]', safe_name):
            raise HTTPException(400, "文件名包含 Windows 保留字符: :*?\"<>|")

        prompts_dir = _get_project_root() / "设定集" / "prompts"
        prompts_dir.mkdir(parents=True, exist_ok=True)
        path = prompts_dir / f"{safe_name}.md"
        if path.is_file():
            raise HTTPException(409, f"文件已存在: {path.name}")

        path.write_text(content + "\n", encoding="utf-8")
        try:
            _watcher.publish(json.dumps({
                "type": "style-updated", "layer": "prompts", "ts": time.time(),
            }))
        except Exception:
            pass
        return {"ok": True, "filename": path.name}

    @app.put("/api/style/prompts/{filename}")
    def update_prompt(filename: str, request: dict):
        """更新提示词文件内容。"""
        content = (request.get("content") or "").strip()
        if not content:
            raise HTTPException(400, "content 不能为空")
        # 安全检查：先 strip 再检查路径穿越
        filename = filename.strip()
        if not filename:
            raise HTTPException(400, "非法文件名")
        if "/" in filename or "\\" in filename or filename == "..":
            raise HTTPException(400, "非法文件名")
        if re.search(r'[:*?"<>|]', filename):
            raise HTTPException(400, "文件名包含 Windows 保留字符")

        prompts_dir = _get_project_root() / "设定集" / "prompts"
        path = prompts_dir / filename
        if not path.is_file():
            raise HTTPException(404, f"文件不存在: {filename}")

        path.write_text(content + "\n", encoding="utf-8")
        try:
            _watcher.publish(json.dumps({
                "type": "style-updated", "layer": "prompts", "ts": time.time(),
            }))
        except Exception:
            pass
        return {"ok": True, "filename": filename}

    @app.delete("/api/style/prompts/{filename}")
    def delete_prompt(filename: str):
        """删除提示词文件。"""
        filename = filename.strip()
        if not filename:
            raise HTTPException(400, "非法文件名")
        if "/" in filename or "\\" in filename or filename == "..":
            raise HTTPException(400, "非法文件名")
        if re.search(r'[:*?"<>|]', filename):
            raise HTTPException(400, "文件名包含 Windows 保留字符")

        prompts_dir = _get_project_root() / "设定集" / "prompts"
        path = prompts_dir / filename
        if not path.is_file():
            raise HTTPException(404, f"文件不存在: {filename}")

        path.unlink()
        try:
            _watcher.publish(json.dumps({
                "type": "style-updated", "layer": "prompts", "ts": time.time(),
            }))
        except Exception:
            pass
        return {"ok": True, "deleted": filename}

    @app.get("/api/style/reviewer-checklist")
    def get_reviewer_checklist():
        """读取审查维度清单。"""
        checklist = [
            {"dimension": "设定一致性", "content": "角色状态/世界规则/物品属性是否与 state.json 一致", "format": "[设定]: pass 或 发现N个问题(简述)", "must_bash": True},
            {"dimension": "时间线", "content": "事件顺序/时间跨度是否合理", "format": "[时间线]: pass 或 发现N个问题(简述)", "must_bash": True},
            {"dimension": "叙事连贯", "content": "视角是否统一/场景切换是否有过渡", "format": "[连贯]: pass 或 发现N个问题(简述)", "must_bash": False},
            {"dimension": "角色一致性", "content": "对话风格/行为动机是否符合人设", "format": "[角色]: pass 或 发现N个问题(简述)", "must_bash": False},
            {"dimension": "逻辑", "content": "因果关系/行为后果是否合理", "format": "[逻辑]: pass 或 发现N个问题(简述)", "must_bash": False},
            {"dimension": "项目规则", "content": "破折号≤20、但≤6、不是X是Y≤1、句号≤70/千字、系统【】格式", "format": "[规则]: pass 或 发现N个问题(简述)", "must_bash": True},
        ]
        # 也返回 anti_patterns
        ap_path = _anti_patterns_path()
        anti_patterns = []
        if ap_path.is_file():
            try:
                data = json.loads(ap_path.read_text(encoding="utf-8"))
                anti_patterns = data if isinstance(data, list) else []
            except Exception:
                pass
        return {"checklist": checklist, "anti_patterns": anti_patterns}

    # ===========================================================
    # API：运维操作（安全写入口）
    # ===========================================================

    _ACTIONS = {
        "ssot-verify": ["ssot", "verify"],
        "ssot-rebuild": ["ssot", "rebuild"],
        "entity-clean": ["entity-clean", "--mark-invalid"],
    }

    @app.post("/api/actions/{action}")
    def run_action(action: str):
        """Execute a low-risk CLI action and return output."""
        if action not in _ACTIONS:
            raise HTTPException(403, f"不允许的操作: {action}")

        # Rate limit: 1 per second per action
        now = time.time()
        last = _ACTION_RATE_LIMIT.get(action, 0)
        if now - last < 1.0:
            raise HTTPException(429, "操作过于频繁，请稍后再试")
        _ACTION_RATE_LIMIT[action] = now

        cmd = [
            sys.executable, "-X", "utf8",
            str(SCRIPTS_DIR / "webnovel.py"),
            "--project-root", str(_get_project_root()),
            *_ACTIONS[action],
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "操作超时（30s）")

        # Push SSE event to notify frontend
        try:
            _watcher.publish(json.dumps({
                "type": "action-done", "action": action,
                "code": result.returncode, "ts": time.time(),
            }))
        except Exception:
            pass

        return {
            "action": action,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "code": result.returncode,
        }

    # ===========================================================
    # API：批量操作
    # ===========================================================

    _BATCH_ACTIONS = {
        "write": {
            "cmd": ["orchestrate", "write"],
            "timeout": 300,
            "desc": "批量写入章节",
        },
        "delete": {
            "cmd": ["delete-chapters"],
            "timeout": 60,
            "desc": "批量删除章节",
        },
    }

    @app.post("/api/batch/{action}")
    async def batch_action(action: str, request: dict):
        """批量操作（write/delete），使用 async subprocess 避免阻塞。"""
        if action not in _BATCH_ACTIONS:
            raise HTTPException(403, f"不允许的批量操作: {action}")

        chapters = request.get("chapters")
        if not chapters:
            raise HTTPException(400, "chapters 不能为空")
        chapters = str(chapters).strip()
        if not re.match(r'^[\d,\-\s]+$', chapters):
            raise HTTPException(400, "chapters 格式无效，只允许数字、逗号、连字符")

        spec = _BATCH_ACTIONS[action]
        cmd = [
            sys.executable, "-X", "utf8",
            str(SCRIPTS_DIR / "webnovel.py"),
            "--project-root", str(_get_project_root()),
            *spec["cmd"], chapters,
        ]

        if action == "delete" and not request.get("confirm", False):
            cmd.append("--dry-run")

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=spec["timeout"],
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            raise HTTPException(504, f"批量操作超时（{spec['timeout']}s）")

        result_stdout = stdout.decode("utf-8", errors="replace")
        result_stderr = stderr.decode("utf-8", errors="replace")
        result_code = proc.returncode or 0

        try:
            _watcher.publish(json.dumps({
                "type": "batch-done", "action": action,
                "code": result_code, "ts": time.time(),
            }))
        except Exception:
            pass

        return {
            "action": action,
            "desc": spec["desc"],
            "stdout": result_stdout,
            "stderr": result_stderr,
            "code": result_code,
            "dry_run": action == "delete" and not request.get("confirm", False),
        }

    # ===========================================================
    # 前端静态文件托管
    # ===========================================================

    if STATIC_DIR.is_dir() and (STATIC_DIR / "index.html").is_file():
        assets_dir = STATIC_DIR / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}")
        def serve_spa(full_path: str):
            """SPA fallback：任何非 /api 路径都返回 index.html。"""
            if full_path.startswith("api/"):
                raise HTTPException(404, "API 路径不存在")
            index = STATIC_DIR / "index.html"
            if index.is_file():
                return FileResponse(str(index))
            raise HTTPException(404, "前端尚未构建")
    else:
        @app.get("/")
        def no_frontend():
            build_cmd = "cd .opencode/dashboard/frontend && npm install && npm run build"
            return HTMLResponse(
                "<h2>Webnovel Dashboard API is running</h2>"
                "<p>前端尚未构建。请先在 <code>dashboard/frontend</code> 目录执行：</p>"
                f"<pre><code>{build_cmd}</code></pre>"
                "<p>构建完成后刷新页面即可。API 文档：<a href='/docs'>/docs</a></p>")

    return app


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------

def _walk_tree(folder: Path, root: Path) -> list[dict]:
    items = []
    for child in sorted(folder.iterdir()):
        if child.is_symlink():
            continue
        rel = str(child.relative_to(root)).replace("\\", "/")
        if child.is_dir():
            items.append({"name": child.name, "type": "dir", "path": rel, "children": _walk_tree(child, root)})
        else:
            items.append({"name": child.name, "type": "file", "path": rel, "size": child.stat().st_size})
    return items


def _is_child(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False
